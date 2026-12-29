"""autoexam: when an automatic exam is due, and starting it in the background."""
from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

from weld import autoexam, jobs
from weld.state import Store
from tests.test_factory import GIT, make_repo


def commit(root: Path, name: str, text: str = "x\n") -> str:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
    subprocess.run(GIT + ["commit", "-q", "-m", f"change {name}"], cwd=root, check=True)
    return subprocess.run(GIT + ["rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def merged_run(root: Path, name: str = "README.md", phase: str = "merged", sha: bool = True) -> str:
    store = Store(root)
    state = store.new_run("t", "brief")
    head = commit(root, name, f"{state.id}\n")
    state.phase = phase
    store.save(state)
    if sha:
        store.log(state, "run.merged", sha=head)
    return state.id


class FakePopen:
    def __init__(self, raises=False):
        self.calls, self.raises = [], raises

    def __call__(self, cmd, **kw):
        if self.raises:
            raise OSError("no fork")
        self.calls.append((cmd, kw))


class Due(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()

    def test_not_merged_or_no_sha(self):
        self.assertIsNone(autoexam.due(self.root, merged_run(self.root, "weld/roles.py", phase="failed")))
        self.assertIsNone(autoexam.due(self.root, merged_run(self.root, "weld/roles.py", sha=False)))

    def test_judge_and_readme(self):
        self.assertEqual(autoexam.due(self.root, merged_run(self.root, "weld/roles.py")), "judge")
        self.assertIsNone(autoexam.due(self.root, merged_run(self.root, "README.md")))

    def test_last_run(self):
        rid = merged_run(self.root, "weld/roles.py")
        autoexam.save_state(self.root, {"merged_seen": 0, "last_run": rid, "last_exam": "e"})
        self.assertIsNone(autoexam.due(self.root, rid))

    def test_tenth_then_eleventh(self):
        for _ in range(9):
            merged_run(self.root)
        rid = merged_run(self.root)
        self.assertEqual(autoexam.due(self.root, rid), "tenth")
        autoexam.after_merge(self.root, rid, say=lambda m: None, popen=FakePopen())
        self.assertEqual(json.loads(autoexam.state_path(self.root).read_text())["merged_seen"], 10)
        self.assertIsNone(autoexam.due(self.root, merged_run(self.root)))

    def test_two_merged_at_once_fire_once(self):
        for _ in range(9):
            merged_run(self.root)
        a, b = merged_run(self.root), merged_run(self.root)   # 11 merged; the exam fires for the first only
        pop = FakePopen()
        autoexam.after_merge(self.root, a, say=lambda m: None, popen=pop)
        autoexam.after_merge(self.root, b, say=lambda m: None, popen=pop)
        self.assertEqual(len(pop.calls), 1)


class Start(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()

    def test_command(self):
        pop = FakePopen()
        exam_id = autoexam.start(self.root, "judge", popen=pop)
        cmd, kw = pop.calls[0]
        self.assertEqual(cmd[3:5], ["exam", str(self.root)])
        for flag in ("--trigger", "--id", "--features", "--max-tokens"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--trigger") + 1], "auto")
        self.assertEqual(cmd[cmd.index("--id") + 1], exam_id)
        self.assertTrue(kw["start_new_session"])
        self.assertTrue((self.root / ".weld" / "exams" / "auto.log").exists())

    def test_running_exam_job_skips(self):
        job = jobs.Job(self.root, "j1", "exam")
        job.dir.mkdir(parents=True)
        job.log("job.start", kind="exam", title="t", pid=os.getpid())
        rid = merged_run(self.root, "weld/roles.py")
        pop = FakePopen()
        self.assertIsNone(autoexam.start(self.root, "judge", popen=pop))
        autoexam.after_merge(self.root, rid, say=lambda m: None, popen=pop)
        self.assertEqual(pop.calls, [])
        self.assertFalse(autoexam.state_path(self.root).exists())


class AfterMerge(unittest.TestCase):
    def test_says_and_never_raises(self):
        root = make_repo()
        rid = merged_run(root, "weld/roles.py")
        said = []
        autoexam.after_merge(root, rid, say=said.append, popen=FakePopen())
        self.assertRegex(said[0], r"^automatic exam \d{8}-\d{6}-[0-9a-f]{4} started \(judge\)$")
        rid2 = merged_run(root, "weld/roles.py")
        said = []
        autoexam.after_merge(root, rid2, say=said.append, popen=FakePopen(raises=True))
        self.assertEqual(len(said), 1)
        self.assertIn("not started", said[0])


if __name__ == "__main__":
    unittest.main()
