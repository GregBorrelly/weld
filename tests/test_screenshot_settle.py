"""scripts/screenshot.py waits for the page to settle before keeping each picture.

The first `weld design` run photographed a concept mid fade-in. These tests pin the settle loop (pure, no
sleeping) and the script around it, with a fake Chrome whose pictures depend on the page time it is given.
Never a real browser, server or designer.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "screenshot.py"
PAGE = "<!doctype html><html><body><h1>concept</h1></body></html>"

# A fake Chrome whose PNG bytes depend on its --virtual-time-budget: different for every budget below
# STUB_SETTLE_MS (a page still fading in), identical from there on. Without STUB_SETTLE_MS it never settles.
SETTLING_CHROME = """#!{python}
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["STUB_RECORD"], "a") as f:
    f.write(json.dumps(argv) + "\\n")
budget = next(int(a.split("=", 1)[1]) for a in argv if a.startswith("--virtual-time-budget="))
settle_ms = os.environ.get("STUB_SETTLE_MS")
body = b"settled" if settle_ms and budget >= int(settle_ms) else ("frame-%d" % budget).encode()
for a in argv:
    if a.startswith("--screenshot="):
        with open(a.split("=", 1)[1], "wb") as f:
            f.write(b"\\x89PNG\\r\\n\\x1a\\n" + body)
if "--dump-dom" in argv:
    print("<html><body>drawn</body></html>")
"""


def load():
    spec = importlib.util.spec_from_file_location("screenshot_settle_script", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def budget(call: list[str]) -> int:
    return next(int(a.split("=", 1)[1]) for a in call if a.startswith("--virtual-time-budget="))


class SettleTests(unittest.TestCase):
    """settle(take): the pure loop, with `take` returning made-up pictures."""

    def setUp(self):
        self.mod = load()

    def test_limit_is_five_seconds(self):
        self.assertEqual(self.mod.SETTLE_LIMIT_S, 5)

    def test_a_fade_in_is_kept_once_two_captures_match(self):
        frames = iter([b"fading-1", b"fading-2", b"done", b"done", b"never-asked"])
        times = []

        def take(t):
            times.append(t)
            return next(frames)

        self.assertEqual(self.mod.settle(take), (b"done", True))
        self.assertEqual(len(times), 4)

    def test_a_page_that_never_settles_keeps_its_last_picture_within_five_seconds(self):
        times = []

        def take(t):
            times.append(t)
            return f"frame at {t}".encode()

        picture, settled = self.mod.settle(take)
        self.assertFalse(settled)
        self.assertEqual(picture, f"frame at {times[-1]}".encode())
        self.assertGreaterEqual(len(times), 2, "a single fixed wait is not enough")
        self.assertTrue(all(t <= 5 for t in times), times)
        self.assertEqual(times[-1], 5, "it goes all the way to the limit before giving up")

    def test_page_times_strictly_increase(self):
        times = []
        self.mod.settle(lambda t: times.append(t) or str(t).encode())
        self.assertTrue(all(a < b for a, b in zip(times, times[1:])), times)
        self.assertGreater(times[0], 0)

    def test_matching_only_counts_for_consecutive_captures(self):
        frames = iter([b"a", b"b", b"a", b"c", b"c"])
        self.assertEqual(self.mod.settle(lambda t: next(frames)), (b"c", True))

    def test_limit_and_step_are_parameters(self):
        times = []
        picture, settled = self.mod.settle(lambda t: times.append(t) or str(t).encode(), limit_s=2, step_s=0.25)
        self.assertFalse(settled)
        self.assertEqual(times, [1.0, 1.25, 1.5, 1.75, 2.0])


class SettleScriptTests(unittest.TestCase):
    """`python3 scripts/screenshot.py OUT` in page mode with a fake Chrome that fades in or animates forever."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="factory-settle-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out, self.record = self.tmp / "out", self.tmp / "calls.jsonl"
        self.page = self.tmp / "concept" / "index.html"
        self.page.parent.mkdir()
        self.page.write_text(PAGE)
        self.chrome = self.tmp / "fake-chrome"
        self.chrome.write_text(SETTLING_CHROME.format(python=sys.executable))
        self.chrome.chmod(0o755)
        self.shots = load().SHOTS

    def script(self, **extra: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "WELD_CHROME": str(self.chrome), "WELD_SCREENSHOT_PAGE": str(self.page),
               "STUB_RECORD": str(self.record), **extra}
        if "STUB_SETTLE_MS" not in extra:
            env.pop("STUB_SETTLE_MS", None)
        return subprocess.run([sys.executable, str(SCRIPT), str(self.out)], cwd=self.tmp, env=env,
                              capture_output=True, text=True, timeout=120)

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def test_a_fading_page_is_kept_once_it_has_settled(self):
        r = self.script(STUB_SETTLE_MS="2500")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), sorted(self.shots), "no temporary PNGs left")
        for name in self.shots:
            self.assertEqual((self.out / name).read_bytes(), b"\x89PNG\r\n\x1a\nsettled", name)
        calls = self.calls()
        url = self.page.resolve().as_uri()
        self.assertTrue(all(c[-1] == url and any(a.startswith("--screenshot=") for a in c) for c in calls), calls)
        self.assertGreaterEqual(len(calls), 2 * len(self.shots))
        self.assertNotIn("did not settle", r.stdout)
        # captures before 2.5s differ, so each picture needed the 2.5s and 3s captures to match
        self.assertTrue(all(budget(c) <= 3000 for c in calls), [budget(c) for c in calls])
        self.assertIn("wrote ", r.stdout)

    def test_a_page_that_animates_forever_is_kept_and_named(self):
        r = self.script()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), sorted(self.shots), "no temporary PNGs left")
        calls = self.calls()
        self.assertTrue(all(budget(c) <= 5000 for c in calls), [budget(c) for c in calls])
        self.assertEqual(max(budget(c) for c in calls), 5000)
        for name in self.shots:
            self.assertIn(f"{name} did not settle within 5s; kept the last picture", r.stdout)
            self.assertEqual((self.out / name).read_bytes(), b"\x89PNG\r\n\x1a\nframe-5000", name)


class DashboardCaptureTests(unittest.TestCase):
    """Dashboard mode's pictures also settle, while its DOM checks keep their fixed budget and URLs."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="factory-settle-dash-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.record = self.tmp / "calls.jsonl"
        self.chrome = self.tmp / "fake-chrome"
        self.chrome.write_text(SETTLING_CHROME.format(python=sys.executable))
        self.chrome.chmod(0o755)
        for key, value in (("STUB_RECORD", str(self.record)), ("STUB_SETTLE_MS", "2000")):
            old = os.environ.get(key)
            os.environ[key] = value
            self.addCleanup(lambda k=key, o=old: os.environ.pop(k, None) if o is None else os.environ.update({k: o}))
        self.mod = load()

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def test_dashboard_pictures_go_through_settle_with_the_still_urls(self):
        out = self.tmp / "out"
        out.mkdir()
        url, phone = "http://127.0.0.1:1/?still", "http://127.0.0.1:1/?still&w=390"
        self.mod._capture(str(self.chrome), url, out, phone)
        self.assertEqual(sorted(p.name for p in out.iterdir()), sorted(self.mod.SHOTS))
        for name in self.mod.SHOTS:
            self.assertEqual((out / name).read_bytes(), b"\x89PNG\r\n\x1a\nsettled", name)
        calls = self.calls()
        self.assertGreaterEqual(len(calls), 2 * len(self.mod.SHOTS))
        for c in calls:
            shot = next(a for a in c if a.startswith("--screenshot="))
            want = phone if "phone-" in shot else url
            self.assertEqual(c[-1], want, c)

    def test_dom_checks_keep_their_fixed_budget(self):
        self.mod.render_problems = lambda dom: []     # the stub's page is not the fixture's dashboard
        self.mod._check_rendered(str(self.chrome), "http://127.0.0.1:1/?still")
        self.mod.phone_url(str(self.chrome), "http://127.0.0.1:1/")
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("--dump-dom" in c and budget(c) == 4000 for c in calls), calls)
        self.assertTrue(all(re.search(r"\?still", c[-1]) for c in calls), calls)


if __name__ == "__main__":
    unittest.main()
