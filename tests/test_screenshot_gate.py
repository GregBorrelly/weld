"""Screenshots and the rubric only for visual features or diffs that touch `[commands] visual_paths`.

Temp projects with a tiny committed screenshot script; never this repo's command, never a real Chrome.
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from weld import roles
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from tests.test_factory import (APPROVE, GIT, PASS, PLAN, SHOT_PNGS, VISUAL_PLAN, FakeWorker, builder, make_repo, rubric)


def project(extra: str = "", screenshot: bool = True) -> Path:
    root = make_repo()
    (root / "shot.py").write_text(SHOT_PNGS)
    toml = root / "weld.toml"
    lines = ("screenshot = 'python3 shot.py'\n" if screenshot else "") + extra
    toml.write_text(toml.read_text().replace("[agents]", lines + "[agents]"))
    subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
    subprocess.run(GIT + ["commit", "-q", "-m", "screenshot command"], cwd=root, check=True)
    return root


def builder_writing(path: str):
    """A builder that changes app.py and also writes one more file."""
    base = builder()

    def go(cwd: Path, prompt: str):
        target = cwd / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n")
        return base(cwd, prompt)
    return go


def run(root: Path, answers: list):
    f = Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None)
    s = f.resume(f.start("Add subtract"))
    return f, s, f.store.events(s.id)


def step_names(events: list[dict]) -> list[str]:
    return [e["name"] for e in events if e["event"] == "step.start"]


class ScreenshotGateTests(unittest.TestCase):
    def test_visual_feature_is_screenshotted_with_the_rubric(self):
        root = project()
        f, s, events = run(root, [VISUAL_PLAN, APPROVE, builder(), dict(PASS, rubric=rubric())])
        self.assertEqual(s.phase, "merged")
        self.assertEqual(step_names(events).count("screenshot command"), 1)
        shots = root / ".weld" / "runs" / s.id / "f1-attempt1-shots"
        self.assertTrue((shots / "a.png").exists())
        prompt = f.worker.calls[3]["prompt"]
        self.assertIn(str((shots / "a.png").resolve()), prompt)
        self.assertIn(roles.rubric_text(), prompt)
        self.assertFalse([e for e in events if e["event"] == "screenshot.skipped"])
        self.assertFalse([e for e in events if e["event"] == "screenshot.visual_paths"])

    def test_non_visual_feature_skips_screenshots_and_rubric(self):
        root = project()
        f, s, events = run(root, [PLAN, APPROVE, builder(), PASS])
        self.assertEqual(s.phase, "merged")
        self.assertNotIn("screenshot command", step_names(events))
        self.assertFalse(list((root / ".weld" / "runs" / s.id).glob("*shots*")))
        prompt = f.worker.calls[3]["prompt"]
        self.assertNotIn(roles.rubric_text(), prompt)
        self.assertNotIn("with the Read tool", prompt)
        skipped = [e for e in events if e["event"] == "screenshot.skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual((skipped[0]["feature"], skipped[0]["attempt"]), ("f1", 1))
        self.assertIn("visual_paths", skipped[0]["why"])
        self.assertIn("not marked visual", skipped[0]["why"])

    def test_non_visual_feature_touching_a_visual_path_is_screenshotted(self):
        root = project("visual_paths = ['ui/**']\n")
        f, s, events = run(root, [PLAN, APPROVE, builder_writing("ui/page.html"), dict(PASS, rubric=rubric())])
        self.assertEqual(s.phase, "merged")
        self.assertEqual(step_names(events).count("screenshot command"), 1)
        self.assertIn(roles.rubric_text(), f.worker.calls[3]["prompt"])
        found = [e for e in events if e["event"] == "screenshot.visual_paths"]
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0]["feature"], found[0]["attempt"], found[0]["files"]), ("f1", 1, ["ui/page.html"]))
        self.assertFalse([e for e in events if e["event"] == "screenshot.skipped"])

    def test_default_visual_paths_include_the_dashboard(self):
        root = project()
        _, s, events = run(root, [PLAN, APPROVE, builder_writing("weld/watch.py"), dict(PASS, rubric=rubric())])
        self.assertEqual(s.phase, "merged")
        found = [e for e in events if e["event"] == "screenshot.visual_paths"]
        self.assertEqual(found[0]["files"], ["weld/watch.py"])

    def test_the_rubric_is_enforced_for_a_diff_touching_a_visual_path(self):
        root = project("visual_paths = ['ui/**']\n")
        _, s, _ = run(root, [PLAN, APPROVE, builder_writing("ui/page.html"), PASS, builder_writing("ui/page2.html"), PASS])
        v = s.features[0].verdicts[0]
        self.assertIs(v["pass"], False)
        self.assertNotEqual(s.features[0].status, "passed")

    def test_no_screenshot_command_logs_no_skip(self):
        root = project(screenshot=False)
        _, s, events = run(root, [PLAN, APPROVE, builder(), PASS])
        self.assertEqual(s.phase, "merged")
        self.assertFalse([e for e in events if e["event"].startswith("screenshot.")])

    def test_failing_tests_end_the_attempt_before_any_decision(self):
        root = project()
        broken = builder("def subtract(a, b):\n    return a + b\n\ndef add(a, b):\n    return 0\n")
        _, s, events = run(root, [PLAN, APPROVE, broken, broken])
        self.assertEqual(s.features[0].status, "failed")
        self.assertNotIn("screenshot command", step_names(events))
        self.assertFalse([e for e in events if e["event"].startswith("screenshot.")])


if __name__ == "__main__":
    unittest.main()
