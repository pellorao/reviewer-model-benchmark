import os
import contextlib
import io
import json
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("BANK_SOURCE", "/nonexistent-source")   # no defaults in bankbuild: tests that reach git are mocked
os.environ.setdefault("BANK_GUARD", "/nonexistent-guard")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bankbuild as bb
import bankmaint as bm
from support import commit_file, new_repo


def info(base="B", lines=100, **extra):
    return {"base": base, "tip": base + "t", "commits": [base + "1"], "lines": lines, "code_files": ["a.py"], "merged": 0,
            "stratum": "recent", "side": "dev", "fixes": [], **extra}


class Bank:
    """A throwaway bank directory and a Cfg whose model call is a fake."""

    def __init__(self, answers=()):
        self.dir = tempfile.TemporaryDirectory(prefix="bm-")
        self.bank = Path(self.dir.name)
        for sub in ("items", "keys", "manifest", "notes/work", "notes/capval"):
            (self.bank / sub).mkdir(parents=True)
        self.prompts, self.answers = [], list(answers)
        self.cfg = bm.Cfg("t1", ask=self.ask, bank=self.bank, src=self.bank, tmp=self.bank)

    def ask(self, prompt, max_usd=0.8):
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)

    def put(self, name, data):
        path = self.bank / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else "\n".join(json.dumps(r) for r in data) if isinstance(data, list) else json.dumps(data))

    def close(self):
        self.dir.cleanup()


class Case(unittest.TestCase):
    def setUp(self):
        self.b = Bank()
        self.cfg = self.b.cfg
        self.addCleanup(self.b.close)


class SpendTest(Case):
    def row(self, cost=0.5):
        return {"type": "result", "result": "answer", "total_cost_usd": cost}

    def test_ask_records_every_call_and_returns_text(self):
        ask = bm.make_ask(self.cfg)
        with mock.patch.object(bb, "llm_result", return_value=self.row()) as call:
            self.assertEqual(ask("p", 0.3), "answer")
        self.assertEqual(call.call_args.kwargs["label"], "reviewer-bench/bankmaint-t1")
        self.assertEqual(call.call_args.kwargs["max_starts"], bm.CALL_STARTS)
        self.assertEqual(bm.spent(self.cfg.work / "spend-t1.jsonl")[0], 1)

    def test_failed_call_counts_and_raises(self):
        ask = bm.make_ask(self.cfg, "custom")
        with mock.patch.object(bb, "llm_result", side_effect=RuntimeError("x")):
            with self.assertRaises(RuntimeError):
                ask("p")
        self.assertEqual(bm.spent(self.cfg.work / "spend-t1.jsonl"), (1, 0.0))

    def test_stops_at_call_and_dollar_limits(self):
        ledger = self.cfg.work / "spend-t1.jsonl"
        ask = bm.make_ask(self.cfg)
        for rows in ([{"usd": 0}] * bm.MAX_CALLS, [{"usd": bm.MAX_USD}]):
            self.b.put("notes/work/spend-t1.jsonl", rows)
            with mock.patch.object(bb, "llm_result") as call:
                with self.assertRaises(SystemExit):
                    ask("p")
            call.assert_not_called()
        self.assertEqual(bm.spent(ledger)[0], 1)


class PoolTest(Case):
    def test_known_pool_merges_first_build_and_other_tags_only(self):
        self.b.put("notes/work/pool.json", {"a": info("A")})
        self.b.put("notes/work/pool-t0.json", {"new": {"b": info("B")}, "old_now": {}})
        self.b.put("notes/work/pool-t1.json", {"new": {"c": info("C")}, "old_now": {}})
        self.assertEqual(sorted(bm.known_pool(self.cfg)), ["a", "b"])

    def test_k2_done_before_skips_errors(self):
        self.b.put("notes/work/k2.json", {"m:f1": {"real_defect": True}, "m:f2": {"error": "X"}})
        self.b.put("notes/work/k2-t0.json", {"n:f3": {"real_defect": False}})
        self.b.put("notes/work/k2-t1.json", {"o:f4": {"real_defect": False}})
        self.assertEqual(bm.k2_done_before(self.cfg), {"m:f1", "n:f3"})

    def test_prep_marks_new_branches_and_strata_and_keeps_old_sides(self):
        self.b.put("notes/work/pool.json", {"old1": info("O1", side="reserve"), "old2": info("O2")})
        now = 100 * 86400
        branches = {"old1": info("O1", merged=now), "old2": info("O2", merged=0),
                    **{f"n{i}": info(f"N{i}", merged=now if i else 0) for i in range(5)},
                    "tiny": info("T", lines=1)}
        fixed = {("n1", "FIX"): ["a.py"]}
        with mock.patch.object(bb, "branches", return_value=branches), mock.patch.object(bb, "fix_pairs", return_value=fixed), \
                mock.patch.object(bb, "git", return_value="HEAD1\n"), mock.patch.object(bm.time, "time", return_value=now):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                bm.prep(self.cfg)
        pool = bm.load_pool(self.cfg)
        self.assertEqual(pool["source_head"], "HEAD1")
        self.assertEqual(sorted(pool["new"]), [f"n{i}" for i in range(5)])   # old and unusable branches are not new
        self.assertEqual(pool["new"]["n1"]["stratum"], "fixed")
        self.assertEqual(pool["new"]["n0"]["stratum"], "clean")
        self.assertEqual(pool["new"]["n2"]["stratum"], "recent")
        self.assertEqual(pool["old_now"]["old1"]["side"], "reserve")
        self.assertEqual(pool["old_now"]["old2"]["stratum"], "clean")
        self.assertIn("new usable 5", out.getvalue())

    def test_second_tag_sees_first_tags_new_branches_as_old(self):
        self.b.put("notes/work/pool.json", {})
        self.b.put("notes/work/pool-t0.json", {"new": {"n0": info("N0", side="reserve")}, "old_now": {}})
        with mock.patch.object(bb, "branches", return_value={"n0": info("N0", merged=0), "n1": info("N1")}), \
                mock.patch.object(bb, "fix_pairs", return_value={}), mock.patch.object(bb, "git", return_value="H\n"), \
                contextlib.redirect_stdout(io.StringIO()):
            bm.prep(self.cfg)
        pool = bm.load_pool(self.cfg)
        self.assertEqual(list(pool["new"]), ["n1"])
        self.assertEqual(pool["old_now"]["n0"]["side"], "reserve")


class K2Test(Case):
    pool = {"new": {"m1": info("M1", fixes=[{"fix": "F1", "files": []}, {"fix": "F2", "files": []}]),
                    "m2": info("M2", side="reserve", fixes=[{"fix": "F3", "files": []}])},
            "old_now": {"m3": {"side": "dev", "stratum": "fixed", "fixes": [{"fix": "F4", "files": []}]},
                        "m4": {"side": "dev", "stratum": "clean", "fixes": []}}}

    def test_candidates_dev_side_with_fixes_not_used_not_done(self):
        self.b.put("items/w3-x.json", {"origin": "m3"})
        got = bm.k2_candidates(self.cfg, self.pool, {"m1:F2"})
        self.assertEqual(got, [("m1", "F1")])
        self.assertEqual(bm.k2_candidates(self.cfg, self.pool, set()), [("m1", "F1"), ("m1", "F2")])

    def run_k2(self, answers, limit=None):
        self.b.answers = list(answers)
        self.b.put("notes/work/pool-t1.json", self.pool)
        self.b.put("notes/work/pool.json", {"m3": info("M3")})
        with mock.patch.object(bb, "diff_text", return_value="diff"), \
                mock.patch.object(bb, "git", side_effect=lambda *a, **k: "text"), contextlib.redirect_stdout(io.StringIO()):
            bm.k2(self.cfg, limit)
        return json.loads((self.cfg.work / "k2-t1.json").read_text())

    def test_answers_and_errors_are_saved_and_errors_asked_again(self):
        good = {"real_defect": True, "introduced_by_branch": True, "severity": "high", "summary": "s", "trigger": "t", "file": "f.py", "anchor": "a"}
        partial = {"real_defect": True, "severity": "high"}
        done = self.run_k2([good, "no json here", partial])
        self.assertEqual(len(done), 3)
        self.assertEqual(sum("error" in v for v in done.values()), 2)   # unparsable and missing-field answers are errors to re-ask
        self.assertEqual(len(self.b.prompts), 3)
        self.assertIn("=== FIX DIFF ===", self.b.prompts[0])
        self.b.prompts.clear()
        done = self.run_k2([good, good])
        self.assertEqual(len(self.b.prompts), 2)
        self.assertFalse(any("error" in v for v in done.values()))

    def test_limit(self):
        self.assertEqual(len(self.run_k2([{"real_defect": False}], limit=1)), 1)

    def test_non_string_text_field_is_an_error_to_re_ask(self):
        null_anchor = {"real_defect": True, "introduced_by_branch": True, "severity": "high", "summary": "s", "trigger": "t", "file": "f.py", "anchor": None}
        done = self.run_k2([null_anchor], limit=1)
        self.assertEqual(list(done.values()), [{"error": "TypeError"}])

    def test_usage_stop_keeps_finished_answers(self):
        self.b.put("notes/work/pool-t1.json", self.pool)
        self.b.put("notes/work/pool.json", {"m3": info("M3")})
        self.b.answers = [{"real_defect": True}, SystemExit("usage stop"), SystemExit("usage stop")]
        with mock.patch.object(bb, "diff_text", return_value="d"), mock.patch.object(bb, "git", return_value="t"), \
                mock.patch.object(bm, "PARALLEL", 1), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                bm.k2(self.cfg)
        self.assertEqual(len(json.loads((self.cfg.work / "k2-t1.json").read_text())), 1)

    def test_answer_is_on_disk_before_the_next_call(self):
        """A killed run (no `finally`) keeps every finished call: the work file holds it when the next call starts."""
        self.b.put("notes/work/pool-t1.json", self.pool)
        self.b.put("notes/work/pool.json", {"m3": info("M3")})
        seen = []

        def ask(prompt, max_usd=0.8):
            path = self.cfg.work / "k2-t1.json"
            seen.append(len(json.loads(path.read_text())) if path.exists() else 0)
            return json.dumps({"real_defect": True})
        self.cfg.ask = ask
        with mock.patch.object(bb, "diff_text", return_value="d"), mock.patch.object(bb, "git", return_value="t"), \
                mock.patch.object(bm, "PARALLEL", 1), contextlib.redirect_stdout(io.StringIO()):
            bm.k2(self.cfg)
        self.assertEqual(seen, [0, 1, 2])


class PlantTest(unittest.TestCase):
    def test_line_range_counts_lines_of_the_replacement(self):
        text = "a\nNEW1\nb\nOLD\nc\n"   # the replacement text also appears earlier: the span still starts at the old text
        self.assertEqual(bm.plant_line_range(text, {"old": "OLD", "new": "NEW1\nNEW2"}), (4, 5))
        self.assertEqual(bm.plant_line_range(text, {"old": "OLD\n", "new": ""}), (4, 4))

    def test_make_patch_replaces_once_and_numbers_lines(self):
        patch, span = bm.make_patch("a\nb\nc\n", {"file": "f.py", "old": "b", "new": "B"})
        self.assertIn("-b\n+B\n", patch)
        self.assertIn("--- a/f.py", patch)
        self.assertEqual(span, (2, 2))

    def test_make_patch_refuses_missing_or_repeated_text(self):
        for old in ("zz", "a"):
            with self.assertRaises(ValueError):
                bm.make_patch("a\na\n", {"file": "f", "old": old, "new": "x"})

    def test_candidates_dev_recent_sized_language_unused_in_hash_order(self):
        ok = info("A")
        pool = {"new": {"a": ok, "b": info("B", lines=10), "c": info("C", side="reserve"), "d": info("D", stratum="fixed"),
                        "e": info("E", code_files=["x.md"]), "f": info("F"), "g": info("G")}}
        self.b = Bank(); self.addCleanup(self.b.close)
        self.b.put("items/w3-x.json", {"origin": "g"})
        got = bm.k3_candidates(self.b.cfg, pool, 5)
        self.assertEqual(sorted(got), ["a", "f"])
        self.assertEqual(bm.k3_candidates(self.b.cfg, pool, 1), got[:1])


class MaterializeTest(unittest.TestCase):
    """One real synthetic repository: a planted patch must replay and byte-compile."""

    def test_planted_patch_replays_and_python_is_compiled(self):
        with tempfile.TemporaryDirectory(prefix="bm-") as tmp:
            repo = new_repo(Path(tmp) / "src")
            base = commit_file(repo, "m.py", "x = 1\ny = 2\n", "base")
            tip = commit_file(repo, "m.py", "x = 1\ny = 3\n", "change")
            cfg = bm.Cfg("t", ask=None, bank=Path(tmp), src=repo, tmp=Path(tmp))
            patch, _ = bm.make_patch("x = 1\ny = 3\n", {"file": "m.py", "old": "y = 3", "new": "y = 4"})
            item = {"base": base, "commits": [tip], "planted": [{"patch": patch, "message": "adjust"}]}
            bm.check_materializes(cfg, item, "m.py")
            broken, _ = bm.make_patch("x = 1\ny = 3\n", {"file": "m.py", "old": "y = 3", "new": "y = ("})
            with self.assertRaises(subprocess.CalledProcessError):
                bm.check_materializes(cfg, {**item, "planted": [{"patch": broken, "message": "m"}]}, "m.py")
            self.assertEqual(list(Path(tmp).glob("tmp*")), [])   # the throwaway repository is removed


class K3Test(Case):
    pool = {"new": {"m1": info("M1", lines=100), "m2": info("M2", lines=120)}, "old_now": {}}

    def setUp(self):
        super().setUp()
        self.b.put("notes/work/pool-t1.json", self.pool)
        self.edit = {"file": "a.py", "old": "one", "new": "two", "message": "tidy", "severity": "high", "summary": "s", "trigger": "t"}
        self.verify = {"real_defect": True, "severity": "high", "trigger": "t", "signposted": False}

    def run_k3(self, answers, n=2, high=1):
        self.b.answers = list(answers)
        with mock.patch.object(bb, "read_at", return_value="zero\none\n"), mock.patch.object(bb, "diff_text", return_value="d"), \
                mock.patch.object(bb, "git", return_value="msg"), mock.patch.object(bm, "check_materializes") as mat, \
                mock.patch.object(bm, "PARALLEL", 1), contextlib.redirect_stdout(io.StringIO()):
            bm.k3(self.cfg, n, high)
        return json.loads((self.cfg.work / "k3-t1.json").read_text()), mat

    def test_plant_then_verify_per_branch_with_target_by_rank(self):
        done, mat = self.run_k3([self.edit, self.verify, self.edit, self.verify])
        self.assertEqual(sorted(a["target"] for a in done.values()), ["high", "medium"])
        for a in done.values():
            self.assertEqual((a["start"], a["end"]), (2, 2))
            self.assertIn("+two", a["patch"])
            self.assertEqual(a["verify"], self.verify)
        self.assertEqual(mat.call_count, 2)
        self.assertEqual(mat.call_args.args[2], "a.py")
        self.assertIn("a.py:2-2", self.b.prompts[1])

    def test_failures_are_kept_as_errors_and_retried_alone(self):
        bad = dict(self.edit, old="absent")
        done, _ = self.run_k3([bad, self.edit, self.verify])
        self.assertEqual(sorted("error" in a for a in done.values()), [False, True])
        self.assertTrue(any(a.get("error", "").startswith("ValueError") for a in done.values()))
        self.b.prompts.clear()
        done, _ = self.run_k3([self.edit, self.verify])
        self.assertEqual(len(self.b.prompts), 2)
        self.assertFalse(any("error" in a for a in done.values()))

    def test_failed_verify_keeps_the_paid_plant(self):
        self.run_k3([self.edit, "no json"], n=1, high=1)   # the verify answer does not parse
        self.b.prompts.clear()
        done, _ = self.run_k3([self.verify], n=1, high=1)
        self.assertEqual(len(self.b.prompts), 1)   # only the verify call is asked again
        self.assertFalse(any("error" in a for a in done.values()), done)

    def test_answer_is_on_disk_before_the_next_branch(self):
        seen = []
        answers = iter([self.edit, self.verify, self.edit, self.verify])

        def ask(prompt, max_usd=0.8):
            path = self.cfg.work / "k3-t1.json"
            seen.append(len(json.loads(path.read_text())) if path.exists() else 0)
            return json.dumps(next(answers))
        self.cfg.ask = ask
        with mock.patch.object(bb, "read_at", return_value="zero\none\n"), mock.patch.object(bb, "diff_text", return_value="d"), \
                mock.patch.object(bb, "git", return_value="msg"), mock.patch.object(bm, "check_materializes"), \
                mock.patch.object(bm, "PARALLEL", 1), contextlib.redirect_stdout(io.StringIO()):
            bm.k3(self.cfg, 2, 1)
        self.assertEqual(seen, [0, 0, 1, 1])


class BuildPiecesTest(unittest.TestCase):
    def test_anchor_line_prefers_exact_line_then_containing_line(self):
        text = "foo(a)\n  bar = 1  \nfoo(a, b)\n"
        self.assertEqual(bm.anchor_line(text, "bar = 1"), 2)
        self.assertEqual(bm.anchor_line(text, "foo(a, b)"), 3)
        self.assertEqual(bm.anchor_line(text, "a, b"), 3)
        self.assertIsNone(bm.anchor_line(text, "zzz"))
        self.assertIsNone(bm.anchor_line(text, ""))
        self.assertIsNone(bm.anchor_line("a\n\nb\n", "  "))   # a blank anchor must not match the first blank line

    def test_real_fixes_skips_answers_with_missing_text_fields(self):
        a = {"real_defect": True, "introduced_by_branch": True, "severity": "medium", "file": "f.py", "anchor": None,
             "summary": "s", "trigger": "t"}
        with mock.patch.object(bb, "read_at", return_value="x\nbad()\n"):
            self.assertEqual(bm.real_fixes({"m1:f1": a}, lambda m: {"tip": "T"}, set()), {})

    def test_followup_seen_collects_seven_char_prefixes(self):
        with tempfile.TemporaryDirectory(prefix="bm-") as tmp:
            (Path(tmp) / "a.md").write_text("fixed in 0123456789abcdef and abcdef1; not 12345 or xyz0123456")
            self.assertEqual(bm.followup_seen([f"{tmp}/*.md", f"{tmp}/none*"]), {"0123456", "abcdef1"})

    def test_real_fixes_keeps_real_introduced_with_found_anchor(self):
        a = {"real_defect": True, "introduced_by_branch": True, "severity": "medium", "file": "f.py", "anchor": "bad()",
             "summary": "s", "trigger": "t"}
        answers = {"m1:fix1111": a, "m2:f2": {**a, "real_defect": False}, "m3:f3": {**a, "severity": "low"},
                   "m4:f4": {**a, "introduced_by_branch": False}, "m5:f5": {**a, "anchor": "absent"},
                   "m6:abcdef1": a}
        with mock.patch.object(bb, "read_at", return_value="x\nbad()\n"):
            got = bm.real_fixes(answers, lambda m: {"tip": "T"}, {"abcdef1"})
        self.assertEqual(sorted(got), ["m1", "m6"])
        self.assertEqual((got["m1"][0]["line"], got["m1"][0]["source"], got["m6"][0]["source"]), (2, "K2", "K1"))

    def test_pick_planted_needs_confirmation_without_signpost_high_first(self):
        def planted(severity, real=True, signposted=False):
            return {"verify": {"real_defect": real, "severity": severity, "signposted": signposted}}
        answers = {"a": planted("medium"), "b": planted("high"), "c": planted("low"), "d": planted("high", real=False),
                   "e": planted("high", signposted=True), "f": {"error": "X"}, "g": planted("medium")}
        got = [m for m, _ in bm.pick_planted(answers, 10)]
        self.assertEqual(got[0], "b")
        self.assertEqual(sorted(got), ["a", "b", "g"])
        self.assertEqual(len(bm.pick_planted(answers, 2)), 2)

    def test_clean_candidates_filters(self):
        old = {m: info(m, commits=[f"{m}{m}00000"]) for m in "abcdef"}
        old["f"]["lines"] = 5
        old_now = {m: {"side": "dev", "stratum": "clean", "fixes": []} for m in "abcdef"}
        old_now["b"]["side"] = "reserve"
        old_now["c"]["fixes"] = [1]
        old_now["d"]["stratum"] = "recent"
        got = bm.clean_candidates(old_now, old, used={"a"}, seen=set())
        self.assertEqual(got, ["e"])
        self.assertEqual(bm.clean_candidates(old_now, old, set(), {"ee00000"}), ["a"])   # a mentioned commit prefix excludes the branch


class BuildTest(Case):
    def setUp(self):
        super().setUp()
        k2a = {"real_defect": True, "introduced_by_branch": True, "severity": "high", "file": "f.py", "anchor": "bad()",
               "summary": "first summary words here", "trigger": "trigger words here"}
        k3a = {"file": "f.py", "start": 3, "end": 4, "patch": "P", "message": "M", "target": "high", "summary": "planted summary",
               "trigger": "planted trigger", "verify": {"real_defect": True, "severity": "medium", "trigger": "vt", "signposted": False}}
        pool = {"new": {"k2m": info("K2", fixes=[{"fix": "F", "files": []}]), "k3m": info("K3")},
                "old_now": {"cl1": {"side": "dev", "stratum": "clean", "fixes": []}, "cl2": {"side": "dev", "stratum": "clean", "fixes": []}}}
        self.b.put("notes/work/pool.json", {"cl1": info("C1"), "cl2": info("C2")})
        self.b.put("notes/work/pool-t1.json", pool)
        self.b.put("notes/work/k2-t1.json", {"k2m:F": k2a})
        self.b.put("notes/work/k3-t1.json", {"k3m": k3a})

    def build(self, **kw):
        with mock.patch.object(bb, "read_at", return_value="x\ny\nbad()\n"), mock.patch.object(bm, "check_materializes") as mat, \
                contextlib.redirect_stdout(io.StringIO()):
            made = bm.build(self.cfg, **kw)
        return made, mat

    def read(self, kind, iid):
        return json.loads((self.b.bank / kind / f"{iid}.json").read_text())

    def test_build_refuses_an_item_another_tag_already_wrote(self):
        iid = bb.item_id("land-first", "k2m")
        self.b.put(f"items/{iid}.json", {"id": iid, "origin": "elsewhere"})   # same id, origin not seen by the used-origin filter
        with self.assertRaises(SystemExit):
            self.build(n_clean=0)

    def test_writes_each_source_and_a_manifest_of_new_items_only(self):
        made, mat = self.build(n_clean=1)
        self.assertEqual(sorted((s, v) for _, s, v in made), [("K2", "high"), ("K3", "medium"), ("N1", "-")])
        self.assertEqual(mat.call_count, 3)
        byname = {s: iid for iid, s, _ in made}
        k2_key = self.read("keys", byname["K2"])
        self.assertEqual(k2_key["defects"][0]["locations"], [{"file": "f.py", "start": 3, "end": 3}])
        self.assertEqual(k2_key["defects"][0]["fix"], "F")
        k3_item = self.read("items", byname["K3"])
        self.assertEqual(k3_item["planted"], [{"patch": "P", "message": "M"}])
        k3_defect = self.read("keys", byname["K3"])["defects"][0]
        self.assertEqual((k3_defect["severity"], k3_defect["planted_severity"]), ("medium", "high"))
        self.assertEqual(self.read("keys", byname["N1"])["defects"], [])
        self.assertEqual(self.read("items", byname["N1"])["source"], "N1")
        self.assertEqual(bb.item_id("land-first", "k2m"), byname["K2"])
        manifest = json.loads((self.b.bank / "manifest" / "dev-t1.json").read_text())
        self.assertEqual(sorted(manifest), ["commit7", "shingles", "tokens", "version"])
        self.assertTrue(manifest["commit7"])
        self.assertEqual(len(json.loads((self.cfg.work / "index-t1.json").read_text())), 3)

    def test_used_branches_and_limits_are_respected(self):
        self.b.put("items/w3-old.json", {"origin": "cl1"})
        made, _ = self.build(n_clean=5, n_k3=0)
        self.assertEqual(sorted(s for _, s, _ in made), ["K2", "N1"])   # cl1 already used, no planted wanted
        self.assertEqual(len([m for m in made if m[1] == "N1"]), 1)

    def test_seen_commits_exclude_clean_branches(self):
        pool = json.loads((self.cfg.work / "pool.json").read_text())
        pool["cl1"]["commits"] = ["abcdef0abc"]
        self.b.put("notes/work/pool.json", pool)
        (self.b.bank / "seen.md").write_text("fix abcdef0 and C1")   # C1 is not a hex id
        made, _ = self.build(seen_patterns=[str(self.b.bank / "seen.md")], n_clean=5)
        self.assertEqual(sorted(s for _, s, _ in made), ["K2", "K3", "N1"])   # only cl2 is left clean

    def test_second_build_with_the_same_tag_is_refused(self):
        self.build(n_clean=0)
        with self.assertRaises(SystemExit):
            self.build(n_clean=0)

    def test_a_refused_build_writes_no_item(self):
        k2 = json.loads((self.cfg.work / "k2-t1.json").read_text())
        first = next(iter(k2)).split(":")[0]
        self.b.put(f"items/{bb.item_id('land-first', first)}.json", {"origin": "x"})   # another tag took this branch
        before = sorted(p.name for p in (self.b.bank / "items").iterdir())
        with self.assertRaises(SystemExit):
            self.build(n_clean=5)
        self.assertEqual(sorted(p.name for p in (self.b.bank / "items").iterdir()), before)

    def test_k2_item_takes_the_highest_severity(self):
        k2a = json.loads((self.cfg.work / "k2-t1.json").read_text())["k2m:F"]
        low = dict(k2a, severity="medium", anchor="y")
        self.b.put("notes/work/k2-t1.json", {"k2m:F": low, "k2m:G": dict(k2a, severity="high")})
        made, _ = self.build(n_clean=0, n_k3=0)
        self.assertEqual([v for _, s, v in made if s == "K2"], ["high"])

    def test_materialize_failures_are_counted_not_fatal(self):
        with mock.patch.object(bb, "read_at", return_value="x\ny\nbad()\n"), \
                mock.patch.object(bm, "check_materializes", side_effect=RuntimeError("no")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            bm.build(self.cfg, n_clean=0)
        self.assertIn("materialize failures 2", out.getvalue())


def op(file, start, fp, end=None):
    return {"file": file, "start": start, "end": start if end is None else end, "fp": fp}


KEY = {"id": "q1", "defects": [{"id": "d1", "severity": "high", "locations": [{"file": "a.py", "start": 10, "end": 12}]},
                               {"id": "d2", "severity": "low", "locations": [{"file": "a.py", "start": 100, "end": 100}]}],
       "known_false": [{"locations": [{"file": "b.py", "start": 1, "end": 1}]}]}


class MatchTest(unittest.TestCase):
    def test_gap_window_and_file(self):
        spot = {"file": "a.py", "start": 10, "end": 12}
        self.assertEqual(bm.gap(op("a.py", 11, "x"), spot), 0)
        self.assertEqual(bm.gap(op("a.py", 17, "x"), spot), 5)
        self.assertIsNone(bm.gap(op("a.py", 18, "x"), spot))
        self.assertEqual(bm.gap(op("a.py", 3, "x", end=5), spot), 5)
        self.assertIsNone(bm.gap(op("c.py", 11, "x"), spot))
        self.assertIsNone(bm.gap(op("a.py", None, "x"), spot))

    def test_pre_match_nearest_defect_then_known_false(self):
        near = {"id": "k", "defects": [{"id": "far", "locations": [{"file": "a.py", "start": 14, "end": 14}]},
                                       {"id": "near", "locations": [{"file": "a.py", "start": 11, "end": 11}]}]}
        self.assertEqual(bm.pre_match(near, op("a.py", 11, "x")), ("defect", "near"))
        self.assertEqual(bm.pre_match(KEY, op("b.py", 2, "x")), ("false", None))
        self.assertIsNone(bm.pre_match(KEY, op("z.py", 2, "x")))

    def test_classify_matches_then_verdicts(self):
        ops = [op("a.py", 11, "m"), op("b.py", 1, "f"), op("z.py", 1, "dupd2"), op("z.py", 2, "dupx"),
               op("z.py", 3, "val"), op("z.py", 4, "inv")]
        verdicts = {"dupd2": {"verdict": "duplicate", "of": "d2"}, "dupx": {"verdict": "duplicate", "of": "nope"},
                    "val": {"verdict": "valid"}, "inv": {"verdict": "invalid"}}
        got = bm.classify(KEY, ops, verdicts)
        self.assertEqual(got, {"hit": {"d1", "d2"}, "valid_new": ["val"], "false": ["f", "inv"]})

    def test_classify_unjudged_raises(self):
        with self.assertRaises(KeyError):
            bm.classify(KEY, [op("z.py", 1, "x")], {})


def row(qid, config, ops):
    return {"key": [qid, config], "batch": "land-first@1", "result": {"opinions": ops}}


class SignalsTest(Case):
    configs = ["c1", "c2", "c3", "c4"]

    def keys(self):
        def defect(did, sev="high", line=10):
            return {"id": did, "severity": sev, "locations": [{"file": "a.py", "start": line, "end": line}]}
        return {"wrong": [defect("d1")], "right": [defect("d1")], "clean": [], "multi": [defect("d1")], "few": [defect("d1")]}

    def setUp(self):
        super().setUp()
        for q, defects in self.keys().items():
            self.b.put(f"items/{q}.json", {"id": q, "scenario": "land-first", **({"control": True} if q == "clean" else {})})
            self.b.put(f"keys/{q}.json", {"id": q, "defects": defects, "known_false": []})
        rows = [row("wrong", "c1", [op("a.py", 10, "early")])]   # replaced by the later run of the same (question, config)
        for c in self.configs:
            rows += [row("wrong", c, [op("a.py", 90, "far")]), row("right", c, [op("a.py", 10, "hit")]),
                     row("clean", c, [op("a.py", 1, "n1")]), row("multi", c, [op("a.py", 10, "h"), op("a.py", 50, f"v1{c}"),
                                                                                 op("a.py", 70, "v2")])]
        rows += [row("few", "c1", [op("a.py", 10, "h")])]
        self.b.put("notes/capval/cache.json", rows)
        verdicts = [{"k": "wrong:far", "v": {"verdict": "invalid"}}, {"k": "clean:n1", "v": {"verdict": "valid"}},
                    {"k": "multi:v1c1", "v": {"verdict": "valid"}}, {"k": "multi:v1c2", "v": {"verdict": "valid"}},
                    {"k": "multi:v1c3", "v": {"verdict": "invalid"}}, {"k": "multi:v1c4", "v": {"verdict": "invalid"}},
                    {"k": "multi:v2", "v": {"verdict": "invalid"}}]
        self.b.put("notes/capval/verdicts-opus.json", verdicts)
        self.b.put("notes/capval/verdicts.json", [{"k": "clean:n1", "v": {"verdict": "invalid"}}, {"k": "multi:v2", "v": {"verdict": "invalid"}}])
        self.b.put("ledger.json", {"scenarios": {"land-first": {"run": {"qids": {"c1": ["wrong", "few"]}}}, "daily": {"run": {}}}})

    def run_signals(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sig = bm.signals(self.cfg, self.b.bank / "ledger.json")
        return sig, out.getvalue()

    def test_signal_lists(self):
        sig, _ = self.run_signals()
        self.assertEqual(sig["all_wrong"], ["wrong"])
        self.assertEqual(sig["all_right"], ["right"])
        self.assertEqual(sig["disputed_clean"], ["clean"])
        self.assertEqual(sig["disputed_multi"], ["multi"])   # two different valid new opinions across the configs
        self.assertEqual(sig["judge_split"], ["clean"])

    def test_fewer_than_four_configs_are_not_judged_for_all_wrong_or_right(self):
        sig, _ = self.run_signals()
        self.assertNotIn("few", sig["all_right"] + sig["all_wrong"])

    def test_output_counts_and_file(self):
        _, text = self.run_signals()
        self.assertIn("pinned by ledger: 2 controls: 1", text)
        self.assertIn("unjudged runs skipped: 0", text)
        saved = json.loads((self.b.bank / "notes" / "signals-t1.json").read_text())
        self.assertEqual(saved["pinned"], ["few", "wrong"])
        self.assertEqual(saved["configs_per_question"]["right"], self.configs)

    def test_unjudged_runs_are_skipped_and_counted(self):
        self.b.put("notes/capval/verdicts-opus.json", [])
        self.b.put("notes/capval/verdicts.json", [])
        _, text = self.run_signals()
        self.assertIn("unjudged runs skipped: 12", text)


class MainTest(Case):
    def test_k3_and_signals_need_their_options(self):
        for argv in (["k3", "--tag", "t", "--n", "3"], ["signals", "--tag", "t"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                bm.main(argv + ["--bank", str(self.b.bank)])

    def test_prep_step_runs_with_given_tag_and_reports_usage(self):
        self.b.put("notes/work/pool.json", {})
        out = io.StringIO()
        with mock.patch.object(bb, "branches", return_value={}), mock.patch.object(bb, "fix_pairs", return_value={}), \
                mock.patch.object(bb, "git", return_value="H\n"), contextlib.redirect_stdout(out):
            self.assertEqual(bm.main(["prep", "--tag", "t9", "--bank", str(self.b.bank)]), 0)
        self.assertTrue((self.cfg.work / "pool-t9.json").exists())
        self.assertIn("model calls so far under tag t9: 0", out.getvalue())


if __name__ == "__main__":
    unittest.main()
