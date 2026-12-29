"""The dashboard shows a person's pending pause and a run paused by a person."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from weld import pause
from weld.state import Feature, Store
from weld.watch import (attention, focus_run, now_playing, snapshot, station, status_line)

NOW = 1_800_000_000.0
NOTE = "paused by a person at 14:05"


def run(**kw) -> dict:
    """A hand-built run entry, building feature f2 with the builder at work."""
    r = {"id": "r1", "title": "Pause at once", "phase": "building", "note": "", "created": NOW - 600,
         "features": [{"id": "f1", "status": "passed"}, {"id": "f2", "status": "building"}],
         "active": {"role": "builder", "since": NOW - 60}, "activity": "builder: editing weld/watch.py",
         "activity_t": NOW - 30, "in_flight": [["builder", "f2"]]}
    r.update(kw)
    return r


class PendingPauseTests(unittest.TestCase):
    def test_status_says_what_the_pause_waits_for(self):
        self.assertEqual(status_line([run()], NOW, 0, None, pause=NOTE),
                         {"state": "paused", "text": "Pausing: waiting for the builder on f2 to finish"})

    def test_status_names_every_lane(self):
        r = run(in_flight=[["builder", "f2"], ["evaluator", "f3"]])
        text = status_line([r], NOW, 0, None, pause=NOTE)["text"]
        self.assertEqual(text, "Pausing: waiting for the builder on f2 and the evaluator on f3 to finish")
        expected = pause.pausing_text([("builder", "f2"), ("evaluator", "f3")])
        self.assertEqual(text, expected[0].upper() + expected[1:])

    def test_status_without_anything_in_flight(self):
        r = run()
        del r["in_flight"]
        self.assertEqual(status_line([r], NOW, 0, None, pause=NOTE)["text"],
                         "Pausing: waiting for the current step to finish")

    def test_now_playing_carries_the_pausing_sentence(self):
        p = now_playing(run(), NOW, pause=NOTE)
        self.assertEqual(p["sentence"], "Pausing: waiting for the builder on f2 to finish")
        self.assertEqual((p["id"], p["title"]), ("r1", "Pause at once"))

    def test_now_playing_explains_the_wait_with_nothing_active(self):
        p = now_playing(run(active=None, activity=""), NOW, pause=NOTE)
        self.assertIsNotNone(p)
        self.assertEqual(p["sentence"], "Pausing: waiting for the builder on f2 to finish")
        self.assertEqual((p["id"], p["title"]), ("r1", "Pause at once"))

    def test_without_a_pause_nothing_changes(self):
        r = run()
        self.assertEqual(status_line([r], NOW, 0, None, pause=None), status_line([r], NOW, 0, None))
        self.assertEqual(status_line([r], NOW, 0, None)["text"], "Running: round 1, building feature 2 of 2, 10 minutes in")
        self.assertEqual(now_playing(r, NOW, pause=None), now_playing(r, NOW))
        self.assertEqual(now_playing(r, NOW)["sentence"], "The builder is editing weld/watch.py")
        self.assertIsNone(now_playing(run(active=None, activity=""), NOW))

    def test_a_pause_with_no_running_run_keeps_the_existing_wording(self):
        self.assertEqual(status_line([], NOW, 0, None, pause=NOTE), {"state": "idle", "text": "Idle"})
        waiting = run(phase="awaiting-merge")
        self.assertEqual(status_line([waiting], NOW, 0, None, pause=NOTE),
                         status_line([waiting], NOW, 0, None))
        stopped = {"running": False, "stopped": {"reason": "STOP file"}}
        self.assertEqual(status_line([run(phase="merged")], NOW, 0, None, loop=stopped, pause=NOTE),
                         {"state": "stopped", "text": "Loop stopped: STOP file"})


class PausedByPersonTests(unittest.TestCase):
    def test_status_reads_the_person_note(self):
        r = run(note=NOTE)
        self.assertEqual(status_line([r], NOW, 0, None), {"state": "paused", "text": "Paused by a person at 14:05"})
        self.assertEqual(status_line([r], NOW, 0, None, pause=NOTE),
                         {"state": "paused", "text": "Paused by a person at 14:05"})
        self.assertIsNone(now_playing(r, NOW))
        self.assertIsNone(now_playing(r, NOW, pause=NOTE))

    def test_needs_you_lists_it_as_paused(self):
        items = attention([run(note=NOTE)], NOW, 0, None)
        self.assertIn({"kind": "paused", "text": '"Pause at once" paused by a person at 14:05', "run": "r1"}, items)

    def test_it_keeps_its_station_and_the_focus(self):
        events = [{"t": NOW - 60, "event": "agent.start", "role": "builder", "feature": "f2"},
                  {"t": NOW - 10, "event": "agent.done", "role": "builder", "feature": "f2"}]
        self.assertEqual(station("building", NOTE, events), station("building", "", events))
        r = run(note=NOTE)
        self.assertIs(focus_run([run(id="old", phase="merged", created=NOW - 9000), r]), r)

    def test_other_wording_is_unchanged(self):
        usage = run(note="paused: usage limit; resume with: weld resume r1")
        self.assertEqual(status_line([usage], NOW, 0, None)["text"], "Paused: usage limit")
        gate = run(phase="awaiting-spec")
        self.assertEqual(status_line([gate], NOW, 0, None)["text"],
                         'Waiting for you: the plan of "Pause at once" needs a yes')
        loop = {"running": False, "stopped": {"reason": "STOP file"}}
        self.assertEqual(status_line([], NOW, 0, None, loop=loop)["text"], "Loop stopped: STOP file")


class SnapshotTests(unittest.TestCase):
    def make_run(self, root: Path) -> None:
        store = Store(root)
        state = store.new_run("demo", "Pause at once")
        state.phase = "building"
        state.features = [Feature("f1", "One", [], status="passed"), Feature("f2", "Two", [], status="building")]
        store.save(state)
        store.log(state, "agent.start", role="builder", feature="f2")

    def test_snapshot_says_pausing_while_the_request_is_pending(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.make_run(root)
            note = pause.request(root, now=NOW)
            snap = snapshot(root)
            json.dumps(snap)
        self.assertEqual(snap["pause_requested"], note)
        self.assertEqual(note, "paused by a person at " + time.strftime("%H:%M", time.localtime(NOW)))
        self.assertEqual(snap["runs"][0]["in_flight"], [["builder", "f2"]])
        self.assertTrue(snap["status"]["text"].startswith("Pausing: waiting for the builder on f2"))
        self.assertEqual(snap["status"]["state"], "paused")
        self.assertEqual(snap["now"]["sentence"], snap["status"]["text"])

    def test_snapshot_without_a_request(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.make_run(root)
            snap = snapshot(root)
            json.dumps(snap)
        self.assertIsNone(snap["pause_requested"])
        self.assertTrue(snap["status"]["text"].startswith("Running: "))

    def test_empty_snapshot_has_the_key(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(snapshot(Path(d))["pause_requested"])


if __name__ == "__main__":
    unittest.main()
