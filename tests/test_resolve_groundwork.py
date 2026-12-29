"""f2: groundwork for the conflict resolver: RunState.resolving, git helpers, resolver prompt and tools."""
from __future__ import annotations

import json
import re
import unittest

from weld import gitops, roles
from weld.project import Project
from weld.state import RunState
from tests.test_factory import GIT, make_repo
import subprocess


def sh(root, *args):
    subprocess.run(GIT + list(args), cwd=root, check=True, capture_output=True)


class ResolvingFieldTests(unittest.TestCase):
    def test_default_is_empty(self):
        self.assertEqual(RunState(id="x", project="p", brief="b", created=0).resolving, "")

    def test_older_json_without_the_key_loads(self):
        s = RunState(id="x", project="p", brief="b", created=0)
        d = json.loads(s.to_json())
        del d["resolving"]
        self.assertEqual(RunState.from_json(json.dumps(d)).resolving, "")

    def test_round_trip_keeps_a_value(self):
        s = RunState(id="x", project="p", brief="b", created=0, resolving="abc123")
        self.assertEqual(RunState.from_json(s.to_json()).resolving, "abc123")


class GitHelperTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()
        self.main = gitops.current_branch(self.root)
        self.old = gitops.head(self.root)

    def commit(self, text, msg):
        (self.root / "app.py").write_text(text)
        sh(self.root, "commit", "-q", "-am", msg)

    def test_is_ancestor(self):
        self.commit("x = 1\n", "next")
        self.assertTrue(gitops.is_ancestor(self.root, self.old))
        self.assertTrue(gitops.is_ancestor(self.root, self.old, "HEAD"))
        sh(self.root, "checkout", "-q", "-b", "other", self.old)
        self.commit("x = 2\n", "other")
        other = gitops.head(self.root)
        sh(self.root, "checkout", "-q", self.main)
        self.assertFalse(gitops.is_ancestor(self.root, other))

    def test_unmerged_files_during_a_conflict(self):
        self.assertEqual(gitops.unmerged_files(self.root), [])
        sh(self.root, "checkout", "-q", "-b", "side")
        self.commit("x = 1\n", "side")
        sh(self.root, "checkout", "-q", self.main)
        self.commit("x = 2\n", "main")
        with self.assertRaises(RuntimeError):
            gitops.git(self.root, "merge", "side")
        self.assertEqual(gitops.unmerged_files(self.root), ["app.py"])
        gitops.git(self.root, "merge", "--abort")
        self.assertEqual(gitops.unmerged_files(self.root), [])


class ResolverRoleTests(unittest.TestCase):
    def test_tools_include_builder_tools_and_git_merge(self):
        p = Project.load(make_repo())
        tools = roles.resolver_tools(p)
        for t in roles.builder_tools(p):
            self.assertIn(t, tools)
        self.assertTrue(roles.allows(tools, "git merge abc123"))
        self.assertFalse(roles.allows(roles.builder_tools(p), "git merge abc123"))

    def test_prompt_is_filled(self):
        text = roles.prompt("resolver", name="proj", test="run-tests", checks="lint", protected="LICENSE, weld.toml",
                            branch="factory/x", main="main", main_sha="abc123", files="app.py")
        self.assertIn("git merge abc123", text)
        self.assertIn("app.py", text)
        self.assertIn("LICENSE, weld.toml", text)
        self.assertIn("backlog", text)
        for name in ("name", "test", "checks", "protected", "branch", "main", "main_sha", "files"):
            self.assertNotIn("{" + name + "}", text)
        self.assertEqual(re.findall(r"\{\w+\}", text), [])


if __name__ == "__main__":
    unittest.main()
