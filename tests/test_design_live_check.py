"""The live-data check: a concept fails for a real request, never for the bare text `/api/` in made-up data.

The first real `weld design` run failed a good concept because a made-up feature title in its table said
`/api/runs`. These tests pin the corrected rule and show that running `weld design` again re-checks existing
concepts with it, keeping and re-photographing them without a designer session.
"""
from __future__ import annotations

import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from weld import cli
from weld.design import DIRECTIONS, concept_dir, concept_problems, live_requests, run_design, write_rationale
from weld.project import Project
from weld.worker import FakeWorker

GIT = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
SCREEN = "the factory watch dashboard"
MADE_UP = ("<!doctype html>\n<html><body><table><tr><td>Status and /api/runs list jobs</td></tr></table>\n"
           "<script>const rows = ['passed f2, Status and /api/runs list jobs'];</script></body></html>\n")
FETCHES = MADE_UP.replace("</body>", "<script>fetch('/api/runs')</script></body>")


def page_with(snippet: str) -> str:
    return f"<!doctype html>\n<html><head></head><body><h1>Factory</h1>{snippet}</body></html>\n"


def lines_for(name: str) -> list[str]:
    return [f"{name} choice {i}: because it reads at a glance" for i in range(1, 6)]


def make_project(screenshot: str | None = None) -> Project:
    root = Path(tempfile.mkdtemp(prefix="factory-live-"))
    subprocess.run(GIT + ["init", "-q"], cwd=root, check=True)
    extra = f"screenshot = '{screenshot}'\n" if screenshot else ""
    (root / "weld.toml").write_text(f"[project]\nname = 'demo'\n[commands]\ntest = 'true'\n{extra}[agents]\nmax_turns = 3\n")
    return Project.load(root)


def fill_concepts(root: Path, pages: dict[str, str]) -> None:
    """Three complete concept folders as a past run left them; `pages` overrides a direction's index.html."""
    for d in DIRECTIONS:
        folder = concept_dir(root, d["name"])
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text(pages.get(d["name"], page_with("<p>run 20261216 building f2</p>")))
        write_rationale(folder, lines_for(d["name"]))


def designer(cwd: Path, prompt: str):
    """A scripted designer that rewrites the page it was asked for with inline made-up data."""
    for d in DIRECTIONS:
        if f"docs/design/concepts/{d['name']}/" in prompt:
            (concept_dir(cwd, d["name"]) / "index.html").write_text(MADE_UP)
            return {"rationale": lines_for(d["name"]), "summary": "redone"}
    raise AssertionError("the prompt names no concept folder")


class LiveRequestRuleTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="factory-concept-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        write_rationale(self.folder, lines_for("x"))

    def problems_for(self, html: str) -> list[str]:
        (self.folder / "index.html").write_text(html)
        return concept_problems(self.folder)

    def test_api_in_made_up_text_is_not_a_problem(self):
        self.assertEqual(self.problems_for(MADE_UP), [])
        self.assertEqual(live_requests(MADE_UP), [])

    def test_api_in_a_comment_or_plain_link_is_not_a_problem(self):
        self.assertEqual(self.problems_for(page_with("<!-- the real page reads /api/runs -->"
                                                     "<a href=\"https://example.com/docs\">docs</a>")), [])

    def test_every_kind_of_request_is_a_problem_that_names_it(self):
        cases = {
            "<script>fetch('/api/runs')</script>": "fetch('/api/runs')",
            "<script>fetch(\"https://example.com/x\")</script>": "fetch(\"https://example.com/x\")",
            "<script>const x = new XMLHttpRequest();</script>": "XMLHttpRequest",
            "<script>const s = new EventSource('/stream');</script>": "EventSource('/stream')",
            "<img src=\"/api/runs/1/shot.png\">": "src=\"/api/runs/1/shot.png\"",
            "<link href='/api/style.css'>": "href='/api/style.css'",
            "<script src=/api/app.js></script>": "src=/api/app.js",
        }
        for snippet, named in cases.items():
            with self.subTest(snippet=snippet):
                problems = self.problems_for(page_with(snippet))
                self.assertEqual(len(problems), 1, problems)
                msg = problems[0]
                self.assertIn("index.html makes a request", msg)
                self.assertIn(named, msg)
                self.assertIn("wires it to live data", msg)
                self.assertIn("a concept uses inline made-up data", msg)

    def test_src_and_href_ignore_case_and_spaces(self):
        self.assertEqual(live_requests(page_with("<IMG SRC = \"/api/x.png\">")), ["SRC = \"/api/x.png\""])

    def test_a_request_hidden_among_made_up_text_still_counts(self):
        self.assertEqual(len(self.problems_for(FETCHES)), 1)


class RecheckTests(unittest.TestCase):
    """`weld design` again: existing concepts are re-checked with the current rule, not rebuilt."""

    def test_concept_failed_only_for_api_text_is_kept_and_photographed_again(self):
        tmp = Path(tempfile.mkdtemp(prefix="factory-shoot-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "shoot.py").write_text(
            "import os, sys, pathlib\nout = pathlib.Path(sys.argv[1])\n"
            "(out / 'desktop-light.png').write_bytes(b'new ' + os.environ['WELD_SCREENSHOT_PAGE'].encode())\n")
        p = make_project(screenshot=f"{sys.executable} {tmp / 'shoot.py'}")
        self.addCleanup(shutil.rmtree, p.root, True)
        fill_concepts(p.root, {"instrument-panel": MADE_UP})
        for d in DIRECTIONS:
            shots = concept_dir(p.root, d["name"]) / "shots"
            shots.mkdir()
            (shots / "desktop-light.png").write_bytes(b"old")
        said: list[str] = []
        w = FakeWorker([])
        results = run_design(p, w, SCREEN, say=said.append)
        self.assertEqual(w.calls, [])
        self.assertEqual([(r["ok"], r["kept"]) for r in results], [(True, True)] * 3, results)
        for d, r in zip(DIRECTIONS, results):
            shot = concept_dir(p.root, d["name"]) / "shots" / "desktop-light.png"
            self.assertEqual(r["shots"], [shot])
            self.assertTrue(shot.read_bytes().startswith(b"new "), "the kept concept is photographed again")
            self.assertIn(f"  {d['name']}: re-checked, already complete, kept", said)

    def test_kept_concept_that_really_fetches_is_redesigned_alone(self):
        p = make_project()
        self.addCleanup(shutil.rmtree, p.root, True)
        fill_concepts(p.root, {"instrument-panel": FETCHES, "editorial": MADE_UP})
        w = FakeWorker([designer])
        results = run_design(p, w, SCREEN, say=lambda s: None)
        self.assertEqual(len(w.calls), 1)
        self.assertIn(DIRECTIONS[2]["brief"], w.calls[0]["prompt"])
        self.assertEqual([(r["ok"], r["kept"]) for r in results], [(True, True), (True, True), (True, False)], results)

    def test_the_command_prints_a_rechecked_line_for_each_kept_concept(self):
        p = make_project()
        self.addCleanup(shutil.rmtree, p.root, True)
        fill_concepts(p.root, {"living-diagram": MADE_UP})
        out = io.StringIO()
        with mock.patch.object(cli, "_worker", lambda args, project: FakeWorker([])), contextlib.redirect_stdout(out):
            code = cli.main(["design", str(p.root), SCREEN, "--worker", "fake"])
        self.assertEqual(code, 0, out.getvalue())
        for d in DIRECTIONS:
            self.assertIn(f"  {d['name']}: re-checked, already complete, kept", out.getvalue())


if __name__ == "__main__":
    unittest.main()
