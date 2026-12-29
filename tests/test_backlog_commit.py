"""f1: ticking a backlog item commits only the backlog file."""
from __future__ import annotations

import subprocess
import unittest

from weld import gitops
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import FakeWorker
from tests.test_factory import make_repo


class TickBacklogTests(unittest.TestCase):
    def test_only_the_backlog_is_committed(self):
        root = make_repo()
        (root / "notes.txt").write_text("mine\n")
        (root / "app.py").write_text("# edited\n")
        f = Factory(Project.load(root), FakeWorker([]), Gates(), say=lambda *_: None)
        f.tick_backlog("Add subtract")
        status = gitops.git(root, "status", "--porcelain").splitlines()
        self.assertIn("?? notes.txt", status)
        self.assertTrue(any(l.strip() == "M app.py" for l in status))   # git() strips the first line's space
        self.assertEqual(gitops.git(root, "show", "--name-only", "--format=", "HEAD").splitlines(), ["BACKLOG.md"])
        self.assertIn("- [x] Add subtract", (root / "BACKLOG.md").read_text())

    def test_staged_files_stay_out_of_the_commit(self):
        root = make_repo()
        (root / "app.py").write_text("# staged\n")
        subprocess.run(["git", "add", "app.py"], cwd=root, check=True)
        (root / "BACKLOG.md").write_text("# Backlog\n- [x] Add subtract\n")
        self.assertTrue(gitops.commit_paths(root, ["BACKLOG.md"], "t"))
        self.assertEqual(gitops.git(root, "show", "--name-only", "--format=", "HEAD").splitlines(), ["BACKLOG.md"])
        self.assertEqual(gitops.git(root, "diff", "--cached", "--name-only"), "app.py")

    def test_nothing_to_commit_returns_none(self):
        root = make_repo()
        self.assertIsNone(gitops.commit_paths(root, ["BACKLOG.md"], "t"))


if __name__ == "__main__":
    unittest.main()
