"""The engine's retry wait looks for a person's pause every minute, so a pause is not missed for two minutes."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from weld import pause as pausemod
from weld.gates import Gates
from weld.pause import is_person_note
from weld.project import Project
from weld.run import RESUMABLE, Factory
from weld.worker import FakeWorker, Result

GIT = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
PLAN = {"spec": "Add subtract(a, b).", "features": [{"id": "f1", "title": "subtract", "acceptance": ["app.subtract(3, 1) == 2"]}]}
APPROVE = {"approve": True, "issues": [], "summary": "fine"}


def make_repo() -> Path:
    root = Path(tempfile.mkdtemp(prefix="factory-test-"))
    subprocess.run(GIT + ["init", "-q"], cwd=root, check=True)
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "scenarios").mkdir()
    (root / "scenarios" / "sum.md").write_text("# Adding works\nadd(1, 2) is 3.\n")
    (root / "BACKLOG.md").write_text("# Backlog\n- [ ] Add subtract\n")
    (root / "weld.toml").write_text("[project]\nname = 't'\nscenarios = 'scenarios'\nbacklog = 'BACKLOG.md'\n"
                                       "[commands]\ntest = 'true'\n[agents]\nmax_turns = 3\nmax_attempts = 2\ndaily_budget_usd = 1.0\n")
    subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
    subprocess.run(GIT + ["commit", "-q", "-m", "start"], cwd=root, check=True)
    return root


def transient() -> Result:
    """A worker failure of the kind that is tried again."""
    return Result(text="", cost_usd=0.0, turns=0, ok=False, error="429 Too Many Requests")


class RetryWaitPauseTests(unittest.TestCase):

    def setUp(self):
        self.slept: list[float] = []
        self.root = make_repo()

    def factory(self, answers: list, sleep=None) -> Factory:
        return Factory(Project.load(self.root), FakeWorker(answers), Gates(), say=lambda *_: None,
                       sleep=sleep or self.slept.append)

    def test_a_short_wait_is_one_chunk_and_the_session_is_retried(self):
        f = self.factory([transient(), transient(), PLAN, APPROVE])
        state = f.start("Add subtract")
        self.assertEqual(self.slept, [5, 30])
        self.assertEqual(state.phase, "awaiting-spec")
        self.assertEqual(len(f.worker.calls), 4)

    def test_a_long_wait_is_sliced_into_minutes(self):
        f = self.factory([transient(), transient(), transient(), PLAN, APPROVE])
        f.start("Add subtract")
        self.assertEqual(self.slept, [5, 30, 60, 60])
        self.assertEqual(len(f.worker.calls), 5)

    def test_a_pause_in_the_first_chunk_stops_the_wait(self):
        def sleep(s):
            self.slept.append(s)
            if s == 60:
                pausemod.request(self.root)
        f = self.factory([transient(), transient(), transient(), PLAN, APPROVE], sleep=sleep)
        state = f.start("Add subtract")
        self.assertEqual(self.slept, [5, 30, 60])          # one chunk of the 120 s wait
        self.assertEqual(len(f.worker.calls), 3)           # the worker is not called again
        self.assertEqual(state.phase, "planning")
        self.assertIn(state.phase, RESUMABLE)
        self.assertTrue(is_person_note(state.note), state.note)
        events = f.store.events(state.id)
        self.assertEqual([e["by"] for e in events if e["event"] == "run.paused"], ["person"])
        starts = [e for e in events if e["event"] == "step.start" and e["name"] == "retry wait"]
        dones = [e for e in events if e["event"] == "step.done" and e["name"] == "retry wait"]
        self.assertEqual(len(starts), 3)
        self.assertEqual(starts[-1]["wait"], 120)
        self.assertEqual(len(dones), 3)
        self.assertEqual(dones[-1]["outcome"], "error")

    def test_the_plan_ahead_factory_ignores_a_pause(self):
        def sleep(s):
            self.slept.append(s)
            pausemod.request(self.root)
        f = self.factory([transient(), transient(), transient(), PLAN, APPROVE], sleep=sleep)
        f.ahead = True
        s = f.store.new_run("t", "Add subtract")
        f.plan(s)
        self.assertEqual(self.slept, [5, 30, 60, 60])
        self.assertEqual(len(f.worker.calls), 5)


if __name__ == "__main__":
    unittest.main()
