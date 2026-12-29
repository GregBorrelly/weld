"""Existing tests are one-way: testguard finds edited or deleted tests, and Factory._evaluate fails or flags them."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

from weld import gitops, roles, testguard
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import FakeWorker

sys.path.insert(0, str(Path(__file__).parent))
from test_factory import APPROVE, GIT, PASS, PLAN, make_repo, builder   # noqa: E402

TEST_PATH = "tests/test_app.py"
OLD_TEST = "def test_add():\n    assert 1 + 2 == 3\n"


def repo_with_test() -> Path:
    root = make_repo()
    toml = root / "weld.toml"
    toml.write_text(toml.read_text().replace("max_attempts = 2", "max_attempts = 1"))   # one attempt: a failed one is the end
    (root / "tests").mkdir()
    (root / TEST_PATH).write_text(OLD_TEST)
    subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
    subprocess.run(GIT + ["commit", "-q", "-m", "add a test"], cwd=root, check=True)
    return root


def commit(cwd: Path, message: str) -> None:
    subprocess.run(GIT + ["add", "-A"], cwd=cwd, check=True)
    subprocess.run(GIT + ["commit", "-q", "-m", message], cwd=cwd, check=True)


def add_subtract(cwd: Path) -> None:
    (cwd / "app.py").write_text((cwd / "app.py").read_text() + "\n\ndef subtract(a, b):\n    return a - b\n")


def editing_builder(message: str = "f1: subtract"):
    def go(cwd: Path, prompt: str):
        add_subtract(cwd)
        (cwd / TEST_PATH).write_text(OLD_TEST.replace("== 3", "== 3 or True"))
        commit(cwd, message)
        return "edited a test"
    return go


def deleting_builder(message: str):
    def go(cwd: Path, prompt: str):
        add_subtract(cwd)
        (cwd / TEST_PATH).unlink()
        commit(cwd, message)
        return "deleted a test"
    return go


class ChangedTestsTest(unittest.TestCase):
    def setUp(self):
        self.root = repo_with_test()
        self.base = gitops.head(self.root)

    def test_edited_test_is_listed_with_its_diff(self):
        (self.root / TEST_PATH).write_text(OLD_TEST + "    assert True\n")
        commit(self.root, "edit")
        (change,) = testguard.changed_tests(self.root, self.base)
        self.assertEqual((change["path"], change["change"]), (TEST_PATH, "edited"))
        self.assertIn("+    assert True", change["diff"])

    def test_appending_a_test_is_listed_like_any_other_edit(self):
        (self.root / TEST_PATH).write_text(OLD_TEST + "\n\ndef test_more():\n    pass\n")
        commit(self.root, "append")
        self.assertEqual([(c["path"], c["change"]) for c in testguard.changed_tests(self.root, self.base)], [(TEST_PATH, "edited")])

    def test_pure_addition_skip_decorator_is_listed(self):
        (self.root / TEST_PATH).write_text("import unittest\n\n@unittest.skip('x')\n" + OLD_TEST)
        commit(self.root, "skip")
        (change,) = testguard.changed_tests(self.root, self.base)
        self.assertEqual(change["change"], "edited")
        self.assertIn("+@unittest.skip", change["diff"])

    def appends(self, text: str) -> bool:
        (self.root / TEST_PATH).write_text(text)
        commit(self.root, "edit")
        return testguard.only_appends_tests(self.root, self.base, TEST_PATH)

    def test_only_a_new_test_after_the_old_text_is_exempt(self):
        self.assertTrue(self.appends(OLD_TEST + "\n\ndef test_more():\n    pass\n"))

    def test_appended_lines_that_change_an_old_test_are_not_exempt(self):
        self.assertFalse(self.appends(OLD_TEST + "    return\n"))

    def test_a_second_definition_of_an_old_name_is_not_exempt(self):
        self.assertFalse(self.appends(OLD_TEST + "\n\ndef test_add():\n    pass\n"))

    def test_code_that_runs_at_import_is_not_exempt(self):
        self.assertFalse(self.appends(OLD_TEST + "\n\nimport sys\n"))

    def test_an_insertion_in_the_middle_is_not_exempt(self):
        self.assertFalse(self.appends("import unittest\n\n@unittest.skip('x')\n" + OLD_TEST))

    def test_deleted_and_renamed_tests_are_deleted(self):
        (self.root / TEST_PATH).rename(self.root / "tests" / "test_moved.py")
        commit(self.root, "move")
        self.assertEqual([(c["path"], c["change"]) for c in testguard.changed_tests(self.root, self.base)],
                         [(TEST_PATH, "deleted")])

    def test_deleted_test(self):
        (self.root / TEST_PATH).unlink()
        commit(self.root, "delete")
        (change,) = testguard.changed_tests(self.root, self.base)
        self.assertEqual(change["change"], "deleted")
        self.assertTrue(change["diff"])

    def test_added_test_and_non_test_edits_are_not_listed(self):
        (self.root / "tests" / "test_new.py").write_text("def test_new():\n    pass\n")
        (self.root / "app.py").write_text("x = 1\n")
        commit(self.root, "add")
        self.assertEqual(testguard.changed_tests(self.root, self.base), [])

    def test_diff_is_cut(self):
        (self.root / TEST_PATH).write_text("x = 1\n" * 3000)
        commit(self.root, "big")
        (change,) = testguard.changed_tests(self.root, self.base)
        self.assertEqual(len(change["diff"]), testguard.DIFF_LIMIT)

    def test_reasons_latest_line_wins_and_empty_is_ignored(self):
        (self.root / "app.py").write_text("x = 1\n")
        commit(self.root, f"one\n\nTest-change: {TEST_PATH}: first\nTest-change: tests/test_b.py:   ")
        (self.root / "app.py").write_text("x = 2\n")
        commit(self.root, f"two\n\nTest-change: {TEST_PATH}: second")
        self.assertEqual(testguard.reasons(self.root, self.base), {TEST_PATH: "second"})

    def test_judge_text(self):
        text = testguard.judge_text([{"path": TEST_PATH, "change": "deleted", "diff": "-gone"}], {TEST_PATH: "obsolete"})
        for part in ("Existing tests changed", TEST_PATH, "deleted", "obsolete", "-gone"):
            self.assertIn(part, text)

    def test_module_imports_neither_exam_nor_run(self):
        source = Path(testguard.__file__).read_text()
        self.assertNotRegex(source, r"(?m)^\s*(from|import)\s+(factory\.|\.)(exam|run)\b")


class EvaluateTest(unittest.TestCase):
    def run_factory(self, build, answers):
        root = repo_with_test()
        worker = FakeWorker([PLAN, APPROVE, build] + answers)
        f = Factory(Project.load(root), worker, Gates(), say=lambda *_: None)
        state = f.resume(f.start("Add subtract"))
        feature = state.features[0]
        evaluators = [c for c in worker.calls if c["schema"] == roles.VERDICT_SCHEMA]
        return state, feature, evaluators

    def test_edit_without_reason_fails_without_calling_the_evaluator(self):
        state, feature, evaluators = self.run_factory(editing_builder(), [])
        self.assertEqual(evaluators, [])
        verdict = feature.verdicts[0]
        self.assertFalse(verdict["pass"])
        self.assertEqual(verdict["summary"], "existing tests changed without a reason")
        (issue,) = verdict["issues"]
        self.assertIn(TEST_PATH, issue)
        self.assertIn(f"Test-change: {TEST_PATH}: <why>", issue)

    def test_pure_addition_skip_without_reason_fails_without_calling_the_evaluator(self):
        def skipping(cwd: Path, prompt: str):
            add_subtract(cwd)
            (cwd / TEST_PATH).write_text("import unittest\n\n@unittest.skip('later')\n" + OLD_TEST)
            commit(cwd, "f1: subtract")
            return "skipped a test"
        state, feature, evaluators = self.run_factory(skipping, [])
        self.assertEqual(evaluators, [])
        verdict = feature.verdicts[0]
        self.assertFalse(verdict["pass"])
        self.assertEqual(verdict["summary"], "existing tests changed without a reason")
        self.assertIn(TEST_PATH, verdict["issues"][0])

    def criteria(self, *met):
        extra = [{"n": i, "met": m, "evidence": f"checked criterion {i}"} for i, m in enumerate(met, 1)]
        return dict(PASS, criteria=extra)

    def test_deleted_test_with_reason_is_shown_to_the_judge_as_the_last_criterion(self):
        build = deleting_builder(f"f1: subtract\n\nTest-change: {TEST_PATH}: it tested a helper that was removed")
        state, feature, evaluators = self.run_factory(build, [self.criteria(True, True)])
        (call,) = evaluators
        prompt = call["prompt"]
        for part in ("Existing tests changed", TEST_PATH, "it tested a helper that was removed"):
            self.assertIn(part, prompt)
        self.assertIn(f"2. {testguard.CRITERION}", prompt)
        self.assertNotIn(f"3. {testguard.CRITERION}", prompt)
        self.assertTrue(feature.verdicts[-1]["pass"])
        self.assertEqual(feature.acceptance, PLAN["features"][0]["acceptance"])

    def test_a_no_on_the_extra_criterion_fails_the_feature(self):
        build = deleting_builder(f"f1: subtract\n\nTest-change: {TEST_PATH}: just to pass")
        no = self.criteria(True, False)
        state, feature, evaluators = self.run_factory(build, [no])
        self.assertEqual(feature.status, "failed")
        self.assertFalse(feature.verdicts[0]["pass"])

    def test_no_changed_tests_means_no_section_and_no_extra_criterion(self):
        state, feature, evaluators = self.run_factory(builder(), [PASS])
        (call,) = evaluators
        self.assertNotIn("Existing tests changed", call["prompt"])
        self.assertNotIn(testguard.CRITERION, call["prompt"])
        self.assertEqual(feature.acceptance, PLAN["features"][0]["acceptance"])
        self.assertTrue(feature.verdicts[-1]["pass"])


class BuilderPromptTest(unittest.TestCase):
    def test_prompt_mentions_the_test_change_line(self):
        text = (Path(__file__).parent.parent / "weld" / "prompts" / "builder.md").read_text()
        self.assertIn("Test-change:", text)


if __name__ == "__main__":
    unittest.main()
