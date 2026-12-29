"""A refused plan is revised by the planner, given the plan it wrote, not written again from nothing (17 Dec 2026)."""
from __future__ import annotations

import unittest

from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import FakeWorker
from tests.test_factory import APPROVE, PASS, PLAN, builder, make_repo

REFUSE = {"approve": False, "issues": ["f1 does not say which file holds subtract"], "summary": "name the file"}


class PlanRevisionTests(unittest.TestCase):
    def run_with(self, answers):
        f = Factory(Project.load(make_repo()), FakeWorker(answers), Gates(), None, say=lambda *_: None, sleep=lambda s: None)
        return f, f.start("Add subtract")

    def test_the_second_planner_is_given_the_refused_plan_and_the_issues(self):
        plan2 = {**PLAN, "spec": "Add subtract(a, b) to app.py."}
        f, s = self.run_with([PLAN, REFUSE, plan2, APPROVE, builder(), PASS])
        first, second = f.worker.calls[0]["prompt"], f.worker.calls[2]["prompt"]
        self.assertNotIn("This is a revision", first)
        self.assertIn("This is a revision", second)
        self.assertIn('"spec": "Add subtract(a, b)."', second)          # the refused plan itself, as JSON
        self.assertIn("app.subtract(3, 1) == 2", second)                # with its features' acceptance criteria
        self.assertIn("f1 does not say which file holds subtract", second)
        self.assertEqual(s.spec, plan2["spec"])

    def test_an_approved_first_plan_is_never_called_a_revision(self):
        f, s = self.run_with([PLAN, APPROVE, builder(), PASS])
        self.assertNotIn("This is a revision", f.worker.calls[0]["prompt"])


if __name__ == "__main__":
    unittest.main()
