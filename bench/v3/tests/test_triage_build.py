import os
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("BANK_SOURCE", "/nonexistent-source")   # no defaults in bankbuild: tests that reach git are mocked
os.environ.setdefault("BANK_GUARD", "/nonexistent-guard")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import triage_build as tb
from support import TempCase

KEY = {"defects": [{"id": "d1", "severity": "high", "locations": [{"file": "a.py", "start": 10, "end": 12}]},
                   {"id": "d2", "severity": "medium", "locations": [{"file": "b.py", "start": 40, "end": 40}]}],
       "known_false": []}
KEYS = {"q1": KEY, "q2": {"defects": [], "known_false": []}}


def op(file, start, fp, severity="high", claim="c"):
    return {"file": file, "start": start, "end": start, "severity": severity, "claim": claim, "fp": fp}


def row(qid, ops, batch="land-first@2026-12-01"):
    return {"key": [qid, "cfg"], "batch": batch, "result": {"opinions": ops}}


ROWS = [row("q1", [op("a.py", 11, "m1"), op("a.py", 12, "m2"), op("b.py", 40, "m3"), op("z.py", 1, "dup"),
                   op("z.py", 2, "inv"), op("z.py", 3, "none"), op("a.py", 11, "low", severity="low"),
                   {**op("n.py", 1, "nolines"), "start": None, "end": None}]),
        row("q2", [op("y.py", 5, "free")]),
        row("q1", [op("a.py", 10, "other")], batch="daily-spec@2026-12-02"),
        row("q3", [op("a.py", 11, "outside")])]
VERDICTS = [{"k": "q1:dup", "v": {"verdict": "duplicate", "of": "d1"}},
            {"k": "q1:inv", "v": {"verdict": "invalid", "of": None}},
            {"k": "q2:free", "v": {"verdict": "valid", "of": None}},
            {"k": "q9:zzz", "v": {"verdict": "duplicate", "of": "dX"}},
            {"k": "q1:ghost", "v": {"verdict": "duplicate", "of": "nope"}}]


def derived():
    rulings = tb.rulings_from_verdicts(VERDICTS, KEYS)
    runs = tb.runs_from_cache(ROWS, {"q1", "q2"})
    return tb.triage_derive.derive(runs, KEYS, rulings), rulings


class InputTest(unittest.TestCase):
    def test_runs_keep_only_wanted_scenario_questions_and_lines(self):
        runs = tb.runs_from_cache(ROWS, {"q1", "q2"})
        self.assertEqual([r["question"] for r in runs], ["q1", "q2"])
        self.assertEqual(len(runs[0]["findings"]), 7)

    def test_rulings(self):
        rulings = tb.rulings_from_verdicts(VERDICTS, KEYS)
        self.assertEqual(rulings[("q1", "dup")], {"valid": True, "severity": "high", "of": "d1"})
        self.assertEqual(rulings[("q1", "inv")], {"valid": False})
        self.assertEqual(rulings[("q2", "free")], {"valid": True})
        self.assertNotIn(("q1", "ghost"), rulings)
        self.assertEqual(len(rulings), 3)


class SelectTest(unittest.TestCase):
    def pick(self, unjudged="skip", dedup="fingerprint", caps=None, per_question=0):
        questions, rulings = derived()
        return tb.select(questions, KEYS, rulings, unjudged, dedup, caps or {}, per_question)

    def test_skip_drops_unjudged(self):
        kept, counts = self.pick()
        self.assertEqual(sorted(q["fingerprint"] for q in kept), ["dup", "free", "inv", "m1", "m2", "m3"])
        self.assertEqual(counts["unjudged_dropped"], 1)
        self.assertEqual({q["fingerprint"]: q["gold"] for q in kept},
                         {"m1": "fix-now", "m2": "fix-now", "dup": "fix-now", "inv": "ignore", "free": "follow-up", "m3": "follow-up"})

    def test_ignore_keeps_unjudged_as_ignore(self):
        kept, _ = self.pick(unjudged="ignore")
        self.assertEqual({q["fingerprint"]: q["gold"] for q in kept}["none"], "ignore")

    def test_dedup_by_defect_collapses_opinions_of_one_defect(self):
        kept, counts = self.pick(dedup="defect")
        self.assertEqual(len([q for q in kept if q["gold"] == "fix-now"]), 1)     # m1, m2 and dup all land on d1
        self.assertEqual(counts["duplicate_dropped"], 2)

    def test_caps(self):
        kept, counts = self.pick(caps={"fix-now": 1})
        self.assertEqual(len([q for q in kept if q["gold"] == "fix-now"]), 1)
        self.assertEqual(counts["class_cap_dropped"], 2)
        kept, counts = self.pick(per_question=1)
        self.assertEqual(sorted(q["question"] for q in kept), ["q1", "q2"])

    def test_same_inputs_same_choice(self):
        self.assertEqual(self.pick(caps={"fix-now": 2})[0], self.pick(caps={"fix-now": 2})[0])


class ItemTest(TempCase):
    def test_finding_row(self):
        f = {"severity": "high", "file": "a.py", "start": 3, "end": 3, "claim": "x | y"}
        self.assertEqual(tb.finding_row(f), "| high | a.py:3 | x / y |")
        self.assertEqual(tb.finding_row({**f, "end": 9}), "| high | a.py:3-9 | x / y |")

    def test_item_and_key_share_an_id_and_carry_the_label(self):
        question = derived()[0][0]
        item, key = tb.make_item(question, "RULE", "DIFF")
        self.assertEqual((item["id"], item["scenario"], item["split"]), (key["id"], "triage", "dev"))
        self.assertEqual((item["severity"], item["diff"]), ("RULE", "DIFF"))
        self.assertEqual(key["label"], question["gold"])

    def bank(self, name):
        bank = self.tmp / name
        for sub in ("items", "keys", "manifest", "notes/capval"):
            (bank / sub).mkdir(parents=True)
        return bank

    def test_write_is_repeatable_and_leaves_existing_items(self):
        bank = self.bank("write")
        made = [tb.make_item(q, "RULE", "DIFF") for q in derived()[0][:2]]
        self.assertEqual(tb.write_bank(bank, made), 2)
        first = (bank / "items" / f"{made[0][0]['id']}.json").read_text()
        self.assertEqual(tb.write_bank(bank, made), 0)
        self.assertEqual((bank / "items" / f"{made[0][0]['id']}.json").read_text(), first)
        self.assertEqual(len(list((bank / "manifest").glob("dev-*.json"))), 1)

    def test_unwritable_questions_do_not_use_cap_slots(self):
        questions, rulings = derived()
        long_one = next(q for q in questions if q["gold"] == "fix-now")
        kept, counts = tb.select(questions, KEYS, rulings, "skip", "fingerprint", {"fix-now": 1}, 0, lambda q: q is not long_one)
        self.assertEqual(counts["too_long_dropped"], 1)
        self.assertEqual(sum(q["gold"] == "fix-now" for q in kept), 1)   # the cap is filled by a question that can be written

    def test_main_counts_without_write_and_writes_with_it(self):
        bank = self.bank("main")
        for qid in KEYS:
            (bank / "items" / f"{qid}.json").write_text(json.dumps({"id": qid, "scenario": "land-first", "split": "dev",
                                                                     "base": "b", "commits": ["c"]}))
            (bank / "keys" / f"{qid}.json").write_text(json.dumps(KEYS[qid]))
        (bank / "notes/capval/cache.json").write_text("\n".join(json.dumps(r) for r in ROWS))
        (bank / "notes/capval/verdicts-opus.json").write_text("\n".join(json.dumps(v) for v in VERDICTS))
        (self.tmp / "rule.txt").write_text("RULE\n")
        args = ["--bank", str(bank), "--unjudged", "skip", "--dedup", "fingerprint", "--max-per-question", "0", "--cap", "none"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(tb, "diff_from", return_value="DIFF"):   # the dry run sizes diffs too
            tb.main(args)
        self.assertIn("kept by class {'fix-now': 3, 'follow-up': 2, 'ignore': 1}", out.getvalue())
        self.assertEqual(len(list((bank / "items").glob("*.json"))), 2)       # only the two land-first inputs
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(tb, "diff_from", return_value="DIFF"):
            tb.main(args + ["--write", "--severity-file", str(self.tmp / "rule.txt")])
        written = [w for w in (json.loads(p.read_text()) for p in (bank / "items").glob("*.json")) if w["scenario"] == "triage"]
        self.assertEqual(len(written), 6)
        self.assertEqual({w["severity"] for w in written}, {"RULE"})


if __name__ == "__main__":
    unittest.main()
