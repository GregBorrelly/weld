"""`weld pause`, the leftover PAUSE that start, resume, improve and run remove, and the pause lines of status."""
from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import weld.cli
from weld import pause as pausemod
from weld.cli import main
from weld.loop import stop_file, write_loop
from weld.pause import PausedByPerson
from weld.state import Feature, Store

from test_factory import APPROVE, PLAN, make_repo
from test_pause_engine import TWO, PausingWorker

CLOCK = 1_800_000_000.0
NOTE = pausemod.note_at(CLOCK)
LEFTOVER = "removed a leftover pause request (.weld/PAUSE)"


def cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(list(argv))
    return code, out.getvalue()


def building_run(store: Store, events: list[dict], note: str = ""):
    """A run in the building phase with two lanes and the given events in its log."""
    s = store.new_run("t", "two functions")
    s.phase, s.note = "building", note
    s.features = [Feature("f2", "subtract", ["works"], status="building"),
                  Feature("f3", "multiply", ["works"], status="evaluating")]
    store.save(s)
    for e in events:
        store.log(s, e.pop("event"), **e)
    return s


def builder_on(feature: str) -> dict:
    return {"event": "agent.start", "role": "builder", "feature": feature}


class PauseCommandTests(unittest.TestCase):
    def test_names_the_builder_of_the_loops_run_and_says_to_carry_on_with_start(self):
        root = make_repo()
        s = building_run(Store(root), [builder_on("f2")])
        write_loop(root, {"pid": 777, "rounds": 0, "current_run": s.id, "stopped": None})
        with mock.patch("weld.loop.pid_alive", return_value=True):
            code, out = cli("pause", str(root))
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), f"the run {s.id} will pause when the builder on f2 finishes; carry on with: weld start")
        self.assertRegex(pausemod.requested(root), r"^paused by a person at \d\d:\d\d$")

    def test_two_lanes_take_their_wording_from_pausing_text(self):
        root = make_repo()
        s = building_run(Store(root), [builder_on("f2"), {"event": "agent.start", "role": "evaluator", "feature": "f3"}])
        write_loop(root, {"pid": 777, "rounds": 0, "current_run": s.id, "stopped": None})
        with mock.patch("weld.loop.pid_alive", return_value=True):
            code, out = cli("pause", str(root))
        self.assertEqual(code, 0)
        self.assertIn(f"the run {s.id} will pause when the builder on f2 and the evaluator on f3 finishes; "
                      f"carry on with: weld start", out)

    def test_without_a_loop_the_newest_run_at_work_is_named_with_resume(self):
        root = make_repo()
        store = Store(root)
        building_run(store, [builder_on("f2"), {"event": "agent.done", "role": "builder", "feature": "f2"}])   # idle
        s = building_run(store, [{"event": "step.start", "name": "test command", "feature": "f2"}])
        with mock.patch("weld.loop.pid_alive", return_value=False):
            code, out = cli("pause", str(root))
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), f"the run {s.id} will pause when the test command on f2 finishes; "
                                      f"carry on with: weld resume {s.id}")

    def test_with_nothing_at_work_it_still_writes_the_request(self):
        root = make_repo()
        building_run(Store(root), [], note=NOTE)   # already paused: not at work
        with mock.patch("weld.loop.pid_alive", return_value=False):
            code, out = cli("pause", str(root))
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "no run is in progress; the loop will not start another round")
        self.assertTrue(pausemod.pause_file(root).exists())

    def test_stop_is_unchanged(self):
        root = make_repo()
        with mock.patch("weld.loop.pid_alive", return_value=False):
            code, out = cli("stop", str(root))
        self.assertEqual((code, out.strip()), (0, "no loop is running"))
        self.assertTrue(stop_file(root).read_text().startswith("requested by weld stop at "))
        self.assertFalse(pausemod.pause_file(root).exists())


class LeftoverPauseTests(unittest.TestCase):
    def test_start_removes_a_leftover_pause_once(self):
        root = make_repo()
        pausemod.request(root, CLOCK)
        with mock.patch("weld.loop.launch", return_value=4242):
            code, out = cli("start", str(root))
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines().count(LEFTOVER), 1)
        self.assertFalse(pausemod.pause_file(root).exists())
        with mock.patch("weld.loop.launch", return_value=4243):
            code, out = cli("start", str(root))
        self.assertNotIn(LEFTOVER, out)

    def test_start_with_a_live_loop_refuses_and_keeps_the_pause(self):
        root = make_repo()
        write_loop(root, {"pid": 777, "rounds": 0, "stopped": None})
        pausemod.request(root, CLOCK)
        with mock.patch("weld.loop.launch") as launch, mock.patch("weld.loop.pid_alive", return_value=True):
            code, out = cli("start", str(root))
        self.assertEqual(code, 3)
        self.assertNotIn(LEFTOVER, out)
        self.assertTrue(pausemod.pause_file(root).exists())
        launch.assert_not_called()

    def test_resume_removes_a_leftover_pause(self):
        root = make_repo()
        store = Store(root)
        s = store.new_run("t", "x")
        s.phase, s.note = "merged", ""
        store.save(s)
        for leftover in (True, False):
            if leftover:
                pausemod.request(root, CLOCK)
            code, out = cli("resume", s.id, str(root))
            self.assertEqual(code, 0)
            self.assertEqual(out.splitlines().count(LEFTOVER), 1 if leftover else 0)
            self.assertFalse(pausemod.pause_file(root).exists())

    def test_improve_removes_a_leftover_pause(self):
        root = make_repo()
        for leftover in (True, False):
            if leftover:
                pausemod.request(root, CLOCK)
            with mock.patch("weld.cli.loopmod.Loop") as Loop:
                Loop.return_value.run.return_value = 0
                code, out = cli("improve", str(root))
            self.assertEqual(code, 0)
            self.assertEqual(out.splitlines().count(LEFTOVER), 1 if leftover else 0)
            self.assertFalse(pausemod.pause_file(root).exists())

    def test_run_removes_a_leftover_pause(self):
        root = make_repo()
        script = Path(tempfile.mkdtemp()) / "script.json"
        script.write_text(json.dumps([PLAN, APPROVE, PLAN, APPROVE]))
        for leftover in (True, False):
            if leftover:
                pausemod.request(root, CLOCK)
            code, out = cli("run", str(root), "-b", "Add subtract", "--worker", "fake", "--script", str(script), "--dry-run")
            self.assertEqual(code, 0)
            self.assertEqual(out.splitlines().count(LEFTOVER), 1 if leftover else 0)
            self.assertFalse(pausemod.pause_file(root).exists())


class StubFactory:
    """Stands in for the Factory: start and resume come back paused by a person."""

    def __init__(self, root: Path, pause_on: str):
        self.p = mock.Mock(root=root)
        self.store = Store(root)
        self.pause_on, self.calls, self.paused = pause_on, [], None

    def _maybe_pause(self, method: str, state):
        self.calls.append(method)
        if method == self.pause_on:
            pausemod.request(self.p.root, CLOCK)   # as if a person asked during the session
            state.note = NOTE
            self.store.save(state)
            self.paused = PausedByPerson(NOTE)
        return state

    def start(self, brief):
        s = self.store.new_run("t", brief)
        s.phase = "building"
        self.store.save(s)
        return self._maybe_pause("start", s)

    def resume(self, state):
        return self._maybe_pause("resume", state)


class PausedRunTests(unittest.TestCase):
    def test_run_paused_in_start_does_not_resume(self):
        root = make_repo()
        f = StubFactory(root, "start")
        with mock.patch("weld.cli._factory", return_value=f):
            code, out = cli("run", str(root), "-b", "x")
        s = f.store.list_runs()[-1]
        self.assertEqual(code, 2)
        self.assertEqual(f.calls, ["start"])
        self.assertIn(f"run {s.id}: building ({NOTE}); carry on with: weld resume {s.id}", out)
        self.assertFalse(pausemod.pause_file(root).exists())

    def test_run_paused_in_resume_says_how_to_carry_on(self):
        root = make_repo()
        f = StubFactory(root, "resume")
        with mock.patch("weld.cli._factory", return_value=f):
            code, out = cli("run", str(root), "-b", "x")
        s = f.store.list_runs()[-1]
        self.assertEqual(code, 2)
        self.assertEqual(f.calls, ["start", "resume"])
        self.assertIn(f"{NOTE}); carry on with: weld resume {s.id}", out)
        self.assertNotIn("Report:", out)
        self.assertFalse(pausemod.pause_file(root).exists())

    def test_resume_paused_again_resumes_once(self):
        root = make_repo()
        f = StubFactory(root, "resume")
        s = f.store.new_run("t", "x")
        s.phase = "building"
        f.store.save(s)
        with mock.patch("weld.cli._factory", return_value=f):
            code, out = cli("resume", s.id, str(root))
        self.assertEqual(code, 2)
        self.assertEqual(f.calls, ["resume"])
        self.assertEqual(out.strip(), f"run {s.id}: building ({NOTE}); carry on with: weld resume {s.id}")
        self.assertFalse(pausemod.pause_file(root).exists())

    def test_a_real_run_paused_during_a_build_then_resumed(self):
        """End to end with a scripted worker: run pauses after the builder, resume carries on to the merge."""
        root = make_repo()
        w = PausingWorker(root, TWO, ("builder", "f1"))
        with mock.patch("weld.cli.Worker", lambda **kw: w):
            code, out = cli("run", str(root), "-b", "Add two functions")
        s = Store(root).list_runs()[-1]
        self.assertEqual(code, 2)
        self.assertRegex(out, rf"run {s.id}: building \(paused by a person at \d\d:\d\d\); carry on with: weld resume {s.id}")
        self.assertFalse(pausemod.pause_file(root).exists())
        self.assertEqual(w.count("evaluator"), 0)
        with mock.patch("weld.cli.Worker", lambda **kw: w):
            code, out = cli("resume", s.id, str(root), "--gate", "")
        self.assertEqual(Store(root).load(s.id).phase, "merged", out)
        self.assertEqual(code, 0)
        self.assertEqual(w.count("builder", "f1"), 1, "the finished build is not run again")


class StatusPauseTests(unittest.TestCase):
    def status(self, root: Path) -> str:
        with mock.patch("weld.loop.pid_alive", return_value=False):
            code, out = cli("status", str(root))
        self.assertEqual(code, 0)
        return out

    def test_pausing_while_the_builder_is_at_work(self):
        root = make_repo()
        store = Store(root)
        s = building_run(store, [builder_on("f2"), {"event": "agent.activity", "role": "builder", "feature": "f2",
                                                     "text": "editing app.py"}])
        before = self.status(root)
        self.assertNotIn("pausing:", before)
        pausemod.request(root, CLOCK)
        lines = self.status(root).splitlines()
        i = next(n for n, l in enumerate(lines) if l.startswith(s.id))
        self.assertEqual(lines[i + 1], "    pausing: waiting for the builder on f2 to finish")

    def test_paused_by_a_person(self):
        root = make_repo()
        store = Store(root)
        other = building_run(store, [builder_on("f2")])
        s = building_run(store, [builder_on("f2"), {"event": "agent.done", "role": "builder", "feature": "f2"}], note=NOTE)
        lines = self.status(root).splitlines()
        i = next(n for n, l in enumerate(lines) if l.startswith(s.id))
        self.assertEqual(lines[i + 1], f"    paused ({NOTE[len('paused '):]})")
        self.assertRegex(lines[i + 1], r"^    paused \(by a person at \d\d:\d\d\)$")
        j = next(n for n, l in enumerate(lines) if l.startswith(other.id))
        self.assertFalse(lines[j + 1].startswith("    pause"), "a run at work without a request keeps its activity line")


class DocsTests(unittest.TestCase):
    def test_help_and_usage_name_pause(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["--help"])
        self.assertIn("pause", out.getvalue())
        line = next(l for l in weld.cli.__doc__.splitlines() if l.strip().startswith("weld pause [path]"))
        rest = " ".join(weld.cli.__doc__.split(line, 1)[1].split("\n", 2)[:2])
        self.assertIn("session in flight finishes", line + rest)
        self.assertIn("weld resume RUN-ID", line + rest)

    def test_readme_explains_pause(self):
        readme = (Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text()
        loop = readme.split("## The self-improvement loop")[1].split("## Testing the judge")[0]
        self.assertIn("weld pause .", loop)
        for part in ("safe point", "paused by a person at HH:MM", "weld resume RUN-ID", "`PAUSE`", "leftover"):
            self.assertIn(part, loop)
        self.assertTrue(re.search(r"weld stop.{0,40}finish", loop, re.S))


if __name__ == "__main__":
    unittest.main()
