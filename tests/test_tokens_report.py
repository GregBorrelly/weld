"""Tokens in `weld report` and `weld tokens`, driven by hand-written event logs (no worker, no f7 needed)."""
from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from weld import tokens
from weld.cli import main
from weld.report import report
from weld.state import Store


def done(role: str, i: int, c: int, o: int, cost: float = 0.5) -> dict:
    return dict(role=role, ok=True, turns=2, cost_usd=cost, input_tokens=i, cached_tokens=c, output_tokens=o)


def make_run(store: Store, events: list[tuple[str, dict]]):
    state = store.new_run("p", "brief")
    for name, data in events:
        store.log(state, name, **data)
    return state


def cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(list(argv))
    return code, out.getvalue()


A_EVENTS = [("run.reductions", dict(map=False, slices=False, trust=False, without=["map", "slices", "trust"])),
            ("agent.done", done("builder", 1000, 5000, 200)), ("agent.done", done("evaluator", 500, 1000, 100)),
            ("spec.sliced", dict(feature="f1", role="builder", sliced=False, why="off for this run"))]
B_EVENTS = [("run.reductions", dict(map=True, slices=True, trust=True, without=[])),
            ("agent.done", done("builder", 500, 5000, 100)), ("agent.done", done("evaluator", 250, 1000, 100)),
            ("spec.sliced", dict(feature="f1", role="builder", sliced=True, why="")),
            ("spec.sliced", dict(feature="f2", role="builder", sliced=True, why="")),
            ("spec.sliced", dict(feature="f3", role="evaluator", sliced=False, why="feature has no spec"))]


class ReportTests(unittest.TestCase):
    def test_tokens_line_and_section(self):
        with TemporaryDirectory() as d:
            store = Store(Path(d))
            state = make_run(store, A_EVENTS)
            lines = report(store, state).splitlines()
            cost = next(i for i, l in enumerate(lines) if l.startswith("Cost: "))
            self.assertEqual(lines[cost + 1], "Tokens: 1500 in, 6000 cached, 300 out")
            text = "\n".join(lines)
            self.assertLess(text.index("## Agent runs"), text.index("## Tokens"))
            self.assertIn("| Role | Sessions | Input | Cached | Output | Cost |", text)
            self.assertIn("| builder | 1 | 1000 | 5000 | 200 | $0.50 |", text)
            self.assertIn("| Total | 2 | 1500 | 6000 | 300 | $1.00 |", text)

    def test_old_run_says_it_predates_recording(self):
        with TemporaryDirectory() as d:
            store = Store(Path(d))
            state = make_run(store, [("agent.done", dict(role="builder", ok=True, turns=1, cost_usd=0.1))])
            text = report(store, state)
            self.assertIn("Tokens: 0 in, 0 cached, 0 out", text)
            self.assertIn("No token counts recorded (this run predates token recording).", text)
            self.assertNotIn("| Role |", text)


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        store = Store(self.root)
        self.a = make_run(store, A_EVENTS).id
        self.b = make_run(store, B_EVENTS).id
        self.c = make_run(store, [("agent.done", done("builder", 10, 0, 0))]).id

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_run(self):
        code, out = cli("tokens", self.a, str(self.root))
        self.assertEqual(code, 0)
        self.assertIn("| builder | 1 | 1000 | 5000 | 200 |", out)
        self.assertIn("| Total | 2 | 1500 | 6000 | 300 |", out)
        self.assertIn("reductions: map off, slices off, trust off", out)
        self.assertIn("spec sliced for 0 of 1 sessions; fell back: f1 (off for this run)", out)

    def test_two_runs_side_by_side_with_percent_change(self):
        code, out = cli("tokens", self.a, self.b, str(self.root))
        self.assertEqual(code, 0)
        self.assertIn("| builder | 1000 | 500 | -50% | 5000 | 5000 | +0% | 200 | 100 | -50% | 6200 | 5600 | -10% |", out)
        self.assertIn("| Total | 1500 | 750 | -50% | 6000 | 6000 | +0% | 300 | 200 | -33% | 7800 | 6950 | -11% |", out)
        self.assertIn("reductions: map on, slices on, trust on", out)
        self.assertIn("spec sliced for 2 of 3 sessions; fell back: f3 (feature has no spec)", out)

    def test_reductions_not_recorded(self):
        code, out = cli("tokens", self.c, str(self.root))
        self.assertEqual(code, 0)
        self.assertIn("reductions: not recorded", out)

    def test_unknown_run(self):
        code, out = cli("tokens", "nope", self.a, str(self.root))
        self.assertEqual(code, 1)
        self.assertIn("no run nope in", out)
        self.assertIn("see weld status", out)
        code, out = cli("tokens", self.a, "nope", str(self.root))
        self.assertEqual(code, 1)

    def test_percent_from_zero(self):
        self.assertEqual(tokens._pct(0, 0), "0%")
        self.assertEqual(tokens._pct(0, 5), "n/a")


if __name__ == "__main__":
    unittest.main()
