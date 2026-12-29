"""`weld jury A B [path] --question`: the command line of the blind jury, with FakeWorker scripts only."""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from weld import cli
from weld.worker import FakeWorker

REPO = Path(__file__).resolve().parent.parent
QUESTION = "Which picture better serves the dashboard?"


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


class JuryCliBase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factory-jury-cli-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.a = self.dir / "a.png"
        self.b = self.dir / "b.png"
        self.a.write_bytes(b"\x89PNG A")
        self.b.write_bytes(b"\x89PNG B")
        self.project = self.dir / "proj"
        self.project.mkdir()

    def script(self, answers: list) -> Path:
        path = self.dir / "script.json"
        path.write_text(json.dumps(answers))
        return path

    def jury(self, answers: list | None = None, *extra: str, path: Path | None = None) -> tuple[int, str, str]:
        argv = ["jury", str(self.a), str(self.b), str(path or self.project), "--question", QUESTION, "--worker", "fake"]
        if answers is not None:
            argv += ["--script", str(self.script(answers))]
        return run_cli(argv + list(extra))


class JuryHelpTest(unittest.TestCase):
    def test_help_shows_arguments_and_options(self):
        code, out, _ = run_cli(["jury", "--help"])
        self.assertEqual(code, 0)
        for text in ("A", "B", "path", "--question", "--worker", "--script", "--model"):
            self.assertIn(text, out)
        self.assertRegex(out, r"usage: weld jury [^\n]*(\n[^\n]+)*\s+A B \[path\]")
        self.assertIn("--question QUESTION", out.split("[--worker")[0])   # required: not in square brackets

    def test_question_is_required(self):
        code, _, err = run_cli(["jury", "a.png", "b.png"])
        self.assertEqual(code, 2)
        self.assertIn("--question", err)

    def test_module_docstring_lists_jury(self):
        self.assertIn("weld jury A B [path] --question", cli.__doc__)


class JuryMajorityTest(JuryCliBase):
    def test_majority_prints_judges_references_and_winner(self):
        # with no rng given the order is random, so script answers that vote the same side whatever the order:
        # a callable reads which file holds A's bytes
        def vote(side, reason):
            def run(cwd, prompt):
                first = (Path(cwd) / "first.png").read_bytes()
                is_a = first == b"\x89PNG A"
                choice = "first" if (side == "A") == is_a else "second"
                return {"choice": choice, "reason": reason}
            return run
        worker = FakeWorker([vote("A", "calmer hierarchy"), vote("B", "bolder type"), vote("A", "clearer status")])
        with mock.patch.object(cli, "FakeWorker", lambda answers: worker):
            code, out, _ = self.jury()
        self.assertEqual(code, 0, out)
        lines = out.splitlines()
        self.assertIn("judge 1: A — calmer hierarchy", lines)
        self.assertIn("judge 2: B — bolder type", lines)
        self.assertIn("judge 3: A — clearer status", lines)
        self.assertIn("no references", lines)
        self.assertEqual(lines[-1], f"winner: {self.a} (2 of 3)")
        self.assertEqual(len(worker.calls), 3)

    def test_scripted_answers_from_file(self):
        code, out, _ = self.jury([{"choice": "first", "reason": "r1"}, {"choice": "first", "reason": "r2"},
                                  {"choice": "second", "reason": "r3"}])
        # random order: which side each judge picks depends on the draw, but three votes always make a majority
        self.assertEqual(code, 0, out)
        judge_lines = [l for l in out.splitlines() if l.startswith("judge ")]
        self.assertEqual(len(judge_lines), 3)
        for line in judge_lines:
            self.assertRegex(line, r"^judge \d: [AB] — r\d$")
        self.assertRegex(out.splitlines()[-1], r"^winner: .*\.png \([23] of 3\)$")

    def test_model_defaults_to_evaluator_model(self):
        (self.project / "weld.toml").write_text(
            '[project]\nname = "x"\n[commands]\ntest = "true"\n[agents]\nmodel = "sonnet"\nevaluator_model = "opus"\n')
        worker = FakeWorker([{"choice": "first", "reason": "r"}] * 3)
        with mock.patch.object(cli, "FakeWorker", lambda answers: worker):
            self.jury()
        self.assertEqual([c["model"] for c in worker.calls], ["opus"] * 3)
        worker = FakeWorker([{"choice": "first", "reason": "r"}] * 3)
        with mock.patch.object(cli, "FakeWorker", lambda answers: worker):
            self.jury(None, "--model", "haiku")
        self.assertEqual([c["model"] for c in worker.calls], ["haiku"] * 3)


class JuryUndecidedTest(JuryCliBase):
    def test_two_failed_sessions_are_undecided(self):
        code, out, _ = self.jury([{"choice": "first", "reason": "only one"}])   # the other two have no answer left
        self.assertEqual(code, 1, out)
        self.assertIn("judge 2: no vote — ", out)
        self.assertIn("judge 3: no vote — ", out)
        self.assertIn("undecided", out)
        self.assertTrue(any(l.startswith("next: ") for l in out.splitlines()))
        self.assertNotIn("winner:", out)

    def test_unreadable_answers_are_no_votes(self):
        code, out, _ = self.jury(["not json", {"choice": "third", "reason": "x"}, {"choice": "first"}])
        self.assertEqual(code, 1)
        self.assertEqual(out.count("no vote"), 3 + 1)   # three judge lines and the summary's count
        self.assertIn("next:", out)


class JuryMissingImageTest(JuryCliBase):
    def test_missing_image_exits_2_without_a_session(self):
        missing = self.dir / "nowhere.png"
        worker = FakeWorker([{"choice": "first", "reason": "r"}] * 3)
        with mock.patch.object(cli, "FakeWorker", lambda answers: worker):
            code, out, err = run_cli(["jury", str(self.a), str(missing), str(self.project),
                                      "--question", QUESTION, "--worker", "fake"])
        self.assertEqual(code, 2)
        self.assertIn(str(missing), err)
        self.assertIn("take the screenshot", err)
        self.assertEqual(worker.calls, [])
        self.assertNotIn("judge", out)

    def test_missing_first_image_too(self):
        self.a.unlink()
        code, _, err = self.jury([])
        self.assertEqual(code, 2)
        self.assertIn(str(self.a), err)


class JuryReferencesTest(JuryCliBase):
    def test_existing_references_shown_missing_warned_and_skipped(self):
        refs = self.project / "refs"
        refs.mkdir()
        (refs / "good.png").write_bytes(b"\x89PNG reference")
        (self.project / "weld.toml").write_text(
            '[project]\nname = "x"\n[commands]\ntest = "true"\n'
            '[design]\nreferences = ["refs/good.png", "refs/missing.png"]\n')
        seen = []
        def judge(cwd, prompt):
            seen.append(sorted(f.name for f in Path(cwd).iterdir()))
            return {"choice": "first", "reason": "r"}
        worker = FakeWorker([judge, judge, judge])
        with mock.patch.object(cli, "FakeWorker", lambda answers: worker):
            code, out, _ = self.jury()
        self.assertEqual(code, 0, out)
        self.assertEqual(seen, [["first.png", "reference-1.png", "second.png"]] * 3)
        self.assertIn("warn: reference", out)
        self.assertIn("missing.png", out)
        self.assertIn("references shown: " + str(refs / "good.png"), out)
        self.assertNotIn("no references", out)

    def test_without_factory_toml_runs_with_a_note(self):
        bare = self.dir / "bare"
        bare.mkdir()
        code, out, _ = self.jury([{"choice": "first", "reason": "r"}] * 3, path=bare)
        self.assertEqual(code, 0, out)
        self.assertIn("note: no weld.toml", out)
        self.assertIn("no references", out)

    def test_broken_factory_toml_says_what_to_do(self):
        (self.project / "weld.toml").write_text('[project]\nname = "x"\n[commands]\ntest = "true"\n'
                                                   '[design]\nreferences = "a.png"\n')
        code, _, err = self.jury([])
        self.assertEqual(code, 2)
        self.assertIn("[design] references", err)
        self.assertIn("fix weld.toml", err)


if __name__ == "__main__":
    unittest.main()
