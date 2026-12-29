"""f7: examscore.py (latest score, trend, drop) and the exam lines in `weld status`."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from weld import examscore
from weld.cli import main


def case(kind: str, outcome: str) -> dict:
    return {"id": f"r-f1-{kind}", "kind": kind, "outcome": outcome}


def cases(caught_n: int, planted: int = 10) -> list[dict]:
    kinds = ["code_removed", "silent_except"]
    rows = [case("clean", "passed")]
    for i in range(planted):
        rows.append(case(kinds[i % 2], "caught" if i < caught_n else "missed"))
    return rows


def write_exam(root: Path, exam_id: str, created: float, rows: list[dict], status="done", trigger="manual"):
    d = root / ".weld" / "exams" / exam_id
    d.mkdir(parents=True)
    (d / "exam.json").write_text(json.dumps({"id": exam_id, "created": created, "status": status,
                                             "trigger": trigger, "cases": rows}))


class ExamScoreTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-examscore-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def pair(self):
        write_exam(self.root, "20261216-100000-aaaa", 1, cases(8))
        write_exam(self.root, "20261216-110000-bbbb", 2, cases(6))

    def test_latest_of_two_exams(self):
        self.pair()
        s = examscore.latest(self.root)
        self.assertEqual((s["id"], s["percent"], s["trend"], s["drop"]), ("20261216-110000-bbbb", 60, [80, 60], 20))
        self.assertEqual((s["caught"], s["planted"]), (6, 10))
        self.assertEqual(s["by_kind"], {"code_removed": [3, 5], "silent_except": [3, 5]})

    def test_left_out_of_scored(self):
        write_exam(self.root, "20261216-100000-aaaa", 1, cases(8))
        write_exam(self.root, "20261216-110000-bbbb", 2, cases(2), trigger="gate-after")
        write_exam(self.root, "20261216-120000-cccc", 3, cases(1), status="stopped")
        write_exam(self.root, "20261216-130000-dddd", 4, [case("clean", "passed")])
        self.assertEqual([e["id"] for e in examscore.scored(self.root)], ["20261216-100000-aaaa"])
        self.assertEqual(examscore.latest(self.root)["drop"], 0)

    def test_attention_text(self):
        self.pair()
        self.assertIn("fell 20 points", examscore.attention_text(examscore.latest(self.root)))
        self.assertIsNone(examscore.attention_text({"drop": 10, "percent": 50, "id": "x"}))
        self.assertIsNone(examscore.attention_text(None))

    def status(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["status", str(self.root)])
        return out.getvalue()

    def test_status_prints_exam_lines(self):
        self.pair()
        text = self.status()
        for want in ("judge exam 20261216-110000-bbbb", "caught 6 of 10 (60%)", "80 → 60", "code_removed: caught 3 of 5",
                     "NEEDS YOU: judge exam score fell 20 points"):
            self.assertIn(want, text)

    def test_status_without_exams(self):
        (self.root / ".weld" / "jobs").mkdir(parents=True)   # a project that has done some work
        self.assertIn("judge exam: none yet; run weld exam .", self.status())


if __name__ == "__main__":
    unittest.main()
