"""f4: a run that touches the judge merges only if the exam scores no lower after the change than before it."""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from weld import gitops
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import FakeWorker
from tests.test_factory import APPROVE, GIT, PASS, PLAN, builder, make_repo


def judge_builder(cwd: Path, prompt: str):
    (cwd / "weld").mkdir(exist_ok=True)
    (cwd / "weld" / "roles.py").write_text("# judge change\n")
    return builder()(cwd, prompt)


def case(i, kind, outcome):
    return {"id": i, "kind": kind, "outcome": outcome}


def exam(eid, caught=2, wrong=0, **kw):
    cases = [case("c-clean", "clean", "wrongly-failed" if wrong else "passed")]
    cases += [case(f"c-{n}", "x", "caught" if n < caught else "missed") for n in range(3)]
    return {"id": eid, "status": "done", "cases": cases, **kw}


class Fake:
    """An exam_process that returns the given exam for gate-before and the given one for gate-after."""

    def __init__(self, before, after):
        self.exams = {"gate-before": before, "gate-after": after}
        self.calls = []

    def __call__(self, root, code_dir, trigger, features, max_tokens, exam_id=None):
        self.calls.append((Path(root), Path(code_dir), trigger, features, max_tokens))
        return self.exams[trigger]


class Capture(Gates):
    def __init__(self, answer="y"):
        super().__init__({"merge"}, ask=lambda q: answer)
        self.summaries = []

    def passes(self, gate, summary):
        if gate == "merge":
            self.summaries.append(summary)
        return super().passes(gate, summary)


class MergeGateJudgeTests(unittest.TestCase):
    def run_it(self, fake, build=judge_builder, gates=None):
        root = make_repo()
        gates = gates or Capture()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, build, PASS]), gates, say=lambda *_: None, exam_process=fake)
        s = f.resume(f.start("Add subtract"))
        return root, f, s, gates

    def events(self, f, s, name):
        return [e for e in f.store.events(s.id) if e["event"] == name]

    def test_equal_scores_merge(self):
        fake = Fake(exam("b"), exam("a"))
        root, f, s, gates = self.run_it(fake)
        self.assertEqual(s.phase, "merged")
        self.assertIn("judge exam: defects caught", gates.summaries[0])
        self.assertIn("clean wrongly failed", gates.summaries[0])
        ev = self.events(f, s, "judge.exam")[0]
        self.assertEqual((ev["before"], ev["after"], ev["outcome"]), ("b", "a", "ok"))
        self.assertEqual(ev["before_score"], [2, 3, 0, 1])
        self.assertEqual(ev["after_score"], [2, 3, 0, 1])

    def test_calls_use_root_and_worktree_with_the_cap(self):
        fake = Fake(exam("b"), exam("a"))
        root, f, s, _ = self.run_it(fake)
        (r1, c1, t1, n1, m1), (r2, c2, t2, n2, m2) = fake.calls
        self.assertEqual((c1.resolve(), t1), (root.resolve(), "gate-before"))
        self.assertEqual((c2.name, t2), (s.id, "gate-after"))
        self.assertEqual(m1, m2)
        self.assertEqual(m1, f.p.exam_max_tokens)

    def assert_stopped_lower(self, fake):
        root, f, s, _ = self.run_it(fake)
        self.assertEqual(s.phase, "stopped")
        self.assertTrue(s.note.startswith("judge change scored lower"))
        self.assertFalse((root / "weld").exists())
        self.assertIn(s.branch, gitops.git(root, "branch", "--list", s.branch))

    def test_fewer_caught_stops(self):
        self.assert_stopped_lower(Fake(exam("b", caught=2), exam("a", caught=1)))

    def test_more_wrongly_failed_stops(self):
        self.assert_stopped_lower(Fake(exam("b"), exam("a", wrong=1)))

    def test_missing_after_exam_stays_resumable(self):
        root, f, s, _ = self.run_it(Fake(exam("b"), None))
        self.assertEqual(s.phase, "awaiting-merge")
        self.assertIn(f"weld resume {s.id}", s.note)
        why = [e["why"] for e in self.events(f, s, "run.stopped")]
        self.assertIn(s.note, why)

    def test_token_cap_note_names_max_tokens(self):
        root, f, s, _ = self.run_it(Fake(exam("b"), exam("a", status="stopped", stopped_by="token-cap")))
        self.assertEqual(s.phase, "awaiting-merge")
        self.assertIn("max_tokens", s.note)

    def test_wait_then_resume_reuses_the_exam(self):
        fake = Fake(exam("b"), exam("a"))
        root, f, s, _ = self.run_it(fake, gates=Capture("w"))
        self.assertEqual(s.phase, "awaiting-merge")
        self.assertEqual(len(fake.calls), 2)
        g = Factory(Project.load(root), FakeWorker([]), Gates(), say=lambda *_: None, exam_process=fake)
        self.assertEqual(g.resume(g.store.load(s.id)).phase, "merged")
        self.assertEqual(len(fake.calls), 2)

    def test_no_judge_path_no_exam(self):
        fake = Fake(None, None)
        root, f, s, gates = self.run_it(fake, build=builder())
        self.assertEqual(s.phase, "merged")
        self.assertEqual(fake.calls, [])
        self.assertNotIn("judge exam", gates.summaries[0])


if __name__ == "__main__":
    unittest.main()
