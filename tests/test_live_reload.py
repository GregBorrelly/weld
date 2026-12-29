"""f1: weld.live Reloader: in-place reload of line/watch, trial before restart, rollback on error."""
from __future__ import annotations

import importlib
import os
import shutil
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from weld.live import Reloader, fingerprint

FILES = {"__init__.py": "", "line.py": "VALUE = 1\n",
         "watch.py": "from . import line\nVALUE = line.VALUE * 10\n", "cli.py": "from . import watch\n"}


class ReloaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.pkg = f"livepkg_{uuid.uuid4().hex}"
        self.dir = Path(tempfile.mkdtemp())
        self.pdir = self.dir / self.pkg
        self.pdir.mkdir()
        self._bytecode = sys.dont_write_bytecode
        self._path = list(sys.path)
        sys.path.insert(0, str(self.dir))
        for name, text in FILES.items():
            (self.pdir / name).write_text(text)
        sys.dont_write_bytecode = True
        importlib.invalidate_caches()
        importlib.import_module(self.pkg + ".cli")
        self.r = Reloader(self.pkg, self.pdir)

    def tearDown(self) -> None:
        sys.dont_write_bytecode = self._bytecode
        sys.path[:] = self._path
        for k in [k for k in sys.modules if k.startswith(self.pkg)]:
            del sys.modules[k]
        shutil.rmtree(self.dir, ignore_errors=True)

    def edit(self, name: str, text: str) -> None:
        """Write a file and push its mtime 2 s past the previous one so the change is always seen."""
        p = self.pdir / name
        old = p.stat().st_mtime if p.exists() else time.time()
        p.write_text(text)
        os.utime(p, (old + 2, old + 2))

    def watch(self):
        return sys.modules[self.pkg + ".watch"]

    def test_fingerprint_lists_top_level_py_only(self) -> None:
        (self.pdir / "sub").mkdir()
        (self.pdir / "sub" / "x.py").write_text("")
        self.assertEqual(set(fingerprint(self.pdir)), set(FILES))

    def test_no_edit_is_same(self) -> None:
        self.assertEqual(self.r.check(now=100.0), "same")

    def test_line_edit_reloads_in_place(self) -> None:
        self.edit("line.py", "VALUE = 2\n")
        self.assertEqual(self.r.check(now=100.0), "reloaded")
        self.assertEqual(self.watch().VALUE, 20)
        self.assertIs(sys.modules[self.pkg + ".cli"].watch, self.watch())

    def test_at_most_once_a_second(self) -> None:
        self.assertEqual(self.r.check(now=100.0), "same")
        self.edit("watch.py", "from . import line\nVALUE = 7\n")
        self.assertEqual(self.r.check(now=100.5), "same")
        self.assertEqual(self.watch().VALUE, 10)
        self.assertEqual(self.r.check(now=101.0), "reloaded")

    def test_syntax_error_rolls_back(self) -> None:
        self.edit("watch.py", "VALUE = (\n")
        self.assertEqual(self.r.check(now=100.0), "broken")
        self.assertEqual(self.watch().VALUE, 10)
        self.assertEqual(self.r.check(now=101.0), "same")
        self.edit("watch.py", "from . import line\nVALUE = 7\n")
        self.assertEqual(self.r.check(now=102.0), "reloaded")
        self.assertEqual(self.watch().VALUE, 7)

    def test_runtime_error_rolls_back(self) -> None:
        self.edit("watch.py", 'VALUE = 99\nraise RuntimeError("x")\n')
        self.assertEqual(self.r.check(now=100.0), "broken")
        self.assertEqual(self.watch().VALUE, 10)

    def test_cli_edit_restarts(self) -> None:
        self.edit("cli.py", "from . import watch\nX = 1\n")
        self.assertEqual(self.r.check(now=100.0), "restart")

    def test_broken_cli_is_broken(self) -> None:
        self.edit("cli.py", "import nope_not_a_module_xyz\n")
        self.assertEqual(self.r.check(now=100.0), "broken")

    def test_pending_restart_is_never_lost(self) -> None:
        self.edit("cli.py", "from . import watch\nX = 1\n")
        self.edit("watch.py", "VALUE = (\n")
        self.assertEqual(self.r.check(now=100.0), "broken")
        self.edit("watch.py", "from . import line\nVALUE = 3\n")
        self.assertEqual(self.r.check(now=101.0), "restart")

    def test_new_file_restarts(self) -> None:
        self.edit("other.py", "Y = 1\n")
        self.assertEqual(self.r.check(now=100.0), "restart")


if __name__ == "__main__":
    unittest.main()
