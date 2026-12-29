"""f8: the evaluator treats the factory's own test run as authoritative and runs only the tests it doubts."""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from weld import roles
from weld.gates import Gates
from weld.project import Project
from weld.report import report
from weld.run import Factory
from weld.worker import FakeWorker, Result
from tests.test_factory import APPROVE, PASS, PLAN, builder, make_repo

ONE = "python3 -m unittest"


def evaluator(commands, verdict=PASS):
    """A scripted evaluator answer that also reports the Bash commands its session typed."""
    def go(cwd: Path, prompt: str) -> Result:
        return Result(text=json.dumps(verdict), cost_usd=0.01, turns=1, ok=True, commands=commands, denials=[])
    return go


def run(answers, without=(), test_cmd=None):
    root = make_repo() if test_cmd is None else make_repo(test_cmd)
    f = Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None, without=without)
    return f, f.resume(f.start("Add subtract"))


def write_toml(extra_commands: str, test: str) -> Project:
    root = Path(tempfile.mkdtemp(prefix="factory-trust-"))
    (root / "weld.toml").write_text(f"[commands]\ntest = '{test}'\n{extra_commands}")
    return Project.load(root)


class TestOneSetting(unittest.TestCase):
    def test_a_python_test_command_defaults_to_unittest(self):
        self.assertEqual(write_toml("", "python3 scripts/partest.py").test_one, ONE)
        self.assertEqual(write_toml("", "python -m pytest").test_one, ONE)

    def test_another_test_command_has_no_default(self):
        self.assertIsNone(write_toml("", "npm test").test_one)

    def test_an_explicit_value_wins_and_must_be_a_string(self):
        self.assertEqual(write_toml("test_one = 'npx jest'\n", "npm test").test_one, "npx jest")
        with self.assertRaises(ValueError):
            write_toml("test_one = 3\n", "npm test")

    def test_this_repository_gets_unittest(self):
        self.assertEqual(Project.load(Path(__file__).resolve().parent.parent).test_one, ONE)


class TrustTextTests(unittest.TestCase):
    def evaluator_prompt(self, f):
        return next(c for c in f.worker.calls if "Per-criterion verdict" in c["prompt"])

    def test_trust_on_tells_the_evaluator_the_run_is_authoritative(self):
        f, s = run([PLAN, APPROVE, builder(), evaluator([{"id": "t", "command": f"{ONE} tests.test_x"}])])
        self.assertEqual(s.phase, "merged")
        prompt = self.evaluator_prompt(f)["prompt"]
        self.assertIn("exited 0", prompt)
        self.assertIn("authoritative", prompt)
        self.assertIn("do not run the whole test command again", prompt)
        self.assertIn(f"`{ONE} tests.test_<topic>`", prompt)
        self.assertIn("say in your summary which ones you ran and why", prompt)
        self.assertIn(f"- `{ONE} tests.test_<topic> 2>&1 | tail -60`", prompt)
        self.assertNotIn("test_<topic>", roles.allowed_commands_text(f.p, Path(s.worktree), "abc"))

    def test_trust_on_allows_the_single_module_form(self):
        f, s = run([PLAN, APPROVE, builder(), evaluator([])])
        tools = self.evaluator_prompt(f)["tools"]
        self.assertIn(f"Bash({ONE}:*)", tools)
        self.assertTrue(roles.allows(tools, f"{ONE} tests.test_x 2>&1 | tail -60"))
        text = roles.allowed_commands_text(f.p, Path(s.worktree), "abc", trust=True)
        self.assertIn(f"- `{ONE} tests.test_<topic> 2>&1 | tail -60`", text)
        for cmd in re.findall(r"^- `([^`]+)`$", text, re.M):
            self.assertTrue(roles.allows(tools, cmd.replace("<topic>", "x")), cmd)
        self.assertTrue(text.startswith(roles.allowed_commands_text(f.p, Path(s.worktree), "abc")))

    def test_trust_off_leaves_the_prompt_and_tools_as_before(self):
        f, s = run([PLAN, APPROVE, builder(), evaluator([])], without=["trust"])
        call = self.evaluator_prompt(f)
        self.assertNotIn("authoritative", call["prompt"])
        self.assertNotIn("tests.test_<topic>", call["prompt"])
        self.assertNotIn(f"Bash({ONE}:*)", call["tools"])
        base = re.search(r"`git diff (\w+)\.\.HEAD`", call["prompt"]).group(1)
        self.assertIn(roles.allowed_commands_text(f.p, Path(s.worktree), base, trust=False), call["prompt"])
        self.assertNotIn(f"Bash({ONE}:*)", roles.evaluator_tools(f.p, trust=False))
        self.assertNotIn("test_<topic>", roles.allowed_commands_text(f.p, Path(s.worktree), "abc", trust=False))

    def test_no_test_one_means_nothing_is_added(self):
        p = write_toml("", "npm test")
        self.assertNotIn("Bash(None:*)", roles.evaluator_tools(p, trust=True))
        self.assertEqual(roles.allowed_commands_text(p, Path("/tmp/wt"), "abc", trust=True),
                         roles.allowed_commands_text(p, Path("/tmp/wt"), "abc"))


class SelfTestTests(unittest.TestCase):
    def test_a_single_module_run_counts_and_trusted_is_recorded(self):
        typed = [{"id": "t1", "command": f"{ONE} tests.test_x 2>&1 | tail -60"}]
        f, s = run([PLAN, APPROVE, builder(), evaluator(typed)])
        v = s.features[0].verdicts[-1]
        self.assertTrue(v["self_test"]["ran"])
        self.assertTrue(v["self_test"]["trusted"])
        self.assertNotIn("unverified", v)
        self.assertEqual([e for e in f.store.events(s.id) if e["event"] == "verdict.unverified"], [])

    def test_a_denied_single_module_run_does_not_count(self):
        typed = [{"id": "t1", "command": f"{ONE} tests.test_x"}]

        def go(cwd, prompt):
            return Result(text=json.dumps(PASS), cost_usd=0.01, turns=1, ok=True, commands=typed,
                          denials=[{"id": "t1", "tool": "Bash", "input": {"command": "x"}}])
        f, s = run([PLAN, APPROVE, builder(), go])
        v = s.features[0].verdicts[-1]
        self.assertFalse(v["self_test"]["ran"])
        self.assertTrue(v["unverified"])

    def test_a_pass_that_ran_no_test_is_still_flagged(self):
        f, s = run([PLAN, APPROVE, builder(), evaluator([{"id": "t1", "command": "git log"}])])
        v = s.features[0].verdicts[-1]
        self.assertFalse(v["self_test"]["ran"])
        self.assertTrue(v["self_test"]["trusted"])
        self.assertTrue(v["unverified"])
        events = [e for e in f.store.events(s.id) if e["event"] == "verdict.unverified"]
        self.assertEqual([(e["feature"], e["blocked"]) for e in events], [("f1", False)])
        self.assertIn("  - flag: passed without the evaluator running the test command itself", report(f.store, s).splitlines())

    def test_with_trust_off_a_single_module_run_does_not_count(self):
        typed = [{"id": "t1", "command": f"{ONE} tests.test_x"}]
        f, s = run([PLAN, APPROVE, builder(), evaluator(typed)], without=["trust"])
        v = s.features[0].verdicts[-1]
        self.assertFalse(v["self_test"]["ran"])
        self.assertFalse(v["self_test"]["trusted"])
        self.assertTrue(v["unverified"])


class ProtectionsTests(unittest.TestCase):
    def test_a_failing_test_command_with_trust_on_fails_before_any_evaluator_session(self):
        broken = builder("def subtract(a, b):\n    return a + b\n\ndef add(a, b):\n    return 0\n")
        f, s = run([PLAN, APPROVE, broken, broken])
        self.assertTrue(f._on(s, "trust"))
        self.assertEqual(s.features[0].status, "failed")
        self.assertIn("exits 1", s.features[0].verdicts[0]["issues"][0])
        started = [e["role"] for e in f.store.events(s.id) if e["event"] == "agent.start"]
        self.assertNotIn("evaluator", started)
        self.assertIn("builder", started)


if __name__ == "__main__":
    unittest.main()
