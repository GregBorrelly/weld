"""`weld jury` and `weld exam` as jobs: .weld/jobs/<id>/events.jsonl with progress, sessions and result.

FakeWorker only; the exam fixtures (greet_run and its verdicts) come from tests/test_factory.py.
"""
from __future__ import annotations

import contextlib
import functools
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from weld import cli, jobs
from weld.state import Store
from weld.worker import FakeWorker

from test_factory import GREET_FAIL, GREET_PASS, greet_run, make_repo, transient
from test_jury_cli import QUESTION, run_cli

EXAM_ANSWERS = [GREET_PASS, GREET_FAIL, GREET_PASS, GREET_FAIL]


def job_events(root: Path) -> list[list[dict]]:
    """Each job's events, oldest job first by the time of its job.start."""
    d = root / ".weld" / "jobs"
    if not d.is_dir():
        return []
    logs = [[json.loads(x) for x in (sub / "events.jsonl").read_text().splitlines()] for sub in d.iterdir()]
    return sorted(logs, key=lambda events: events[0]["t"])


def of(events: list[dict], name: str) -> list[dict]:
    return [e for e in events if e["event"] == name]


def picks(side: str):
    """A judge that votes for picture `side` ("A" or "B") whichever slot the jury put it in."""
    def judge(cwd: Path, prompt: str):
        first = (Path(cwd) / "first.png").read_bytes()
        return {"choice": "first" if first.endswith(side.encode()) else "second", "reason": f"{side} reads better"}
    return judge


class JuryJobTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factory-jury-job-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.a, self.b = self.dir / "a.png", self.dir / "b.png"
        self.a.write_bytes(b"\x89PNG A")
        self.b.write_bytes(b"\x89PNG B")
        self.project = self.dir / "proj"
        self.project.mkdir()

    def jury(self, worker, a: Path | None = None) -> tuple[int, str, str]:
        with mock.patch.object(cli, "FakeWorker", lambda answers: worker):
            return run_cli(["jury", str(a or self.a), str(self.b), str(self.project), "--question", QUESTION,
                            "--worker", "fake"])

    def test_a_jury_logs_three_judges_and_the_winner(self):
        worker = FakeWorker([picks("B"), picks("A"), picks("B")])
        code, out, _ = self.jury(worker)
        self.assertEqual(code, 0, out)
        [events] = job_events(self.project)
        start = events[0]
        self.assertEqual((start["event"], start["kind"], start["title"]), ("job.start", "jury", QUESTION))
        self.assertEqual([(e["step"], e["n"], e["of"]) for e in of(events, "job.progress")],
                         [("judge", 1, 3), ("judge", 2, 3), ("judge", 3, 3)])
        done = of(events, "agent.done")
        self.assertEqual([e["role"] for e in done], ["judge"] * 3)
        self.assertTrue(all(e["ok"] and e["cost_usd"] == 0.01 for e in done))
        # the progress line of each judge comes before its session
        names = [e["event"] for e in events]
        self.assertEqual(names, ["job.start"] + ["job.progress", "agent.start", "agent.done"] * 3 + ["job.done"])
        result = events[-1]["result"]
        self.assertEqual((result["winner"], result["path"], result["votes"], result["sessions"]), ("B", str(self.b), 2, 3))
        self.assertEqual(result["tally"], {"A": 1, "B": 2})

        view = jobs.list_jobs(self.project)[0]
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["result_text"], "picked b.png (2 of 3 judges)")
        self.assertAlmostEqual(view["cost_usd"], 0.03)
        self.assertAlmostEqual(Store(self.project, create=False).spent_today(), 0.03)

    def test_the_judge_sessions_stay_blind(self):
        prompts = []
        def judge(cwd, prompt):
            prompts.append((str(cwd), prompt))
            return {"choice": "first", "reason": "r"}
        code, out, _ = self.jury(FakeWorker([judge] * 3))
        self.assertEqual(code, 0, out)
        for cwd, prompt in prompts:
            for leak in ("a.png", "b.png", str(self.dir), "proj"):
                self.assertNotIn(leak, prompt)
            self.assertNotIn(str(self.dir), cwd)
        [events] = job_events(self.project)
        for e in of(events, "agent.start"):
            self.assertNotIn(str(self.dir), e.get("cwd", ""))

    def test_an_undecided_jury_is_done_with_no_winner(self):
        code, out, _ = self.jury(FakeWorker([{"choice": "first", "reason": "only one"}]))
        self.assertEqual(code, 1, out)
        [events] = job_events(self.project)
        result = events[-1]["result"]
        self.assertEqual(events[-1]["event"], "job.done")
        self.assertIsNone(result["winner"])
        self.assertIsNone(result["path"])
        self.assertEqual([e["ok"] for e in of(events, "agent.done")], [True, False, False])
        self.assertEqual(jobs.list_jobs(self.project)[0]["result_text"], "undecided")

    def test_a_missing_image_makes_no_job(self):
        worker = FakeWorker([picks("A")] * 3)
        code, _, _ = self.jury(worker, a=self.dir / "nowhere.png")
        self.assertEqual(code, 2)
        self.assertFalse((self.project / ".weld").exists())

    def test_an_interrupted_jury_is_stopped(self):
        def interrupt(cwd, prompt):
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.jury(FakeWorker([interrupt]))
        [events] = job_events(self.project)
        self.assertEqual(events[-1]["event"], "job.stopped")
        self.assertEqual(jobs.list_jobs(self.project)[0]["status"], "stopped")


class ExamJobTests(unittest.TestCase):
    def exam(self, root: Path, answers: list, *extra: str) -> tuple[int, str]:
        script = Path(tempfile.mkdtemp()) / "answers.json"
        self.addCleanup(shutil.rmtree, script.parent, True)
        script.write_text(json.dumps(answers))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["exam", str(root), "--worker", "fake", "--script", str(script), *extra])
        return code, out.getvalue()

    def exam_json(self, root: Path, exam_id: str) -> dict:
        return json.loads((root / ".weld" / "exams" / exam_id / "exam.json").read_text())

    def test_an_exam_logs_each_judged_case_and_its_score(self):
        root, f, state = greet_run()
        spent_before = Store(root, create=False).spent_today()
        code, out = self.exam(root, EXAM_ANSWERS)
        self.assertEqual(code, 0, out)
        [events] = job_events(root)
        start = events[0]
        self.assertEqual((start["event"], start["kind"]), ("job.start", "exam"))
        progress = of(events, "job.progress")
        # seven planned cases, all applicable to greet: one "case n of 7" before each
        self.assertEqual([(e["step"], e["n"], e["of"]) for e in progress], [("case", n, 7) for n in range(1, 8)])
        self.assertEqual(events[-1]["event"], "job.done")
        result = events[-1]["result"]
        exam = self.exam_json(root, result["exam_id"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["caught"], [5, 6])
        self.assertEqual(result["wrongly_failed"], [0, 1])

        view = jobs.list_jobs(root)[0]
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["result_text"], "caught 5 of 6 defects; 0 of 1 good features wrongly failed")
        self.assertAlmostEqual(view["cost_usd"], exam["cost_usd"])
        self.assertAlmostEqual(view["cost_usd"], 0.04)

        # no session cost in the job log, so today's spend counts the exam once, through its case runs
        self.assertEqual([e for e in of(events, "agent.done") if e.get("cost_usd")], [])
        spent = Store(root, create=False).spent_today()
        self.assertAlmostEqual(spent, spent_before + exam["cost_usd"])
        shutil.rmtree(root / ".weld" / "jobs")
        self.assertAlmostEqual(Store(root, create=False).spent_today(), spent)

    def test_a_running_exam_reads_case_n_of_m(self):
        root, f, state = greet_run()
        lines = []
        def answer(verdict):
            def a(cwd, prompt):
                [events] = job_events(root)
                lines.append(jobs.job_view(events)["line"])
                return verdict
            return a
        worker = FakeWorker([answer(v) for v in EXAM_ANSWERS])
        with mock.patch.object(cli, "_worker", lambda args, p: worker), contextlib.redirect_stdout(io.StringIO()):
            cli.main(["exam", str(root), "--worker", "fake"])
        self.assertEqual(len(lines), 4)
        self.assertTrue(lines[0].startswith("exam: case 1 of 7"), lines)
        for line in lines:
            self.assertRegex(line, r"^exam: case \d of 7")

    def test_the_budget_stops_the_exam_and_the_job_is_done_not_running(self):
        root, f, state = greet_run()
        code, out = self.exam(root, EXAM_ANSWERS, "--budget", "0.06")
        self.assertEqual(code, 2, out)
        [events] = job_events(root)
        self.assertEqual(events[-1]["event"], "job.done")
        result = events[-1]["result"]
        self.assertEqual(result["status"], "stopped")
        self.assertIn("daily budget", result["note"])
        view = jobs.list_jobs(root)[0]
        self.assertEqual(view["status"], "done")
        self.assertNotEqual(view["status"], "running")
        self.assertEqual(view["line"], "")
        self.assertIn("(exam stopped)", view["result_text"])
        self.assertAlmostEqual(view["cost_usd"], self.exam_json(root, result["exam_id"])["cost_usd"])

    def test_a_pause_stops_the_exam_and_the_job_is_not_running(self):
        root, f, state = greet_run()
        worker = FakeWorker([transient() for _ in range(8)])
        no_sleep = functools.partial(cli.run_exam, sleep=lambda s: None)
        with mock.patch.object(cli, "_worker", lambda args, p: worker), mock.patch.object(cli, "run_exam", no_sleep), \
                contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["exam", str(root), "--worker", "fake"])
        self.assertEqual(code, 2)
        [events] = job_events(root)
        self.assertEqual(events[-1]["result"]["status"], "stopped")
        self.assertTrue(events[-1]["result"]["note"].startswith("paused:"))
        self.assertIn(jobs.list_jobs(root)[0]["status"], ("done", "stopped"))

    def test_an_exam_that_raises_is_stopped(self):
        root, f, state = greet_run()
        def boom(*a, **k):
            raise RuntimeError("disk full")
        with mock.patch.object(cli, "run_exam", boom), self.assertRaises(RuntimeError):
            self.exam(root, EXAM_ANSWERS)
        view = jobs.list_jobs(root)[0]
        self.assertEqual(view["status"], "stopped")
        self.assertIn("disk full", view["why"])

    def test_a_dry_run_makes_no_job(self):
        root, f, state = greet_run()
        code, out = self.exam(root, [], "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertFalse((root / ".weld" / "jobs").exists())

    def test_nothing_to_examine_is_a_done_job_with_an_empty_score(self):
        root = make_repo()
        code, out = self.exam(root, [])
        self.assertEqual(code, 1, out)
        view = jobs.list_jobs(root)[0]
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["result_text"], "caught 0 of 0 defects; 0 of 0 good features wrongly failed")


if __name__ == "__main__":
    unittest.main()
