"""A person's pause during a loop wait ends the loop within one chunk and is recorded on the run."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from weld import loop as loopmod
from weld import pause as pausemod
from weld.loop import Loop, loop_log, read_loop, stop_file
from weld.run import Pause
from weld.state import Feature, Store

CLOCK = 1_800_000_000.0
NOTE = pausemod.note_at(CLOCK)


class StubFactory:
    """A factory whose start hits a usage limit; resume must never be reached."""

    def __init__(self, root: Path, calls: list):
        self.root, self.calls = root, calls
        self.store = Store(root)
        self.paused = None
        self.last_run = None
        self.p = None

    def next_backlog_item(self):
        return "Add a thing"

    def tick_backlog(self, item):
        pass

    def start(self, brief):
        self.calls.append("start")
        state = self.store.new_run("p", brief)
        state.phase = "building"
        state.features = [Feature("f1", "a thing", ["it works"], status="building")]
        self.store.save(state)
        self.last_run = state
        self.paused = Pause("usage limit", error="usage limit reached, resets in 1 hour", kind="usage limit")
        return state

    def resume(self, state):
        self.calls.append("resume")
        self.last_run = state
        return state


class PauseLimitWaitTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.calls: list[str] = []
        self.made: list[StubFactory] = []
        self.slept: list[float] = []

    def tearDown(self):
        self.tmp.cleanup()

    def loop(self, sleep=None, **kw) -> Loop:
        def make_factory():
            f = StubFactory(self.root, self.calls)
            self.made.append(f)
            return f

        def pausing_sleep(s):
            self.slept.append(s)
            pausemod.request(self.root, CLOCK)
        opts = dict(sleep=sleep or pausing_sleep, now=lambda: CLOCK, awake=lambda pid: None,
                    run_tests=lambda p: (0, ""), say=lambda *_: None)
        return Loop(self.root, make_factory, **{**opts, **kw})

    def lines(self) -> list[str]:
        return [line[20:] for line in loop_log(self.root).read_text().splitlines()]

    def test_the_pause_ends_the_loop_and_is_recorded_on_the_run(self):
        self.assertEqual(self.loop().run(), 0)
        self.assertEqual(self.slept, [60])
        self.assertEqual(len(self.made), 1)
        self.assertEqual(self.calls, ["start"])
        data = read_loop(self.root)
        [state] = Store(self.root).list_runs()
        self.assertEqual((data["current_run"], data["current_item"]), (state.id, "Add a thing"))
        self.assertIsNone(data["waiting_until"])
        self.assertEqual(data["stopped"]["reason"], NOTE)
        self.assertRegex(NOTE, r"^paused by a person at \d\d:\d\d$")
        self.assertFalse(pausemod.pause_file(self.root).exists())
        self.assertFalse(stop_file(self.root).exists())
        self.assertEqual(state.phase, "building")
        self.assertEqual([(f.id, f.status) for f in state.features], [("f1", "building")])
        self.assertEqual(state.note, NOTE)
        paused = [e for e in Store(self.root).events(state.id) if e["event"] == "run.paused"]
        self.assertEqual([(e["by"], e["why"]) for e in paused], [("person", NOTE)])

    def test_the_next_loop_resumes_it_and_the_resume_is_its_own_event(self):
        self.loop().run()
        [state] = Store(self.root).list_runs()

        class Resumer(StubFactory):
            def resume(self, st):
                self.calls.append("resume")
                self.last_run = st
                st.phase, st.note = "merged", ""
                self.store.save(st)
                return st
        lp = Loop(self.root, lambda: Resumer(self.root, self.calls), max_rounds=1, sleep=self.slept.append,
                  now=lambda: CLOCK, awake=lambda pid: None, run_tests=lambda p: (0, ""), say=lambda *_: None)
        self.assertEqual(lp.run(), 0)
        self.assertIn(f"round 1: resuming run {state.id}", self.lines())
        resumed = [e for e in Store(self.root).events(state.id) if e["event"] == "run.resumed"]
        self.assertEqual([e["was"] for e in resumed], [NOTE])

    def test_a_run_that_cannot_be_loaded_does_not_crash_the_loop(self):
        def sleep(s):
            self.slept.append(s)
            store = Store(self.root)
            [state] = store.list_runs()
            (store.dir(state.id) / "state.json").unlink()
            pausemod.request(self.root, CLOCK)
        self.assertEqual(self.loop(sleep=sleep).run(), 0)
        self.assertEqual(read_loop(self.root)["stopped"]["reason"], NOTE)
        self.assertNotIn("crashed", loop_log(self.root).read_text())

    def test_the_chunk_comment_names_both_checks(self):
        line = next(l for l in Path(loopmod.__file__).read_text().splitlines() if l.startswith("CHUNK = 60"))
        self.assertIn("STOP and PAUSE", line)


if __name__ == "__main__":
    unittest.main()
