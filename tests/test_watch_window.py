"""The dashboard's usage-window data: `window_panel` wording from hand-made status dicts, and `snapshot()['window']`."""
from __future__ import annotations

import dataclasses
import shutil
import tempfile
import unittest
from pathlib import Path

from weld import pool
from weld.project import Project
from weld.state import Store, format_duration
from weld.watch import snapshot, window_panel

from test_factory import make_repo

NOW = 1_800_000_000.0
KEYS = {"fraction", "over", "label", "used", "allowed", "left", "kept", "resets", "holding", "holding_text",
        "basis", "note"}


def st(**kw) -> dict:
    d = {"used": 4_200_000, "capacity": 10_000_000, "allowed": 6_000_000, "fraction": 0.42, "left": 1_800_000,
         "resets_at": NOW + 7800, "window_start": NOW - 10_200, "measured": False, "hit_at": None, "share": 0.6,
         "level": 0}
    d.update(kw)
    return d


def base(**kw) -> Project:
    root = make_repo()
    p = Project.load(root)
    shutil.rmtree(root, True)
    return dataclasses.replace(p, planners=3, area_planners=2, plan_ahead=True, parallel_builders=30, **kw)


class Panel(unittest.TestCase):
    def test_keys_and_label(self):
        p = window_panel(st(), base(), NOW)
        self.assertEqual(set(p), KEYS)
        self.assertEqual(p["label"], "42% of the factory's share used")
        self.assertTrue(p["left"].startswith("about "))
        self.assertTrue(p["left"].endswith(" left before the factory pauses"))
        self.assertFalse(p["over"])

    def test_over(self):
        p = window_panel(st(fraction=1.1, used=6_600_000, left=0, level=4), base(), NOW)
        self.assertTrue(p["over"])
        self.assertEqual(p["left"], "the factory's share is used up: it waits for the reset")
        self.assertEqual(p["label"], "110% of the factory's share used")

    def test_resets(self):
        p = window_panel(st(resets_at=NOW + 7800), base(), NOW)
        self.assertRegex(p["resets"], r"^resets at \d\d:\d\d, in ")
        self.assertTrue(p["resets"].endswith(format_duration(7800)))
        none = window_panel(st(resets_at=None), base(), NOW)
        self.assertEqual(none["resets"], "no window open: one starts with the next session")

    def test_kept(self):
        self.assertEqual(window_panel(st(share=0.6), base(), NOW)["kept"],
                         "40% of each window is left for you (an estimate)")

    def test_holding(self):
        p = window_panel(st(level=0), base(), NOW)
        self.assertEqual((p["holding"], p["holding_text"]), ([], "holding back nothing"))
        p = window_panel(st(level=3, fraction=0.95), base(), NOW)
        self.assertEqual(p["holding_text"], "holding back: one plan at a time instead of 3; area planning off; "
                                            "plan-ahead off; 2 lanes instead of 30")
        self.assertEqual(len(p["holding"]), 4)

    def test_holding_skips_steps_the_base_does_not_change(self):
        b = dataclasses.replace(base(), planners=1, area_planners=0, plan_ahead=False, parallel_builders=2)
        self.assertEqual(window_panel(st(level=3), b, NOW)["holding_text"], "holding back nothing")

    def test_no_base_holds_nothing(self):
        self.assertEqual(window_panel(st(level=3), None, NOW)["holding_text"], "holding back nothing")

    def test_basis(self):
        self.assertEqual(window_panel(st(), base(), NOW)["basis"],
                         "window size is a starting guess until a limit is hit")
        p = window_panel(st(measured=True, hit_at=NOW - 3600), base(), NOW)
        self.assertTrue(p["basis"].startswith("window size measured at the limit hit on "))

    def test_note(self):
        note = window_panel(st(), base(), NOW)["note"]
        self.assertIn("factory's own tokens only", note)
        self.assertIn("your own use of the plan fills the same window", note)

    def test_no_dollar_sign(self):
        for s in (st(), st(fraction=1.1, level=4, measured=True, hit_at=NOW - 60), st(resets_at=None, level=3)):
            for k, v in window_panel(s, base(), NOW).items():
                self.assertNotIn("$", str(v), k)


class Snapshot(unittest.TestCase):
    def test_empty_folder(self):
        d = Path(tempfile.mkdtemp(prefix="factory-test-"))
        self.addCleanup(shutil.rmtree, d, True)
        w = snapshot(d, now=NOW)["window"]
        self.assertEqual(set(w), KEYS)
        self.assertEqual(w["used"], "0")
        self.assertEqual(w["holding_text"], "holding back nothing")

    def test_project_without_runs(self):
        root = make_repo()
        self.addCleanup(shutil.rmtree, root, True)
        snap = snapshot(root, now=NOW)
        self.assertEqual(set(snap["window"]), KEYS)
        self.assertEqual(snap["window"]["resets"], "no window open: one starts with the next session")

    def test_with_usage(self):
        root = make_repo()
        self.addCleanup(shutil.rmtree, root, True)
        store = Store(root)
        s = store.new_run("t", "add things")
        store.log(s, "agent.done", role="builder", cost_usd=0.5, turns=1, input_tokens=1_000_000,
                  cached_tokens=0, output_tokens=500_000)
        store.save(s)
        snap = snapshot(root)
        w = snap["window"]
        self.assertEqual(set(w), KEYS)
        self.assertGreater(w["fraction"], 0)
        self.assertNotEqual(w["used"], "0")
        self.assertTrue(w["resets"].startswith("resets at "))
        self.assertIn("$", snap["spend"]["label"])
        self.assertEqual(snap["spend"]["limit"], 1.0)
        self.assertEqual(pool.status([], NOW, 0.6)["used"], 0)


if __name__ == "__main__":
    unittest.main()
