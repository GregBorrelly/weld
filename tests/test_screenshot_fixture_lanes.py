"""The screenshot fixture has a run built in parallel lanes, so the diagram and the jury pictures show lanes, a
combine step and a feature waiting on others. These tests read the fixture back through the same Store the
dashboard uses, so they check what the page will be given, not how the fixture is written."""
from __future__ import annotations

import importlib.util
import tempfile
import time
import unittest
from pathlib import Path

from weld.project import Project
from weld.state import Store

REPO = Path(__file__).resolve().parent.parent


def load_script():
    spec = importlib.util.spec_from_file_location("screenshot_script_lanes", REPO / "scripts" / "screenshot.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FixtureLanesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / "fixture"
        cls.repo_toml = (REPO / "weld.toml").read_bytes()
        load_script().make_fixture(cls.root)
        cls.store = Store(cls.root)
        cls.rid = next(p.name for p in (cls.root / ".weld" / "runs").iterdir() if p.name.endswith("-bild"))
        cls.state = cls.store.load(cls.rid)
        cls.events = cls.store.events(cls.rid)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_fixture_project_allows_thirty_builders(self):
        self.assertIn("parallel_builders = 30", (self.root / "weld.toml").read_text())
        self.assertEqual(Project.load(self.root).parallel_builders, 30)
        # the repository's own weld.toml is untouched
        self.assertEqual((REPO / "weld.toml").read_bytes(), self.repo_toml)

    def test_features_have_statuses_and_after(self):
        got = [(f.id, f.title, f.status, f.after) for f in self.state.features]
        self.assertEqual(got, [
            ("f1", "Filter box", "passed", []),
            ("f2", "Highlight the match", "building", ["f1"]),
            ("f3", "Remember the filter in the URL", "evaluating", ["f1"]),
            ("f4", "Clear the filter with Escape", "pending", ["f2", "f3"]),
        ])
        self.assertEqual(self.state.phase, "building")

    def test_events_are_in_time_order(self):
        times = [e["t"] for e in self.events]
        self.assertEqual(times, sorted(times))

    def test_events_show_an_open_batch_of_two(self):
        ev = self.events

        def first(pred, start=0):
            return next(i for i in range(start, len(ev)) if pred(ev[i]))

        landed = first(lambda e: e["event"] == "feature.landed" and e.get("feature") == "f1")
        batch = first(lambda e: e["event"] == "batch.start" and e.get("features") == ["f2", "f3"], landed + 1)
        builder = first(lambda e: e["event"] == "agent.start" and e.get("role") == "builder"
                        and e.get("feature") == "f2", batch + 1)
        evaluator = first(lambda e: e["event"] == "agent.start" and e.get("role") == "evaluator"
                          and e.get("feature") == "f3", batch + 1)
        activity = first(lambda e: e["event"] == "agent.activity", max(builder, evaluator) + 1)
        self.assertLess(time.time() - ev[activity]["t"], 120, "the activity is recent")
        self.assertFalse([e for e in ev[batch + 1:] if e["event"] == "batch.done"], "the batch is still open")


if __name__ == "__main__":
    unittest.main()
