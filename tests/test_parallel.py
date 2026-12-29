"""Features of one run built at the same time, and a refused plan made smaller instead of thrown away."""
from __future__ import annotations

import json
import subprocess
import threading
import unittest
from pathlib import Path

from weld import roles
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory, Stop
from weld.worker import Result

from test_factory import APPROVE, GIT, make_repo


def plan(*features: tuple) -> dict:
    return {"spec": "Two functions.", "features": [dict({"id": i, "title": t, "acceptance": [f"{t} works"]}, **({} if a is None else {"after": a}))
                                                    for i, t, a in features]}


class RoleWorker:
    """Answers by role (told apart by the schema asked for), so the order parallel sessions call in does not matter."""

    def __init__(self, plan_: dict, build, reviews: list | None = None):
        self.plan, self.build, self.reviews = plan_, build, list(reviews or [])
        self.calls: list[dict] = []
        self.lock = threading.Lock()

    def run(self, cwd: Path, prompt: str, *, tools, max_turns, schema=None, **kw) -> Result:
        role = {id(roles.PLAN_SCHEMA): "planner", id(roles.REVIEW_SCHEMA): "reviewer", id(roles.VERDICT_SCHEMA): "evaluator"}.get(id(schema), "builder")
        with self.lock:
            self.calls.append({"role": role, "cwd": str(cwd), "prompt": prompt})
            review = (self.reviews.pop(0) if self.reviews else APPROVE) if role == "reviewer" else None
        if role == "planner":
            text = json.dumps(self.plan)
        elif role == "reviewer":
            text = json.dumps(review)
        elif role == "evaluator":
            text = json.dumps({"pass": True, "score": 9, "issues": [], "scenarios": [], "summary": "good",
                               "criteria": [{"n": 1, "met": True, "evidence": "app.py: the function is there; `python3 -c 'import app'` exits 0"}]})
        else:
            text = self.build(cwd, prompt) or "built"
        return Result(text=text, cost_usd=0.01, turns=1, ok=True)

    def of(self, role: str) -> list[dict]:
        return [c for c in self.calls if c["role"] == role]


def repo(parallel: int | None = 2) -> Path:
    root = make_repo()
    if parallel:
        with (root / "weld.toml").open("a") as f:
            f.write(f"parallel_builders = {parallel}\n")
        subprocess.run(GIT + ["commit", "-q", "-am", "parallel"], cwd=root, check=True)
    return root


def own_files(cwd: Path, prompt: str) -> str:
    name = "sub" if "subtract-feature" in prompt else "mul"
    (cwd / f"{name}.py").write_text(f"def {name}(a, b):\n    return 0\n")
    subprocess.run(GIT + ["add", "-A"], cwd=cwd, check=True)
    subprocess.run(GIT + ["commit", "-q", "-m", name], cwd=cwd, check=True)
    return name


def same_file(cwd: Path, prompt: str) -> str:
    name = "sub" if "subtract-feature" in prompt else "mul"
    (cwd / "app.py").write_text((cwd / "app.py").read_text() + f"\n\ndef {name}(a, b):\n    return 0\n")
    subprocess.run(GIT + ["commit", "-q", "-am", name], cwd=cwd, check=True)
    return name


def run(root: Path, worker: RoleWorker):
    f = Factory(Project.load(root), worker, Gates(), say=lambda *_: None)
    return f, f.resume(f.start("Add two functions"))


class ParallelBuilderTests(unittest.TestCase):
    def test_independent_features_are_built_in_their_own_worktrees_and_both_merge(self):
        root = repo()
        w = RoleWorker(plan(("f1", "subtract-feature", []), ("f2", "multiply-feature", [])), own_files)
        f, s = run(root, w)
        self.assertEqual(s.phase, "merged")
        self.assertEqual([x.status for x in s.features], ["passed", "passed"])
        self.assertTrue((root / "sub.py").exists() and (root / "mul.py").exists())
        cwds = sorted(Path(c["cwd"]).name for c in w.of("builder"))
        self.assertEqual(cwds, [f"{s.id}-f1", f"{s.id}-f2"])
        events = [e["event"] for e in f.store.events(s.id)]
        self.assertIn("batch.start", events)
        self.assertEqual(events.count("feature.landed"), 2)
        self.assertEqual(list((root / ".weld" / "worktrees").iterdir()), [], "every worktree is removed")
        self.assertEqual([x.worktree for x in f.store.load(s.id).features], ["", ""])
        self.assertNotIn(f"weld/{s.id}-f1", subprocess.run(GIT + ["branch"], cwd=root, capture_output=True, text=True).stdout)

    def test_features_that_do_not_combine_are_built_again_one_on_top_of_the_other(self):
        root = repo()
        w = RoleWorker(plan(("f1", "subtract-feature", []), ("f2", "multiply-feature", [])), same_file)
        f, s = run(root, w)
        self.assertEqual(s.phase, "merged")
        text = (root / "app.py").read_text()
        self.assertIn("def sub", text)
        self.assertIn("def mul", text)
        self.assertEqual(len(w.of("builder")), 3, "two at once, then the one that did not combine again")
        again = w.of("builder")[-1]
        self.assertEqual(Path(again["cwd"]).name, s.id, "the rebuild happens on the run's own branch")
        self.assertIn("built at the same time", again["prompt"])
        self.assertIn("feature.unlanded", [e["event"] for e in f.store.events(s.id)])
        self.assertLessEqual(max(x.attempts for x in s.features), 1, "a rebuild after a failed combine is not held against the feature")

    def test_one_at_a_time_unless_the_project_asks_for_more(self):
        root = repo(parallel=None)
        w = RoleWorker(plan(("f1", "subtract-feature", []), ("f2", "multiply-feature", [])), own_files)
        f, s = run(root, w)
        self.assertEqual(s.phase, "merged")
        self.assertEqual([Path(c["cwd"]).name for c in w.of("builder")], [s.id, s.id])
        self.assertNotIn("batch.start", [e["event"] for e in f.store.events(s.id)])

    def test_a_feature_that_does_not_say_what_it_builds_on_waits_for_every_earlier_one(self):
        root = repo()
        w = RoleWorker(plan(("f1", "subtract-feature", None), ("f2", "multiply-feature", None)), own_files)
        f, s = run(root, w)
        self.assertEqual(s.phase, "merged")
        self.assertEqual([Path(c["cwd"]).name for c in w.of("builder")], [s.id, s.id])

    def test_a_feature_waits_for_the_one_it_names(self):
        root = repo()
        w = RoleWorker(plan(("f1", "subtract-feature", []), ("f2", "multiply-feature", ["f1"])), own_files)
        f, s = run(root, w)
        self.assertEqual(s.phase, "merged")
        self.assertNotIn("batch.start", [e["event"] for e in f.store.events(s.id)])

    def test_an_interrupted_batch_is_put_back_to_be_built_again(self):
        root = repo()
        w = RoleWorker(plan(("f1", "subtract-feature", []), ("f2", "multiply-feature", [])), own_files)
        f = Factory(Project.load(root), w, Gates(), say=lambda *_: None)
        s = f.start("Add two functions")
        f._spec_gate(s)
        for x in s.features:
            x.worktree, x.status, x.base, x.attempts = str(root / ".weld" / "worktrees" / f"{s.id}-{x.id}"), "building", "abc", 1
        f.store.save(s)
        s = f.resume(f.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        self.assertEqual([x.attempts for x in s.features], [1, 1], "the interrupted attempts were not counted")


class ShrinkRefusedPlanTests(unittest.TestCase):
    REJECT = {"approve": False, "issues": ["f2 is too big for one session"], "summary": "too big"}

    def test_a_plan_refused_twice_is_made_smaller_and_the_run_goes_on(self):
        root = repo(parallel=None)
        w = RoleWorker(plan(("f1", "subtract-feature", None)), own_files, reviews=[self.REJECT, self.REJECT, self.REJECT])
        f, s = run(root, w)
        self.assertEqual(s.phase, "merged", "three refusals no longer end the run")
        plans = w.of("planner")
        self.assertEqual(len(plans), 4)
        self.assertNotIn("make it smaller", plans[1]["prompt"])
        self.assertIn("refused 2 times", plans[2]["prompt"])
        self.assertIn("Left for a later run", plans[2]["prompt"])
        self.assertIn("f2 is too big for one session", plans[3]["prompt"])

    def test_a_plan_refused_every_time_still_fails_the_run(self):
        root = repo(parallel=None)
        w = RoleWorker(plan(("f1", "subtract-feature", None)), own_files, reviews=[self.REJECT] * (Factory.REVIEW_ROUNDS + 1))
        f = Factory(Project.load(root), w, Gates(), say=lambda *_: None)
        with self.assertRaises(Stop):
            f.start("Add two functions")
        self.assertEqual(f.store.latest().phase, "failed")
        self.assertEqual(len(w.of("planner")), Factory.REVIEW_ROUNDS + 1)


class UsageLimitTests(unittest.TestCase):
    LIMIT = "You've hit your 5-hour limit \u00b7 resets 11:50pm (America/New_York)"

    def test_the_real_limit_message_is_a_usage_limit_with_a_reset_time(self):
        import time
        from weld.loop import wait_seconds
        from weld.worker import transient_kind
        self.assertEqual(transient_kind(self.LIMIT), "usage limit")
        now = time.mktime((2026, 12, 15, 23, 4, 0, 0, 0, -1))
        seconds, why = wait_seconds(self.LIMIT, now, 0)
        self.assertEqual(why, "reset time in the error")
        self.assertEqual(round(seconds), 46 * 60 + 60)

    def test_a_usage_limit_pauses_the_run_at_once_instead_of_failing_it(self):
        class Limited(RoleWorker):
            def run(self, cwd, prompt, **kw):
                self.calls.append({"role": "any", "cwd": str(cwd), "prompt": prompt})
                return Result(text="", cost_usd=0, turns=1, ok=False, error=UsageLimitTests.LIMIT)
        root = repo(parallel=None)
        w = Limited(plan(("f1", "subtract-feature", None)), own_files)
        f = Factory(Project.load(root), w, Gates(), say=lambda *_: None, sleep=lambda s: self.fail("no retry wait for a usage limit"))
        s = f.start("Add two functions")
        self.assertEqual(len(w.calls), 1)
        self.assertEqual(s.phase, "planning", "still resumable, not failed")
        self.assertTrue(s.note.startswith("paused"))
        self.assertEqual(getattr(f.paused, "kind", ""), "usage limit")


if __name__ == "__main__":
    unittest.main()
