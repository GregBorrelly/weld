"""`weld design` after the concepts: the round-robin jury, its standings and docs/design/decision.md.

FakeWorker only. Each concept's screenshot holds bytes naming the concept, so a scripted judge can read the two
pictures in its folder and vote for a chosen concept whatever order the jury drew.
"""
from __future__ import annotations

import contextlib
import io
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from weld import cli, design
from weld.design import DIRECTIONS, OVERRULE, choose, concept_dir, decision_path, write_decision
from weld.project import Project
from weld.worker import FakeWorker, Result

GIT = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
SCREEN = "the factory watch dashboard"
NAMES = [d["name"] for d in DIRECTIONS]
E, L, I = NAMES
PAGE = "<!doctype html>\n<html><body><h1>Factory</h1></body></html>\n"
SHOOTER = ("import os, sys, pathlib\n"
           "out = pathlib.Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)\n"
           "name = pathlib.Path(os.environ['WELD_SCREENSHOT_PAGE']).parent.name\n"
           "(out / 'b-phone.png').write_bytes(b'PNG other ' + name.encode())\n"
           "(out / 'a-desktop.png').write_bytes(b'PNG ' + name.encode())\n")


def png(name: str) -> bytes:
    return b"PNG " + name.encode()


def make_project(screenshot: bool = True, references: list[str] | None = None) -> Project:
    root = Path(tempfile.mkdtemp(prefix="factory-design-jury-")).resolve()
    subprocess.run(GIT + ["init", "-q"], cwd=root, check=True)
    (root / "shoot.py").write_text(SHOOTER)
    shot = f"screenshot = '{sys.executable} shoot.py'\n" if screenshot else ""
    refs = ("[design]\nreferences = [" + ", ".join(f"'{r}'" for r in references) + "]\n") if references else ""
    (root / "weld.toml").write_text(f"[project]\nname = 'demo'\n[commands]\ntest = 'true'\n{shot}"
                                       f"[agents]\nmax_turns = 3\n{refs}")
    return Project.load(root)


def concept_results(p: Project) -> list[dict]:
    """Three complete results, each with two shots; the first (sorted) names its concept."""
    results = []
    for n in NAMES:
        shots = concept_dir(p.root, n) / "shots"
        shots.mkdir(parents=True, exist_ok=True)
        (shots / "z-other.png").write_bytes(b"PNG not the first shot")
        (shots / "a-first.png").write_bytes(png(n))
        results.append({"name": n, "ok": True, "kept": False, "problems": [],
                        "shots": [shots / "z-other.png", shots / "a-first.png"]})
    return results


def judge(prefer: str, reason: str | None = None, seen: list | None = None):
    """A scripted judge that votes for the concept `prefer`, whichever slot its picture landed in."""
    def go(cwd, prompt):
        if seen is not None:
            seen.append(sorted(f.name for f in Path(cwd).iterdir()))
        first = (Path(cwd) / "first.png").read_bytes()
        return {"choice": "first" if first == png(prefer) else "second",
                "reason": reason or f"{prefer} reads at a glance"}
    return go


def pair_judges(*pairs: tuple[str, ...]) -> list:
    """Judges for the three pairings in DIRECTIONS order: each argument is the three votes of one pairing."""
    return [judge(v) for votes in pairs for v in votes]


def designer(cwd: Path, prompt: str):
    folder = re.search(r"`(docs/design/concepts/[a-z0-9-]+)/index\.html`", prompt).group(1)
    (Path(cwd) / folder).mkdir(parents=True, exist_ok=True)
    (Path(cwd) / folder / "index.html").write_text(PAGE)
    return {"rationale": [f"choice {i}: it reads at a glance" for i in range(1, 6)], "summary": "s"}


class ChooseTests(unittest.TestCase):
    def setUp(self):
        self.p = make_project()
        self.addCleanup(shutil.rmtree, self.p.root, True)
        self.results = concept_results(self.p)

    def choose(self, worker, **kw):
        return choose(self.p, worker, SCREEN, self.results, say=lambda s: None, rng=random.Random(7), **kw)

    def test_nine_sessions_over_the_three_pairs_on_each_first_shot(self):
        seen = []
        w = FakeWorker([judge(E, seen=seen)] * 6 + [judge(L, seen=seen)] * 3)
        decision = self.choose(w, model="judge-model")
        self.assertEqual(len(w.calls), 9)
        self.assertTrue(all(c["tools"] == ["Read"] and c["model"] == "judge-model" for c in w.calls))
        self.assertEqual([(pr["a"], pr["b"]) for pr in decision["pairings"]], [(E, L), (E, I), (L, I)])
        self.assertEqual(len({c["cwd"] for c in w.calls}), 9, "every judge has a folder of its own")
        self.assertTrue(all(s == ["first.png", "second.png"] for s in seen), seen)
        for c in w.calls:   # the prompt never names a concept, its folder or its file
            for n in NAMES:
                self.assertNotIn(n, c["prompt"])
            self.assertNotIn("a-first", c["prompt"])
            self.assertIn(SCREEN, c["prompt"])

    def test_references_that_exist_are_copied_to_every_judge(self):
        p = make_project(references=["refs/good.png", "refs/missing.png"])
        self.addCleanup(shutil.rmtree, p.root, True)
        (p.root / "refs").mkdir()
        (p.root / "refs" / "good.png").write_bytes(b"PNG reference")
        results = concept_results(p)
        seen, said = [], []
        w = FakeWorker([judge(E, seen=seen)] * 9)
        decision = choose(p, w, SCREEN, results, say=said.append)
        self.assertEqual(len(w.calls), 9)
        self.assertTrue(all(s == ["first.png", "reference-1.png", "second.png"] for s in seen), seen)
        self.assertEqual(decision["references"], [p.root / "refs" / "good.png"])
        self.assertTrue(any("refs/missing.png" in s and "does not exist" in s for s in said), said)

    def test_clear_winner(self):
        w = FakeWorker(pair_judges((L, L, E), (I, I, I), (I, L, I)))
        d = self.choose(w)
        self.assertEqual(d["winner"], I)
        self.assertEqual([(s["name"], s["wins"], s["votes"]) for s in d["standings"]],
                         [(I, 2, 5), (L, 1, 3), (E, 0, 1)])
        self.assertEqual([pr["winner"] for pr in d["pairings"]], [L, I, I])
        self.assertEqual(d["pairings"][0]["votes"], {E: 1, L: 2})

    def test_a_cycle_of_one_win_each_is_broken_by_votes(self):
        # living-diagram beats editorial 2-1, instrument-panel beats living-diagram 3-0, editorial beats
        # instrument-panel 3-0: one pair win each, so total votes decide: editorial 4, instrument-panel 3, living 2
        w = FakeWorker(pair_judges((L, L, E), (E, E, E), (I, I, I)))
        d = self.choose(w)
        self.assertEqual([pr["winner"] for pr in d["pairings"]], [L, E, I])
        self.assertEqual([(s["name"], s["wins"], s["votes"]) for s in d["standings"]],
                         [(E, 1, 4), (I, 1, 3), (L, 1, 2)])
        self.assertEqual(d["winner"], E)

    def test_full_tie_falls_back_to_directions_order(self):
        w = FakeWorker(pair_judges((E, E, L), (I, I, E), (L, L, I)))
        d = self.choose(w)
        self.assertEqual([(s["wins"], s["votes"]) for s in d["standings"]], [(1, 3)] * 3)
        self.assertEqual(d["winner"], E)

    def test_undecided_pair_wins_nothing_but_its_votes_count(self):
        failed = Result(text="", cost_usd=0, turns=0, ok=False, error="session crashed")
        w = FakeWorker([judge(E), judge(L), failed] + pair_judges((I, I, I), (L, L, L)))
        d = self.choose(w)
        self.assertIsNone(d["pairings"][0]["winner"])
        self.assertEqual(d["pairings"][0]["votes"], {E: 1, L: 1})
        self.assertIn("session crashed", d["pairings"][0]["judges"][2]["error"])
        self.assertEqual([(s["name"], s["wins"], s["votes"]) for s in d["standings"]],
                         [(L, 1, 4), (I, 1, 3), (E, 0, 1)])

    def test_no_vote_at_all_means_no_winner(self):
        d = self.choose(FakeWorker([]))
        self.assertIsNone(d["winner"])

    def test_nothing_runs_without_shots_or_with_a_failed_concept(self):
        w = FakeWorker([judge(E)] * 9)
        self.results[1]["ok"] = False
        self.assertIsNone(self.choose(w))
        self.results[1]["ok"] = True
        self.results[2]["shots"] = []
        self.assertIsNone(self.choose(w))
        p = make_project(screenshot=False)
        self.addCleanup(shutil.rmtree, p.root, True)
        self.assertIsNone(choose(p, w, SCREEN, concept_results(p), say=lambda s: None))
        self.assertEqual(w.calls, [])


class WriteDecisionTests(unittest.TestCase):
    def test_file_holds_everything(self):
        p = make_project(references=["refs/good.png"])
        self.addCleanup(shutil.rmtree, p.root, True)
        (p.root / "refs").mkdir()
        (p.root / "refs" / "good.png").write_bytes(b"PNG reference")
        failed = Result(text="", cost_usd=0, turns=0, ok=False, error="session crashed")
        w = FakeWorker([judge(E, "big type"), judge(L, "the flow moves"), failed]
                       + [judge(E, "calm grid")] * 3 + [judge(I, "dense gauges")] * 3)
        d = choose(p, w, SCREEN, concept_results(p), say=lambda s: None)
        path = write_decision(p.root, d)
        self.assertEqual(path, p.root / "docs" / "design" / "decision.md")
        text = path.read_text()
        self.assertRegex(text, rf"(?m)^Winner: {E}$")
        self.assertIn(SCREEN, text)
        self.assertIn(design.jury_question(SCREEN), text)
        self.assertIn(OVERRULE, text)
        self.assertIn("A person may overrule this decision by editing this file: change the Winner line and say why.", text)
        self.assertIn("then by the order of the directions", text)
        for s in d["standings"]:
            self.assertIn(f"{s['name']}: {s['wins']} pair(s) won, {s['votes']} judge vote(s)", text)
        self.assertIn(f"{E} against {L}: 1 to 1, undecided", text)
        self.assertIn(f"{E} against {I}: 3 to 0, {E} wins", text)
        self.assertIn(f"chose {E}: big type", text)
        self.assertIn(f"chose {L}: the flow moves", text)
        self.assertIn("cast no vote: the judge session failed: session crashed", text)
        self.assertIn(f"chose {I}: dense gauges", text)
        self.assertIn("refs/good.png", text)

    def test_no_references_is_said(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        d = {"winner": E, "screen": SCREEN, "question": "q?", "references": [], "pairings": [],
             "standings": [{"name": n, "wins": 0, "votes": 0} for n in NAMES]}
        text = write_decision(root, d).read_text()
        self.assertIn("No reference screenshots were shown", text)


class DesignCommandJuryTests(unittest.TestCase):
    def main(self, p: Project, worker, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(cli, "_worker", lambda args, project: worker), contextlib.redirect_stdout(out):
            code = cli.main(["design", str(p.root), SCREEN, "--worker", "fake", *extra])
        return code, out.getvalue()

    def test_writes_the_decision_and_prints_winner_and_path(self):
        p = make_project()
        self.addCleanup(shutil.rmtree, p.root, True)
        w = FakeWorker([designer] * 3 + pair_judges((L, L, L), (I, E, E), (L, L, I)))
        code, out = self.main(p, w)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(w.calls), 12)
        path = decision_path(p.root)
        self.assertTrue(path.is_file())
        self.assertRegex(path.read_text(), rf"(?m)^Winner: {L}$")
        self.assertIn(f"winner: {L}", out)
        self.assertIn("docs/design/decision.md", out)

    def test_existing_decision_is_kept_unless_again(self):
        p = make_project()
        self.addCleanup(shutil.rmtree, p.root, True)
        path = decision_path(p.root)
        path.parent.mkdir(parents=True)
        path.write_text("Winner: editorial\n\nI overruled the jury: the type is the brand.\n")
        before = path.read_text()
        w = FakeWorker([designer] * 3 + [judge(I)] * 9)
        code, out = self.main(p, w)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(w.calls), 3, "no judge runs")
        self.assertEqual(path.read_text(), before)
        self.assertIn("decision kept", out)
        self.assertIn("a person may have edited it", out)
        self.assertIn("--again", out)

        w = FakeWorker([designer] * 3 + [judge(I)] * 9)
        code, out = self.main(p, w, "--again")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(w.calls), 12)
        self.assertRegex(path.read_text(), rf"(?m)^Winner: {I}$")

    def test_no_screenshot_command_no_judge_no_file(self):
        p = make_project(screenshot=False)
        self.addCleanup(shutil.rmtree, p.root, True)
        w = FakeWorker([designer] * 3 + [judge(E)] * 9)
        code, out = self.main(p, w)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(w.calls), 3)
        self.assertFalse(decision_path(p.root).exists())
        self.assertIn("no decision was made", out)
        self.assertIn("[commands] screenshot", out.split("no decision was made")[1])

    def test_failed_concept_no_judge_no_file(self):
        p = make_project()
        self.addCleanup(shutil.rmtree, p.root, True)
        w = FakeWorker([designer, "not json", designer] + [judge(E)] * 9)
        code, out = self.main(p, w)
        self.assertEqual(code, 1, out)
        self.assertEqual(len(w.calls), 3)
        self.assertFalse(decision_path(p.root).exists())
        self.assertIn(f"no decision was made: {L} did not complete", out)
        self.assertIn("run `weld design` again", out)

    def test_judges_that_all_fail_write_nothing_and_keep_exit_code(self):
        p = make_project()
        self.addCleanup(shutil.rmtree, p.root, True)
        code, out = self.main(p, FakeWorker([designer] * 3))
        self.assertEqual(code, 0, out)
        self.assertFalse(decision_path(p.root).exists())
        self.assertIn("not one of the nine judge sessions cast a vote", out)
        self.assertIn("weld doctor", out)

    def test_judges_use_the_evaluators_model(self):
        p = make_project()
        self.addCleanup(shutil.rmtree, p.root, True)
        toml = p.root / "weld.toml"
        toml.write_text(toml.read_text() + "")
        toml.write_text(toml.read_text().replace("max_turns = 3\n", "max_turns = 3\nevaluator_model = 'judge-model'\n"))
        w = FakeWorker([designer] * 3 + [judge(E)] * 9)
        code, out = self.main(Project.load(p.root), w)
        self.assertEqual(code, 0, out)
        self.assertEqual([c["model"] for c in w.calls[3:]], ["judge-model"] * 9)


class DocsTests(unittest.TestCase):
    def test_readme_mentions_jury_and_decision_file(self):
        readme = (Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text()
        self.assertIn("weld jury", readme)
        self.assertIn("docs/design/decision.md", readme)
        self.assertIn(OVERRULE.split(":")[0], readme)

    def test_cli_docstring_mentions_decision(self):
        self.assertIn("docs/design/decision.md", cli.__doc__)


if __name__ == "__main__":
    unittest.main()
