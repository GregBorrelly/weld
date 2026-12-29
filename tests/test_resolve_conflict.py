"""f3: Factory._resolve_conflict runs a resolver session, checks the result itself and has it re-judged."""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

from weld import gitops
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory, Stop
from weld.worker import FakeWorker
from tests.test_factory import APPROVE, GIT, PASS, PLAN, builder, make_repo

BOTH = "def add(a, b):\n    return a + b\n\n\ndef subtract(a, b):\n    return a - b\n\n\ndef rsub(a, b):\n    return b - a\n"


def sh(root, *args, check=True):
    return subprocess.run(GIT + list(args), cwd=root, check=check, capture_output=True, text=True)


def verdict(n: int = 3) -> dict:
    return {**PASS, "criteria": [{"n": i, "met": True, "evidence": f"app.py: criterion {i} holds; ran the test command"} for i in range(1, n + 1)]}


def merge_sha(prompt: str) -> str:
    return re.search(r"git merge ([0-9a-f]{40})", prompt).group(1)


def resolver(text=BOTH, extra=None, commit=True, merge=True, then=None):
    """A resolver callable: merges main, writes app.py, optionally edits other files, commits."""
    def go(cwd, prompt):
        if merge:
            sh(cwd, "merge", merge_sha(prompt), check=False)
        if text is not None:
            (cwd / "app.py").write_text(text)
        for name, body in (extra or {}).items():
            (cwd / name).write_text(body)
        if commit:
            sh(cwd, "add", "-A")
            sh(cwd, "commit", "-q", "--no-edit", "-m", "resolve")
        if then:
            raise then
        return "resolved"
    return go


class ResolveConflictTests(unittest.TestCase):
    def setup_run(self, answers, protect_backlog=False, backlog_commit=False):
        root = make_repo()
        if protect_backlog:
            toml = (root / "weld.toml").read_text().replace("protected = ['LICENSE']", "protected = ['LICENSE', 'BACKLOG.md']")
            (root / "weld.toml").write_text(toml)
            sh(root, "commit", "-q", "-am", "protect the backlog")
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates({"merge"}, ask=lambda q: "w"), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "awaiting-merge")
        if backlog_commit:
            (root / "BACKLOG.md").write_text("# Backlog\n- [x] Add subtract\n- [ ] Add multiply\n")
            sh(root, "commit", "-q", "-am", "tick the backlog")
        (root / "app.py").write_text("def add(a, b):\n    return a + b\n\n\ndef subtract(a, b):\n    return b - a\n")
        sh(root, "commit", "-q", "-am", "conflicting")
        g = Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None)
        state = g.store.load(s.id)
        self.main_head = gitops.head(root)
        return root, g, state

    def events(self, g, state, name):
        return [e for e in g.store.events(state.id) if e["event"] == name]

    def assert_untouched_main(self, root):
        self.assertEqual(gitops.head(root), self.main_head)
        self.assertEqual(gitops.git(root, "status", "--porcelain", "--untracked-files=no"), "")

    def test_correct_resolver_with_a_passing_verdict_returns(self):
        root, g, state = self.setup_run([resolver(), verdict()])
        wt = Path(state.worktree)
        before = gitops.head(wt)
        self.assertIsNone(g._resolve_conflict(state, ["app.py"]))
        self.assertEqual(state.resolving, before)
        start = self.events(g, state, "merge.resolve_start")
        self.assertEqual(len(start), 1)
        self.assertEqual(start[0]["files"], ["app.py"])
        self.assertEqual(len(self.events(g, state, "merge.resolved")), 1)
        self.assertTrue(gitops.is_ancestor(wt, self.main_head))
        self.assert_untouched_main(root)

    def test_marker_is_saved_before_the_resolver_runs(self):
        seen = []
        root, g, state = self.setup_run([])
        wt = Path(state.worktree)
        before = gitops.head(wt)

        def spy(cwd, prompt):
            seen.append(g.store.load(state.id).resolving)
            return resolver()(cwd, prompt)
        g.worker = FakeWorker([spy, verdict()])
        g._resolve_conflict(state, ["app.py"])
        self.assertEqual(seen, [before])

    def test_main_commits_to_a_protected_backlog_do_not_count(self):
        root, g, state = self.setup_run([], protect_backlog=True, backlog_commit=True)
        wt = Path(state.worktree)
        self.assertIn("BACKLOG.md", g.p.protected_paths())
        sh(wt, "merge", self.main_head, check=False)
        (wt / "app.py").write_text(BOTH)
        sh(wt, "add", "app.py")
        self.assertEqual(g._resolution_problem(wt, self.main_head), "")

    def test_resolver_that_edits_the_backlog_is_refused(self):
        bad = resolver(extra={"BACKLOG.md": "# Backlog\n- [x] Add subtract\n- [x] Add multiply\n"})
        root, g, state = self.setup_run([bad], protect_backlog=True, backlog_commit=True)
        with self.assertRaises(Stop) as c:
            g._resolve_conflict(state, ["app.py"])
        self.assertIn("BACKLOG.md", str(c.exception))
        self.assertEqual(len(g.worker.calls), 1)   # the evaluator was not asked
        self.assert_untouched_main(root)

    def test_resolution_problem_names_an_edited_backlog(self):
        root, g, state = self.setup_run([], protect_backlog=True, backlog_commit=True)
        wt = Path(state.worktree)
        sh(wt, "merge", self.main_head, check=False)
        (wt / "app.py").write_text(BOTH)
        sh(wt, "add", "app.py")
        (wt / "BACKLOG.md").write_text("changed\n")
        self.assertIn("BACKLOG.md", g._resolution_problem(wt, self.main_head))

    def test_resolver_that_does_nothing_is_dropped(self):
        root, g, state = self.setup_run([lambda cwd, prompt: "did nothing"])
        wt = Path(state.worktree)
        before = gitops.head(wt)
        with self.assertRaises(Stop):
            g._resolve_conflict(state, ["app.py"])
        self.assertEqual(gitops.head(wt), before)
        self.assertEqual(state.resolving, "")
        self.assertEqual([e["files"] for e in self.events(g, state, "merge.resolve_failed")], [["app.py"]])
        self.assertIn("app.py", state.note)
        self.assertIn(f"weld resume {state.id}", state.note)
        self.assertEqual(g.store.load(state.id).resolving, "")
        self.assert_untouched_main(root)

    def test_resolver_that_leaves_the_conflict_is_dropped(self):
        root, g, state = self.setup_run([resolver(text=None, commit=False)])
        wt = Path(state.worktree)
        with self.assertRaises(Stop) as c:
            g._resolve_conflict(state, ["app.py"])
        self.assertIn("app.py", str(c.exception))
        self.assertIn("conflicted files", state.note)
        self.assertNotEqual(sh(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode, 0)
        self.assertEqual(len(g.worker.calls), 1)

    def test_resolver_whose_tests_fail_is_never_judged(self):
        root, g, state = self.setup_run([resolver(text="def subtract(a, b):\n    return a - b\n"), verdict()])
        with self.assertRaises(Stop):
            g._resolve_conflict(state, ["app.py"])
        self.assertEqual(len(g.worker.calls), 1)
        self.assertEqual(state.resolving, "")
        self.assertEqual(len(self.events(g, state, "merge.resolve_failed")), 1)

    def test_a_failing_verdict_drops_the_resolution(self):
        bad = {**verdict(), "criteria": [{"n": 1, "met": False, "evidence": "app.py: main's change is gone"}] + verdict()["criteria"][1:]}
        root, g, state = self.setup_run([resolver(), bad])
        wt = Path(state.worktree)
        before = gitops.head(wt)
        with self.assertRaises(Stop):
            g._resolve_conflict(state, ["app.py"])
        self.assertIn("the evaluator failed the resolution", state.note)
        self.assertEqual(gitops.head(wt), before)
        self.assertEqual(state.resolving, "")

    def test_a_failed_session_stops_with_no_other_exception(self):
        root, g, state = self.setup_run([])
        with self.assertRaises(Stop) as c:
            g._resolve_conflict(state, ["app.py"])
        self.assertIn("app.py", str(c.exception))
        self.assertIn("session failed", state.note)
        self.assertEqual(state.resolving, "")

    def test_a_crash_leaves_the_marker_for_the_next_resume(self):
        root, g, state = self.setup_run([resolver(then=RuntimeError("boom"))])
        before = gitops.head(Path(state.worktree))
        with self.assertRaises(RuntimeError):
            g._resolve_conflict(state, ["app.py"])
        self.assertEqual(g.store.load(state.id).resolving, before)


if __name__ == "__main__":
    unittest.main()
