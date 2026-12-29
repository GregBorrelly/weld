"""weld watch follows the code: handler swap after a reload, re-exec on the same port after a restart."""
from __future__ import annotations

import io
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from weld import cli, live, watch


class FakeReloader:
    """check() returns the listed answers (an Exception instance is raised), then 'same' forever."""

    def __init__(self, answers):
        self.answers = list(answers)

    def check(self):
        if not self.answers:
            return "same"
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


def wait_for(cond, timeout):
    """Poll `cond` until it is true or `timeout` seconds pass."""
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class FollowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="factory-live-cli-")).resolve()
        self.server = watch.make_server(self.tmp, 0)
        self.original = self.server.RequestHandlerClass
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.stop = threading.Event()

    def tearDown(self):
        self.stop.set()
        if self.thread.is_alive():
            self.server.shutdown()
        self.thread.join(5)
        self.server.server_close()

    def follow(self, answers):
        t = threading.Thread(target=live.follow, args=(self.server, self.tmp, FakeReloader(answers), self.stop, 0.01),
                             daemon=True)
        t.start()
        return t

    def test_reloaded_swaps_the_handler(self):
        self.follow(["reloaded"])
        self.assertTrue(wait_for(lambda: self.server.RequestHandlerClass is not self.original, 2))
        cls = self.server.RequestHandlerClass
        self.assertTrue(issubclass(cls, sys.modules["weld.watch"].Handler))
        self.assertEqual(cls.root, self.tmp)
        with urllib.request.urlopen(f"http://127.0.0.1:{self.server.server_address[1]}/", timeout=5) as r:
            self.assertEqual(r.status, 200)

    def test_restart_stops_the_server(self):
        self.follow(["restart"])
        self.assertTrue(wait_for(lambda: not self.thread.is_alive(), 5))
        self.assertIs(self.server.restart, True)

    def test_a_raising_check_does_not_stop_follow(self):
        self.follow([RuntimeError("boom"), "reloaded"])
        self.assertTrue(wait_for(lambda: self.server.RequestHandlerClass is not self.original, 2))


class FakeServer:
    server_address = ("127.0.0.1", 4242)

    def __init__(self, interrupt=False):
        self.calls = []
        self.interrupt = interrupt

    def serve_forever(self):
        if self.interrupt:
            raise KeyboardInterrupt
        self.restart = True

    def server_close(self):
        self.calls.append("close")


class CmdWatchTest(unittest.TestCase):
    def run_watch(self, fake):
        tmp = Path(tempfile.mkdtemp(prefix="factory-live-cmd-")).resolve()
        out = io.StringIO()
        execve = mock.Mock(side_effect=lambda *a: fake.calls.append("execve"))
        with mock.patch("weld.watch.make_server", return_value=fake), \
                mock.patch("weld.cli.os.execve", execve), redirect_stdout(out):
            code = cli.main(["watch", str(tmp), "--port", "0"])
        return tmp, code, out.getvalue(), execve

    def test_restart_reexecs_on_the_bound_port(self):
        fake = FakeServer()
        tmp, _, out, execve = self.run_watch(fake)
        execve.assert_called_once()
        exe, argv, env = execve.call_args[0]
        self.assertEqual(exe, sys.executable)
        self.assertEqual(argv, [sys.executable, "-m", "weld", "watch", str(tmp), "--port", "4242"])
        self.assertTrue(env["PYTHONPATH"].startswith(str(Path(live.__file__).parent.parent)))
        self.assertEqual(fake.calls, ["close", "execve"])
        self.assertIn("restarting on port 4242", out)

    def test_ctrl_c_returns_zero_without_exec(self):
        fake = FakeServer(interrupt=True)
        _, code, _, execve = self.run_watch(fake)
        self.assertEqual(code, 0)
        execve.assert_not_called()
        self.assertEqual(fake.calls, ["close"])


if __name__ == "__main__":
    unittest.main()
