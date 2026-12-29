"""f8: the dashboard's Exam panel and the 'needs you' item when the judge exam score drops."""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from weld import watch
from tests.test_examscore import cases, write_exam


class WatchExamTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-watchexam-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_drop_shows_panel_data_and_attention(self):
        write_exam(self.root, "20261216-100000-aaaa", 1, cases(8))
        write_exam(self.root, "20261216-110000-bbbb", 2, cases(6))
        snap = watch.snapshot(self.root)
        self.assertEqual(snap["exam"]["percent"], 60)
        items = [a for a in snap["attention"] if a["kind"] == "exam"]
        self.assertEqual(len(items), 1)
        self.assertIn("fell 20 points", items[0]["text"])

    def test_no_exam(self):
        snap = watch.snapshot(self.root)
        self.assertIsNone(snap["exam"])
        self.assertFalse([a for a in snap["attention"] if a["kind"] == "exam"])

    def test_page_has_panel(self):
        for needle in ('id="exam"', "No exam yet", "function drawExam", "x.percent", "x.caught", "x.planted",
                       "by_kind", "x.trend", ".att-exam::before"):
            self.assertIn(needle, watch.PAGE)
        self.assertIn("drawExam(data.exam)", watch.PAGE)


if __name__ == "__main__":
    unittest.main()
