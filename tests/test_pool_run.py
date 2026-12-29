"""The factory narrows itself as its share of the usage window fills, pauses at the share, and resumes after the reset.

Every test uses a fake clock and fake usage: one record in the current window whose weight the test (or the fake worker,
as sessions complete) sets as a fraction of the factory's allowed part of the window.
"""
from __future__ import annotations

import dataclasses
import subprocess
import threading
import unittest
from pathlib import Path
from unittest import mock

from weld import loop, pool, run as run_mod
from weld.gates import Gates
from weld.pool import Record
from weld.project import Project
from weld.run import Factory, Pause
from weld.state import Feature

from test_factory import APPROVE, GIT, make_repo
from test_parallel import RoleWorker, own_files, plan

T0 = 1_800_000_000.0
NOW = T0 + 60
RESETS = T0 + pool.WINDOW_SECONDS
ALLOWED = int(pool.DEFAULT_WINDOW_TOKENS * 0.6)
REJECT = {"approve": False, "issues": ["too vague"], "summary": "no"}


class Usage:
    """Fake usage: one record in the window started at T0, set as a fraction of the factory's allowed part."""

    def __init__(self):
        self.weight = 0
        self.lock = threading.Lock()

    def __call__(self, now: float) -> list[Record]:
        with self.lock:
            return [Record(T0, self.weight, False)] if self.weight else []

    def at(self, fraction: float) -> None:
        with self.lock:
            self.weight = int(fraction * ALLOWED)

    def add(self, fraction: float) -> None:
        with self.lock:
            self.weight += int(fraction * ALLOWED)


class Clock:
    def __init__(self, t: float = NOW):
        self.t = t

    def __call__(self) -> float:
        return self.t


class PoolWorker(RoleWorker):
    """A RoleWorker whose every session adds to the fake usage, by role, once it is done."""

    def __init__(self, plan_, build, usage: Usage, bumps: dict | None = None, reviews=None, hook=None):
        super().__init__(plan_, build, reviews)
        self.usage, self.bumps, self.hook = usage, bumps or {}, hook

    def run(self, cwd, prompt, **kw):
        r = super().run(cwd, prompt, **kw)
        with self.lock:
            role = self.calls[-1]["role"]
        if self.hook:
            self.hook(role, prompt)
        self.usage.add(self.bumps.get(role, 0))
        return r


def repo(extra: str = "") -> Path:
    root = make_repo()
    with (root / "weld.toml").open("a") as f:
        f.write(extra)
    if extra:
        subprocess.run(GIT + ["commit", "-q", "-am", "pool settings"], cwd=root, check=True)
    return root


def factory(root: Path, worker, usage: Usage, clock: Clock | None = None, **kw) -> Factory:
    return Factory(Project.load(root), worker, Gates(), say=lambda *_: None, clock=clock or Clock(), usage=usage, **kw)


def events(f: Factory, run_id: str, name: str) -> list[dict]:
    return [e for e in f.store.events(run_id) if e["event"] == name]


def narrowed(f: Factory, run_id: str) -> list[dict]:
    return events(f, run_id, "pool.narrowed")


def run_with_features(f: Factory, n: int):
    s = f.store.new_run("t", "x")
    s.features = [Feature(id=f"f{i}", title=f"t{i}", acceptance=["a"], after=[]) for i in range(n)]
    return s


class NarrowingTests(unittest.TestCase):
    def test_a_filling_share_cuts_the_next_round_to_one_plan_and_logs_it_once(self):
        root = repo("planners = 3\n")
        u = Usage()
        # round 1's three planners fill 75% between them; the reviewers' checks after that see it, round 2 then plans once
        w = PoolWorker(plan(("f1", "subtract-feature", [])), own_files, u, reviews=[REJECT] * 3,
                       hook=lambda role, prompt: u.add(0.25) if role == "planner" and len(w.of("planner")) <= 3 else None)
        f = factory(root, w, u)
        s = f.start("Add subtract")
        self.assertEqual(len(w.of("planner")), 4, "three in round 1, exactly one in round 2")
        self.assertEqual(len(w.of("reviewer")), 4)
        self.assertEqual(s.phase, "awaiting-spec")
        n = [e for e in narrowed(f, s.id) if e["setting"] == "planners"]
        self.assertEqual(len(n), 1)
        self.assertEqual((n[0]["from"], n[0]["to"]), (3, 1))
        self.assertIn("75%", n[0]["why"])
        self.assertEqual(f.p.planners, 1)
        self.assertEqual(f.base.planners, 3)

    def test_steps_come_in_order_and_each_is_logged_once(self):
        root = repo()
        u = Usage()
        f = factory(root, None, u)
        f.base = f.p = dataclasses.replace(f.base, planners=3, area_planners=3, plan_ahead=True, parallel_builders=30)
        s = f.store.new_run("t", "x")
        for fraction in (0.72, 0.82, 0.92):
            u.at(fraction)
            for _ in range(5):
                f._pool_check(s)
        got = [(e["setting"], e["from"], e["to"]) for e in narrowed(f, s.id)]
        self.assertEqual(got, [("planners", 3, 1), ("area_planners", 3, 0), ("plan_ahead", True, False), ("parallel_builders", 30, 2)])
        self.assertEqual([e["level"] for e in narrowed(f, s.id)], [1, 2, 2, 3])
        self.assertEqual((f.p.planners, f.p.area_planners, f.p.plan_ahead, f.p.parallel_builders), (1, 0, False, 2))
        self.assertEqual(f.base.parallel_builders, 30, "the configured settings are never narrowed")

    def test_never_below_one(self):
        root = repo("planners = 1\nparallel_builders = 1\n")
        u = Usage()
        f = factory(root, None, u)
        s = f.store.new_run("t", "x")
        u.at(0.95)
        f._pool_check(s)
        self.assertEqual(narrowed(f, s.id), [])
        self.assertEqual((f.p.planners, f.p.parallel_builders), (1, 1))

    def test_at_most_two_lanes_at_ninety_percent(self):
        root = repo("parallel_builders = 30\n")
        u = Usage()
        f = factory(root, None, u)
        s = run_with_features(f, 5)
        self.assertEqual(len(f._ready(s)), 5)
        u.at(0.95)
        f._pool_check(s)
        self.assertEqual(len(f._ready(s)), 2)

    def test_two_lanes_while_the_share_crosses_ninety_percent(self):
        root = repo("planners = 2\nparallel_builders = 2\n")
        u = Usage()
        reads: list[Project] = []
        holder: dict = {}

        def build(cwd, prompt):
            reads.append(holder["f"].p)
            return own_files(cwd, prompt)

        w = PoolWorker(plan(("f1", "subtract-feature", []), ("f2", "multiply-feature", [])), build, u,
                       bumps={"planner": 0.02, "reviewer": 0.02, "builder": 0.43, "evaluator": 0.02})
        f = holder["f"] = factory(root, w, u)
        s = f.start("Add two functions")
        s = f.resume(s)
        self.assertIsNone(f.paused)
        self.assertEqual([x.status for x in s.features], ["passed", "passed"])
        self.assertEqual(s.phase, "merged")
        settings = [e["setting"] for e in narrowed(f, s.id)]
        self.assertIn("planners", settings)
        self.assertEqual(len(settings), len(set(settings)))
        self.assertEqual(len(reads), 2)
        whole = [f.base] + [pool.narrowed(f.base, lvl) for lvl in range(4)]
        for p in reads + [f.p]:
            self.assertIn(p, whole)


class PauseTests(unittest.TestCase):
    def setUp(self):
        self.root = repo("planners = 2\n")
        self.u = Usage()
        self.clock = Clock()
        # the first evaluator ends the first feature; the share is then used up, before the second feature is built
        self.w = PoolWorker(plan(("f1", "subtract-feature", []), ("f2", "multiply-feature", [])), own_files, self.u,
                            hook=lambda role, prompt: self.u.at(1.05) if role == "evaluator" else None)
        self.f = factory(self.root, self.w, self.u, self.clock)
        self.s = self.f.resume(self.f.start("Add two functions"))

    def test_the_run_pauses_at_the_share_and_keeps_its_phase(self):
        s, f = self.s, self.f
        self.assertEqual(s.phase, "building")
        self.assertEqual(s.features[0].status, "passed")
        self.assertNotEqual(s.features[1].status, "passed")
        self.assertTrue(s.note.startswith("paused: the factory has used its share"))
        self.assertIn("resume with: weld resume " + s.id, s.note)
        self.assertIsInstance(f.paused, Pause)
        self.assertEqual(f.paused.kind, "pool share")
        self.assertIn(f"|{int(RESETS)}", f.paused.error)
        wait, _ = loop.wait_seconds(f.paused.error, NOW, 1)
        self.assertAlmostEqual(wait, RESETS - NOW + 60, delta=1)
        paused = events(f, s.id, "run.paused")
        self.assertEqual(len(paused), 1)
        self.assertEqual((paused[0]["kind"], paused[0]["resets_at"]), ("pool share", int(RESETS)))

    def test_resume_before_the_reset_stays_paused_with_the_same_reason(self):
        s, f = self.s, self.f
        note, builders = s.note, len(self.w.of("builder"))
        f.store.log(s, "run.resumed", phase=s.phase, was=s.note)
        s = f.resume(s)
        self.assertEqual((s.phase, s.note), ("building", note))
        self.assertEqual(f.paused.kind, "pool share")
        names = [e["event"] for e in f.store.events(s.id)]
        self.assertEqual(names.count("run.paused"), 1)
        self.assertEqual(names.count("pool.still_paused"), 1)
        self.assertLess(names.index("run.paused"), names.index("run.resumed"))
        self.assertLess(names.index("run.resumed"), names.index("pool.still_paused"))
        self.assertEqual(len(self.w.of("builder")), builders, "no feature is built")

    def test_resume_after_the_reset_carries_on_without_building_passed_features_again(self):
        s, f = self.s, self.f
        self.assertEqual(len(self.w.of("builder")), 1)
        self.clock.t = RESETS + 1
        f.store.log(s, "run.resumed", phase=s.phase, was=s.note)
        s = f.resume(s)
        self.assertEqual(s.phase, "merged")
        self.assertIsNone(f.paused)
        builders = self.w.of("builder")
        self.assertEqual(len(builders), 2)
        self.assertIn("multiply-feature", builders[1]["prompt"])
        self.assertEqual(f.p, f.base)
        restored = events(f, s.id, "pool.restored")
        self.assertEqual([e["setting"] for e in restored], ["planners"])
        names = [e["event"] for e in f.store.events(s.id)]
        self.assertLess(names.index("run.paused"), names.index("run.resumed"))


class AcrossFactoriesTests(unittest.TestCase):
    def test_a_new_factory_does_not_log_a_step_again_and_a_second_run_gets_its_own(self):
        root = repo("planners = 3\n")
        u = Usage()
        u.at(0.75)
        w = PoolWorker(plan(("f1", "subtract-feature", [])), own_files, u)
        f = factory(root, w, u)
        s = f.start("Add subtract")
        self.assertEqual(len(narrowed(f, s.id)), 1)
        g = factory(root, w, u)
        g.resume(f.store.load(s.id))
        self.assertEqual(len(narrowed(g, s.id)), 1, "the log already had it at this level")
        s2 = g.start("Add multiply")
        self.assertEqual(len(narrowed(g, s2.id)), 1, "marks are kept per run")
        self.assertEqual(len(narrowed(g, s.id)), 1)


class PlanAheadTests(unittest.TestCase):
    def test_the_ahead_factory_stops_at_level_two_and_the_main_run_is_unaffected(self):
        root = repo("plan_ahead = true\n")
        u = Usage()
        w = PoolWorker(plan(("f1", "subtract-feature", [])), own_files, u,
                       hook=lambda role, prompt: u.at(0.85) if role == "planner" and "Add multiply" in prompt else None)
        f = factory(root, w, u)
        made: list[tuple] = []
        real = run_mod.Factory

        def spy(*a, **kw):
            made.append((a, kw))
            return real(*a, **kw)

        with mock.patch("weld.run.Factory", spy):
            s = f.start("Add subtract")
            s = f.resume(s)
        for th in list(run_mod._AHEAD.values()):
            th.join(30)
        self.assertEqual(len(made), 1)
        self.assertIs(made[0][0][0], f.base, "built with the configured settings, not the narrowed ones")
        self.assertIs(made[0][1]["usage"], u)
        self.assertIsNone(f.paused)
        self.assertEqual(s.phase, "merged")
        ahead = [r for r in f.store.list_runs() if r.brief == "Add multiply"]
        self.assertEqual(len(ahead), 1)
        self.assertEqual(ahead[0].phase, "stopped")
        paused = events(f, ahead[0].id, "run.paused")
        self.assertEqual([e["kind"] for e in paused], ["pool share"])
        self.assertEqual([e["event"] for e in f.store.events(s.id) if e["event"] == "run.paused"], [])


if __name__ == "__main__":
    unittest.main()
