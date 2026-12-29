"""f1: the builder's instructions say never to edit the backlog file."""
from __future__ import annotations

import re
import unittest

from weld import roles
from weld.gates import Gates
from weld.project import Project
from weld.roles import PROMPTS
from weld.run import Factory
from weld.worker import FakeWorker
from tests.test_factory import APPROVE, PASS, PLAN, builder, make_repo


def backlog_rules(text: str) -> list[str]:
    return [l for l in text.splitlines() if l.startswith("- ") and "backlog" in l.lower() and "never" in l.lower()]


class BuilderBacklogRuleTests(unittest.TestCase):
    def test_filled_prompt_has_the_rule_in_one_line(self):
        text = roles.prompt("builder", name="p", test="t", checks="none", protected="x", spec="s", feature_id="f1",
                            feature_title="T", acceptance="- a", feedback="")
        rules = backlog_rules(text)
        self.assertEqual(len(rules), 1)
        self.assertIn("factory ticks the backlog itself", rules[0])

    def test_no_placeholder_in_the_rule(self):
        raw = (PROMPTS / "builder.md").read_text()
        self.assertEqual(re.findall(r"\{\w+\}", backlog_rules(raw)[0]), [])

    def test_builder_receives_the_rule(self):
        root = make_repo()
        w = FakeWorker([PLAN, APPROVE, builder(), PASS])
        f = Factory(Project.load(root), w, Gates({"merge"}, ask=lambda q: "w"), say=lambda *_: None)
        f.resume(f.start("Add subtract"))
        prompts = [c["prompt"] for c in w.calls if "You are the builder" in c["prompt"]]
        self.assertTrue(prompts)
        for p in prompts:
            self.assertEqual(len(backlog_rules(p)), 1)


if __name__ == "__main__":
    unittest.main()
