"""`weld design` as a job: .weld/jobs/<id>/events.jsonl with designer and judge progress and the result.

FakeWorker only; the helpers come from the existing design tests so the scripted designers and judges are the same.
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

from weld import cli, jobs
from weld.design import DIRECTIONS, choose, run_design
from weld.worker import FakeWorker, Result

from test_design import designer
from test_design_jury import SCREEN, concept_results, make_project, pair_judges

NAMES = [d["name"] for d in DIRECTIONS]
E, L, I = NAMES


def job_events(root: Path) -> list[list[dict]]:
    """Each job's events, oldest job first by the time of its job.start (ids made in one second sort randomly)."""
    d = root / ".weld" / "jobs"
    if not d.is_dir():
        return []
    logs = [[json.loads(x) for x in (sub / "events.jsonl").read_text().splitlines()] for sub in d.iterdir()]
    return sorted(logs, key=lambda events: events[0]["t"])


def of(events: list[dict], name: str) -> list[dict]:
    return [e for e in events if e["event"] == name]


class DesignJobCommandTests(unittest.TestCase):
    def setUp(self):
        self.p = make_project()
        self.addCleanup(shutil.rmtree, self.p.root, True)

    def main(self, worker, *extra):
        out = io.StringIO()
        with mock.patch.object(cli, "_worker", lambda args, project: worker), contextlib.redirect_stdout(out):
            code = cli.main(["design", str(self.p.root), SCREEN, "--worker", "fake", *extra])
        return code, out.getvalue()

    def test_full_design_logs_designers_judges_and_result(self):
        w = FakeWorker([designer()] * 3 + pair_judges((L, L, E), (I, E, I), (L, L, L)))
        code, out = self.main(w)
        self.assertEqual(code, 0, out)
        self.assertIn("winner: living-diagram", out)
        logs = job_events(self.p.root)
        self.assertEqual(len(logs), 1, "one job per command")
        events = logs[0]
        start = events[0]
        self.assertEqual((start["event"], start["kind"], start["title"]), ("job.start", "design", SCREEN))
        self.assertTrue(all(e["job"] == start["job"] for e in events))

        progress = of(events, "job.progress")
        designers = [e for e in progress if e["step"] == "designer"]
        self.assertEqual([(e["n"], e["of"], e["label"]) for e in designers], [(1, 3, E), (2, 3, L), (3, 3, I)])
        judges = [e for e in progress if e["step"] == "judge"]
        self.assertEqual([(e["n"], e["of"]) for e in judges], [(n, 9) for n in range(1, 10)])

        done = of(events, "agent.done")
        self.assertEqual([e["role"] for e in done], ["designer"] * 3 + ["judge"] * 9)
        self.assertTrue(all(e["cost_usd"] == 0.01 and e["ok"] for e in done))
        self.assertEqual([e["role"] for e in of(events, "agent.start")], ["designer"] * 3 + ["judge"] * 9)

        last = events[-1]
        self.assertEqual(last["event"], "job.done")
        self.assertEqual(of(events, "job.stopped"), [])
        result = last["result"]
        self.assertEqual(result["winner"], L)
        self.assertEqual(result["decision"], "docs/design/decision.md")
        self.assertEqual([c["name"] for c in result["concepts"]], NAMES)
        for c in result["concepts"]:
            self.assertTrue(c["ok"])
            self.assertEqual(c["page"], f"docs/design/concepts/{c['name']}/index.html")
            self.assertEqual(c["shots"], [f"docs/design/concepts/{c['name']}/shots/a-desktop.png",
                                          f"docs/design/concepts/{c['name']}/shots/b-phone.png"])
            for shot in c["shots"]:
                self.assertTrue((self.p.root / shot).is_file())

        view = jobs.list_jobs(self.p.root)[0]
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["result_text"], "3 concepts; jury picked living-diagram")
        self.assertAlmostEqual(view["cost_usd"], 0.12)

    def test_failed_concept_has_no_judges_and_no_decision(self):
        w = FakeWorker([designer(), Result(text="", cost_usd=0.02, turns=1, ok=False, error="ran out"), designer()])
        code, out = self.main(w)
        self.assertEqual(code, 1, out)
        events = job_events(self.p.root)[0]
        self.assertEqual([e["step"] for e in of(events, "job.progress")], ["designer"] * 3)
        failed = of(events, "agent.done")[1]
        self.assertEqual((failed["ok"], failed["cost_usd"], failed["error"]), (False, 0.02, "ran out"))
        result = events[-1]["result"]
        self.assertEqual(events[-1]["event"], "job.done")
        self.assertEqual([c["ok"] for c in result["concepts"]], [True, False, True])
        self.assertEqual(result["concepts"][1]["shots"], [])
        self.assertEqual((result["winner"], result["decision"]), (None, None))
        self.assertEqual(jobs.list_jobs(self.p.root)[0]["result_text"], "2 concepts; no decision")

    def test_kept_decision_is_reported(self):
        w = FakeWorker([designer()] * 3 + pair_judges((I, I, I), (I, I, I), (I, I, I)))
        self.assertEqual(self.main(w)[0], 0)
        code, out = self.main(FakeWorker([]))           # concepts and decision kept: no session at all
        self.assertEqual(code, 0, out)
        self.assertIn("decision kept", out)
        logs = job_events(self.p.root)
        self.assertEqual(len(logs), 2, "one job per command")
        events = logs[1]
        self.assertEqual(events[0]["event"], "job.start")
        self.assertEqual(of(events, "agent.done"), [])
        self.assertEqual(events[-1]["result"]["winner"], I)
        self.assertEqual(events[-1]["result"]["decision"], "docs/design/decision.md")

    def test_designer_exception_stops_the_job_and_propagates(self):
        def boom(cwd, prompt):
            raise RuntimeError("the designer fell over")
        w = FakeWorker([designer(), boom])
        with self.assertRaises(RuntimeError):
            self.main(w)
        events = job_events(self.p.root)[0]
        self.assertEqual(events[-1]["event"], "job.stopped")
        self.assertIn("the designer fell over", events[-1]["why"])
        self.assertEqual(of(events, "job.done"), [])
        self.assertEqual(of(events, "agent.done")[-1]["ok"], False)
        view = jobs.list_jobs(self.p.root)[0]
        self.assertEqual(view["status"], "stopped")

    def test_interrupt_stops_the_job(self):
        def stop(cwd, prompt):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.main(FakeWorker([stop]))
        events = job_events(self.p.root)[0]
        self.assertEqual((events[-1]["event"], events[-1]["why"]), ("job.stopped", "KeyboardInterrupt"))

    def test_broken_project_makes_no_job(self):
        (self.p.root / "weld.toml").unlink()
        with self.assertRaises(FileNotFoundError):
            self.main(FakeWorker([]))
        self.assertEqual(job_events(self.p.root), [])


class DesignJobFunctionTests(unittest.TestCase):
    """run_design and choose with a job given directly, and unchanged without one."""

    def setUp(self):
        self.p = make_project(screenshot=False)
        self.addCleanup(shutil.rmtree, self.p.root, True)

    def test_run_design_with_job(self):
        job = jobs.start_job(self.p.root, "design", SCREEN)
        results = run_design(self.p, FakeWorker([designer()] * 3), SCREEN, say=lambda s: None, job=job)
        self.assertTrue(all(r["ok"] for r in results))
        events = job.events()
        self.assertEqual([(e["event"], e.get("role") or e.get("label")) for e in events[1:]],
                         [x for n in NAMES for x in (("job.progress", n), ("agent.start", "designer"),
                                                       ("agent.done", "designer"))])

    def test_run_design_without_job_writes_no_log(self):
        run_design(self.p, FakeWorker([designer()] * 3), SCREEN, say=lambda s: None)
        self.assertFalse((self.p.root / ".weld").exists())

    def test_choose_with_job_keeps_the_jury_blind(self):
        self.p = make_project()                         # the jury needs the screenshot command set
        self.addCleanup(shutil.rmtree, self.p.root, True)
        job = jobs.start_job(self.p.root, "design", SCREEN)
        w = FakeWorker(pair_judges((E, E, L), (I, I, E), (L, I, I)))
        decision = choose(self.p, w, SCREEN, concept_results(self.p), say=lambda s: None, job=job)
        self.assertEqual(decision["winner"], I)
        for call in w.calls:
            for n in NAMES:
                self.assertNotIn(n, call["prompt"])
            self.assertNotIn(str(self.p.root), call["cwd"])
        events = job.events()
        judges = of(events, "job.progress")
        self.assertEqual([(e["step"], e["n"], e["of"]) for e in judges], [("judge", n, 9) for n in range(1, 10)])
        self.assertEqual([e["role"] for e in of(events, "agent.done")], ["judge"] * 9)


if __name__ == "__main__":
    unittest.main()
