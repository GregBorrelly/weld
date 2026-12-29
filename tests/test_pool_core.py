"""Tests for weld/pool.py (windows, capacity, levels, narrowing, the usage log) and `[agents] pool_share`."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from weld import pool
from weld.pool import DEFAULT_WINDOW_TOKENS as D, HISTORY_SECONDS, WINDOW_SECONDS as W, Record
from weld.project import Project, write_template

H = 3600
NOW = 1_800_000_000.0
M = 1_000_000


def rec(ago_h: float, w: int, hit: bool = False) -> Record:
    return Record(NOW - ago_h * H, w, hit)


class WeightTest(unittest.TestCase):
    def test_weight(self):
        self.assertEqual(pool.weight({"input_tokens": 1000, "output_tokens": 200, "cached_tokens": 5000}), 1700)

    def test_bad_fields_are_zero(self):
        self.assertEqual(pool.weight({}), 0)
        self.assertEqual(pool.weight({"input_tokens": "x", "output_tokens": None, "cached_tokens": [1]}), 0)


class StatusTest(unittest.TestCase):
    def test_empty(self):
        st = pool.status([], NOW, 0.6)
        self.assertEqual(st["used"], 0)
        self.assertIsNone(st["resets_at"])
        self.assertEqual(st["capacity"], D)
        self.assertFalse(st["measured"])
        self.assertEqual(st["level"], 0)

    def test_current_window(self):
        recs = [rec(1, 100), rec(0.5, 200)]
        st = pool.status(recs, NOW, 0.6)
        self.assertEqual(st["used"], 300)
        self.assertEqual(st["resets_at"], recs[0].t + W)
        self.assertEqual(st["allowed"], int(D * 0.6))

    def test_windows_split(self):
        ws = pool.windows([rec(0, 1), rec(11, 2), rec(10, 3)])
        self.assertEqual([len(w[2]) for w in ws], [2, 1])
        self.assertEqual(ws[0][1], ws[0][0] + W)

    def test_completed_window_raises_capacity(self):
        st = pool.status([rec(20, 14 * M)], NOW, 0.6)
        self.assertEqual(st["capacity"], 14 * M)
        self.assertEqual(st["used"], 0)
        self.assertIsNone(st["resets_at"])

    def test_current_window_does_not_count_for_capacity(self):
        st = pool.status([rec(1, 12 * M)], NOW, 0.6)
        self.assertEqual(st["capacity"], D)
        self.assertGreater(st["fraction"], 1)
        self.assertEqual(st["level"], 4)
        later = pool.status([rec(1, 12 * M)], NOW + W, 0.6)
        self.assertEqual(later["capacity"], 12 * M)

    def test_hit_sets_capacity_and_later_hit_replaces(self):
        st = pool.status([rec(30, 6 * M, True)], NOW, 0.6)
        self.assertEqual((st["capacity"], st["measured"]), (6 * M, True))
        self.assertEqual(st["hit_at"], NOW - 30 * H)
        st = pool.status([rec(30, 6 * M, True), rec(10, 4 * M, True)], NOW, 0.6)
        self.assertEqual(st["capacity"], 4 * M)

    def test_hit_counts_only_up_to_itself(self):
        st = pool.status([rec(2, 3 * M), rec(1, 0, True), rec(0.5, 5 * M)], NOW, 0.6)
        self.assertEqual(st["capacity"], 3 * M)           # the 5M after the hit does not count
        self.assertEqual(pool.status([rec(2, 3 * M), rec(1, M, True), rec(0.5, 5 * M)], NOW, 1)["capacity"], 4 * M)

    def test_floor(self):
        floor = int(0.25 * D)
        self.assertEqual(pool.status([rec(30, 100_000, True)], NOW, 0.6)["capacity"], floor)
        self.assertEqual(pool.status([rec(30, 0, True)], NOW, 0.6)["capacity"], floor)
        st = pool.status([rec(30, 0, True), rec(1, M)], NOW, 0.6)
        self.assertLess(st["fraction"], 1)

    def test_zero_allowed(self):
        self.assertEqual(pool.status([rec(1, 5)], NOW, 0)["fraction"], 0)

    def test_left(self):
        st = pool.status([rec(1, M)], NOW, 0.5)
        self.assertEqual(st["left"], 5 * M - M)
        self.assertEqual(pool.status([rec(1, 9 * M)], NOW, 0.5)["left"], 0)


class LevelTest(unittest.TestCase):
    def test_levels(self):
        got = [pool.level(f) for f in (0, 0.69, 0.70, 0.79, 0.80, 0.89, 0.90, 0.99, 1.0, 2)]
        self.assertEqual(got, [0, 0, 1, 1, 2, 2, 3, 3, 4, 4])


def make_project(root: Path, **kw) -> Project:
    (root / "weld.toml").write_text('[project]\nname = "x"\n[commands]\ntest = "true"\n')
    p = Project.load(root)
    import dataclasses
    return dataclasses.replace(p, **kw)


class NarrowTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.base = make_project(self.root, planners=3, area_planners=4, plan_ahead=True, parallel_builders=30)

    def test_levels(self):
        n = pool.narrowed(self.base, 3)
        self.assertEqual((n.planners, n.area_planners, n.plan_ahead, n.parallel_builders), (1, 0, False, 2))
        n1 = pool.narrowed(self.base, 1)
        self.assertEqual((n1.planners, n1.area_planners, n1.plan_ahead, n1.parallel_builders), (1, 4, True, 30))
        self.assertEqual(pool.narrowed(self.base, 0), self.base)

    def test_base_unchanged(self):
        pool.narrowed(self.base, 3)
        self.assertEqual((self.base.planners, self.base.parallel_builders), (3, 30))

    def test_never_below_one(self):
        import dataclasses
        b = dataclasses.replace(self.base, planners=1, parallel_builders=1)
        n = pool.narrowed(b, 3)
        self.assertEqual((n.planners, n.parallel_builders), (1, 1))

    def test_holding_back(self):
        self.assertEqual(pool.holding_back(self.base, 3), [
            "one plan at a time instead of 3", "area planning off", "plan-ahead off", "2 lanes instead of 30"])
        self.assertEqual(pool.holding_back(self.base, 1), ["one plan at a time instead of 3"])
        self.assertEqual(pool.holding_back(self.base, 0), [])

    def test_holding_back_only_changed(self):
        import dataclasses
        b = dataclasses.replace(self.base, planners=1, area_planners=0, parallel_builders=2)
        self.assertEqual(pool.holding_back(b, 3), ["plan-ahead off"])

    def test_steps_order(self):
        self.assertEqual([s[1] for s in pool.STEPS], ["planners", "area_planners", "plan_ahead", "parallel_builders"])
        self.assertEqual([s[0] for s in pool.STEPS], sorted(s[0] for s in pool.STEPS))


def write_events(path: Path, events: list[dict], mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def done(t: float, **kw) -> dict:
    return {"event": "agent.done", "t": t, **kw}


class UsageLogTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.now = __import__("time").time()

    def test_reads_runs_exams_jobs_and_only_agent_done(self):
        n = self.now
        write_events(self.root / "runs/a/events.jsonl", [done(n - 10, input_tokens=5), {"event": "run.start", "t": n - 9}])
        write_events(self.root / "exams/e/runs/b/events.jsonl", [done(n - 8, output_tokens=7, transient="usage limit")])
        write_events(self.root / "jobs/j/events.jsonl", [done(n - 6, cached_tokens=100)])
        recs = pool.UsageLog(self.root).records(n)
        self.assertEqual(recs, [Record(n - 10, 5, False), Record(n - 8, 7, True), Record(n - 6, 10, False)])

    def test_old_file_skipped_without_opening(self):
        n = self.now
        p = self.root / "runs/old/events.jsonl"
        write_events(p, [done(n - 100, input_tokens=1)], mtime=n - HISTORY_SECONDS - 100)
        with mock.patch.object(pool.UsageLog, "_parse", side_effect=AssertionError("opened")):
            self.assertEqual(pool.UsageLog(self.root).records(n), [])

    def test_old_records_in_fresh_file_dropped(self):
        n = self.now
        write_events(self.root / "runs/a/events.jsonl",
                     [done(n - HISTORY_SECONDS - 5, input_tokens=1), done(n - 5, input_tokens=2)])
        self.assertEqual([r.weight for r in pool.UsageLog(self.root).records(n)], [2])

    def test_unchanged_file_parsed_once(self):
        n = self.now
        p = self.root / "runs/a/events.jsonl"
        write_events(p, [done(n - 5, input_tokens=2)])
        log = pool.UsageLog(self.root)
        real = pool.UsageLog._parse
        with mock.patch.object(pool.UsageLog, "_parse", side_effect=real) as m:
            log.records(n)
            log.records(n)
            self.assertEqual(m.call_count, 1)
            with p.open("a") as f:
                f.write(json.dumps(done(n - 4, input_tokens=3)) + "\n")
            self.assertEqual([r.weight for r in log.records(n)], [2, 3])
            self.assertEqual(m.call_count, 2)

    def test_missing_dir(self):
        self.assertEqual(pool.UsageLog(self.root / "nope").records(self.now), [])


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def load(self, line: str = "") -> Project:
        (self.root / "weld.toml").write_text('[project]\nname = "x"\n[commands]\ntest = "true"\n[agents]\n' + line)
        return Project.load(self.root)

    def test_default_and_value(self):
        self.assertEqual(self.load().pool_share, 0.6)
        self.assertEqual(self.load("pool_share = 0.2\n").pool_share, 0.2)
        self.assertEqual(self.load("pool_share = 1\n").pool_share, 1.0)

    def test_invalid(self):
        for bad in ("0", "1.5", "true", '"x"', "-0.1"):
            with self.assertRaises(ValueError, msg=bad) as cm:
                self.load(f"pool_share = {bad}\n")
            self.assertIn("pool_share", str(cm.exception))

    def test_template_line(self):
        write_template(self.root)
        text = (self.root / "weld.toml").read_text()
        self.assertIn("# pool_share = 0.6", text)
        self.assertEqual(Project.load(self.root).pool_share, 0.6)


if __name__ == "__main__":
    unittest.main()
