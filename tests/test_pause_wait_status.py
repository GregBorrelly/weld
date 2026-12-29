"""Status and `weld pause` say 'pausing' during a wait: the loop looks again within a minute."""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from weld import pause as pausemod
from weld.cli import main
from weld.loop import pause_line, status_text, waiting_pausing_text, write_loop
from weld.state import Feature, Store

from test_factory import make_repo

SENTENCE = "pausing: the loop stops waiting out the usage limit within a minute"
LIMIT_NOTE = "paused: the builder hit the plan's usage limit, retrying at 15:00"


def cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(list(argv))
    return code, out.getvalue()


def waiting_repo(note: str = LIMIT_NOTE):
    """A repo with a building run and a loop waiting out a usage limit on it."""
    root = make_repo()
    store = Store(root)
    s = store.new_run("t", "two functions")
    s.phase, s.note = "building", note
    s.features = [Feature("f2", "subtract", ["works"], status="building")]
    store.save(s)
    write_loop(root, {"pid": 777, "rounds": 0, "current_run": s.id, "stopped": None,
                      "waiting_until": 1_800_003_600.0, "waiting_kind": "usage limit"})
    return root, s


class SentenceTests(unittest.TestCase):
    def test_names_the_wait_kind(self):
        self.assertEqual(waiting_pausing_text("usage limit"), SENTENCE)

    def test_falls_back_to_pause(self):
        self.assertEqual(waiting_pausing_text(None), "pausing: the loop stops waiting out the pause within a minute")


class StatusTextTests(unittest.TestCase):
    def test_pending_pause_during_a_wait_is_not_about_the_current_step(self):
        root, _ = waiting_repo()
        pausemod.request(root)
        text = status_text(root, 1_800_000_000.0, alive=lambda pid: True)
        self.assertIn(SENTENCE, text)
        self.assertNotIn("current step", text)

    def test_no_pause_request_shows_the_wait_only(self):
        root, _ = waiting_repo()
        text = status_text(root, 1_800_000_000.0, alive=lambda pid: True)
        self.assertIn("waiting until", text)
        self.assertNotIn("pausing", text)


class PauseLineTests(unittest.TestCase):
    def test_waiting_kind_gives_the_waiting_sentence(self):
        root, s = waiting_repo()
        pausemod.request(root)
        self.assertEqual(pause_line(root, s, [], waiting_kind="usage limit"), SENTENCE)

    def test_without_waiting_kind_the_old_answer_stays(self):
        root, s = waiting_repo()
        pausemod.request(root)
        self.assertIsNone(pause_line(root, s, []))

    def test_a_person_note_still_wins(self):
        root, s = waiting_repo(note=pausemod.note_at(1_800_000_000.0))
        pausemod.request(root)
        self.assertTrue(pause_line(root, s, [], waiting_kind="usage limit").startswith("paused ("))


class CommandTests(unittest.TestCase):
    def test_status_prints_pausing_under_the_waiting_run(self):
        root, s = waiting_repo()
        pausemod.request(root)
        with mock.patch("weld.loop.pid_alive", return_value=True):
            code, out = cli("status", str(root))
        self.assertEqual(code, 0)
        lines = out.splitlines()
        i = next(n for n, line in enumerate(lines) if line.startswith(s.id))
        self.assertIn("pausing", lines[i + 1])

    def test_pause_names_the_run_and_says_to_carry_on(self):
        root, s = waiting_repo()
        with mock.patch("weld.loop.pid_alive", return_value=True):
            code, out = cli("pause", str(root))
        self.assertEqual(code, 0)
        self.assertIn("within a minute", out)
        self.assertIn("usage limit", out)
        self.assertIn(s.id, out)
        self.assertIn("weld start", out)


if __name__ == "__main__":
    unittest.main()
