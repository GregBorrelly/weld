"""A pause asked for by a person: the run stops at the next safe point inside the round and resumes from there."""
from __future__ import annotations

import re
import threading
import unittest
from pathlib import Path

from weld import gitops, pause, roles
from weld.budget import BudgetExceeded
from weld.gates import Gates
from weld.pause import PausedByPerson
from weld.project import Project
from weld.run import Factory, Pause

from test_factory import make_repo
from test_parallel import RoleWorker, own_files, plan, repo

TWO = plan(("f1", "subtract-feature", None), ("f2", "multiply-feature", None))
NOTE = re.compile(r"^paused by a person at \d\d:\d\d$")


def feature_of(prompt: str) -> str:
    """Which feature a builder or evaluator prompt is about, told by its title."""
    return "f1" if "subtract-feature" in prompt else "f2" if "multiply-feature" in prompt else ""


class PausingWorker(RoleWorker):
    """A scripted worker that asks for a pause from inside one session, then answers as usual."""

    def __init__(self, root: Path, plan_: dict, when: tuple[str, str]):
        super().__init__(plan_, own_files)
        self.root, self.when, self.asked = root, when, False

    def run(self, cwd, prompt, **kw):
        r = super().run(cwd, prompt, **kw)
        role = self.calls[-1]["role"]
        if not self.asked and (role, feature_of(prompt) if role in ("builder", "evaluator") else "") == self.when:
            self.asked = True
            pause.request(self.root)
        return r

    def count(self, role: str, feature: str = "") -> int:
        return sum(1 for c in self.of(role) if not feature or feature_of(c["prompt"]) == feature)


def factory(root: Path, worker) -> Factory:
    return Factory(Project.load(root), worker, Gates(), say=lambda *_: None)


class PauseEngineTests(unittest.TestCase):
    def assert_paused(self, f: Factory, s, phase: str) -> None:
        saved = f.store.load(s.id)
        self.assertEqual(saved.phase, phase)
        self.assertRegex(saved.note, NOTE)
        self.assertIsInstance(f.paused, PausedByPerson)
        self.assertEqual(f.paused.note, saved.note)
        events = f.store.events(s.id)
        paused = [e for e in events if e["event"] == "run.paused"]
        self.assertEqual(len(paused), 1)
        self.assertEqual(paused[0]["by"], "person")
        self.assertEqual(paused[0]["why"], saved.note)
        starts = [(e["role"], e.get("feature")) for e in events if e["event"] == "agent.start"]
        dones = [(e["role"], e.get("feature")) for e in events if e["event"] == "agent.done"]
        key = lambda x: (x[0], x[1] or "")                 # lanes overlap, so sessions finish in any order
        self.assertEqual(sorted(starts, key=key), sorted(dones, key=key), "every session that started also finished")
        self.assertTrue(pause.pause_file(f.p.root).exists(), "the engine never removes the request")

    def test_a_pause_during_a_build_goes_straight_to_judgement_on_resume(self):
        root = make_repo()
        w = PausingWorker(root, TWO, ("builder", "f1"))
        f = factory(root, w)
        s = f.resume(f.start("Add two functions"))
        self.assert_paused(f, s, "building")
        f1, f2 = s.features
        self.assertEqual((f1.status, f1.attempts), ("evaluating", 1))
        self.assertTrue(f1.base)
        self.assertEqual(f2.status, "pending")
        self.assertEqual(w.count("evaluator"), 0)

        pause.clear(root)
        s = f.resume(f.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        self.assertIsNone(f.paused)
        self.assertEqual(w.count("builder", "f1"), 1, "the finished builder session is not run again")
        self.assertEqual(w.count("evaluator", "f1"), 1)
        self.assertEqual([x.attempts for x in s.features], [1, 1])
        self.assertIn("feature.continued", [e["event"] for e in f.store.events(s.id)])

    def test_a_pause_during_a_judgement_keeps_the_verdict_and_builds_the_next_feature_on_resume(self):
        root = make_repo()
        w = PausingWorker(root, TWO, ("evaluator", "f1"))
        f = factory(root, w)
        s = f.resume(f.start("Add two functions"))
        self.assert_paused(f, s, "building")
        f1, f2 = s.features
        self.assertEqual((f1.status, len(f1.verdicts), f1.attempts), ("passed", 1, 1))
        self.assertEqual((f2.status, f2.attempts), ("pending", 0))
        self.assertEqual(w.count("builder", "f2"), 0)

        pause.clear(root)
        s = f.resume(f.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        self.assertEqual((w.count("builder", "f1"), w.count("evaluator", "f1")), (1, 1))
        self.assertEqual((w.count("builder", "f2"), w.count("evaluator", "f2")), (1, 1))
        self.assertEqual([x.attempts for x in s.features], [1, 1])
        self.assertTrue((root / "mul.py").exists())

    def test_a_pause_while_planning_takes_effect_once_the_plan_is_approved(self):
        for role in ("planner", "reviewer"):
            with self.subTest(role=role):
                root = make_repo()
                w = PausingWorker(root, TWO, (role, ""))
                f = factory(root, w)
                s = f.start("Add two functions")
                self.assert_paused(f, s, "awaiting-spec")
                self.assertEqual([x.status for x in s.features], ["pending", "pending"])
                self.assertEqual((w.count("planner"), w.count("reviewer")), (1, 1))

                pause.clear(root)
                s = f.resume(f.store.load(s.id))
                self.assertEqual(s.phase, "merged")
                self.assertEqual((w.count("planner"), w.count("reviewer")), (1, 1), "planning is not done again")

    def test_a_pause_pending_at_resume_stops_before_the_first_feature(self):
        root = make_repo()
        w = PausingWorker(root, TWO, ("reviewer", ""))
        f = factory(root, w)
        s = f.start("Add two functions")
        s = f.resume(s)                                    # the request is still there: no builder starts
        self.assertEqual(f.store.load(s.id).phase, "building")
        self.assertRegex(f.store.load(s.id).note, NOTE)
        self.assertIsInstance(f.paused, PausedByPerson)
        self.assertEqual(w.count("builder"), 0)

    def test_builder_and_evaluator_events_name_their_feature_and_planning_events_do_not(self):
        root = make_repo()
        w = RoleWorker(TWO, own_files)
        f = factory(root, w)
        s = f.resume(f.start("Add two functions"))
        self.assertEqual(s.phase, "merged")
        for e in f.store.events(s.id):
            if e["event"] in ("agent.start", "agent.done"):
                if e["role"] in ("builder", "evaluator"):
                    self.assertIn(e.get("feature"), ("f1", "f2"))
                else:
                    self.assertNotIn("feature", e)


LANES = plan(("f1", "subtract-feature", []), ("f2", "multiply-feature", []))


class LaneWorker(RoleWorker):
    """Two lanes at once: `script(role, feature)` runs inside each builder or evaluator session, before it answers."""

    def __init__(self, script):
        super().__init__(LANES, own_files)
        self.script = script

    def run(self, cwd, prompt, **kw):
        role = {id(roles.VERDICT_SCHEMA): "evaluator"}.get(id(kw.get("schema")), "builder" if kw.get("schema") is None else "")
        if role:
            self.script(role, feature_of(prompt))
        return super().run(cwd, prompt, **kw)

    count = PausingWorker.count


class PauseLaneTests(unittest.TestCase):
    """With two lanes in flight, each finishes its own session, stops at its own safe point, and carries on after resume."""

    def assert_lanes_paused(self, f: Factory, s) -> None:
        PauseEngineTests.assert_paused(self, f, s, "building")

    def landed(self, f: Factory, s) -> list[str]:
        return sorted(e["feature"] for e in f.store.events(s.id) if e["event"] == "feature.landed")

    def test_a_pause_during_two_builds_keeps_both_lanes_and_judges_them_on_resume(self):
        root = repo(2)
        both = threading.Barrier(2, timeout=30)            # the two builder sessions overlap

        def script(role, feature):
            if role == "builder" and not pause.requested(root):
                both.wait()
                if feature == "f1":
                    pause.request(root)

        w = LaneWorker(script)
        f = factory(root, w)
        s = f.resume(f.start("Add two functions"))
        self.assert_lanes_paused(f, s)
        for x in s.features:
            self.assertEqual((x.status, x.attempts), ("evaluating", 1), x.id)
            self.assertTrue(x.base, x.id)
            self.assertTrue(x.worktree and Path(x.worktree).exists(), x.id)
        self.assertEqual(w.count("evaluator"), 0)

        pause.clear(root)
        s = f.resume(f.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        self.assertIsNone(f.paused)
        self.assertEqual((w.count("builder", "f1"), w.count("builder", "f2")), (1, 1), "no builder session runs again")
        self.assertEqual((w.count("evaluator", "f1"), w.count("evaluator", "f2")), (1, 1))
        self.assertEqual([x.attempts for x in s.features], [1, 1])
        self.assertEqual(self.landed(f, s), ["f1", "f2"])
        self.assertTrue((root / "sub.py").exists() and (root / "mul.py").exists())

    def test_a_pause_during_one_lanes_judgement_lets_the_other_lane_finish_its_build(self):
        root = repo(2)
        asked = threading.Event()

        def script(role, feature):
            if role == "builder" and feature == "f2" and not asked.is_set():
                self.assertTrue(asked.wait(30), "f1's evaluator asks for the pause while f2 builds")
            if role == "evaluator" and feature == "f1" and not asked.is_set():
                pause.request(root)
                asked.set()

        w = LaneWorker(script)
        f = factory(root, w)
        s = f.resume(f.start("Add two functions"))
        self.assert_lanes_paused(f, s)
        f1, f2 = s.features
        self.assertEqual((f1.status, f1.attempts), ("passed", 1))
        self.assertEqual((f2.status, f2.attempts), ("evaluating", 1))
        self.assertTrue(f2.base)
        self.assertEqual((w.count("evaluator", "f1"), w.count("evaluator", "f2")), (1, 0))
        self.assertEqual(self.landed(f, s), [], "a lane that passed and then paused is landed on resume")

        pause.clear(root)
        calls = len(w.calls)
        s = f.resume(f.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        new = [(c["role"], feature_of(c["prompt"])) for c in w.calls[calls:]]
        self.assertEqual(new, [("evaluator", "f2")], "f1 lands with no session, f2 goes straight to its evaluator")
        self.assertEqual([x.attempts for x in s.features], [1, 1])
        self.assertEqual(self.landed(f, s), ["f1", "f2"])

    def test_a_lane_stopped_after_a_failed_verdict_starts_its_next_attempt_in_its_own_worktree(self):
        root = repo(2)
        f = factory(root, RoleWorker(LANES, own_files))
        s = f.start("Add two functions")
        s.phase = "building"
        f._open_worktree(s)
        lane = s.features[0]
        path, branch = f._feature_place(s, lane)
        gitops.add_worktree(Path(s.worktree), path, branch)
        lane.worktree, lane.status, lane.attempts, lane.base = str(path), "evaluating", 1, ""
        lane.verdicts.append({"pass": False, "score": 3, "issues": ["wrong"], "scenarios": [], "summary": "no"})
        f._recover_batch(s)
        self.assertEqual((lane.status, lane.attempts, lane.worktree), ("evaluating", 1, str(path)))
        self.assertTrue(path.exists())
        self.assertEqual(f._ready(s), [lane], "the kept lane comes before any pending feature")


class SafePointTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()
        self.f = factory(self.root, RoleWorker(TWO, own_files))
        self.state = self.f.store.new_run("t", "a brief")

    def test_agent_events_carry_the_feature_only_when_given(self):
        class Busy:
            def run(self, cwd, prompt, *, on_activity=None, **kw):
                on_activity("reading app.py")
                from weld.worker import Result
                return Result(text="ok", cost_usd=0.0, turns=1, ok=True)
        self.f.worker = Busy()
        self.f.agent(self.state, "builder", self.root, "go", [], feature="f1")
        self.f.agent(self.state, "builder", self.root, "go", [])
        events = [e for e in self.f.store.events(self.state.id) if e["event"].startswith("agent.")]
        names = ["agent.start", "agent.activity", "agent.done"]
        self.assertEqual([e["event"] for e in events], names * 2)
        self.assertEqual([e.get("feature") for e in events[:3]], ["f1"] * 3)
        self.assertTrue(all("feature" not in e for e in events[3:]))

    def test_raises_only_when_asked_and_never_removes_the_request(self):
        self.f._safe_point(self.state)                     # nothing asked: nothing happens
        note = pause.request(self.root, now=0)
        with self.assertRaises(PausedByPerson) as cm:
            self.f._safe_point(self.state)
        self.assertEqual(cm.exception.note, note)
        self.assertTrue(pause.pause_file(self.root).exists())

    def test_the_plan_ahead_factory_never_pauses(self):
        pause.request(self.root)
        self.f.ahead = True
        self.f._safe_point(self.state)
        self.assertTrue(pause.pause_file(self.root).exists())

    def test_lanes_raise_a_persons_pause_before_any_other_error(self):
        person, transient, budget = PausedByPerson("paused by a person at 10:00"), Pause("paused: x"), BudgetExceeded("over")
        self.assertIs(Factory._first_error([ValueError("x"), transient, person]), person)
        self.assertIs(Factory._first_error([ValueError("x"), budget, transient]), budget)

        def boom():
            raise ValueError("boom")

        def stop():
            raise person
        with self.assertRaises(PausedByPerson):
            self.f._parallel([boom, stop, lambda: 1])


if __name__ == "__main__":
    unittest.main()
