"""AGENTS.md 'Question bank': question-bank content reaches a model only through bankbuild.py / bankmaint.py."""

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
V3 = ROOT / "bench" / "v3"
MODEL_CALLERS = {"bankbuild.py"}   # bankmaint.py reaches a model only through bankbuild.llm_result
NEEDLES = ("claude-guard", "claude_guard", "GUARD")


def tracked_py():
    out = subprocess.run(["git", "ls-files", "*.py"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [ROOT / p for p in out.split()]


class ModelInputScopeTest(unittest.TestCase):
    def test_only_bankbuild_calls_a_model(self):
        for path in tracked_py():
            if path.parent == V3 / "tests" or path == Path(__file__).resolve():
                continue
            hit = any(n in path.read_text() for n in NEEDLES)
            if path.parent == V3 and path.name in MODEL_CALLERS:
                self.assertTrue(hit, path.name)
            elif path.parent == V3 and path.name == "bankmaint.py":
                self.assertIn("bb.llm_result", path.read_text())
            else:
                self.assertFalse(hit and path.name != "bankmaint.py",
                                 f"{path.relative_to(ROOT)} calls a model; update AGENTS.md 'Question bank' or route it through bankbuild.py")

    def test_page_and_snapshot_code_never_reads_the_bank(self):
        for name in ("build.py", "stats.py"):
            self.assertNotIn(".bank", (ROOT / name).read_text(), f"{name} must not read the question bank")
        for path in (ROOT / "tools").glob("*.py"):
            self.assertNotIn(".bank", path.read_text(), f"{path.name} must not read the question bank")


if __name__ == "__main__":
    unittest.main()
