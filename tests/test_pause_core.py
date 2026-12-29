"""The pause groundwork: the PAUSE file, PausedByPerson, in_flight and pausing_text."""
from __future__ import annotations

import ast
import tempfile
import time
import unittest
from pathlib import Path

from weld import pause
from weld.state import Feature


def ev(event: str, **fields) -> dict:
    return {"event": event, **fields}


class PauseFileTests(unittest.TestCase):
    def test_request_requested_clear(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(pause.pause_file(root), root / ".weld" / "PAUSE")
            self.assertFalse((root / ".weld").exists())
            self.assertIsNone(pause.requested(root))
            t = 1_700_000_000.0
            note = pause.request(root, now=t)
            want = "paused by a person at " + time.strftime("%H:%M", time.localtime(t))
            self.assertEqual(note, want)
            self.assertTrue(pause.pause_file(root).exists())
            self.assertEqual(pause.requested(root), want)
            self.assertTrue(pause.clear(root))
            self.assertIsNone(pause.requested(root))
            self.assertFalse(pause.clear(root))

    def test_note_at(self):
        t = 1_700_003_600.0
        self.assertEqual(pause.note_at(t), "paused by a person at " + time.strftime("%H:%M", time.localtime(t)))

    def test_empty_file_still_counts(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".weld").mkdir()
            pause.pause_file(root).touch()
            self.assertEqual(pause.requested(root), "paused by a person")
            self.assertEqual(pause.NOTE_PREFIX, "paused by a person")


class PausedByPersonTests(unittest.TestCase):
    def test_carries_note(self):
        e = pause.PausedByPerson("paused by a person at 10:05")
        self.assertEqual(e.note, "paused by a person at 10:05")
        self.assertEqual(str(e), "paused by a person at 10:05")

    def test_not_a_pause_or_stop(self):
        from weld import run
        self.assertFalse(issubclass(pause.PausedByPerson, run.Pause))
        self.assertFalse(issubclass(pause.PausedByPerson, run.Stop))

    def test_is_person_note(self):
        self.assertTrue(pause.is_person_note("paused by a person at 10:05"))
        self.assertFalse(pause.is_person_note("paused: usage limit until 14:00"))
        self.assertFalse(pause.is_person_note(""))
        self.assertFalse(pause.is_person_note(None))

    def test_imports_only_stdlib_and_state(self):
        tree = ast.parse(Path(pause.__file__).read_text())
        names = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names.append(("." * node.level) + (node.module or ""))
        factory_imports = [n for n in names if n.startswith(("weld", "."))]
        self.assertEqual(factory_imports, ["weld.state"])


class InFlightTests(unittest.TestCase):
    def test_one_lane(self):
        events = [ev("agent.start", role="builder", feature="f2")]
        self.assertEqual(pause.in_flight(events), [("builder", "f2")])
        events.append(ev("agent.done", role="builder", feature="f2"))
        self.assertEqual(pause.in_flight(events), [])

    def test_two_lanes(self):
        events = [ev("agent.start", role="builder", feature="f2"),
                  ev("agent.start", role="builder", feature="f3"),
                  ev("agent.done", role="builder", feature="f2"),
                  ev("agent.start", role="evaluator", feature="f2")]
        self.assertEqual(pause.in_flight(events), [("builder", "f3"), ("evaluator", "f2")])

    def test_open_step(self):
        events = [ev("step.start", name="test command", feature="f2")]
        self.assertEqual(pause.in_flight(events), [("test command", "f2")])
        events.append(ev("step.done", name="test command", feature="f2", outcome="ok"))
        self.assertEqual(pause.in_flight(events), [])

    def test_no_feature_on_event_takes_the_one_active_feature(self):
        events = [ev("agent.start", role="builder")]
        objects = [Feature("f1", "one", [], status="passed"), Feature("f2", "two", [], status="building")]
        dicts = [{"id": "f1", "status": "passed"}, {"id": "f2", "status": "building"}]
        self.assertEqual(pause.in_flight(events, objects), [("builder", "f2")])
        self.assertEqual(pause.in_flight(events, dicts), [("builder", "f2")])

    def test_no_feature_stays_blank_when_not_exactly_one_active(self):
        events = [ev("agent.start", role="builder")]
        none_active = [Feature("f1", "one", [], status="passed"), Feature("f2", "two", [], status="pending")]
        two_active = [{"id": "f1", "status": "building"}, {"id": "f2", "status": "evaluating"}]
        self.assertEqual(pause.in_flight(events, none_active), [("builder", "")])
        self.assertEqual(pause.in_flight(events, two_active), [("builder", "")])
        self.assertEqual(pause.in_flight(events), [("builder", "")])

    def test_retried_session(self):
        events = [ev("agent.start", role="builder", feature="f2"),
                  ev("step.start", name="retry wait", feature="f2"),
                  ev("agent.done", role="builder", feature="f2", outcome="transient"),
                  ev("step.done", name="retry wait", feature="f2"),
                  ev("agent.start", role="builder", feature="f2")]
        self.assertEqual(pause.in_flight(events), [("builder", "f2")])

    def test_open_retry_wait_inside_a_session_is_not_listed(self):
        events = [ev("agent.start", role="builder", feature="f2"),
                  ev("step.start", name="retry wait", feature="f2")]
        self.assertEqual(pause.in_flight(events), [("builder", "f2")])

    def test_other_and_malformed_events_are_ignored(self):
        events = [{"role": "builder"}, ev("run.start"), ev("agent.activity", role="builder", feature="f2"),
                  ev("agent.start", role="builder", feature="f2")]
        self.assertEqual(pause.in_flight(events), [("builder", "f2")])


class PausingTextTests(unittest.TestCase):
    def test_wording(self):
        self.assertEqual(pause.pausing_text([("builder", "f2")]),
                         "pausing: waiting for the builder on f2 to finish")
        self.assertEqual(pause.pausing_text([("builder", "f2"), ("evaluator", "f3")]),
                         "pausing: waiting for the builder on f2 and the evaluator on f3 to finish")
        self.assertEqual(pause.pausing_text([("test command", "f2")]),
                         "pausing: waiting for the test command on f2 to finish")
        self.assertEqual(pause.pausing_text([("builder", "")]),
                         "pausing: waiting for the builder to finish")
        self.assertEqual(pause.pausing_text([("builder", "f1"), ("builder", "f2"), ("evaluator", "f3")]),
                         "pausing: waiting for the builder on f1, the builder on f2 and the evaluator on f3 to finish")
        self.assertEqual(pause.pausing_text([]), "pausing: waiting for the current step to finish")


if __name__ == "__main__":
    unittest.main()
