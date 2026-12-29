"""f5: the scenarios digest is checked at every evaluation and before the merge."""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import FakeWorker
from tests.test_factory import APPROVE, PASS, PLAN, builder, make_repo


def head(root: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def edit_scenarios(root: Path):
    """A builder step that also rewrites a scenario in the main checkout."""
    inner = builder()

    def go(cwd: Path, prompt: str):
        (root / "scenarios" / "sum.md").write_text("# Adding works\nchanged under the run.\n")
        return inner(cwd, prompt)
    return go


class ScenariosDigestTests(unittest.TestCase):
    def test_a_change_during_the_build_stops_the_run_before_the_evaluator(self):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, edit_scenarios(root), PASS]), Gates(), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "stopped")
        events = [e["event"] for e in f.store.events(s.id)]
        self.assertIn("scenarios.changed", events)
        self.assertNotIn("evaluator", [e["role"] for e in f.store.events(s.id) if e["event"] == "agent.start"])
        self.assertIn("weld run", s.note)

    def test_a_change_while_waiting_at_the_merge_gate_stops_the_run(self):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]),
                    Gates({"merge"}, ask=lambda q: "wait"), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "awaiting-merge")
        before = head(root)
        (root / "scenarios" / "sum.md").write_text("# Adding works\nchanged while waiting.\n")
        g = Factory(Project.load(root), FakeWorker([]), Gates({"merge"}, ask=lambda q: "yes"), say=lambda *_: None)
        s = g.resume(g.store.load(s.id))
        self.assertEqual(s.phase, "stopped")
        self.assertEqual(head(root), before)
        self.assertEqual([e["event"] for e in g.store.events(s.id)].count("scenarios.changed"), 1)

    def test_an_empty_digest_is_skipped(self):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates(), say=lambda *_: None)
        s = f.start("Add subtract")
        s.scenarios_digest = ""
        (root / "scenarios" / "sum.md").write_text("# Adding works\nchanged.\n")
        f._check_scenarios(s)   # does nothing, does not raise
        self.assertNotEqual(s.phase, "stopped")


if __name__ == "__main__":
    unittest.main()
