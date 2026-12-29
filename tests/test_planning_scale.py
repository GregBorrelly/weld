"""Planning and review that scale: candidate plans, review by lens, planning by area, planning the next item ahead."""
from __future__ import annotations

import json
import subprocess
import threading
import unittest
from pathlib import Path

from weld import roles, run as runmod
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import Result

from test_factory import GIT, make_repo
from test_parallel import own_files

OK = {"approve": True, "issues": [], "summary": "fine"}
VERDICT = {"pass": True, "score": 9, "issues": [], "scenarios": [], "summary": "good",
           "criteria": [{"n": 1, "met": True, "evidence": "the file is there; `python3 -c 'import app'` exits 0"}]}


def feats(*rows):
    return [dict({"id": i, "title": t, "acceptance": [f"{t} works"]}, **({} if a is None else {"after": a})) for i, t, a in rows]


class Scripted:
    """Answers by role; the planner and the reviewer are functions of the prompt, so parallel calls need no order."""

    def __init__(self, planner, reviewer=lambda prompt: OK, lead=None):
        self.planner, self.reviewer, self.lead = planner, reviewer, lead
        self.calls, self.lock = [], threading.Lock()

    def run(self, cwd, prompt, *, tools, max_turns, schema=None, **kw) -> Result:
        role = {id(roles.PLAN_SCHEMA): "planner", id(roles.AREAS_SCHEMA): "lead", id(roles.REVIEW_SCHEMA): "reviewer",
                id(roles.VERDICT_SCHEMA): "evaluator"}.get(id(schema), "builder")
        with self.lock:
            self.calls.append({"role": role, "prompt": prompt, "cwd": str(cwd)})
        if role == "planner":
            text = json.dumps(self.planner(prompt))
        elif role == "lead":
            text = json.dumps(self.lead(prompt))
        elif role == "reviewer":
            text = json.dumps(self.reviewer(prompt))
        elif role == "evaluator":
            text = json.dumps(VERDICT)
        else:
            text = own_files(cwd, prompt)
        return Result(text=text, cost_usd=0.01, turns=1, ok=True)

    def n(self, role):
        return sum(1 for c in self.calls if c["role"] == role)


def repo(**agents) -> Path:
    root = make_repo()
    with (root / "weld.toml").open("a") as f:
        for k, v in agents.items():
            f.write(f"{k} = {json.dumps(v)}\n")
    if agents:
        subprocess.run(GIT + ["commit", "-q", "-am", "config"], cwd=root, check=True)
    return root


def factory(root, worker) -> Factory:
    return Factory(Project.load(root), worker, Gates(), say=lambda *_: None)


WIDE = {"spec": "WIDE plan.", "features": feats(("f1", "subtract-feature", []), ("f2", "multiply-feature", []))}
CHAIN = {"spec": "CHAIN plan.", "features": feats(("f1", "subtract-feature", []), ("f2", "multiply-feature", ["f1"]))}


class CandidatePlanTests(unittest.TestCase):
    def test_several_plans_are_written_at_once_and_the_one_with_most_at_once_is_used(self):
        root = repo(planners=3)
        w = Scripted(lambda p: WIDE if "most features that can be built at the same time" in p else CHAIN)
        f = factory(root, w)
        s = f.start("Add two functions")
        self.assertEqual((w.n("planner"), w.n("reviewer")), (3, 3))
        self.assertEqual(s.spec, "WIDE plan.")
        ev = [e for e in f.store.events(s.id) if e["event"] == "plan.candidates"]
        self.assertEqual((ev[0]["written"], ev[0]["approved"]), (3, 3))

    def test_a_refusal_costs_no_extra_round_when_another_plan_is_approved(self):
        root = repo(planners=3)
        refuse = {"approve": False, "issues": ["too big"], "summary": "no"}
        w = Scripted(lambda p: WIDE if "smallest features" in p else CHAIN, reviewer=lambda p: OK if "WIDE plan." in p else refuse)
        s = factory(root, w).start("Add two functions")
        self.assertEqual(s.phase, "awaiting-spec")
        self.assertEqual(w.n("planner"), 3, "one round of three, not a second round")
        self.assertEqual(s.spec, "WIDE plan.")

    def test_one_planner_is_the_old_behaviour(self):
        root = repo()
        w = Scripted(lambda p: CHAIN)
        s = factory(root, w).start("Add two functions")
        self.assertEqual((w.n("planner"), w.n("reviewer")), (1, 1))
        self.assertEqual(s.features[1].after, ["f1"])


class ReviewByLensTests(unittest.TestCase):
    BIG = {"spec": "Big.", "features": feats(("f1", "a", []), ("f2", "b", []), ("f3", "c", []))}

    def test_a_large_plan_is_read_by_three_reviewers_and_one_refusal_sends_it_back(self):
        root = repo(review_lenses_over=2)
        seen = {"n": 0}

        def reviewer(prompt):
            if "ONE thing only: size" in prompt:
                seen["n"] += 1
                if seen["n"] == 1:
                    return {"approve": False, "issues": ["f2 is too big"], "summary": "split f2"}
            return OK

        w = Scripted(lambda p: self.BIG, reviewer=reviewer)
        f = factory(root, w)
        s = f.start("Do a big thing")
        self.assertEqual(s.phase, "awaiting-spec")
        self.assertEqual((w.n("planner"), w.n("reviewer")), (2, 6))
        second = [c for c in w.calls if c["role"] == "planner"][1]["prompt"]
        self.assertIn("[size] f2 is too big", second)
        lenses = [e.get("lenses") for e in f.store.events(s.id) if e["event"] == "spec.reviewed"]
        self.assertEqual(lenses[0], ["size", "checkable", "independent"])

    def test_a_small_plan_has_one_reviewer(self):
        root = repo(review_lenses_over=8)
        w = Scripted(lambda p: self.BIG)
        factory(root, w).start("Do a thing")
        self.assertEqual(w.n("reviewer"), 1)


class PlanByAreaTests(unittest.TestCase):
    def test_a_lead_splits_the_item_and_each_area_is_planned_at_once(self):
        root = repo(area_planners=3)
        lead = lambda p: {"spec": "Overall.", "areas": [{"name": "core", "scope": "the arithmetic", "needs": []},
                                                        {"name": "ui", "scope": "the page", "must_not_touch": "app.py", "needs": ["core"]}]}
        planner = lambda p: {"spec": "area spec", "features": feats(("f1", "first", []), ("f2", "second", None))}
        w = Scripted(planner, lead=lead)
        f = factory(root, w)
        s = f.start("Build a calculator")
        self.assertEqual((w.n("lead"), w.n("planner")), (1, 2))
        self.assertEqual([x.id for x in s.features], ["core-f1", "core-f2", "ui-f1", "ui-f2"])
        self.assertEqual(s.features[0].after, [])
        self.assertEqual(s.features[1].after, ["core-f1"], "inside an area an unstated order is the written order")
        self.assertEqual(s.features[2].after, ["core-f1", "core-f2"], "an area that needs another waits for all of it")
        self.assertEqual(s.features[3].after, ["core-f1", "core-f2", "ui-f1"])
        self.assertIn("## Area: ui", s.spec)
        area_prompt = [c for c in w.calls if c["role"] == "planner"][0]["prompt"]
        self.assertIn("ONE AREA", area_prompt)

    def test_a_single_area_is_planned_the_ordinary_way(self):
        root = repo(area_planners=3)
        w = Scripted(lambda p: CHAIN, lead=lambda p: {"spec": "x", "areas": [{"name": "all", "scope": "everything"}]})
        s = factory(root, w).start("Small thing")
        self.assertEqual((w.n("lead"), w.n("planner")), (1, 1))
        self.assertEqual([x.id for x in s.features], ["f1", "f2"])


class PlanAheadTests(unittest.TestCase):
    def setUp(self):
        runmod._AHEAD.clear()

    def wait(self):
        for th in list(runmod._AHEAD.values()):
            th.join(20)

    def test_the_next_item_is_planned_while_this_one_builds_and_its_plan_is_used(self):
        root = repo(plan_ahead=True)                      # the test backlog: "Add subtract", then "Add multiply"
        w = Scripted(lambda p: {"spec": "One function.", "features": feats(("f1", "subtract-feature" if "Add subtract" in p else "multiply-feature", []))})
        f = factory(root, w)
        s1 = f.resume(f.start("Add subtract"))
        self.assertEqual(s1.phase, "merged")
        self.wait()
        self.assertEqual(w.n("planner"), 2, "the second item was planned during the first")
        planned = json.loads((root / ".weld" / "planned.json").read_text())
        self.assertIn("Add multiply", planned)
        f2 = factory(root, w)
        s2 = f2.start("Add multiply")
        self.assertEqual(s2.id, planned["Add multiply"]["run"])
        self.assertEqual(w.n("planner"), 2, "no second planning of the same item")
        self.assertIn("plan.reused", [e["event"] for e in f2.store.events(s2.id)])
        self.assertEqual(f2.resume(s2).phase, "merged")
        self.assertTrue((root / "mul.py").exists())

    def test_a_plan_made_ahead_is_dropped_when_the_files_it_names_changed(self):
        root = repo(plan_ahead=True)
        w = Scripted(lambda p: {"spec": "Edit sub.py and mul.py.", "features": feats(("f1", "subtract-feature" if "Add subtract" in p else "multiply-feature", []))})
        f = factory(root, w)
        f.resume(f.start("Add subtract"))                 # merges sub.py, which the plan made ahead names
        self.wait()
        f2 = factory(root, w)
        s2 = f2.start("Add multiply")
        self.assertEqual(w.n("planner"), 3, "planned again, against the code as it now is")
        old = [r for r in f2.store.list_runs() if r.phase == "stopped"]
        self.assertTrue(old and "changed before it was built" in old[0].note)
        self.assertEqual(s2.phase, "awaiting-spec")

    def test_off_unless_asked_for(self):
        root = repo()
        w = Scripted(lambda p: {"spec": "One.", "features": feats(("f1", "subtract-feature", []))})
        f = factory(root, w)
        f.resume(f.start("Add subtract"))
        self.assertEqual(w.n("planner"), 1)
        self.assertFalse((root / ".weld" / "planned.json").exists())


if __name__ == "__main__":
    unittest.main()
