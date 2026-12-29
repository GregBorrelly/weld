"""autoexam.after_merge is called by the loop, `weld run` and `weld resume` only when a run merged."""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from weld import cli
from weld.loop import Loop
from weld.state import Store

from test_pause_loop import StubFactory, keep_building, merge


class LoopWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_loop(self, script: list):
        calls: list[str] = []
        lp = Loop(self.root, lambda: StubFactory(self.root, script, calls), max_rounds=1, sleep=lambda s: None,
                  now=lambda: 1_800_000_000.0, awake=lambda pid: None, run_tests=lambda p: (0, ""), say=lambda *_: None)
        with mock.patch("weld.autoexam.after_merge") as am:
            lp.run()
        return am

    def test_a_merging_round_calls_it_once_with_the_run_id(self):
        am = self.run_loop([merge])
        [state] = Store(self.root).list_runs()
        self.assertEqual(am.call_count, 1)
        self.assertEqual(am.call_args.args[:2], (self.root, state.id))

    def test_a_round_that_does_not_merge_does_not_call_it(self):
        am = self.run_loop([keep_building, keep_building])
        am.assert_not_called()


class FakeFactory:
    def __init__(self, phase: str, root: Path):
        self.phase, self.paused = phase, None
        self.p = SimpleNamespace(root=root)
        self.store = SimpleNamespace(load=lambda rid: SimpleNamespace(id=rid, phase=phase, note=""),
                                     log=lambda *a, **k: None)

    def start(self, brief):
        return SimpleNamespace(id="RID", phase="building", note="")

    def resume(self, state):
        return SimpleNamespace(id=state.id, phase=self.phase, note="")


class CliWiringTests(unittest.TestCase):
    def call(self, fn, phase: str, args: SimpleNamespace):
        root = Path("/tmp/somewhere")
        with mock.patch.object(cli, "_project", return_value=SimpleNamespace(root=root)), \
                mock.patch.object(cli, "_clear_leftover_pause"), \
                mock.patch.object(cli, "_factory", return_value=FakeFactory(phase, root)), \
                mock.patch("weld.autoexam.after_merge") as am, \
                contextlib.redirect_stdout(io.StringIO()):
            code = fn(args)
        return code, am, root

    def test_run_calls_it_when_merged(self):
        code, am, root = self.call(cli.cmd_run, "merged", SimpleNamespace(path=".", brief="b", dry_run=False))
        self.assertEqual(code, 0)
        am.assert_called_once_with(root, "RID")

    def test_run_does_not_call_it_otherwise(self):
        for phase in ("failed", "stopped", "awaiting-merge"):
            with self.subTest(phase):
                code, am, _ = self.call(cli.cmd_run, phase, SimpleNamespace(path=".", brief="b", dry_run=False))
                self.assertEqual(code, 2)
                am.assert_not_called()

    def test_resume_calls_it_when_merged(self):
        code, am, root = self.call(cli.cmd_resume, "merged", SimpleNamespace(path=".", run_id="R1"))
        self.assertEqual(code, 0)
        am.assert_called_once_with(root, "R1")

    def test_resume_does_not_call_it_otherwise(self):
        for phase in ("failed", "stopped", "awaiting-merge"):
            with self.subTest(phase):
                code, am, _ = self.call(cli.cmd_resume, phase, SimpleNamespace(path=".", run_id="R1"))
                self.assertEqual(code, 2)
                am.assert_not_called()


if __name__ == "__main__":
    unittest.main()
