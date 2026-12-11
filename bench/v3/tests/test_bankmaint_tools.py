"""Tests of the three bankmaint tool steps added after the first run: answer-key recheck and merge (keycheck, keymerge), writing new
questions into every scenario (axis, recheck, scenarios), and a bank-version bump that clears only the changed scenarios (bump).
Synthetic data only: fake questions, a throwaway source repository, a fake model call."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bankbuild as bb
import bankmaint as bm
from support import commit_file, new_repo
from test_bankmaint import Bank, Case, info, op, row

REAL = {"real_defect": True, "severity": "high", "summary": "reviewer found a defect here", "trigger": "when it runs"}
NOT_REAL = {"real_defect": False, "severity": "low", "summary": "no", "trigger": "no"}


def quiet():
    return contextlib.redirect_stdout(io.StringIO())


def defect(did="d1", sev="high", line=10, file="a.py", **extra):
    return {"id": did, "axis": "correctness", "severity": sev, "locations": [{"file": file, "start": line, "end": line}],
            "summary": f"summary {did}", "trigger": f"trigger {did}", "source": "K3", **extra}


class AxisOfTest(unittest.TestCase):
    def test_axis_comes_from_the_scenario_name(self):
        self.assertEqual([bm.axis_of(s) for s in ("daily-cost", "full-spec", "land-first", "land-recheck", "control", "daily-correctness")],
                         ["cost", "spec", "correctness", "correctness", "correctness", "correctness"])


class KeyOpsTest(unittest.TestCase):
    """The patch a model recheck gives a key: pure functions."""

    def key(self):
        return {"id": "q", "defects": [defect("d1"), defect("d2", line=50)], "known_false": []}

    def test_unreal_defect_is_dropped_and_other_severity_is_set(self):
        ops = bm.key_ops(self.key(), "correctness", {"key:d1": NOT_REAL, "key:d2": dict(REAL, severity="medium")})
        self.assertEqual(ops, [{"op": "drop", "id": "d1"}, {"op": "severity", "id": "d2", "to": "medium"}])

    def test_real_defect_with_same_severity_changes_nothing(self):
        self.assertEqual(bm.key_ops(self.key(), "correctness", {"key:d1": REAL}), [])

    def test_new_defect_is_added_once_per_place(self):
        at = {"file": "a.py", "start": 90, "end": 91}
        answers = {"op:x": dict(REAL, at=at), "op:y": dict(REAL, at={"file": "a.py", "start": 92, "end": 92}),
                   "op:z": dict(REAL, at={"file": "a.py", "start": 300, "end": 300})}
        ops = bm.key_ops(self.key(), "cost", answers)
        self.assertEqual([o["op"] for o in ops], ["add", "add"])   # y is within the window of x
        self.assertEqual(ops[0]["defect"]["id"], "d3")
        self.assertEqual(ops[1]["defect"]["id"], "d4")
        self.assertEqual((ops[0]["defect"]["axis"], ops[0]["defect"]["locations"]), ("cost", [at]))
        self.assertEqual(ops[0]["defect"]["source"], "R1")

    def test_a_new_finding_near_an_existing_defect_or_graded_low_is_not_added(self):
        answers = {"op:x": dict(REAL, at={"file": "a.py", "start": 12, "end": 12}),
                   "op:y": dict(REAL, severity="low", at={"file": "a.py", "start": 200, "end": 200}),
                   "op:z": dict(NOT_REAL, at={"file": "a.py", "start": 300, "end": 300})}
        self.assertEqual(bm.key_ops(self.key(), "correctness", answers), [])

    def test_apply_ops(self):
        key = self.key()
        new = bm.apply_ops(key, [{"op": "drop", "id": "d1"}, {"op": "severity", "id": "d2", "to": "low"},
                                 {"op": "add", "defect": defect("d3", line=70)}])
        self.assertEqual([(d["id"], d["severity"]) for d in new["defects"]], [("d2", "low"), ("d3", "high")])
        self.assertEqual(len(key["defects"]), 2)   # the argument is not changed


class KeyCheckTest(Case):
    configs = ["c1", "c2", "c3", "c4"]

    def setUp(self):
        super().setUp()
        d = defect()
        self.b.put("items/wrong.json", {"id": "wrong", "scenario": "daily-cost", "base": "B", "commits": [], "origin": "o1"})
        self.b.put("items/clean.json", {"id": "clean", "scenario": "land-first", "base": "B", "commits": [], "origin": "o2"})
        self.b.put("keys/wrong.json", {"id": "wrong", "defects": [d], "known_false": []})
        self.b.put("keys/clean.json", {"id": "clean", "defects": [], "known_false": []})
        rows = []
        for c in self.configs:
            rows += [row("wrong", c, [op("a.py", 90, "far")]), row("clean", c, [dict(op("a.py", 3, "n1"), claim="the claim")])]
        self.b.put("notes/capval/cache.json", rows)
        self.b.put("notes/capval/verdicts-opus.json", [{"k": "wrong:far", "v": {"verdict": "invalid"}},
                                                       {"k": "clean:n1", "v": {"verdict": "valid"}}])
        self.b.put("notes/capval/verdicts.json", [])

    def check(self, answers, **kw):
        self.b.answers = list(answers)
        with mock.patch.object(bm, "review_view", return_value=("DIFF", "WINDOW")), mock.patch.object(bm, "PARALLEL", 1), quiet():
            bm.keycheck(self.cfg, **kw)
        return json.loads((self.cfg.work / "keycheck-t1.json").read_text())

    def test_one_call_per_key_defect_of_a_wrong_question_and_per_new_opinion_of_a_disputed_one(self):
        done = self.check([REAL, REAL])
        self.assertEqual(sorted(done), ["clean:op:n1", "wrong:key:d1"])
        self.assertEqual(done["clean:op:n1"]["at"], {"file": "a.py", "start": 3, "end": 3})
        self.assertEqual(len(self.b.prompts), 2)
        text = "\n".join(self.b.prompts)
        self.assertIn("DIFF", text)
        self.assertIn("the claim", text)          # the reviewer's claim goes into the check
        self.assertIn("**cost**", self.b.prompts[0])   # the axis comes from the question's scenario

    def test_finished_answers_are_not_asked_again_and_errors_are(self):
        self.check([REAL, "no json"])
        self.b.prompts.clear()
        done = self.check([REAL])
        self.assertEqual(len(self.b.prompts), 1)
        self.assertFalse(any("error" in a for a in done.values()))

    def test_answers_of_another_tag_count_as_done(self):
        self.b.put("notes/work/keycheck-t0.json", {"wrong:key:d1": REAL})
        self.check([REAL])
        self.assertEqual(len(self.b.prompts), 1)

    def test_limit(self):
        self.check([REAL], limit=1)
        self.assertEqual(len(self.b.prompts), 1)

    def test_answer_missing_a_field_is_an_error(self):
        done = self.check([{"real_defect": True}, REAL])
        self.assertEqual(sum("error" in a for a in done.values()), 1)


class KeyMergeTest(Case):
    def setUp(self):
        super().setUp()
        old = [defect("d1"), defect("d2", line=50)]
        for q, scenario, origin, defects in (("a", "land-first", "o", old), ("b", "daily-correctness", "o", old),
                                            ("c", "full-cost", "o", [defect("d1", file="z.py")]), ("d", "land-first", "p", old)):
            self.b.put(f"items/{q}.json", {"id": q, "scenario": scenario, "origin": origin, "base": "B", "commits": ["C"]})
            self.b.put(f"keys/{q}.json", {"id": q, "defects": defects, "known_false": []})
        self.b.put("notes/work/keycheck-t1.json", {
            "a:key:d1": NOT_REAL,
            "a:op:x": dict(REAL, at={"file": "a.py", "start": 90, "end": 90}, summary="a brand new finding about code", trigger="some new trigger"),
            "a:key:d2": REAL})

    def merge(self):
        with quiet():
            return bm.keymerge(self.cfg)

    def key(self, q):
        return json.loads((self.b.bank / "keys" / f"{q}.json").read_text())

    def test_key_is_changed_and_the_old_one_is_kept(self):
        self.merge()
        self.assertEqual([d["id"] for d in self.key("a")["defects"]], ["d2", "d3"])
        saved = json.loads((self.cfg.work / "keybak-t1" / "a.json").read_text())
        self.assertEqual([d["id"] for d in saved["defects"]], ["d1", "d2"])

    def test_copies_of_the_same_origin_with_the_same_defects_follow_and_others_do_not(self):
        changed = self.merge()
        self.assertEqual(sorted(changed), ["a", "b"])
        self.assertEqual(self.key("b")["defects"], self.key("a")["defects"])
        self.assertEqual([d["id"] for d in self.key("c")["defects"]], ["d1"])   # same origin, other defects: untouched
        self.assertEqual([d["id"] for d in self.key("d")["defects"]], ["d1", "d2"])   # other origin: untouched

    def test_a_land_recheck_sibling_of_the_same_origin_has_no_defects_and_is_skipped(self):
        self.b.put("items/e.json", {"id": "e", "scenario": "land-recheck", "origin": "o", "base": "B", "commits": ["C"]})
        self.b.put("keys/e.json", {"id": "e", "variant": "v", "expected": "fix", "group": "g"})
        self.assertEqual(sorted(self.merge()), ["a", "b"])
        self.assertNotIn("defects", self.key("e"))

    def test_record_and_manifest(self):
        self.merge()
        rec = json.loads((self.cfg.work / "keychanged-t1.json").read_text())
        self.assertEqual(rec["qids"], ["a", "b"])
        self.assertEqual(rec["scenarios"], {"daily-correctness": 1, "land-first": 1})
        self.assertEqual(sorted(rec["jobs"]), ["a:key:d1", "a:key:d2", "a:op:x"])
        manifest = json.loads((self.b.bank / "manifest" / "keys-t1.json").read_text())
        self.assertTrue(manifest["commit7"])

    def test_answers_are_merged_once(self):
        self.merge()
        self.assertEqual(self.merge(), [])   # nothing new: the jobs are recorded
        self.assertEqual([d["id"] for d in self.key("a")["defects"]], ["d2", "d3"])

    def test_answers_of_an_earlier_tag_are_merged_under_the_next_tag(self):
        cfg2 = bm.Cfg("t2", ask=None, bank=self.b.bank, src=self.cfg.src, tmp=self.cfg.tmp)
        with quiet():
            bm.keymerge(cfg2)
        self.assertEqual([d["id"] for d in self.key("a")["defects"]], ["d2", "d3"])
        self.assertEqual(self.merge(), [])   # t1 finds them recorded under t2

    def test_errors_and_unchanged_answers_change_nothing(self):
        self.b.put("notes/work/keycheck-t1.json", {"a:key:d1": {"error": "X"}, "a:key:d2": REAL})
        self.assertEqual(self.merge(), [])
        self.assertEqual(len(self.key("a")["defects"]), 2)
        self.assertFalse((self.cfg.work / "keybak-t1").exists())


def source_repo(tmp):
    """A throwaway source repository: a base commit and one branch commit that changes a.py; docs that name a.py."""
    repo = new_repo(Path(tmp) / "src")
    commit_file(repo, "b.py", "".join(f"b{i} = {i}\n" for i in range(30)), "other file")
    commit_file(repo, "AGENTS.md", "# Rules\n- Keep functions short.\n", "rules")
    commit_file(repo, "docs/spec.md", "The tool a.py must print the total.\n", "spec")
    base = commit_file(repo, "a.py", "".join(f"v{i} = {i}\n" for i in range(10)), "base a")
    tip = commit_file(repo, "a.py", "".join(f"v{i} = {i}\n" for i in range(10)) + "total = sum([v1, v2])\n", "change")
    return repo, base, tip


class ScenarioCase(unittest.TestCase):
    """Class-level source repository; each test gets its own bank directory."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="bms-")
        cls.repo, cls.base, cls.tip = source_repo(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        self.b = Bank()
        self.addCleanup(self.b.close)
        self.cfg = self.b.cfg
        self.cfg.src = self.repo
        self.cfg.tmp = self.b.bank
        self.pool_info = info(self.base, lines=100, tip=self.tip, commits=[self.tip], code_files=["a.py"])
        self.b.put("notes/work/pool-t1.json", {"new": {"m1": self.pool_info, "m2": dict(self.pool_info)}, "old_now": {}})
        text = "".join(f"v{i} = {i}\n" for i in range(10)) + "total = sum([v1, v2])\n"
        self.edit = {"file": "a.py", "old": "sum([v1, v2])", "new": "sum([v1])", "message": "tidy", "severity": "medium",
                     "summary": "planted summary text", "trigger": "planted trigger text"}
        patch, (start, end) = bm.make_patch(text, self.edit)
        self.plant = dict(self.edit, patch=patch, start=start, end=end, target="medium",
                          verify={"real_defect": True, "severity": "medium", "trigger": "vt", "signposted": False})

    def item(self, kind, iid):
        return json.loads((self.b.bank / kind / f"{iid}.json").read_text())

    def land_first(self, m="m1", planted=True):
        """A land-first item and key as `build` writes them, plus the index and k3 work files of tag t1."""
        iid = bb.item_id("land-first", m)
        item = {"id": iid, "scenario": "land-first", "split": "dev", "source": "K3" if planted else "N1", "base": self.base,
                "commits": [self.tip], "origin": m}
        defects = []
        if planted:
            item["planted"] = [{"patch": self.plant["patch"], "message": "tidy"}]
            defects = [{"id": "d1", "axis": "correctness", "severity": "medium", "locations": [{"file": "a.py", "start": self.plant["start"],
                        "end": self.plant["end"]}], "summary": "planted summary text", "trigger": "vt", "source": "K3", "verified": "x"}]
        self.b.put(f"items/{iid}.json", item)
        self.b.put(f"keys/{iid}.json", {"id": iid, "defects": defects, "known_false": []})
        return iid


class AxisStepTest(ScenarioCase):
    def run_axis(self, answers, axis="cost", n=2, **kw):
        self.b.answers = list(answers)
        with mock.patch.object(bm, "PARALLEL", 1), quiet():
            bm.axis(self.cfg, axis, n, **kw)
        return json.loads((self.cfg.work / f"axis-{axis}-t1.json").read_text())

    def test_each_axis_plants_and_verifies_a_branch_and_cost_aims_two_in_five_high(self):
        done = self.run_axis([self.edit, self.plant["verify"]] * 2)
        self.assertEqual(sorted(a["target"] for a in done.values()), ["high", "high"])   # ranks 0 and 1 of a cost run aim high
        for a in done.values():
            self.assertEqual((a["start"], a["end"]), (self.plant["start"], self.plant["end"]))
        self.assertIn("**cost** axis", self.b.prompts[0])
        self.assertIn("**cost** axis", self.b.prompts[1])
        self.assertIn("Severity for the Cost axis", self.b.prompts[0])

    def test_standards_axis_gets_the_standards_documents_and_aims_medium(self):
        done = self.run_axis([self.edit, self.plant["verify"]], axis="standards", n=1)
        self.assertEqual([a["target"] for a in done.values()], ["medium"])
        self.assertIn("Keep functions short", self.b.prompts[0])
        self.assertNotIn("must print the total", self.b.prompts[0])

    def test_spec_axis_records_the_spec_documents_and_skips_branches_without_one(self):
        done = self.run_axis([self.edit, self.plant["verify"]], axis="spec", n=1)
        (answer,) = done.values()
        self.assertEqual(answer["spec"], ["docs/spec.md"])
        self.assertIn("must print the total", self.b.prompts[0])
        self.b.put("notes/work/pool-t1.json", {"new": {"m3": dict(self.pool_info, code_files=["b.py"])}, "old_now": {}})
        self.b.answers = []
        with mock.patch.object(bm, "PARALLEL", 1), quiet():
            bm.axis(self.cfg, "spec", 1)   # no spec document names b.py: nothing is asked
        self.assertEqual(len(self.b.prompts), 2)   # still the two of the first run

    def test_branches_already_in_the_axis_scenario_are_not_taken_again(self):
        self.b.put("items/w3-x.json", {"scenario": "daily-cost", "origin": "m1"})
        done = self.run_axis([self.edit, self.plant["verify"]], n=2)
        self.assertEqual(sorted(done), ["m2"])

    def test_standards_extra_section_is_read_from_the_source(self):
        commit_file(self.repo, "NOTES.md", "# Notes\n## Engineering\n- Flat code only.\n## Other\n- Skip me.\n", "notes")
        info_now = dict(self.pool_info, tip=bb.git("rev-parse", "HEAD", cwd=self.repo).strip())
        docs = bm.docs_for(self.cfg, "standards", info_now, ("NOTES.md#Engineering",))
        text = "\n".join(t for _, t in docs)
        self.assertIn("Flat code only", text)
        self.assertNotIn("Skip me", text)


class RecheckStepTest(ScenarioCase):
    def setUp(self):
        super().setUp()
        self.iid = self.land_first()
        self.b.put("notes/work/index-t1.json", json.dumps([[self.iid, "K3", "medium"]]))
        self.b.put("notes/work/k3-t1.json", {"m1": self.plant})

    def test_units_have_a_mechanical_fix_that_undoes_the_plant(self):
        units = bm.recheck_units(self.cfg)
        (unit,) = units.values()
        self.assertEqual(unit["origin"], "m1")
        self.assertIn("-total = sum([v1])", unit["fixed"])
        self.assertIn("+total = sum([v1, v2])", unit["fixed"])
        self.assertEqual((unit["file"], unit["severity"]), ("a.py", "medium"))

    def test_a_k2_unit_uses_the_real_fix_commit_when_it_applies(self):
        fix = commit_file(self.repo, "a.py", "".join(f"v{i} = {i}\n" for i in range(10)) + "total = sum([v1, v2, v3])\n", "fix")
        iid = bb.item_id("land-first", "m2")
        self.b.put(f"items/{iid}.json", {"id": iid, "scenario": "land-first", "source": "K2", "base": self.base, "commits": [self.tip], "origin": "m2"})
        self.b.put(f"keys/{iid}.json", {"id": iid, "known_false": [], "defects": [defect("d1", file="a.py", line=11, fix=fix)]})
        self.b.put("notes/work/index-t1.json", json.dumps([[self.iid, "K3", "medium"], [iid, "K2", "high"]]))
        units = bm.recheck_units(self.cfg)
        self.assertEqual(sorted(u["kind"] for u in units.values()), ["K2", "K3"])
        k2 = next(u for u in units.values() if u["kind"] == "K2")
        self.assertIn("sum([v1, v2, v3])", k2["fixed"])
        self.assertEqual(k2["pre"], [])

    def run_recheck(self, answers):
        self.b.answers = list(answers)
        edit = {"file": "a.py", "old": "sum([v1])", "new": "sum([v1, v1])"}
        with mock.patch.object(bm, "PARALLEL", 1), quiet():
            bm.recheck(self.cfg)
        return json.loads((self.cfg.work / "recheck-t1.json").read_text()), edit

    def test_unfixed_and_regress_variants_are_asked_and_verified(self):
        edit = {"file": "a.py", "old": "sum([v1])", "new": "sum([v1, v1])"}
        v = {"original_resolved": False, "new_defect": "none", "new_defect_location": ""}
        r = {"original_resolved": True, "new_defect": "high", "new_defect_location": "a.py:11"}
        done, _ = self.run_recheck([edit, v, edit, r])
        self.assertEqual(sorted(done), [f"{self.iid}:regress", f"{self.iid}:unfixed"])
        self.assertIn("-total = sum([v1])", done[f"{self.iid}:unfixed"]["patch"])
        self.assertEqual(done[f"{self.iid}:regress"]["verify"], r)
        self.assertIn("INSUFFICIENT", self.b.prompts[0])
        self.assertIn("NEW, different defect", self.b.prompts[2])

    def test_failures_are_errors_and_asked_again_alone(self):
        edit = {"file": "a.py", "old": "absent", "new": "x"}
        done, _ = self.run_recheck([edit, edit])
        self.assertTrue(all("error" in a for a in done.values()))
        self.b.prompts.clear()
        good = {"file": "a.py", "old": "sum([v1])", "new": "sum([v1, v1])"}
        v = {"original_resolved": False, "new_defect": "none", "new_defect_location": ""}
        done, _ = self.run_recheck([good, v, good, v])
        self.assertEqual(len(self.b.prompts), 4)


class ScenariosBase(ScenarioCase):
    def setUp(self):
        super().setUp()
        self.k3 = self.land_first("m1")
        self.n1 = self.land_first("m2", planted=False)
        self.b.put("notes/work/index-t1.json", json.dumps([[self.k3, "K3", "medium"], [self.n1, "N1", "-"]]))
        self.b.put("notes/work/k3-t1.json", {"m1": self.plant})

    def scenarios(self, **kw):
        with quiet():
            return bm.scenarios(self.cfg, **kw)


class ScenariosReplayTest(ScenariosBase):
    def test_every_written_item_is_replayed_and_a_broken_one_is_counted(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bm.scenarios(self.cfg)
        self.assertIn("materialize failures 0", out.getvalue())
        broken = bb.item_id("daily-cost", "m2")
        self.b.put(f"items/{broken}.json", {"base": "nope", "commits": []})
        self.assertEqual(bm.materialize_failures(self.cfg, [broken]), [broken])


class ScenariosStepTest(ScenariosBase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(bm, "materialize_failures", return_value=[])   # replaying every item is slow; one test above does it
        patch.start()
        self.addCleanup(patch.stop)

    def test_correctness_copies_go_to_daily_and_full_and_the_key_follows(self):
        made = self.scenarios()
        daily = bb.item_id("daily-correctness", "m1")
        full = bb.item_id("full-correctness", "m1")
        self.assertIn(daily, made)
        self.assertEqual(self.item("keys", daily)["defects"], self.item("keys", self.k3)["defects"])
        self.assertEqual(self.item("keys", daily)["id"], daily)
        item = self.item("items", full)
        self.assertEqual((item["mode"], item["commits"], item["base"], item["scenario"]), ("full", [], self.tip, "full-correctness"))
        self.assertEqual(item["planted"], self.item("items", self.k3)["planted"])
        self.assertIn("a.py", item["paths"])
        self.assertTrue(set(item["paths"]) <= {"a.py", "b.py"})   # the block is source code files, never documents

    def test_clean_questions_go_to_every_axis_and_spec_needs_a_document(self):
        self.scenarios()
        for scenario in ("daily-cost", "full-cost", "daily-standards", "daily-spec", "full-spec"):
            iid = bb.item_id(scenario, "m2")
            self.assertEqual(self.item("keys", iid)["defects"], [], scenario)
            self.assertEqual(self.item("items", iid)["source"], "N1")
        self.assertEqual(self.item("items", bb.item_id("daily-spec", "m2"))["spec"], ["docs/spec.md"])

    def test_clean_question_of_a_branch_without_a_spec_document_skips_spec_only(self):
        pool = {"new": {"m2": dict(self.pool_info, code_files=["b.py"])}, "old_now": {}}
        self.b.put("notes/work/pool-t1.json", pool)
        self.scenarios()
        self.assertTrue((self.b.bank / "items" / f"{bb.item_id('daily-cost', 'm2')}.json").exists())
        self.assertFalse((self.b.bank / "items" / f"{bb.item_id('daily-spec', 'm2')}.json").exists())

    def test_axis_plants_become_axis_items_with_their_own_key(self):
        good = dict(self.plant, spec=["docs/spec.md"], target="high", verify={"real_defect": True, "severity": "high", "trigger": "ax trigger", "signposted": False})
        bad = dict(good, verify=dict(good["verify"], signposted=True))
        self.b.put("notes/work/axis-spec-t1.json", {"m1": good, "m2": bad, "m3": {"error": "X"}})
        self.scenarios()
        iid = bb.item_id("daily-spec", "m1")
        item, key = self.item("items", iid), self.item("keys", iid)
        self.assertEqual((item["spec"], item["source"], item["planted"][0]["message"]), (["docs/spec.md"], "K3", "tidy"))
        d = key["defects"][0]
        self.assertEqual((d["axis"], d["severity"], d["planted_severity"], d["trigger"]), ("spec", "high", "high", "ax trigger"))
        self.assertEqual(self.item("items", bb.item_id("full-spec", "m1"))["spec"], ["docs/spec.md"])
        self.assertEqual(self.item("items", bb.item_id("full-spec", "m1"))["mode"], "full")

    def test_recheck_groups_write_the_variants_that_verified(self):
        unit_id = self.k3
        v_un = {"original_resolved": False, "new_defect": "medium", "new_defect_location": ""}
        v_re = {"original_resolved": True, "new_defect": "none", "new_defect_location": ""}   # a regress variant that is not high: dropped
        self.b.put("notes/work/recheck-t1.json", {f"{unit_id}:unfixed": {"patch": "UNFIX", "verify": v_un},
                                                  f"{unit_id}:regress": {"patch": "REG", "verify": v_re}})
        self.scenarios()
        by = {self.item("keys", p.stem)["variant"]: p.stem for p in (self.b.bank / "keys").glob("*.json")
              if "variant" in json.loads(p.read_text())}
        self.assertEqual(sorted(by), ["fixed", "unfixed"])
        key = self.item("keys", by["unfixed"])
        self.assertEqual(key["expected"], {"resolved": False, "new_defect": "medium"})
        self.assertEqual(self.item("keys", by["fixed"])["expected"], {"resolved": True, "new_defect": None})
        item = self.item("items", by["unfixed"])
        self.assertEqual(len(item["planted"]), 2)
        self.assertEqual(item["planted"][1]["patch"], "UNFIX")
        self.assertEqual(item["opinions"], [{"summary": "planted summary text", "trigger": "vt", "file": "a.py", "line": self.plant["start"]}])
        self.assertEqual(item["group"], key["group"])
        self.assertEqual(self.item("keys", by["fixed"])["group"], key["group"])

    def test_manifest_covers_the_new_items_and_the_run_is_refused_twice(self):
        made = self.scenarios()
        manifest = json.loads((self.b.bank / "manifest" / "scen-t1.json").read_text())
        self.assertTrue(manifest["commit7"])
        self.assertEqual(len(json.loads((self.cfg.work / "scen-t1.json").read_text())), len(made))
        with self.assertRaises(SystemExit):
            self.scenarios()

    def test_an_existing_item_is_never_overwritten(self):
        daily = bb.item_id("daily-correctness", "m1")
        self.b.put(f"items/{daily}.json", {"id": daily, "marker": "old"})
        self.b.put(f"keys/{daily}.json", {"id": daily, "defects": []})
        made = self.scenarios()
        self.assertNotIn(daily, made)
        self.assertEqual(self.item("items", daily)["marker"], "old")

    def test_needs_the_index_of_a_build(self):
        (self.cfg.work / "index-t1.json").unlink()
        with self.assertRaises(SystemExit):
            self.scenarios()

    def test_item_whose_key_file_is_outside_the_block_is_skipped(self):
        with mock.patch.object(bm, "full_block", return_value=(["b.py"], 30)):
            made = self.scenarios()
        self.assertNotIn(bb.item_id("full-correctness", "m1"), made)
        self.assertIn(bb.item_id("daily-correctness", "m1"), made)


class ReviewViewTest(ScenarioCase):
    def test_diff_of_the_replayed_repository_and_numbered_window(self):
        item = {"base": self.base, "commits": [self.tip], "planted": [{"patch": self.plant["patch"], "message": "tidy"}]}
        diff, window = bm.review_view(self.cfg, item, "a.py", 11)
        self.assertIn("+total = sum([v1])", diff)
        self.assertIn("  11: total = sum([v1])", window)

    def test_full_item_shows_the_planted_patch_as_the_diff(self):
        item = {"base": self.tip, "commits": [], "mode": "full", "paths": ["a.py"], "planted": [{"patch": self.plant["patch"], "message": "m"}]}
        diff, window = bm.review_view(self.cfg, item, "a.py", 11)
        self.assertIn("+total = sum([v1])", diff)
        self.assertIn("11: total", window)


class BumpTest(unittest.TestCase):
    FINAL = "final"

    def ledger(self):
        def sc(status, qids, **extra):
            return {"status": status, "counts": {}, "run": {"qids": {"A": qids}, **extra}, "verdict": "v"}
        return {"version": 1, "bank_version": "bank-v3.1", "open_item": None, "voided_batches": {}, "started_day": "2026-11-28",
                "scenarios": {"s-same": sc(self.FINAL, ["q1", "q2"]), "s-changed": sc(self.FINAL, ["q3", "q4"]),
                              "s-open": sc("running", ["q5"]), "s-sup": sc(self.FINAL, ["q6"], supplement=[{"qids": ["q7"]}])}}

    def rows(self):
        key = lambda q, v: [q, "c1", "p", "m", "h", v]
        return [{"key": key(q, v), "batch": "b", "result": {"r": q}} for q in ("q1", "q2", "q3", "q4", "q5", "q6", "q7")
                for v in ("bank-v3.1",)] + [{"key": ["q1", "c2", "p", "m", "h", "bank-v3.0"], "batch": "b", "result": {}}]

    def test_scenarios_that_hold_a_changed_question_or_are_not_final_restart(self):
        led, plan = bm.bump_ledger(self.ledger(), "bank-v3.2", {"q3"}, ())
        self.assertEqual(sorted(led["scenarios"]), ["s-same", "s-sup"])
        self.assertEqual(plan["reset"], ["s-changed", "s-open"])
        self.assertEqual(plan["kept"], ["s-same", "s-sup"])
        self.assertEqual((led["bank_version"], led["started_day"]), ("bank-v3.2", "2026-11-28"))

    def test_a_question_in_a_supplement_counts_and_so_does_the_also_list(self):
        led, plan = bm.bump_ledger(self.ledger(), "bank-v3.2", {"q7"}, ["s-same"])
        self.assertEqual(plan["reset"], ["s-open", "s-same", "s-sup"])
        self.assertEqual(sorted(led["scenarios"]), ["s-changed"])

    def test_open_item_of_a_reset_scenario_is_cleared_others_kept(self):
        led = self.ledger()
        led["open_item"] = {"scenario": "s-same", "day": "d"}
        self.assertEqual(bm.bump_ledger(led, "v2", {"q9"}, ())[0]["open_item"], {"scenario": "s-same", "day": "d"})
        self.assertIsNone(bm.bump_ledger(led, "v2", {"q1"}, ())[0]["open_item"])

    def test_both_final_keys_count_as_finished(self):
        led = self.ledger()
        led["scenarios"]["s-same"]["status"] = "final_tie"
        self.assertEqual(bm.bump_ledger(led, "bank-v3.2", {"q3"}, ())[1]["kept"], ["s-same", "s-sup"])

    def test_a_ledger_with_an_unknown_status_is_refused_not_reset(self):
        led = self.ledger()
        led["scenarios"]["s-same"]["status"] = "\u5b9a\u7248"      # a ledger the workshop tool has not rewritten yet
        with self.assertRaises(SystemExit):
            bm.bump_ledger(led, "bank-v3.2", {"q3"}, ())

    def test_same_version_is_refused(self):
        with self.assertRaises(SystemExit):
            bm.bump_ledger(self.ledger(), "bank-v3.1", set(), ())

    def test_cache_rows_of_kept_scenarios_get_the_new_version_and_the_old_rows_stay(self):
        new = bm.rekey_rows(self.rows(), "bank-v3.1", "bank-v3.2", {"q1", "q2", "q6", "q7"})
        self.assertEqual(sorted(r["key"][0] for r in new), ["q1", "q2", "q6", "q7"])
        self.assertTrue(all(r["key"][5] == "bank-v3.2" for r in new))
        self.assertEqual(new[0]["batch"], "b")

    def test_a_row_already_under_the_new_version_is_not_copied_twice(self):
        rows = self.rows()
        rows.append({"key": ["q1", "c1", "p", "m", "h", "bank-v3.2"], "batch": "b", "result": {}})
        new = bm.rekey_rows(rows, "bank-v3.1", "bank-v3.2", {"q1"})
        self.assertEqual(new, [])

    def test_the_later_row_of_a_key_is_the_one_copied(self):
        rows = self.rows() + [{"key": ["q1", "c1", "p", "m", "h", "bank-v3.1"], "batch": "b", "result": {"r": "later"}}]
        new = bm.rekey_rows(rows, "bank-v3.1", "bank-v3.2", {"q1"})
        self.assertEqual([r["result"] for r in new], [{"r": "later"}])


class BumpStepTest(Case):
    def setUp(self):
        super().setUp()
        led = BumpTest().ledger()
        self.b.put("ledger.json", led)
        self.b.put("notes/capval/cache.json", BumpTest().rows())
        self.b.put("notes/work/keychanged-t1.json", {"qids": ["q3"], "scenarios": {}, "jobs": []})
        self.ledger_path = self.b.bank / "ledger.json"
        self.cache_path = self.b.bank / "notes/capval/cache.json"

    def bump(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bm.bump(self.cfg, "bank-v3.2", [self.ledger_path], self.cache_path, **kw)
        return out.getvalue()

    def test_dry_run_prints_the_plan_and_writes_nothing(self):
        before = (self.ledger_path.read_text(), self.cache_path.read_text())
        text = self.bump(dry_run=True)
        self.assertIn("kept 2", text)
        self.assertIn("reset 2", text)
        self.assertEqual((self.ledger_path.read_text(), self.cache_path.read_text()), before)

    def test_bump_writes_ledger_cache_and_backup(self):
        self.bump()
        led = json.loads(self.ledger_path.read_text())
        self.assertEqual((led["bank_version"], sorted(led["scenarios"])), ("bank-v3.2", ["s-same", "s-sup"]))
        rows = [json.loads(line) for line in self.cache_path.read_text().splitlines()]
        new = [r for r in rows if r["key"][5] == "bank-v3.2"]
        self.assertEqual(sorted(r["key"][0] for r in new), ["q1", "q2", "q6", "q7"])
        self.assertEqual(len(rows), len(BumpTest().rows()) + 4)   # old rows stay
        self.assertEqual(len(list(self.ledger_path.parent.glob("ledger.json.before-bump-t1"))), 1)
        record = json.loads((self.cfg.work / "bump-t1.json").read_text())
        self.assertEqual((record["to"], record["reset"]), ("bank-v3.2", ["s-changed", "s-open"]))

    def test_rerun_after_a_crash_between_cache_and_ledger_is_harmless(self):
        self.bump()
        led = json.loads(self.ledger_path.read_text())
        led["bank_version"] = "bank-v3.1"   # the ledger write was lost, the cache rows are in
        self.ledger_path.write_text(json.dumps(dict(BumpTest().ledger())))
        self.bump()
        rows = [json.loads(line) for line in self.cache_path.read_text().splitlines()]
        self.assertEqual(len([r for r in rows if r["key"][5] == "bank-v3.2"]), 4)

    def test_changed_questions_come_from_every_keymerge_record_and_the_also_list(self):
        self.b.put("notes/work/keychanged-t0.json", {"qids": ["q1"], "scenarios": {}, "jobs": []})
        self.bump(also=["s-sup"])
        self.assertEqual(sorted(json.loads(self.ledger_path.read_text())["scenarios"]), [])

    def test_changes_consumed_by_an_earlier_bump_are_not_counted_again(self):
        self.b.put("notes/work/keychanged-t0.json", {"qids": ["q1"], "scenarios": {}, "jobs": []})
        self.b.put("notes/work/bump-t0.json", {"consumed": ["keychanged-t0.json"]})
        self.bump()
        self.assertEqual(sorted(json.loads(self.ledger_path.read_text())["scenarios"]), ["s-same", "s-sup"])
        self.assertEqual(json.loads((self.cfg.work / "bump-t1.json").read_text())["consumed"], ["keychanged-t1.json"])

    def test_a_locked_ledger_is_not_touched(self):
        import fcntl
        with open(f"{self.ledger_path}.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            with self.assertRaises(SystemExit):
                self.bump()
        self.assertEqual(json.loads(self.ledger_path.read_text())["bank_version"], "bank-v3.1")


class MainStepsTest(Case):
    def test_new_steps_need_their_options(self):
        for argv in (["axis", "--tag", "t", "--n", "3"], ["axis", "--tag", "t", "--axis", "cost"], ["bump", "--tag", "t", "--to", "v"],
                     ["bump", "--tag", "t", "--ledger", "l.json", "--cache", "c"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                bm.main(argv + ["--bank", str(self.b.bank)])

    def test_axis_must_be_one_of_the_three(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            bm.main(["axis", "--tag", "t", "--n", "1", "--axis", "correctness", "--bank", str(self.b.bank)])


if __name__ == "__main__":
    unittest.main()
