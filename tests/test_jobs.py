"""`weld.jobs`: the event log of work started outside a run (design, jury, exam), and its spend."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from weld import jobs
from weld.state import Store
from weld.worker import FakeWorker, Result


def lines(job: jobs.Job) -> list[dict]:
    return [json.loads(x) for x in job.path.read_text().splitlines()]


def ev(event: str, t: float, **data) -> dict:
    return {"t": t, "job": "20261216-090000-abcd", "event": event, **data}


class JobLogTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-jobs-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_start_job_writes_job_start_first(self):
        for kind in ("design", "jury", "exam"):
            job = jobs.start_job(self.root, kind, f"a {kind} title")
            self.assertEqual(job.path, self.root / ".weld" / "jobs" / job.id / "events.jsonl")
            self.assertRegex(job.id, r"^\d{8}-\d{6}-[0-9a-f]{4}$")
            first = lines(job)[0]
            self.assertEqual(first["event"], "job.start")
            self.assertEqual((first["kind"], first["title"], first["pid"], first["job"]),
                             (kind, f"a {kind} title", os.getpid(), job.id))
        with self.assertRaises(ValueError):
            jobs.start_job(self.root, "party", "no such kind")

    def test_run_session_logs_start_activity_done(self):
        job = jobs.start_job(self.root, "design", "dashboard")

        class Chatty(FakeWorker):
            def run(self, cwd, prompt, *, tools, max_turns, **kw):
                kw["on_activity"]("Reading README.md")
                return super().run(cwd, prompt, tools=tools, max_turns=max_turns, **kw)

        r = jobs.run_session(job, Chatty(["done"]), self.root, "draw it", role="designer", tools=[], max_turns=3)
        self.assertTrue(r.ok)
        events = lines(job)[1:]
        self.assertEqual([e["event"] for e in events], ["agent.start", "agent.activity", "agent.done"])
        self.assertEqual(events[0]["role"], "designer")
        self.assertEqual((events[1]["role"], events[1]["what"]), ("designer", "Reading README.md"))
        done = events[2]
        self.assertEqual((done["role"], done["ok"], done["cost_usd"], done["turns"]), ("designer", True, 0.01, 1))

    def test_run_session_with_plain_fake_worker_and_failure(self):
        job = jobs.start_job(self.root, "jury", "pick")
        w = FakeWorker([Result(text="", cost_usd=0.5, turns=2, ok=False, error="boom")])
        r = jobs.run_session(job, w, self.root, "judge", role="judge", tools=[], max_turns=1)
        self.assertFalse(r.ok)
        done = lines(job)[-1]
        self.assertEqual((done["event"], done["ok"], done["cost_usd"], done["error"]), ("agent.done", False, 0.5, "boom"))

    def test_context_done_and_stopped(self):
        with jobs.job_context(self.root, "design", "dashboard") as job:
            job.progress("designer", 1, 3, "living-diagram")
            job.done({"winner": "living-diagram", "concepts": []})
        last = lines(job)[-1]
        self.assertEqual((last["event"], last["result"]["winner"]), ("job.done", "living-diagram"))
        self.assertEqual(sum(1 for e in lines(job) if e["event"] in jobs.CLOSING), 1)

        with self.assertRaises(KeyboardInterrupt):
            with jobs.job_context(self.root, "exam", "exam") as job2:
                raise KeyboardInterrupt
        last = lines(job2)[-1]
        self.assertEqual(last["event"], "job.stopped")
        self.assertTrue(last["why"])

        with self.assertRaisesRegex(RuntimeError, "disk full"):
            with jobs.job_context(self.root, "jury", "pick") as job3:
                raise RuntimeError("disk full")
        self.assertEqual(lines(job3)[-1]["event"], "job.stopped")
        self.assertIn("disk full", lines(job3)[-1]["why"])

        with jobs.job_context(self.root, "jury", "pick") as job4:
            pass
        self.assertEqual((lines(job4)[-1]["event"], lines(job4)[-1]["why"]), ("job.stopped", jobs.NO_DONE))


class JobViewTest(unittest.TestCase):
    T0 = 1_800_000_000.0

    def start(self, kind="design"):
        return ev("job.start", self.T0, kind=kind, title="the screen", pid=4242)

    def test_status_rules(self):
        events = [self.start()]
        seen = []
        running = jobs.job_view(events, self.T0 + 10, alive=lambda pid: seen.append(pid) or True)
        self.assertEqual(seen, [4242])
        self.assertEqual(running["status"], "running")
        self.assertEqual(running["line"], "design: starting, under a minute in")

        dead = jobs.job_view(events, self.T0 + 10, alive=lambda pid: False)
        self.assertEqual(dead["status"], "stopped")
        self.assertIn("process ended without finishing", dead["why"])
        self.assertEqual(dead["line"], "")

        done = jobs.job_view(events + [ev("job.done", self.T0 + 60, result={"winner": None, "concepts": []})],
                             self.T0 + 99, alive=lambda pid: False)
        self.assertEqual((done["status"], done["ended"]), ("done", self.T0 + 60))

        stopped = jobs.job_view(events + [ev("job.stopped", self.T0 + 5, why="KeyboardInterrupt")],
                                self.T0 + 99, alive=lambda pid: True)
        self.assertEqual((stopped["status"], stopped["why"]), ("stopped", "KeyboardInterrupt"))
        self.assertEqual(set(running), {"id", "kind", "title", "status", "started", "ended", "line", "result",
                                        "result_text", "cost_usd", "why"})

    def test_progress_lines(self):
        design = [self.start(), ev("job.progress", self.T0 + 30, step="designer", n=2, of=3, label="living-diagram")]
        v = jobs.job_view(design, self.T0 + 4 * 60 + 5, alive=lambda pid: True)
        self.assertEqual(v["line"], "design: designer 2 of 3, living-diagram, 4 minutes in")
        self.assertEqual(jobs.job_view(design, self.T0 + 61, alive=lambda p: True)["line"],
                         "design: designer 2 of 3, living-diagram, 1 minute in")
        exam = [self.start("exam"), ev("job.progress", self.T0 + 1, step="case", n=3, of=10)]
        self.assertIn("exam: case 3 of 10", jobs.job_view(exam, self.T0 + 2, alive=lambda p: True)["line"])

    def test_cost_and_result_text(self):
        events = [self.start(), ev("agent.done", self.T0 + 1, role="designer", ok=True, cost_usd=0.75),
                  ev("agent.done", self.T0 + 2, role="designer", ok=False, cost_usd=0.25),
                  ev("job.done", self.T0 + 3, result={"winner": "living-diagram",
                                                      "concepts": [{"name": n, "ok": True} for n in "abc"]})]
        v = jobs.job_view(events, self.T0 + 9, alive=lambda p: False)
        self.assertAlmostEqual(v["cost_usd"], 1.0)
        self.assertEqual(v["result_text"], "3 concepts; jury picked living-diagram")
        self.assertEqual(jobs.result_text("design", {"concepts": [{"name": "a", "ok": True}], "winner": None}),
                         "1 concept; no decision")
        self.assertEqual(jobs.result_text("jury", {"winner": "A", "path": "/x/editorial.png", "votes": 2, "sessions": 3}),
                         "picked editorial.png (2 of 3 judges)")
        self.assertEqual(jobs.result_text("jury", {"winner": None, "path": None}), "undecided")
        exam = [self.start("exam"), ev("job.done", self.T0 + 3, cost_usd=4.5,
                                       result={"status": "done", "caught": [3, 4], "wrongly_failed": [1, 2]})]
        v = jobs.job_view(exam, self.T0 + 9, alive=lambda p: False)
        self.assertEqual(v["result_text"], "caught 3 of 4 defects; 1 of 2 good features wrongly failed")
        self.assertEqual(v["cost_usd"], 4.5)


class ListJobsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-jobs-list-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_no_factory_dir_returns_empty_and_creates_nothing(self):
        self.assertEqual(jobs.list_jobs(self.root), [])
        self.assertFalse((self.root / ".weld").exists())

    def test_corrupt_line_skipped_newest_first(self):
        a = jobs.start_job(self.root, "jury", "first")
        a.done({"winner": None, "path": None})
        b = jobs.start_job(self.root, "exam", "second")
        with b.path.open("a") as f:
            f.write("{not json\n")
        b.progress("case", 1, 2)
        views = jobs.list_jobs(self.root, alive=lambda p: True)
        by_id = {v["id"]: v for v in views}
        self.assertEqual(set(by_id), {a.id, b.id})
        self.assertEqual(by_id[b.id]["status"], "running")
        self.assertIn("exam: case 1 of 2", by_id[b.id]["line"])
        self.assertEqual(by_id[a.id]["status"], "done")
        self.assertEqual(views[0]["id"], max(a.id, b.id))


class SpentTodayTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-jobs-spend-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_jobs_count_in_today_spend(self):
        store = Store(self.root)
        state = store.new_run("p", "brief")
        store.log(state, "agent.done", role="builder", ok=True, cost_usd=1.0)
        job = jobs.start_job(self.root, "design", "dashboard")
        job.log("agent.done", role="designer", ok=True, cost_usd=2.0)
        old = json.dumps({"t": time.time() - 86400, "job": job.id, "event": "agent.done", "cost_usd": 50.0})
        with job.path.open("a") as f:
            f.write(old + "\n")
        self.assertAlmostEqual(store.spent_today(), 3.0)
        self.assertAlmostEqual(Store(self.root, create=False).spent_today(), 3.0)

    def test_jobs_only_without_runs_dir(self):
        job = jobs.start_job(self.root, "jury", "pick")
        job.log("agent.done", role="judge", ok=True, cost_usd=0.5)
        self.assertFalse((self.root / ".weld" / "runs").exists())
        self.assertAlmostEqual(Store(self.root, create=False).spent_today(), 0.5)


if __name__ == "__main__":
    unittest.main()
