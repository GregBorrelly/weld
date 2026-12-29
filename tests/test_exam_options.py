"""`weld exam`: --id, --trigger, the token cap, and exam.json written every time."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path

from weld import cli
from weld.budget import Budget
from weld.exam import run_exam
from weld.project import Project
from weld.worker import FakeWorker, Result

from test_factory import GREET_FAIL, GREET_PASS, greet_run, make_repo

EXAM_ANSWERS = [GREET_PASS, GREET_FAIL, GREET_PASS, GREET_FAIL]
X = "20261217-010203-abcd"


def counted(verdict: dict, tokens: int = 100):
    """A worker answer that reports `tokens` input tokens."""
    def answer(cwd, prompt):
        return Result(text=json.dumps(verdict), cost_usd=0.01, turns=1, ok=True, input_tokens=tokens)
    return answer


def exam_json(root: Path, exam_id: str) -> dict:
    return json.loads((root / ".weld" / "exams" / exam_id / "exam.json").read_text())


class ExamOptionsTests(unittest.TestCase):
    def test_no_merged_features_still_writes_exam_json(self):
        root = make_repo()
        exam = run_exam(root, FakeWorker([]), Budget(5, 0), say=lambda *_: None, exam_id=X, trigger="gate-before")
        on_disk = exam_json(root, X)
        self.assertEqual(on_disk["status"], "done")
        self.assertEqual((on_disk["cases"], on_disk["features"]), ([], []))
        self.assertEqual(on_disk["trigger"], "gate-before")
        self.assertIn("max_tokens", on_disk)
        self.assertIn("tokens", on_disk)
        self.assertEqual(exam["id"], X)

    def test_token_cap_stops_after_the_first_judged_case(self):
        root, f, state = greet_run()
        worker = FakeWorker([counted(v, 500) for v in EXAM_ANSWERS])
        exam = run_exam(root, worker, Budget(5, 0), say=lambda *_: None, exam_id=X, max_tokens=100)
        on_disk = exam_json(root, X)
        self.assertEqual((on_disk["status"], on_disk["stopped_by"]), ("stopped", "token-cap"))
        self.assertIn("max_tokens", on_disk["note"])
        self.assertGreaterEqual(on_disk["tokens"], 500)
        rows = on_disk["cases"]
        judged = [i for i, c in enumerate(rows) if c["outcome"] not in ("not-run", "n/a")]
        self.assertEqual(judged, [0])
        self.assertIn("not-run", [c["outcome"] for c in rows[1:]])
        self.assertTrue(all(c["outcome"] in ("not-run", "n/a") for c in rows[1:]))
        self.assertEqual(exam["stopped_by"], "token-cap")

    def test_budget_stop_and_completed_exam_record_stopped_by(self):
        root, f, state = greet_run()
        stopped = run_exam(root, FakeWorker([counted(v) for v in EXAM_ANSWERS]), Budget(0.03, 0), say=lambda *_: None)
        self.assertEqual((stopped["status"], stopped["stopped_by"]), ("stopped", "budget"))
        done = run_exam(root, FakeWorker([counted(v) for v in EXAM_ANSWERS]), Budget(5, 0), say=lambda *_: None)
        self.assertEqual((done["status"], done["stopped_by"]), ("done", ""))
        self.assertEqual(done["trigger"], "manual")
        self.assertEqual(done["max_tokens"], 0)

    def test_project_reads_the_exam_table(self):
        root = make_repo()
        p = Project.load(root)
        self.assertEqual((p.exam_features, p.exam_max_tokens), (3, 2000000))
        toml = root / "weld.toml"
        original = toml.read_text()
        toml.write_text(original + "\n[exam]\nfeatures = 5\nmax_tokens = 0\n")
        p = Project.load(root)
        self.assertEqual((p.exam_features, p.exam_max_tokens), (5, 0))
        toml.write_text(original + '\n[exam]\nmax_tokens = "lots"\n')
        with self.assertRaisesRegex(ValueError, "max_tokens"):
            Project.load(root)
        toml.write_text(original + "\n[exam]\nfeatures = 2.5\n")
        with self.assertRaisesRegex(ValueError, "features"):
            Project.load(root)

    def test_cli_flags_and_id_check(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["exam", "--help"])
        text = out.getvalue()
        for word in ("--id", "--trigger", "--max-tokens", "manual", "auto", "gate-before", "gate-after"):
            self.assertIn(word, text)
        root = make_repo()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["exam", str(root), "--worker", "fake", "--id", "nope"])
        self.assertEqual(code, 2)
        self.assertIn("YYYYMMDD-HHMMSS-xxxx", err.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["exam", str(root), "--worker", "fake", "--id", X, "--trigger", "auto"])
        self.assertEqual(code, 1)
        self.assertEqual(exam_json(root, X)["trigger"], "auto")


if __name__ == "__main__":
    unittest.main()
