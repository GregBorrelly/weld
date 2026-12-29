"""Keep `weld watch` current: notice when the factory's own source changed and say how to pick it up.

`fingerprint` and `Reloader` decide; they never exit or exec. The caller acts on the answer."""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

SAME, RELOADED, RESTART, BROKEN = "same", "reloaded", "restart", "broken"


def fingerprint(package_dir: Path) -> dict[str, tuple[int, int]]:
    """{file name: (mtime_ns, size)} for every *.py directly in package_dir, to spot edits by stat alone."""
    out: dict[str, tuple[int, int]] = {}
    for p in Path(package_dir).glob("*.py"):
        try:
            st = p.stat()
        except OSError:
            continue
        out[p.name] = (st.st_mtime_ns, st.st_size)
    return out


class Reloader:
    """Compares the package's files to the last good state and reloads in place or vouches for a restart."""

    def __init__(self, package: str, package_dir: Path,
                 reloadable: tuple[str, ...] = ("line", "watch")) -> None:
        self.package = package
        self.package_dir = Path(package_dir)
        self.reloadable = reloadable
        self._good = self._tried = fingerprint(self.package_dir)
        self._last = float("-inf")

    def check(self, now: float | None = None) -> str:
        """Look at the disk at most once a second and return SAME, RELOADED, RESTART or BROKEN."""
        now = time.monotonic() if now is None else now
        if now - self._last < 1.0:
            return SAME
        self._last = now
        cur = fingerprint(self.package_dir)
        if cur == self._tried:
            return SAME
        self._tried = cur
        # Measured against the last good state, so a pending change is never lost behind a later fix.
        changed = {n for n in cur.keys() | self._good.keys() if cur.get(n) != self._good.get(n)}
        if not changed:
            return SAME
        if all(n in {m + ".py" for m in self.reloadable} for n in changed):
            return self._reload(cur)
        return self._trial(cur)

    def _reload(self, cur: dict[str, tuple[int, int]]) -> str:
        """Re-import the reloadable modules in order; on any error put their old contents back."""
        names = [f"{self.package}.{m}" for m in self.reloadable]
        saved = {n: dict(sys.modules[n].__dict__) for n in names if n in sys.modules}
        try:
            for n in names:
                if n in sys.modules:
                    importlib.reload(sys.modules[n])
                elif n == names[-1]:
                    importlib.import_module(n)
        except BaseException:
            for n, d in saved.items():
                sys.modules[n].__dict__.clear()
                sys.modules[n].__dict__.update(d)
            return BROKEN
        self._good = cur
        return RELOADED

    def _trial(self, cur: dict[str, tuple[int, int]]) -> str:
        """Check in a fresh interpreter that the new code imports; only then is a restart safe."""
        try:
            r = subprocess.run([sys.executable, "-c", f"import {self.package}.cli"],
                               cwd=self.package_dir.parent, env=os.environ | {"PYTHONDONTWRITEBYTECODE": "1"},
                               capture_output=True, timeout=60)
        except (subprocess.TimeoutExpired, OSError):
            return BROKEN
        if r.returncode != 0:
            return BROKEN
        self._good = cur
        return RESTART


def follow(server, root: Path, reloader, stop: threading.Event, interval: float = 1.0) -> None:
    """Check the code until `stop` is set: swap the server's handler after a reload, ask it to stop for a restart.

    socketserver reads RequestHandlerClass on every request, so the next request already runs the new code."""
    while not stop.is_set():
        try:
            answer = reloader.check()
            if answer == RELOADED:
                handler = sys.modules["weld.watch"].Handler
                server.RequestHandlerClass = type("BoundHandler", (handler,), {"root": Path(root)})
            elif answer == RESTART:
                server.restart = True
                server.shutdown()
                return
        except Exception:
            pass   # a failed check must never end the watcher
        stop.wait(interval)
