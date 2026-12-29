"""f2: a conflicting merge into main is aborted, the run stays at awaiting-merge, and resume tries again."""
from __future__ import annotations

import subprocess
import unittest

from weld import gitops
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import FakeWorker
from tests.test_factory import APPROVE, GIT, PASS, PLAN, builder, make_repo


def commit_app(root, text: str, message: str) -> None:
    (root / "app.py").write_text(text)
    subprocess.run(GIT + ["commit", "-q", "-am", message], cwd=root, check=True)


class MergeConflictTests(unittest.TestCase):
    def test_conflict_is_aborted_and_resume_merges_once_main_is_fixed(self):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates({"merge"}, ask=lambda q: "w"), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "awaiting-merge")
        before = gitops.head(root)
        commit_app(root, (root / "app.py").read_text() + "\n\ndef subtract(a, b):\n    return b - a\n", "conflicting")
        g = Factory(Project.load(root), FakeWorker([]), Gates(), say=lambda *_: None)
        s = g.resume(g.store.load(s.id))
        self.assertFalse((root / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(gitops.git(root, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertEqual(s.phase, "awaiting-merge")
        self.assertIn("app.py", s.note)
        self.assertIn(f"weld resume {s.id}", s.note)
        events = [e for e in g.store.events(s.id) if e["event"] == "merge.conflict"]
        self.assertEqual([e["files"] for e in events], [["app.py"]])
        subprocess.run(GIT + ["reset", "-q", "--hard", before], cwd=root, check=True)   # undo the conflicting commit
        h = Factory(Project.load(root), FakeWorker([]), Gates(), say=lambda *_: None)
        self.assertEqual(h.resume(h.store.load(s.id)).phase, "merged")

    def test_merge_raises_naming_branch_and_files(self):
        root = make_repo()
        main = gitops.current_branch(root)
        subprocess.run(GIT + ["checkout", "-q", "-b", "side"], cwd=root, check=True)
        commit_app(root, "x = 1\n", "side")
        subprocess.run(GIT + ["checkout", "-q", main], cwd=root, check=True)
        commit_app(root, "x = 2\n", "main")
        with self.assertRaises(RuntimeError) as c:
            gitops.merge(root, "side", "m")
        self.assertIn("side", str(c.exception))
        self.assertIn("app.py", str(c.exception))
        self.assertFalse((root / ".git" / "MERGE_HEAD").exists())


if __name__ == "__main__":
    unittest.main()
