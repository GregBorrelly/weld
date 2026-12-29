"""f4: the merge gate drops unjudged resolutions first, resolves on conflict, and merges again."""
from __future__ import annotations

import unittest
from pathlib import Path

from weld import gitops
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import FakeWorker
from tests.test_factory import APPROVE, PASS, PLAN, builder, make_repo
from tests.test_resolve_conflict import BOTH, resolver, sh, verdict

CONFLICT = "def add(a, b):\n    return a + b\n\n\ndef subtract(a, b):\n    return b - a\n"


class MergeGateResolveTests(unittest.TestCase):
    def setup_run(self, conflict=True):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates({"merge"}, ask=lambda q: "w"), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "awaiting-merge")
        self.before = gitops.head(root)
        if conflict:
            (root / "app.py").write_text(CONFLICT)
            sh(root, "commit", "-q", "-am", "conflicting")
        return root, s.id

    def resume(self, root, rid, answers, gates=None):
        g = Factory(Project.load(root), FakeWorker(answers), gates or Gates(), say=lambda *_: None)
        return g, g.resume(g.store.load(rid))

    def names(self, g, rid):
        return [e["event"] for e in g.store.events(rid)]

    def merge_steps(self, g, rid):
        return [i for i, e in enumerate(g.store.events(rid)) if e["event"] == "step.start" and e.get("name") == "merge"]

    def assert_clean_main(self, root):
        self.assertFalse((root / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(gitops.git(root, "status", "--porcelain", "--untracked-files=no"), "")

    def test_resolved_end_to_end(self):
        root, rid = self.setup_run()
        g, s = self.resume(root, rid, [resolver(), verdict()])
        self.assertEqual(s.phase, "merged")
        self.assertEqual((root / "app.py").read_text(), BOTH)
        self.assert_clean_main(root)
        self.assertEqual(s.resolving, "")
        names = self.names(g, rid)
        self.assertEqual(names.count("merge.conflict"), 1)
        order = [names.index(n) for n in ("merge.conflict", "merge.resolve_start", "merge.resolved", "run.merged")]
        self.assertEqual(order, sorted(order))

    def test_failed_resolution_stops_resumably(self):
        root, rid = self.setup_run()
        head = gitops.head(root)
        g, s = self.resume(root, rid, [lambda cwd, prompt: "nothing"])
        self.assertEqual(s.phase, "awaiting-merge")
        self.assertIn("app.py", s.note)
        self.assertIn(f"weld resume {rid}", s.note)
        self.assertEqual(gitops.head(root), head)
        self.assert_clean_main(root)
        self.assertIn("run.stopped", self.names(g, rid))

    def test_second_conflict_stops(self):
        root, rid = self.setup_run()

        def again(cwd, prompt):
            resolver()(cwd, prompt)
            (root / "app.py").write_text(CONFLICT.replace("b - a", "0"))
            sh(root, "commit", "-q", "-am", "main moved on")
            return "resolved"
        g, s = self.resume(root, rid, [again, verdict()])
        self.assertEqual(s.phase, "awaiting-merge")
        self.assertEqual(self.names(g, rid).count("merge.conflict"), 2)
        for part in ("still conflicted", "app.py", f"weld resume {rid}"):
            self.assertIn(part, s.note)
        self.assert_clean_main(root)
        self.assertEqual(s.resolving, "")

    def test_killed_resolver_is_dropped_on_resume(self):
        root, rid = self.setup_run()
        g = Factory(Project.load(root), FakeWorker([resolver(extra={"unjudged.txt": "x\n"}, then=RuntimeError("killed"))]), Gates(), say=lambda *_: None)
        with self.assertRaises(RuntimeError):
            g.resume(g.store.load(rid))
        self.assertTrue(g.store.load(rid).resolving)
        sh(root, "reset", "-q", "--hard", self.before)
        h, s = self.resume(root, rid, [])
        self.assertEqual(s.phase, "merged")
        self.assertFalse((root / "unjudged.txt").exists())
        names = self.names(h, rid)
        dropped = names.index("merge.resolve_dropped")
        self.assertLess(dropped, [i for i in self.merge_steps(h, rid) if i > dropped][0])

    def test_cleanup_comes_before_the_gate(self):
        root, rid = self.setup_run(conflict=False)
        g0 = Factory(Project.load(root), FakeWorker([]), Gates(), say=lambda *_: None)
        state = g0.store.load(rid)
        wt = Path(state.worktree)
        state.resolving = gitops.head(wt)
        (wt / "unjudged.txt").write_text("x\n")
        sh(wt, "add", "-A")
        sh(wt, "commit", "-q", "-m", "unjudged")
        g0.store.save(state)
        g, s = self.resume(root, rid, [], Gates({"merge"}, ask=lambda q: "w"))
        names = self.names(g, rid)
        self.assertLess(names.index("merge.resolve_dropped"), names.index("gate.merge", names.index("merge.resolve_dropped")))
        self.assertEqual(self.merge_steps(g, rid), [])
        self.assertFalse((wt / "unjudged.txt").exists())
        self.assertEqual(g.store.load(rid).resolving, "")


if __name__ == "__main__":
    unittest.main()
