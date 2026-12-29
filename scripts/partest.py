"""Run the unit tests in several processes at once: same tests, same pass or fail, a fraction of the time.

    python3 scripts/partest.py [start_dir]

The tests are found the way `python3 -m unittest discover -s tests` finds them, split by test class into one
group per processor (largest classes first), and each group runs in its own `python3 -m unittest`. Exit code 0
only when every group passes; the output of any group that fails is printed in full.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def classes(suite, out: dict[str, int]) -> None:
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            classes(t, out)
        else:
            name = f"{type(t).__module__}.{type(t).__qualname__}"
            out[name] = out.get(name, 0) + 1


def main() -> int:
    start = Path(sys.argv[1] if len(sys.argv) > 1 else "tests")
    sys.path.insert(0, os.getcwd())               # as `python3 -m unittest` has it: the project is importable
    found: dict[str, int] = {}
    classes(unittest.defaultTestLoader.discover(str(start)), found)
    if not found or any(n.startswith("unittest.loader.") for n in found):   # nothing found or a file failed to import
        return subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(start), "-q"]).returncode
    n = max(1, min(len(found), int(os.environ.get("PARTEST_JOBS") or os.cpu_count() or 4)))
    groups: list[list[str]] = [[] for _ in range(n)]
    sizes = [0] * n
    for name, count in sorted(found.items(), key=lambda kv: -kv[1]):
        i = sizes.index(min(sizes))
        groups[i].append(name)
        sizes[i] += count
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [str(start.resolve()), os.getcwd(), os.environ.get("PYTHONPATH", "")])))
    t0 = time.monotonic()

    def run(group: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "unittest", "-q", *group], env=env, capture_output=True, text=True)

    with ThreadPoolExecutor(n) as pool:
        results = list(pool.map(run, groups))
    bad = [r for r in results if r.returncode != 0]
    for r in bad:
        sys.stderr.write(r.stdout + r.stderr)
    total = sum(found.values())
    print(f"{'FAILED' if bad else 'OK'}: {total} tests in {len(found)} classes, {n} processes, {time.monotonic() - t0:.1f}s", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
