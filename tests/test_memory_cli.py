"""`weld memory`: the list, one entry in full, and `--rebuild`, which writes entries for runs that ended before.

Live runs are driven by FakeWorker in throwaway git repositories, as in tests/test_memory_run.py; the rebuild's
summariser is a FakeWorker too, so no test calls a real model.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from weld import jobs, memory
from weld.cli import NO_MEMORY, main, memory_target
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory, Stop
from weld.state import Store, format_duration
from weld.worker import FakeWorker

from test_factory import APPROVE, PASS, PLAN, UNMET, builder, make_repo

BRIEF_A = "Add subtract to app.py"
BRIEF_B = "Make subtract in app.py check its arguments"
SUMMARY_A = {"summary": "The run added subtract to app.py. The first try was sent back, the second passed.",
             "decisions": ["subtract takes two numbers"]}
SUMMARY_B = {"summary": "Nothing was planned for the argument check.", "decisions": []}
FAIL = {"pass": False, "score": 3, "issues": ["subtract(3.5, 1) raises TypeError"], "summary": "not yet",
        "scenarios": [{"name": "sum.md", "satisfied": True}], "criteria": UNMET}
NO_PLAN = {"spec": "nothing", "features": []}


def cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(list(argv))
    return code, out.getvalue()


def factory(root: Path, answers: list, summaries: list, **kw) -> Factory:
    return Factory(Project.load(root), FakeWorker(answers), kw.pop("gates", Gates()), say=lambda *_: None,
                   summariser=FakeWorker(summaries), **kw)


def two_live_runs(root: Path) -> tuple[str, str]:
    """Run A merges after one send-back; run B's planner reads A's entry and its plan fails. Returns their ids."""
    a = factory(root, [PLAN, APPROVE, builder(), FAIL, builder("def other(a):\n    return a\n"), PASS], [SUMMARY_A])
    sa = a.resume(a.start(BRIEF_A))
    assert sa.phase == "merged", sa.note
    time.sleep(1.1)                                    # run ids are made to the second
    b = factory(root, [NO_PLAN], [SUMMARY_B])
    try:
        b.start(BRIEF_B)
    except Stop:
        pass
    return sa.id, b.last_run.id


def all_entries(root: Path) -> dict[str, dict]:
    return {p.stem: json.loads(p.read_text()) for p in sorted(memory.memory_dir(root).glob("*.json"))}


def index_ids(root: Path) -> list[str]:
    path = memory.memory_dir(root) / "index.jsonl"
    return [json.loads(l)["id"] for l in path.read_text().splitlines()]


def job_events(root: Path) -> list[dict]:
    logs = jobs.job_logs(root)
    return logs[-1] if logs else []


def without_written(e: dict) -> dict:
    return {k: v for k, v in e.items() if k != "written"}


class RebuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = make_repo()
        cls.a, cls.b = two_live_runs(cls.root)
        cls.live = all_entries(cls.root)

    def fresh(self) -> Path:
        """A copy of the project with the live runs and no memory."""
        root = Path(tempfile.mkdtemp(prefix="factory-memory-")) / "p"
        shutil.copytree(self.root, root)
        shutil.rmtree(memory.memory_dir(root))
        return root

    def rebuild(self, root: Path, answers: list) -> tuple[dict, FakeWorker]:
        worker = FakeWorker(answers)
        with jobs.job_context(root, "memory", "rebuild the memory") as job:
            result = memory.rebuild(root, worker, job)
            job.done(result)
        self.job = job                                 # two jobs in the same second do not sort in start order
        return result, worker

    def test_the_live_runs_read_each_other(self):
        self.assertEqual(self.live[self.b]["used"], [self.a])
        self.assertEqual(self.live[self.a]["used_by"], [self.b])
        self.assertEqual(len(self.live[self.a]["sent_back"]), 1)

    def test_a_rebuild_gives_back_the_live_entries(self):
        root = self.fresh()
        result, worker = self.rebuild(root, [SUMMARY_A, SUMMARY_B])
        self.assertEqual(result, {"written": 2, "kept": 0})
        rebuilt = all_entries(root)
        self.assertEqual(sorted(rebuilt), sorted(self.live))
        for rid, live in self.live.items():
            self.assertEqual(without_written(rebuilt[rid]), without_written(live), rid)
        self.assertEqual(index_ids(root), sorted([self.a, self.b]))
        self.assertEqual([c["tools"] for c in worker.calls], [[], []])
        self.assertEqual([c["max_turns"] for c in worker.calls], [3, 3])

    def test_a_rebuild_writes_no_run_log_and_logs_its_sessions_to_the_job(self):
        root = self.fresh()
        store = Store(root)
        before = {rid: (store.dir(rid) / "events.jsonl").read_text() for rid in (self.a, self.b)}
        self.rebuild(root, [SUMMARY_A, SUMMARY_B])
        for rid, text in before.items():
            self.assertEqual((store.dir(rid) / "events.jsonl").read_text(), text)
        done = [e for e in self.job.events() if e["event"] == "agent.done"]
        self.assertEqual([(e["role"], e["cost_usd"]) for e in done], [("summariser", 0.01), ("summariser", 0.01)])

        result, worker = self.rebuild(root, [SUMMARY_A])
        self.assertEqual(result, {"written": 0, "kept": 2})
        self.assertEqual(worker.calls, [])
        self.assertEqual([e for e in self.job.events() if e["event"] == "agent.start"], [])

    def test_a_stopped_entry_is_replaced_and_final_ones_are_kept(self):
        root = self.fresh()
        self.rebuild(root, [SUMMARY_A, SUMMARY_B])
        merged = (memory.memory_dir(root) / f"{self.a}.json").read_text()
        path = memory.memory_dir(root) / f"{self.b}.json"
        stale = json.loads(path.read_text())
        stale.update(outcome="stopped", summary="an old stopped summary")
        path.write_text(json.dumps(stale))
        result, worker = self.rebuild(root, [{"summary": "A fresh summary of the failed plan.", "decisions": []}])
        self.assertEqual(result, {"written": 1, "kept": 1})
        self.assertEqual(len(worker.calls), 1)
        e = memory.load(root, self.b)
        self.assertEqual((e["outcome"], e["summary"]), ("failed", "A fresh summary of the failed plan."))
        self.assertEqual(e["used"], [self.a])
        self.assertEqual((memory.memory_dir(root) / f"{self.a}.json").read_text(), merged)
        self.assertEqual(index_ids(root), sorted([self.a, self.b]))

    def test_a_spent_budget_stops_the_rebuild_before_any_session(self):
        root = self.fresh()
        toml = root / "weld.toml"
        toml.write_text(toml.read_text().replace("daily_budget_usd = 1.0", "daily_budget_usd = 0.015"))
        # today's run logs already hold more than $0.015 of sessions
        result, worker = self.rebuild(root, [SUMMARY_A, SUMMARY_B])
        self.assertEqual((result["written"], worker.calls), (0, []))
        self.assertIn("daily budget", result["stopped"])

    def test_the_cli_rebuilds_in_a_job(self):
        root = self.fresh()
        script = Path(tempfile.mkdtemp()) / "answers.json"
        script.write_text(json.dumps([SUMMARY_A, SUMMARY_B]))
        code, out = cli("memory", str(root), "--rebuild", "--worker", "fake", "--script", str(script))
        self.assertEqual((code, out.strip()), (0, "memory rebuilt: 2 written, 0 kept"))
        events = job_events(root)
        self.assertEqual((events[0]["kind"], events[0]["title"]), ("memory", "rebuild the memory"))
        self.assertEqual(events[-1]["event"], "job.done")
        self.assertEqual(events[-1]["result"], {"written": 2, "kept": 0})
        self.assertEqual(jobs.job_view(events)["result_text"], "2 written, 0 kept")


class UnavailableWorkerTests(unittest.TestCase):
    def test_rebuild_with_a_worker_that_cannot_run_says_how_to_fix_it(self):
        root = make_repo()
        worker = mock.Mock()
        worker.available.return_value = None
        worker.binary = "claude"
        with mock.patch("weld.cli._worker", return_value=worker):
            code, out = cli("memory", str(root), "--rebuild")
        self.assertEqual(code, 1)
        self.assertIn("`claude` is not on PATH", out)
        self.assertIn("run: weld doctor . (it says how to sign in)", out)
        worker.run.assert_not_called()
        self.assertEqual(jobs.job_logs(root), [])


def entry(run_id: str, title: str, summary: str, ended: float, **more) -> dict:
    e = {"id": run_id, "item": title, "title": title, "outcome": "merged", "note": "", "started": ended - 125,
         "ended": ended, "duration_s": 125.0, "cost_usd": 0.4567, "summary": summary, "decisions": [],
         "plan_rounds": 1, "features": [], "sent_back": [], "files": ["app.py"], "diff_stat": "", "merge_sha": "",
         "used": [], "used_by": []}
    e.update(more)
    return e


class ListTests(unittest.TestCase):
    def three(self) -> tuple[Path, float]:
        root = make_repo()
        now = time.time()
        memory.write(root, entry("20261210-100000-aaaa", "Oldest work", "The oldest summary.", now - 3000))
        memory.write(root, entry("20261212-100000-cccc", "Newest work", "The newest summary.", now - 1000, outcome="failed"))
        memory.write(root, entry("20261211-100000-bbbb", "Middle work", "The middle summary.", now - 2000, outcome="stopped"))
        return root, now

    def test_the_list_is_newest_first_with_the_summary_under_each_line(self):
        root, now = self.three()
        code, out = cli("memory", str(root))
        self.assertEqual(code, 0)
        when = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t))
        d = format_duration(125)
        self.assertEqual(out.splitlines(), [
            f"{when(now - 1000)}  failed  {d}  $0.46  Newest work", "    The newest summary.",
            f"{when(now - 2000)}  stopped  {d}  $0.46  Middle work", "    The middle summary.",
            f"{when(now - 3000)}  merged  {d}  $0.46  Oldest work", "    The oldest summary.",
        ])

    def test_n_limits_the_list(self):
        root, _ = self.three()
        code, out = cli("memory", str(root), "--n", "2")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertTrue(lines[0].endswith("Newest work"))
        self.assertTrue(lines[2].endswith("Middle work"))

    def test_no_memory_says_what_to_do(self):
        root = make_repo()
        code, out = cli("memory", str(root))
        self.assertEqual((code, out.strip()), (0, NO_MEMORY))
        self.assertEqual(NO_MEMORY, "no memory yet: an entry is written when a run ends; for runs that ended "
                                    "before, run: weld memory --rebuild")
        self.assertFalse(memory.memory_dir(root).exists(), "listing writes nothing")


class DetailTests(unittest.TestCase):
    RID = "20261212-100000-cccc"

    def setUp(self):
        self.root = make_repo()
        verdicts = [
            {"pass": False, "score": 3, "summary": "not yet", "issues": ["no test"],
             "criteria": [{"n": 1, "criterion": "subtract works", "met": False, "evidence": "app.py has no subtract"}]},
            {"pass": True, "score": 8, "summary": "good",
             "issues": [], "criteria": [{"n": 1, "criterion": "subtract works", "met": True, "evidence": "app.py:4 returns a - b"}]},
        ]
        memory.write(self.root, entry(self.RID, "Add subtract", "Subtract was added.", time.time(),
                                      decisions=["two numbers only"],
                                      features=[{"id": "f1", "title": "subtract", "status": "passed", "attempts": 2, "verdicts": verdicts}],
                                      sent_back=[{"feature": "f1", "attempt": 1, "summary": "not yet", "issues": ["no test"]}],
                                      files=["app.py", "tests/test_app.py"], diff_stat=" app.py | 2 ++",
                                      used=["20261201-100000-0000"], used_by=["20261213-100000-dddd"]))

    def test_one_entry_in_full(self):
        cwd = os.getcwd()
        os.chdir(self.root)                            # a lone RUN-ID means the project in the current directory
        try:
            code, out = cli("memory", self.RID)
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0)
        for text in ("Add subtract", "Subtract was added.", "two numbers only", "f1: subtract (passed, 2 attempts)",
                     "attempt 1: fail, score 3: not yet", "attempt 2: pass, score 8: good",
                     "evidence: app.py has no subtract", "evidence: app.py:4 returns a - b",
                     "sent back:", "f1 attempt 1: not yet", "- no test", "  app.py", "  tests/test_app.py",
                     "app.py | 2 ++", "used: 20261201-100000-0000", "used by: 20261213-100000-dddd"):
            self.assertIn(text, out)
        self.assertEqual(out.splitlines()[-1], f"full timeline: weld report {self.RID}")

    def test_path_and_run_id_together(self):
        code, out = cli("memory", str(self.root), self.RID)
        self.assertEqual(code, 0)
        self.assertIn(f"full timeline: weld report {self.RID}", out)

    def test_an_unknown_id_says_how_to_list_them(self):
        code, out = cli("memory", str(self.root), "20261299-000000-ffff")
        self.assertEqual((code, out.strip()), (1, "no memory entry for 20261299-000000-ffff; list them with: weld memory"))

    def test_how_the_arguments_are_read(self):
        self.assertEqual(memory_target(None, None), (".", None))
        self.assertEqual(memory_target("proj", None), ("proj", None))
        self.assertEqual(memory_target("20261212-100000-cccc", None), (".", "20261212-100000-cccc"))
        self.assertEqual(memory_target("proj", "20261212-100000-cccc"), ("proj", "20261212-100000-cccc"))
        d = Path(tempfile.mkdtemp())
        (d / "20261212-100000-cccc").mkdir()
        cwd = os.getcwd()
        os.chdir(d)                                    # a directory with a run id's name is a path
        try:
            self.assertEqual(memory_target("20261212-100000-cccc", None), ("20261212-100000-cccc", None))
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()
