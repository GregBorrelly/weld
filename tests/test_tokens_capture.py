"""Token capture: the worker's closing usage block, the agent.done events that carry it, and the sums in tokens.py."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from weld import jobs, tokens
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import FakeWorker, Result, _to_result

from test_factory import APPROVE, PASS, PLAN, builder, make_repo

USAGE = {"input_tokens": 10, "cache_creation_input_tokens": 5, "cache_read_input_tokens": 200, "output_tokens": 30}
KEYS = ("input_tokens", "cached_tokens", "output_tokens")


class ResultTests(unittest.TestCase):
    def test_existing_constructions_default_to_zero(self):
        r = Result(text="x", cost_usd=0, turns=1, ok=True)
        self.assertEqual((r.input_tokens, r.cached_tokens, r.output_tokens), (0, 0, 0))

    def test_usage_is_read_from_the_result_line(self):
        r = _to_result({"result": "hi", "usage": USAGE}, 0, "")
        self.assertEqual((r.input_tokens, r.cached_tokens, r.output_tokens), (15, 200, 30))

    def test_missing_or_malformed_usage_gives_zeros(self):
        for usage in (None, "lots", [1, 2], {"input_tokens": "ten", "output_tokens": None, "cache_read_input_tokens": True}):
            data = {"result": "hi"} if usage is None else {"result": "hi", "usage": usage}
            r = _to_result(data, 0, "")
            self.assertEqual((r.input_tokens, r.cached_tokens, r.output_tokens), (0, 0, 0), usage)


class EventTests(unittest.TestCase):
    def test_agent_done_events_carry_tokens(self):
        root = make_repo()

        def judge(cwd, prompt):
            return Result(text=json.dumps(PASS), cost_usd=0.5, turns=2, ok=True,
                          input_tokens=111, cached_tokens=2222, output_tokens=33)
        summary = Result(text=json.dumps({"summary": "Added subtract.", "decisions": []}), cost_usd=0.1, turns=1, ok=True,
                         input_tokens=7, cached_tokens=8, output_tokens=9)
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), judge]), Gates(), say=lambda *_: None,
                    summariser=FakeWorker([summary]))
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        done = [e for e in f.store.events(s.id) if e["event"] == "agent.done"]
        self.assertTrue(done)
        for e in done:
            for k in KEYS:
                self.assertIn(k, e)
        ev = next(e for e in done if e["role"] == "evaluator")
        self.assertEqual([ev[k] for k in KEYS], [111, 2222, 33])
        sm = next(e for e in done if e["role"] == "summariser")
        self.assertEqual([sm[k] for k in KEYS], [7, 8, 9])

    def test_job_sessions_carry_tokens(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            job = jobs.start_job(root, "exam", "t")
            r = Result(text="x", cost_usd=0.2, turns=1, ok=True, input_tokens=4, cached_tokens=5, output_tokens=6)
            jobs.run_session(job, FakeWorker([r]), root, "p", role="examiner", tools=[], max_turns=1)
            e = next(e for e in job.events() if e["event"] == "agent.done")
            self.assertEqual([e[k] for k in KEYS], [4, 5, 6])


class SumTests(unittest.TestCase):
    EVENTS = [
        {"event": "agent.done", "role": "builder", "cost_usd": 1.0, "input_tokens": 10, "cached_tokens": 100, "output_tokens": 5},
        {"event": "agent.done", "role": "builder", "cost_usd": 0.5, "input_tokens": 1, "cached_tokens": 2, "output_tokens": 3},
        {"event": "agent.done", "role": "planner", "cost_usd": 0.25},        # an old event: no token fields
        {"event": "run.merged"},
    ]

    def test_by_role(self):
        r = tokens.by_role(self.EVENTS)
        self.assertEqual(r["builder"], {"sessions": 2, "input": 11, "cached": 102, "output": 8, "cost_usd": 1.5})
        self.assertEqual(r["planner"], {"sessions": 1, "input": 0, "cached": 0, "output": 0, "cost_usd": 0.25})
        self.assertEqual(set(r), {"builder", "planner"})

    def test_total(self):
        t = tokens.total(self.EVENTS)
        self.assertEqual((t["sessions"], t["input"], t["cached"], t["output"], t["cost_usd"]), (3, 11, 102, 8, 1.75))
        self.assertEqual(tokens.total([])["sessions"], 0)

    def test_compact(self):
        self.assertEqual(tokens.compact(940), "940")
        self.assertEqual(tokens.compact(85_000), "85k")
        self.assertEqual(tokens.compact(1_234_567), "1.2M")


if __name__ == "__main__":
    unittest.main()
