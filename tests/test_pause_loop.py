"""The loop and a person's pause: it ends at once, keeps the run for `weld start`, and status says so."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from weld import pause as pausemod
from weld.loop import Loop, loop_log, pause_line, read_loop, status_text, stop_file, write_loop
from weld.pause import PausedByPerson
from weld.run import Pause
from weld.state import Feature, RunState, Store

CLOCK = 1_800_000_000.0
NOTE = pausemod.note_at(CLOCK)


class StubFactory:
    """A factory whose start and resume follow a script shared by every factory the loop makes."""

    def __init__(self, root: Path, script: list, calls: list):
        self.root, self.script, self.calls = root, script, calls
        self.store = Store(root)
        self.paused = None
        self.last_run = None
        self.p = None
        self.ticked: list[str] = []

    def next_backlog_item(self):
        return "Add a thing"

    def tick_backlog(self, item):
        self.ticked.append(item)

    def start(self, brief):
        self.calls.append("start")
        state = self.store.new_run("p", brief)
        state.phase = "building"
        state.features = [Feature("f1", "a thing", ["it works"], status="building")]
        self.store.save(state)
        self.last_run = state
        return self.script.pop(0)(self, state)

    def resume(self, state):
        self.calls.append("resume")
        self.last_run = state
        return self.script.pop(0)(self, state)


def keep_building(f, state):
    """The run goes on, still building."""
    return state


def person_pause(f, state):
    """A person asks for a pause during the session; the engine stops at the safe point after it."""
    pausemod.request(f.root, CLOCK)
    state.note = NOTE
    f.store.save(state)
    f.store.log(state, "run.paused", why=NOTE, by="person")
    f.paused = PausedByPerson(NOTE)
    return state


def raise_person_pause(f, state):
    """The same pause, but it escapes the engine as an exception."""
    pausemod.request(f.root, CLOCK)
    raise PausedByPerson(NOTE)


def transient_pause(f, state):
    """A transient error the loop waits out."""
    f.paused = Pause("rate limited", error="rate limit", kind="rate limit")
    return state


def merge(f, state):
    state.phase, state.note = "merged", ""
    f.store.save(state)
    return state


class LoopPauseTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.calls: list[str] = []
        self.made: list[StubFactory] = []
        self.slept: list[float] = []

    def tearDown(self):
        self.tmp.cleanup()

    def loop(self, script: list, **kw) -> Loop:
        def make_factory():
            f = StubFactory(self.root, script, self.calls)
            self.made.append(f)
            return f
        opts = dict(sleep=self.slept.append, now=lambda: CLOCK, awake=lambda pid: None,
                    run_tests=lambda p: (0, ""), say=lambda *_: None)
        return Loop(self.root, make_factory, **{**opts, **kw})

    def lines(self) -> list[str]:
        return [line[20:] for line in loop_log(self.root).read_text().splitlines()]

    def only_run(self) -> RunState:
        [state] = Store(self.root).list_runs()
        return state

    def assert_paused_loop(self, data: dict, rounds: int = 0, misses: int = 0) -> None:
        self.assertIsNone(data["pid"])
        self.assertEqual(data["rounds"], rounds)
        self.assertEqual(data["misses"], misses)
        self.assertEqual(data["stopped"]["reason"], NOTE)
        self.assertRegex(data["stopped"]["reason"], r"^paused by a person at \d\d:\d\d$")
        self.assertFalse(stop_file(self.root).exists())
        self.assertFalse(pausemod.pause_file(self.root).exists())
        self.assertIn(f"loop paused: {NOTE}; carry on with: weld start", self.lines())

    def test_a_paused_factory_ends_the_loop_and_keeps_the_run(self):
        lp = self.loop([person_pause])
        self.assertEqual(lp.run(), 0)
        data = read_loop(self.root)
        state = self.only_run()
        self.assertEqual(data["current_run"], state.id)
        self.assertEqual(data["current_item"], "Add a thing")
        self.assert_paused_loop(data)
        self.assertEqual(self.calls, ["start"])   # a paused run is not resumed in the same round
        self.assertFalse(any("crashed" in l or "not merged" in l for l in self.lines()))

    def test_a_pause_raised_out_of_resume_is_the_same_pause(self):
        lp = self.loop([keep_building, raise_person_pause])
        self.assertEqual(lp.run(), 0)
        data = read_loop(self.root)
        self.assertEqual(data["current_run"], self.only_run().id)
        self.assertEqual(data["current_item"], "Add a thing")
        self.assert_paused_loop(data)
        self.assertEqual(self.calls, ["start", "resume"])
        self.assertNotIn("crashed", loop_log(self.root).read_text())

    def test_a_resumed_run_that_pauses_keeps_its_item_and_misses(self):
        state = Store(self.root).new_run("p", "Old item")
        state.phase = "building"
        Store(self.root).save(state)
        write_loop(self.root, {"pid": None, "current_run": state.id, "current_item": "Old item", "misses": 2})
        lp = self.loop([person_pause])
        self.assertEqual(lp.run(), 0)
        data = read_loop(self.root)
        self.assertEqual((data["current_run"], data["current_item"]), (state.id, "Old item"))
        self.assert_paused_loop(data)

    def test_a_pause_during_a_wait_ends_the_loop_after_that_chunk(self):
        def sleep(s):
            self.slept.append(s)
            pausemod.request(self.root, CLOCK)
        lp = self.loop([transient_pause], sleep=sleep)
        self.assertEqual(lp.run(), 0)
        self.assertEqual(self.slept, [60])
        self.assertEqual(len(self.made), 1)        # no fresh factory after the wait
        self.assertEqual(self.calls, ["start"])    # and no resume
        data = read_loop(self.root)
        self.assertEqual(data["current_run"], self.only_run().id)
        self.assertIsNone(data["waiting_until"])
        self.assert_paused_loop(data)

    def test_a_pause_before_the_first_round_starts_nothing(self):
        pausemod.request(self.root, CLOCK)
        lp = self.loop([])
        self.assertEqual(lp.run(), 0)
        self.assertEqual(self.made, [])
        self.assert_paused_loop(read_loop(self.root))

    def test_a_pause_after_a_merged_round_ends_the_loop(self):
        def run_tests(p):
            pausemod.request(self.root, CLOCK)
            return 0, ""
        lp = self.loop([merge, merge, merge], max_rounds=3, run_tests=run_tests)
        self.assertEqual(lp.run(), 0)
        data = read_loop(self.root)
        self.assertIsNone(data["current_run"])
        self.assert_paused_loop(data, rounds=1)
        self.assertEqual(self.calls, ["start"])   # round 2 never started
        self.assertIn(f"round 1 merged: {self.only_run().id}", self.lines())

    def test_the_next_loop_resumes_the_same_run_and_merges(self):
        self.assertEqual(self.loop([person_pause]).run(), 0)
        rid = self.only_run().id
        self.calls.clear()
        lp = self.loop([merge], max_rounds=1)
        self.assertEqual(lp.run(), 0)
        self.assertIn(f"round 1: resuming run {rid}", self.lines())
        self.assertIn(f"round 1 merged: {rid}", self.lines())
        self.assertEqual(self.calls, ["resume"])
        self.assertEqual(self.only_run().phase, "merged")
        resumed = [e for e in Store(self.root).events(rid) if e["event"] == "run.resumed"]
        self.assertEqual([(e["by"], e["was"]) for e in resumed], [("loop", NOTE)])
        self.assertEqual(self.made[-1].ticked, ["Add a thing"])

    def test_a_transient_pause_is_still_waited_out(self):
        lp = self.loop([transient_pause, merge], max_rounds=1)
        self.assertEqual(lp.run(), 0)
        self.assertEqual(self.slept, [60])
        self.assertEqual(self.only_run().phase, "merged")


class PauseLineTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def run_with(self, events: list[dict], phase: str = "building", note: str = "") -> RunState:
        state = self.store.new_run("p", "do a thing")
        state.phase, state.note = phase, note
        state.features = [Feature("f2", "two", ["a"], status="building"), Feature("f3", "three", ["b"], status="evaluating")]
        self.store.save(state)
        for e in events:
            self.store.log(state, e.pop("event"), **e)
        return state

    def test_a_person_note_reads_paused(self):
        state = self.run_with([], note="paused by a person at 10:42")
        self.assertEqual(pause_line(self.root, state, []), "paused (by a person at 10:42)")

    def test_one_lane_in_flight(self):
        pausemod.request(self.root)
        state = self.run_with([{"event": "agent.start", "role": "builder", "feature": "f2"}])
        self.assertEqual(pause_line(self.root, state, self.store.events(state.id)),
                         "pausing: waiting for the builder on f2 to finish")

    def test_two_lanes_in_flight(self):
        pausemod.request(self.root)
        state = self.run_with([{"event": "agent.start", "role": "builder", "feature": "f2"},
                               {"event": "agent.start", "role": "evaluator", "feature": "f3"}])
        events = self.store.events(state.id)
        self.assertEqual(pause_line(self.root, state, events),
                         pausemod.pausing_text([("builder", "f2"), ("evaluator", "f3")]))
        self.assertEqual(pause_line(self.root, state, events),
                         "pausing: waiting for the builder on f2 and the evaluator on f3 to finish")

    def test_no_request_or_a_finished_run_gives_none(self):
        events = [{"event": "agent.start", "role": "builder", "feature": "f2"}]
        state = self.run_with([dict(e) for e in events])
        self.assertIsNone(pause_line(self.root, state, events))
        pausemod.request(self.root)
        merged = self.run_with([dict(e) for e in events], phase="merged")
        self.assertIsNone(pause_line(self.root, merged, events))


class StatusTextPauseTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_running_loop_with_a_pending_pause_says_what_it_waits_for(self):
        state = self.store.new_run("p", "do a thing")
        state.phase = "building"
        self.store.save(state)
        self.store.log(state, "agent.start", role="builder", feature="f2")
        write_loop(self.root, {"pid": 42, "rounds": 0, "current_run": state.id})
        self.assertEqual(status_text(self.root, CLOCK, alive=lambda p: True), f"loop: running (pid 42), round 1, run {state.id}")
        pausemod.request(self.root)
        line = status_text(self.root, CLOCK, alive=lambda p: True)
        self.assertTrue(line.endswith(", pausing: waiting for the builder on f2 to finish"), line)

    def test_a_running_loop_without_a_run_waits_for_the_current_step(self):
        write_loop(self.root, {"pid": 42, "rounds": 2, "current_run": None})
        pausemod.request(self.root)
        self.assertEqual(status_text(self.root, CLOCK, alive=lambda p: True),
                         "loop: running (pid 42), round 3, run -, pausing: waiting for the current step to finish")

    def test_a_loop_ended_by_a_pause(self):
        write_loop(self.root, {"pid": None, "stopped": {"reason": "paused by a person at 10:42", "at": CLOCK, "rounds": 4}})
        self.assertEqual(status_text(self.root, CLOCK, alive=lambda p: False),
                         "loop: paused (by a person at 10:42) after round 4; carry on with: weld start")


if __name__ == "__main__":
    unittest.main()
