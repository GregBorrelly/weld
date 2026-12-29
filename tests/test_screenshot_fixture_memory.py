"""The screenshot fixture has memory entries, so the Memory view and the shelf have something to show in the
pictures. They are read back through `weld.memory`, the same code the dashboard uses."""
from __future__ import annotations

import importlib.util
import re
import tempfile
import unittest
from pathlib import Path

from weld import memory
from weld.state import Store

REPO = Path(__file__).resolve().parent.parent


def load_script():
    spec = importlib.util.spec_from_file_location("screenshot_script_memory", REPO / "scripts" / "screenshot.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sentences(text: str) -> int:
    return len([s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s])


class FixtureMemoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / "fixture"
        load_script().make_fixture(cls.root)
        cls.store = Store(cls.root, create=False)
        cls.index = memory.index(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def entries(self) -> dict[str, dict]:
        return {line["outcome"]: memory.load(self.root, line["id"]) for line in self.index}

    def test_a_merged_a_failed_and_a_stopped_entry(self):
        self.assertGreaterEqual(len(self.index), 3)
        self.assertTrue({"merged", "failed", "stopped"} <= {line["outcome"] for line in self.index})
        for line in self.index:
            self.assertTrue((self.root / ".weld" / "memory" / f"{line['id']}.json").is_file())

    def test_index_is_newest_first(self):
        ended = [line["ended"] for line in self.index]
        self.assertEqual(ended, sorted(ended, reverse=True))

    def test_each_entry_is_full(self):
        for outcome, e in self.entries().items():
            with self.subTest(outcome):
                self.assertIsNotNone(e)
                self.assertGreaterEqual(sentences(e["summary"]), 3, e["summary"])
                self.assertTrue(e["files"])
                self.assertTrue(e["diff_stat"])
                self.assertTrue(e["features"])
                verdicts = [v for f in e["features"] for v in f["verdicts"]]
                self.assertTrue(verdicts)
                evidence = [c["evidence"] for v in verdicts for c in v["criteria"]]
                self.assertTrue(evidence and all(evidence))
                self.assertGreater(e["written"], 0)

    def test_entries_agree_with_the_runs(self):
        for outcome, e in self.entries().items():
            with self.subTest(outcome):
                state = self.store.load(e["id"])
                self.assertEqual(state.phase, outcome)
                self.assertEqual(e["title"], memory.title_of(state.brief))

    def test_sent_back_lists_the_failed_verdicts(self):
        e = self.entries()
        self.assertEqual([(s["feature"], s["attempt"]) for s in e["merged"]["sent_back"]], [("f2", 1)])
        self.assertEqual([(s["feature"], s["attempt"]) for s in e["failed"]["sent_back"]], [("f1", 1), ("f1", 2)])
        self.assertEqual([(s["feature"], s["attempt"]) for s in e["stopped"]["sent_back"]], [("f1", 1)])

    def test_building_run_read_memory_as_planner(self):
        rid = next(p.name for p in (self.root / ".weld" / "runs").iterdir() if p.name.endswith("-bild"))
        reads = [e for e in self.store.events(rid) if e.get("event") == "memory.read"]
        self.assertTrue(reads)
        self.assertEqual(reads[0]["role"], "planner")
        known = {line["id"] for line in self.index}
        self.assertTrue(reads[0]["ids"] and set(reads[0]["ids"]) <= known)

    def test_a_run_has_a_memory_written_event(self):
        written = [(p.name, e) for p in (self.root / ".weld" / "runs").iterdir()
                   for e in self.store.events(p.name) if e.get("event") == "memory.written"]
        self.assertTrue(written)
        rid, e = written[0]
        self.assertEqual(e["id"], rid)
        self.assertEqual(e["outcome"], self.store.load(rid).phase)
        self.assertIsNotNone(memory.load(self.root, rid))


if __name__ == "__main__":
    unittest.main()
