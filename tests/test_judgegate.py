"""judgegate: judge paths, an exam in a subprocess, and comparing two exams."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from weld import judgegate as jg
from tests.test_factory import make_repo

REPO = Path(__file__).resolve().parent.parent


def case(i, kind, outcome):
    return {"id": i, "kind": kind, "outcome": outcome}


def exam(cases=None, status="done", **kw):
    base = [case("a-clean", "clean", "passed"), case("a-x", "x", "caught"), case("a-y", "y", "caught"),
            case("a-z", "z", "missed")] if cases is None else cases
    return {"id": "e", "status": status, "cases": base, **kw}


class TouchesJudge(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(jg.touches_judge(["weld/roles.py", "README.md"]), ["weld/roles.py"])
        self.assertEqual(jg.touches_judge(["weld/run.py"]), [])


class Compare(unittest.TestCase):
    def test_equal_ok(self):
        out, line = jg.compare(exam(), exam())
        self.assertEqual(out, "ok")
        self.assertEqual(line, "judge exam: defects caught 2 of 3 → 2 of 3; clean wrongly failed 0 of 1 → 0 of 1")

    def test_lower_fewer_caught(self):
        a = exam()
        a["cases"][1]["outcome"] = "missed"
        self.assertEqual(jg.compare(exam(), a)[0], "lower")

    def test_lower_wrongly_failed(self):
        a = exam()
        a["cases"][0]["outcome"] = "wrongly-failed"
        out, line = jg.compare(exam(), a)
        self.assertEqual(out, "lower")
        self.assertIn("clean wrongly failed 0 of 1 → 1 of 1", line)

    def test_incomplete_none(self):
        self.assertEqual(jg.compare(None, exam())[0], "incomplete")
        self.assertEqual(jg.compare(exam(), None)[0], "incomplete")

    def test_incomplete_status(self):
        self.assertEqual(jg.compare(exam(), exam(status="stopped"))[0], "incomplete")

    def test_incomplete_not_run(self):
        a = exam()
        a["cases"][3]["outcome"] = "not-run"
        self.assertEqual(jg.compare(exam(), a)[0], "incomplete")

    def test_incomplete_case_ids(self):
        a = exam()
        a["cases"][1]["id"] = "other"
        self.assertEqual(jg.compare(exam(), a)[0], "incomplete")

    def test_incomplete_na_set(self):
        a = exam()
        a["cases"][3]["outcome"] = "n/a"
        self.assertEqual(jg.compare(exam(), a)[0], "incomplete")

    def test_same_na_ok(self):
        a, b = exam(), exam()
        a["cases"][3]["outcome"] = b["cases"][3]["outcome"] = "n/a"
        self.assertEqual(jg.compare(a, b)[0], "ok")

    def test_incomplete_planted(self):
        a, b = exam(), exam()
        b["cases"][3]["outcome"] = "no-verdict"      # same ids and n/a set; planted counts agree here
        self.assertEqual(jg.compare(a, b)[0], "ok")
        b["cases"][3]["kind"] = "clean"              # a defect row became a clean row: planted 3 -> 2
        self.assertEqual(jg.compare(a, b)[0], "incomplete")

    def test_empty_ok(self):
        self.assertEqual(jg.compare(exam([]), exam([]))[0], "ok")


class Note(unittest.TestCase):
    def test_token_cap(self):
        n = jg.incomplete_note(exam(), exam(stopped_by="token-cap"), "why", "RUN-ID")
        for s in ("max_tokens", "weld.toml", "weld resume RUN-ID"):
            self.assertIn(s, n)

    def test_other(self):
        n = jg.incomplete_note(exam(), exam(stopped_by="budget"), "why", "RUN-ID")
        self.assertIn("weld resume RUN-ID", n)
        self.assertNotIn("max_tokens", n)


class RunExamProcess(unittest.TestCase):
    def test_fake_run(self):
        root = Path(tempfile.mkdtemp())
        code = Path(tempfile.mkdtemp())
        seen = {}

        def fake(cmd, **kw):
            seen.update(cmd=cmd, **kw)
            d = root / ".weld" / "exams" / "20260101-000000-abcd"
            d.mkdir(parents=True)
            (d / "exam.json").write_text(json.dumps({"id": "20260101-000000-abcd", "status": "done"}))

        out = jg.run_exam_process(root, code, "gate-before", 3, 99, exam_id="20260101-000000-abcd", run=fake)
        self.assertEqual(out["status"], "done")
        self.assertEqual(seen["cwd"], str(code))
        self.assertEqual(seen["env"]["PYTHONPATH"], str(code))
        cmd = seen["cmd"]
        for flag, val in (("--id", "20260101-000000-abcd"), ("--trigger", "gate-before"),
                          ("--features", "3"), ("--max-tokens", "99")):
            self.assertEqual(cmd[cmd.index(flag) + 1], val)

    def test_none_when_missing(self):
        root = Path(tempfile.mkdtemp())
        self.assertIsNone(jg.run_exam_process(root, root, "manual", 1, 0, run=lambda *a, **k: None))

    def test_real_no_features(self):
        root = make_repo()
        out = jg.run_exam_process(root, REPO, "gate-before", 3, 0)
        self.assertIsNotNone(out)
        self.assertEqual(out["status"], "done")
        self.assertEqual(out["cases"], [])


if __name__ == "__main__":
    unittest.main()
