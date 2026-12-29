"""f4: `weld status`, `snapshot()` and GET /api/runs list jobs with progress, result and spend; a job whose
process died without a closing event is shown as stopped, never as running."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from weld import jobs, watch
from weld.cli import main
from weld.state import Store

def dead_pid() -> int:
    """A pid that is certainly not running: a child that has exited and been reaped."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def write_job(root: Path, job_id: str, events: list[dict]) -> Path:
    d = root / ".weld" / "jobs" / job_id
    d.mkdir(parents=True, exist_ok=True)
    path = d / "events.jsonl"
    path.write_text("".join(json.dumps({"job": job_id, **e}) + "\n" for e in events))
    return path


class JobsStatusTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-jobs-status-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.now = time.time()

    # -- fixtures --

    def running_design(self, job_id="20261216-100000-aaaa", minutes=4):
        t0 = self.now - minutes * 60 - 5
        write_job(self.root, job_id, [
            {"t": t0, "event": "job.start", "kind": "design", "title": "dashboard", "pid": os.getpid(), "total": 3},
            {"t": t0 + 1, "event": "job.progress", "step": "designer", "n": 1, "of": 3, "label": "control-room"},
            {"t": t0 + 2, "event": "agent.done", "role": "designer", "ok": True, "cost_usd": 0.40, "turns": 3, "error": ""},
            {"t": t0 + 3, "event": "job.progress", "step": "designer", "n": 2, "of": 3, "label": "living-diagram"},
        ])
        return job_id

    def dead_job(self, job_id="20261216-090000-dddd"):
        t0 = self.now - 600
        write_job(self.root, job_id, [
            {"t": t0, "event": "job.start", "kind": "jury", "title": "pick a picture", "pid": dead_pid()},
            {"t": t0 + 1, "event": "job.progress", "step": "judge", "n": 1, "of": 3},
        ])
        return job_id

    def finished_jury(self, job_id="20261216-080000-cccc"):
        t0 = self.now - 1200
        write_job(self.root, job_id, [
            {"t": t0, "event": "job.start", "kind": "jury", "title": "a.png vs b.png", "pid": dead_pid()},
            {"t": t0 + 5, "event": "agent.done", "role": "judge", "ok": True, "cost_usd": 0.25, "turns": 1, "error": ""},
            {"t": t0 + 9, "event": "agent.done", "role": "judge", "ok": True, "cost_usd": 0.25, "turns": 1, "error": ""},
            {"t": t0 + 10, "event": "job.done",
             "result": {"winner": "A", "path": "/x/shots/a.png", "votes": 2, "sessions": 3}},
        ])
        return job_id

    def finished_exam(self, job_id="20261216-070000-eeee"):
        t0 = self.now - 1800
        write_job(self.root, job_id, [
            {"t": t0, "event": "job.start", "kind": "exam", "title": "exam", "pid": dead_pid()},
            {"t": t0 + 1, "event": "job.progress", "step": "case", "n": 1, "of": 2},
            {"t": t0 + 60, "event": "job.done", "cost_usd": 1.5,
             "result": {"status": "done", "caught": [3, 4], "wrongly_failed": [0, 2], "exam_id": "x"}},
        ])
        return job_id

    def status(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["status", str(self.root)])
        self.assertEqual(code, 0)
        return out.getvalue()

    # -- weld status --

    def test_status_prints_running_design_job_without_runs(self):
        jid = self.running_design()
        text = self.status()
        lines = text.splitlines()
        head = next(line for line in lines if jid in line)
        self.assertIn("design", head)
        self.assertIn("running", head)
        progress = lines[lines.index(head) + 1]
        self.assertTrue(progress.startswith("    "), progress)
        self.assertEqual(progress.strip(), "design: designer 2 of 3, living-diagram, 4 minutes in")
        self.assertIn("spent today: $0.40", text)

    def test_status_shows_dead_job_as_stopped_with_reason(self):
        jid = self.dead_job()
        head = next(line for line in self.status().splitlines() if jid in line)
        self.assertIn("stopped", head)
        self.assertNotIn("running", head)
        self.assertIn(jobs.DIED, head)

    def test_status_shows_finished_jobs_result_and_cost(self):
        jury, exam = self.finished_jury(), self.finished_exam()
        lines = self.status().splitlines()
        jline = next(line for line in lines if jury in line)
        self.assertIn("done", jline)
        self.assertIn("$  0.50", jline)
        self.assertIn("picked a.png (2 of 3 judges)", jline)
        eline = next(line for line in lines if exam in line)
        self.assertIn("$  1.50", eline)
        self.assertIn("caught 3 of 4 defects; 0 of 2 good features wrongly failed", eline)
        # the exam's cost comes from its case runs, not from its job log, so only the jury's spend counts here
        self.assertIn("spent today: $0.50", "\n".join(lines))

    def test_status_beside_runs_and_old_jobs_hidden(self):
        store = Store(self.root)
        store.new_run("p", "a brief")
        jid = self.running_design()
        old = "20261101-090000-0000"
        write_job(self.root, old, [
            {"t": self.now - 30 * 86400, "event": "job.start", "kind": "exam", "title": "old", "pid": dead_pid()},
            {"t": self.now - 30 * 86400 + 5, "event": "job.done", "result": {"caught": [1, 1], "wrongly_failed": [0, 0]}},
        ])
        text = self.status()
        self.assertIn(jid, text)
        self.assertNotIn(old, text)

    def test_recent_jobs_keeps_old_running_ones(self):
        old_running = "20261101-090000-1111"
        write_job(self.root, old_running, [
            {"t": self.now - 30 * 86400, "event": "job.start", "kind": "exam", "title": "slow", "pid": os.getpid()},
        ])
        views = jobs.recent_jobs(self.root, self.now)
        self.assertEqual([v["id"] for v in views], [old_running])
        self.assertEqual(views[0]["status"], "running")

    # -- snapshot and /api/runs --

    def test_snapshot_lists_jobs_newest_first_without_creating_dirs(self):
        root = self.root
        (root / ".weld").mkdir()
        exam, jury, dead, design = self.finished_exam(), self.finished_jury(), self.dead_job(), self.running_design()
        before = sorted(p.relative_to(root) for p in root.rglob("*"))
        snap = watch.snapshot(root, self.now)
        self.assertEqual(sorted(p.relative_to(root) for p in root.rglob("*")), before)
        self.assertFalse((root / ".weld" / "runs").exists())
        self.assertEqual([j["id"] for j in snap["jobs"]], [design, dead, jury, exam])
        for j in snap["jobs"]:
            for key in ("id", "kind", "status", "line", "result", "result_text", "cost_usd", "why"):
                self.assertIn(key, j)
        by_id = {j["id"]: j for j in snap["jobs"]}
        self.assertEqual(by_id[dead]["status"], "stopped")
        self.assertEqual(by_id[dead]["why"], jobs.DIED)
        self.assertEqual(by_id[dead]["line"], "")
        self.assertEqual(by_id[design]["status"], "running")
        self.assertEqual(by_id[jury]["result_text"], "picked a.png (2 of 3 judges)")
        self.assertAlmostEqual(snap["spent_today"], 0.40 + 0.50)

    def test_snapshot_status_line_not_idle_while_job_runs(self):
        self.running_design()
        snap = watch.snapshot(self.root, self.now)
        self.assertEqual(snap["status"]["state"], "running")
        self.assertNotIn("idle", snap["status"]["text"].lower())
        self.assertIn("design: designer 2 of 3", snap["status"]["text"])
        self.assertAlmostEqual(snap["spent_today"], 0.40)

    def test_snapshot_without_factory_dir_has_empty_jobs(self):
        snap = watch.snapshot(self.root, self.now)
        self.assertEqual(snap["jobs"], [])
        self.assertFalse((self.root / ".weld").exists())

    def test_snapshot_with_runs_also_counts_job_spend(self):
        store = Store(self.root)
        state = store.new_run("p", "brief")
        store.log(state, "agent.done", role="builder", ok=True, cost_usd=1.0, turns=1, error="")
        self.finished_jury()
        snap = watch.snapshot(self.root, self.now)
        self.assertAlmostEqual(snap["spent_today"], 1.5)
        self.assertEqual(len(snap["jobs"]), 1)

    def test_status_line_dead_job_is_not_running(self):
        self.dead_job()
        snap = watch.snapshot(self.root, self.now)
        self.assertNotEqual(snap["status"]["state"], "running")

    def test_api_runs_returns_jobs(self):
        self.dead_job()
        jid = self.running_design()
        server = watch.make_server(self.root, 0)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/api/runs"
        with urllib.request.urlopen(url, timeout=10) as res:
            data = json.loads(res.read())
        self.assertEqual(data["jobs"][0]["id"], jid)
        self.assertEqual(data["jobs"][0]["status"], "running")
        self.assertEqual(data["jobs"][0]["line"], "design: designer 2 of 3, living-diagram, 4 minutes in")
        self.assertEqual(data["jobs"][1]["status"], "stopped")
        self.assertFalse((self.root / ".weld" / "runs").exists())


if __name__ == "__main__":
    unittest.main()
