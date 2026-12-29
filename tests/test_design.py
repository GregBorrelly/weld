"""`weld design`: three directions, the designer prompt, the concept loop and its file checks."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from weld import cli, design
from weld.design import (DIRECTIONS, concept_dir, concept_problems, designer_prompt, designer_tools, run_design,
                            write_rationale)
from weld.project import Project
from weld.worker import FakeWorker, Result

ROOT = Path(__file__).resolve().parent.parent
GIT = ["git","-c", "user.email=t@t", "-c", "user.name=t"]
SCREEN = "the factory watch dashboard"
PAGE = "<!doctype html>\n<html><body><h1>Factory</h1><p>run 20261216 building f2</p></body></html>\n"


def make_project(screenshot: str | None = None) -> Project:
    root = Path(tempfile.mkdtemp(prefix="factory-design-"))
    subprocess.run(GIT + ["init", "-q"], cwd=root, check=True)
    extra = f"screenshot = '{screenshot}'\n" if screenshot else ""
    (root / "weld.toml").write_text(f"[project]\nname = 'demo'\n[commands]\ntest = 'true'\n{extra}[agents]\nmax_turns = 3\n")
    return Project.load(root)


def lines_for(name: str) -> list[str]:
    return [f"{name} choice {i}: because it reads at a glance" for i in range(1, 6)]


def designer(page: str = PAGE, rationale: list[str] | None = None):
    """A scripted designer: writes index.html into the folder its prompt names, answers with the rationale."""
    def go(cwd: Path, prompt: str):
        folder = re.search(r"`(docs/design/concepts/[a-z0-9-]+)/index\.html`", prompt).group(1)
        (Path(cwd) / folder).mkdir(parents=True, exist_ok=True)
        (Path(cwd) / folder / "index.html").write_text(page)
        name = folder.rsplit("/", 1)[-1]
        return {"rationale": rationale if rationale is not None else lines_for(name), "summary": f"{name} concept"}
    return go


class DirectionTests(unittest.TestCase):
    def test_three_distinct_directions(self):
        self.assertEqual(len(DIRECTIONS), 3)
        names = [d["name"] for d in DIRECTIONS]
        self.assertEqual(len(set(names)), 3)
        for n in names:
            self.assertRegex(n, r"^[a-z0-9-]+$")
        briefs = [d["brief"] for d in DIRECTIONS]
        self.assertEqual(len(set(briefs)), 3)
        for d in DIRECTIONS:
            self.assertTrue(d["title"].strip() and d["brief"].strip())

    def test_schema_wants_five_rationale_lines(self):
        r = design.DESIGN_SCHEMA["properties"]["rationale"]
        self.assertEqual((r["type"], r["minItems"], r["maxItems"]), ("array", 5, 5))
        self.assertIn("summary", design.DESIGN_SCHEMA["properties"])


class PromptTests(unittest.TestCase):
    def setUp(self):
        self.p = make_project()
        self.addCleanup(shutil.rmtree, self.p.root, True)

    def test_prompt_holds_everything_the_designer_needs(self):
        for d in DIRECTIONS:
            text = designer_prompt(self.p, SCREEN, d)
            self.assertIn(SCREEN, text)
            self.assertIn(d["brief"], text)
            self.assertIn(d["title"], text)
            self.assertIn("demo", text)
            self.assertIn("awwwards.com site of the day", text)
            self.assertRegex(text, r"Avoid a plain list of text rows on a dark background")
            self.assertRegex(text, r"Web fonts, motion, SVG and canvas are all welcome")
            self.assertIn(f"docs/design/concepts/{d['name']}", text)
            self.assertIn("/api/", text)
            self.assertIn(".weld/", text)
            self.assertNotRegex(text, r"\{(name|screen|title|brief|folder)\}")

    def test_prompt_knows_only_its_own_direction(self):
        for d in DIRECTIONS:
            text = designer_prompt(self.p, SCREEN, d)
            for other in DIRECTIONS:
                if other is not d:
                    self.assertNotIn(other["brief"], text)

    def test_tools_write_but_no_shell(self):
        tools = designer_tools(self.p)
        self.assertIn("Write", tools)
        self.assertFalse([t for t in tools if t.startswith("Bash")])


class ConceptProblemTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="factory-concept-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        (self.folder / "index.html").write_text(PAGE)
        write_rationale(self.folder, lines_for("x"))

    def test_complete_concept_has_no_problems(self):
        self.assertEqual(concept_problems(self.folder), [])

    def test_missing_index(self):
        (self.folder / "index.html").unlink()
        self.assertTrue(any("index.html is missing" in x for x in concept_problems(self.folder)))

    def test_empty_index(self):
        (self.folder / "index.html").write_text("  \n")
        self.assertTrue(any("empty" in x for x in concept_problems(self.folder)))

    def test_index_without_html(self):
        (self.folder / "index.html").write_text("<div>just a fragment</div>")
        self.assertTrue(any("<html>" in x for x in concept_problems(self.folder)))

    def test_html_check_ignores_case(self):
        (self.folder / "index.html").write_text("<!DOCTYPE html><HTML><BODY>x</BODY></HTML>")
        self.assertEqual(concept_problems(self.folder), [])

    def test_index_that_calls_the_api(self):
        (self.folder / "index.html").write_text(PAGE.replace("</body>", "<script>fetch('/api/runs')</script></body>"))
        self.assertTrue(any("/api/" in x for x in concept_problems(self.folder)))

    def test_missing_rationale(self):
        (self.folder / "rationale.md").unlink()
        self.assertTrue(any("rationale.md is missing" in x for x in concept_problems(self.folder)))

    def test_rationale_with_too_few_or_too_many_lines(self):
        for n in (4, 6):
            (self.folder / "rationale.md").write_text("\n".join(f"line {i}" for i in range(n)) + "\n")
            problems = concept_problems(self.folder)
            self.assertTrue(any(f"{n} non-empty line" in x for x in problems), problems)

    def test_blank_lines_do_not_count(self):
        (self.folder / "rationale.md").write_text("a\n\nb\nc\n  \nd\ne\n")
        self.assertEqual(concept_problems(self.folder), [])

    def test_write_rationale_cleans_each_line(self):
        write_rationale(self.folder, ["  one  ", "two\nlines", "three", "four", "five\n"])
        self.assertEqual((self.folder / "rationale.md").read_text(), "one\ntwo lines\nthree\nfour\nfive\n")


class RunDesignTests(unittest.TestCase):
    def setUp(self):
        self.p = make_project()
        self.addCleanup(shutil.rmtree, self.p.root, True)
        self.said: list[str] = []

    def run_design(self, worker, **kw):
        return run_design(self.p, worker, SCREEN, say=self.said.append, **kw)

    def test_three_sessions_three_concepts(self):
        w = FakeWorker([designer(), designer(), designer()])
        results = self.run_design(w)
        self.assertEqual(len(w.calls), 3)
        self.assertEqual([r["name"] for r in results], [d["name"] for d in DIRECTIONS])
        for d, call, r in zip(DIRECTIONS, w.calls, results):
            folder = concept_dir(self.p.root, d["name"])
            self.assertEqual(folder, self.p.root / "docs" / "design" / "concepts" / d["name"])
            self.assertEqual((folder / "index.html").read_text(), PAGE)
            self.assertEqual((folder / "rationale.md").read_text().splitlines(), lines_for(d["name"]))
            self.assertEqual(r, {"name": d["name"], "ok": True, "kept": False, "problems": [], "shots": []})
            self.assertIn(d["brief"], call["prompt"])
            self.assertEqual(call["tools"], designer_tools(self.p))
            self.assertEqual(call["max_turns"], self.p.max_turns_for("planner"))
        self.assertFalse((self.p.root / ".weld" / "runs").exists())

    def test_model_override(self):
        w = FakeWorker([designer(), designer(), designer()])
        self.run_design(w, model="some-model")
        self.assertEqual({c["model"] for c in w.calls}, {"some-model"})

    def test_four_rationale_lines_fail_only_that_concept(self):
        w = FakeWorker([designer(), designer(rationale=lines_for("x")[:4]), designer()])
        results = self.run_design(w)
        self.assertEqual(len(w.calls), 3)
        self.assertEqual([r["ok"] for r in results], [True, False, True])
        self.assertTrue(any("4 non-empty rationale line" in x for x in results[1]["problems"]), results[1]["problems"])
        self.assertFalse((concept_dir(self.p.root, DIRECTIONS[1]["name"]) / "rationale.md").exists())
        for i in (0, 2):
            self.assertEqual(concept_problems(concept_dir(self.p.root, DIRECTIONS[i]["name"])), [])

    def test_failed_session_fails_only_that_concept(self):
        failed = Result(text="", cost_usd=0, turns=0, ok=False, error="the session ran out of turns")
        w = FakeWorker([designer(), designer(), failed])
        results = self.run_design(w)
        self.assertEqual([r["ok"] for r in results], [True, True, False])
        self.assertTrue(any("ran out of turns" in x for x in results[2]["problems"]), results[2]["problems"])

    def test_answer_that_is_not_json(self):
        def prose(cwd, prompt):
            designer()(cwd, prompt)
            return "I made a lovely page."
        results = self.run_design(FakeWorker([prose, designer(), designer()]))
        self.assertFalse(results[0]["ok"])
        self.assertTrue(any("not JSON" in x for x in results[0]["problems"]))

    def test_page_that_calls_the_api_is_a_problem(self):
        bad = designer(page=PAGE.replace("</body>", "<script>fetch('/api/state')</script></body>"))
        results = self.run_design(FakeWorker([designer(), bad, designer()]))
        self.assertEqual([r["ok"] for r in results], [True, False, True])
        self.assertTrue(any("/api/" in x for x in results[1]["problems"]))

    def test_again_keeps_complete_concepts_unless_asked(self):
        self.run_design(FakeWorker([designer(), designer(), designer()]))
        w = FakeWorker([])
        results = self.run_design(w)
        self.assertEqual(w.calls, [])
        self.assertEqual([(r["ok"], r["kept"]) for r in results], [(True, True)] * 3)
        w = FakeWorker([designer(), designer(), designer()])
        results = self.run_design(w, again=True)
        self.assertEqual(len(w.calls), 3)
        self.assertEqual([(r["ok"], r["kept"]) for r in results], [(True, False)] * 3)

    def test_rerun_redoes_only_the_broken_concept(self):
        self.run_design(FakeWorker([designer(), designer(rationale=["only one"]), designer()]))
        w = FakeWorker([designer()])
        results = self.run_design(w)
        self.assertEqual(len(w.calls), 1)
        self.assertIn(DIRECTIONS[1]["brief"], w.calls[0]["prompt"])
        self.assertEqual([r["kept"] for r in results], [True, False, True])
        self.assertTrue(all(r["ok"] for r in results))


class ShootTests(unittest.TestCase):
    def test_screenshot_runs_in_page_mode_and_returns_pngs(self):
        script = ("import os, sys, pathlib; out = pathlib.Path(sys.argv[1]); "
                  "page = os.environ['WELD_SCREENSHOT_PAGE']; assert pathlib.Path(page).is_file(), page; "
                  "(out / 'b.png').write_bytes(b'png'); (out / 'a.png').write_bytes(b'png'); print('shot', page)")
        tmp = Path(tempfile.mkdtemp(prefix="factory-shot-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "shoot.py").write_text(script)
        p = make_project(screenshot=f"python3 {tmp / 'shoot.py'}")
        self.addCleanup(shutil.rmtree, p.root, True)
        stale = concept_dir(p.root, DIRECTIONS[0]["name"]) / "shots" / "old.png"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"old")
        results = run_design(p, FakeWorker([designer(), designer(), designer()]), SCREEN, say=lambda s: None)
        self.assertTrue(all(r["ok"] for r in results), results)
        for d, r in zip(DIRECTIONS, results):
            shots = concept_dir(p.root, d["name"]) / "shots"
            self.assertEqual(r["shots"], [shots / "a.png", shots / "b.png"])
        self.assertFalse(stale.exists())

    def test_failing_screenshot_is_a_problem(self):
        p = make_project(screenshot="echo chrome crashed; exit 3; true")
        self.addCleanup(shutil.rmtree, p.root, True)
        results = run_design(p, FakeWorker([designer(), designer(), designer()]), SCREEN, say=lambda s: None)
        self.assertFalse(any(r["ok"] for r in results))
        self.assertTrue(all("exited 3" in r["problems"][0] and "chrome crashed" in r["problems"][0] for r in results))

    def test_no_screenshot_command_runs_nothing(self):
        p = make_project()
        self.addCleanup(shutil.rmtree, p.root, True)
        self.assertEqual(design.shoot_concept(p, concept_dir(p.root, "editorial")), (0, "", []))
        results = run_design(p, FakeWorker([designer(), designer(), designer()]), SCREEN, say=lambda s: None)
        self.assertEqual([(r["ok"], r["shots"]) for r in results], [(True, [])] * 3)
        self.assertFalse(any((concept_dir(p.root, d["name"]) / "shots").exists() for d in DIRECTIONS))

    def test_shoot_concept_appends_the_quoted_folder_and_sets_the_page(self):
        tmp = Path(tempfile.mkdtemp(prefix="factory-shot-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "shoot.py").write_text(
            "import json, os, pathlib, sys\n"
            "out = pathlib.Path(sys.argv[1])\n"
            "(out / 'desktop-light.png').write_bytes(b'png')\n"
            f"pathlib.Path({str(tmp / 'record.json')!r}).write_text(json.dumps("
            "{'argv': sys.argv[1:], 'cwd': os.getcwd(), 'page': os.environ.get('WELD_SCREENSHOT_PAGE')}))\n")
        p = make_project(screenshot=f"python3 {tmp / 'shoot.py'}")
        self.addCleanup(shutil.rmtree, p.root, True)
        folder = concept_dir(p.root, "living diagram")         # a space shows the folder is shell-quoted
        folder.mkdir(parents=True)
        (folder / "index.html").write_text(PAGE)
        (folder / "shots").mkdir()
        (folder / "shots" / "stale.png").write_bytes(b"old")
        code, output, pngs = design.shoot_concept(p, folder)
        self.assertEqual(code, 0, output)
        self.assertEqual(pngs, [folder / "shots" / "desktop-light.png"])
        rec = json.loads((tmp / "record.json").read_text())
        self.assertEqual(rec["argv"], [str(folder / "shots")])
        self.assertEqual(Path(rec["cwd"]).resolve(), p.root.resolve())
        self.assertTrue(Path(rec["page"]).is_absolute())
        self.assertEqual(Path(rec["page"]).resolve(), (folder / "index.html").resolve())
        self.assertFalse((folder / "shots" / "stale.png").exists())


SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "screenshot.py"
FAKE_CHROME = """#!{python}
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["STUB_RECORD"], "a") as f:
    f.write(json.dumps(argv) + "\\n")
teardown = os.environ.get("STUB_TEARDOWN", "")
if teardown != "nothing":
    for a in argv:
        if a.startswith("--screenshot="):
            with open(a.split("=", 1)[1], "wb") as f:
                f.write(b"\\x89PNG\\r\\n\\x1a\\nstub")
    if "--dump-dom" in argv:
        print("<html><body>drawn</body></html>")
if teardown:   # what a real macOS Chrome sometimes does after its work: hang on shutdown, then kill itself
    print("Teardown watchdog expired; recording dump and terminating.", file=sys.stderr)
    sys.exit(2)
"""


class ScreenshotPageModeTests(unittest.TestCase):
    """scripts/screenshot.py with WELD_SCREENSHOT_PAGE: a fake Chrome only, never a real browser or server."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="factory-page-shots-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out, self.record, self.scratch = self.tmp / "out", self.tmp / "calls.jsonl", self.tmp / "scratch"
        self.scratch.mkdir()
        self.page = self.tmp / "concept" / "index.html"
        self.page.parent.mkdir()
        self.page.write_text(PAGE)

    def script(self, page: Path, chrome: str, **extra: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "WELD_CHROME": chrome, "WELD_SCREENSHOT_PAGE": str(page),
               "STUB_RECORD": str(self.record), "TMPDIR": str(self.scratch), **extra}
        return subprocess.run([sys.executable, str(SCRIPT), str(self.out)], cwd=self.tmp, env=env,
                              capture_output=True, text=True, timeout=60)

    def fake_chrome(self) -> str:
        path = self.tmp / "fake-chrome"
        path.write_text(FAKE_CHROME.format(python=sys.executable))
        path.chmod(0o755)
        return str(path)

    def load(self):
        spec = importlib.util.spec_from_file_location("screenshot_script", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def shots(self) -> tuple[str, ...]:
        return self.load().SHOTS

    def test_a_chrome_killed_by_its_teardown_watchdog_after_the_picture_still_counts(self):
        # The evaluator's macOS Chrome dumped the page, then exited 2 with "Teardown watchdog expired".
        r = self.script(self.page, self.fake_chrome(), STUB_TEARDOWN="after")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in self.out.glob("*.png")), sorted(self.shots()))
        calls = [json.loads(line) for line in self.record.read_text().splitlines()]
        # The stub draws the same bytes every time, so each picture settles after exactly two captures;
        # a retry of any teardown-killed capture would show up as more calls.
        self.assertEqual(len(calls), 2 * len(self.shots()), "no retry when the picture was written")
        self.assertTrue(all(any(a.startswith("--screenshot=") for a in c) for c in calls), calls)

    def test_a_teardown_watchdog_before_the_picture_is_retried_once_then_fails(self):
        r = self.script(self.page, self.fake_chrome(), STUB_TEARDOWN="nothing")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Chrome exited 2", r.stderr)
        self.assertIn("check that this Chrome runs headless", r.stderr)
        self.assertEqual(len(self.record.read_text().splitlines()), 2, "one retry, then it stops")

    def test_stale_pictures_cannot_pass_for_a_teardown_that_drew_nothing(self):
        self.out.mkdir()
        for name in self.shots():
            (self.out / name).write_bytes(b"old")
        r = self.script(self.page, self.fake_chrome(), STUB_TEARDOWN="nothing")
        self.assertEqual(r.returncode, 1, r.stdout)

    def test_a_dom_dump_killed_by_the_teardown_watchdog_is_kept(self):
        mod, chrome = self.load(), self.fake_chrome()
        os.environ["STUB_RECORD"], os.environ["STUB_TEARDOWN"] = str(self.record), "after"
        self.addCleanup(os.environ.pop, "STUB_RECORD", None)
        self.addCleanup(os.environ.pop, "STUB_TEARDOWN", None)
        r = mod._chrome([chrome, "--dump-dom", "http://x/"], mod._dumped)
        self.assertIn("drawn", r.stdout)
        os.environ["STUB_TEARDOWN"] = "nothing"
        with self.assertRaises(mod.Failed):
            mod._chrome([chrome, "--dump-dom", "http://x/"], mod._dumped)
        # any other non-zero exit is still a failure at once, with no retry
        os.environ["STUB_TEARDOWN"] = ""
        bad = self.tmp / "bad-chrome"
        bad.write_text(f"#!{sys.executable}\nimport sys\nprint('<html>')\nsys.exit(3)\n")
        bad.chmod(0o755)
        with self.assertRaises(mod.Failed):
            mod._chrome([str(bad), "--dump-dom", "http://x/"], mod._dumped)

    def test_photographs_the_file_url_without_a_server_or_fixture(self):
        r = self.script(self.page, self.fake_chrome())
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = [json.loads(line) for line in self.record.read_text().splitlines()]
        shots = self.shots()
        self.assertGreaterEqual(len(calls), 2 * len(shots), "each picture is captured at least twice to settle")
        self.assertTrue(all(any(a.startswith("--screenshot=") for a in c) for c in calls), calls)
        url = self.page.resolve().as_uri()
        self.assertTrue(url.startswith("file://"))
        self.assertTrue(all(c[-1] == url for c in calls), calls)
        self.assertFalse(any("http://" in a for c in calls for a in c), "no weld watch server")
        self.assertFalse(any("--dump-dom" in c for c in calls), "no dashboard render or width check")
        self.assertEqual(sorted(p.name for p in self.out.glob("*.png")), sorted(shots))
        self.assertEqual(list(self.scratch.iterdir()), [], "no fixture project was built")
        self.assertIn("wrote ", r.stdout)

    def test_page_that_does_not_exist_exits_1_and_says_what_to_do(self):
        missing = self.tmp / "nowhere" / "index.html"
        r = self.script(missing, self.fake_chrome())
        self.assertEqual(r.returncode, 1)
        self.assertIn(str(missing), r.stderr)
        self.assertIn("WELD_SCREENSHOT_PAGE", r.stderr)
        self.assertIn("point it at an existing", r.stderr)
        self.assertFalse(self.record.exists(), "Chrome never ran")

    def test_without_chrome_page_mode_skips(self):
        r = self.script(self.page, "none")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip().startswith("skipped: no Chrome found"), r.stdout)
        self.assertEqual(list(self.out.glob("*.png")), [])


class DesignCommandTests(unittest.TestCase):
    """`weld design [path] "what the screen is for"` on the command line."""

    def setUp(self):
        self.p = make_project()
        self.addCleanup(shutil.rmtree, self.p.root, True)

    def main(self, argv, worker=None):
        """Run the CLI with stdout captured; with `worker`, cli._worker hands that FakeWorker over."""
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            if worker is not None:
                stack.enter_context(mock.patch.object(cli, "_worker", lambda args, project: worker))
            stack.enter_context(contextlib.redirect_stdout(out))
            code = cli.main(argv)
        return code, out.getvalue()

    def test_help_shows_the_arguments_and_options(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            cli.main(["design", "--help"])
        self.assertEqual(e.exception.code, 0)
        for word in ("path", "screen", "--worker", "--script", "--model", "--again"):
            self.assertIn(word, out.getvalue())

    def test_help_from_the_command_line(self):
        r = subprocess.run([sys.executable, "-m", "weld", "design", "--help"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("screen", r.stdout)
        self.assertIn("--again", r.stdout)

    def test_three_concepts_written_and_listed(self):
        w = FakeWorker([designer(), designer(), designer()])
        code, out = self.main(["design", str(self.p.root), SCREEN, "--worker", "fake"], w)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(w.calls), 3)
        for d in DIRECTIONS:
            folder = concept_dir(self.p.root, d["name"])
            self.assertTrue((folder / "index.html").is_file())
            self.assertTrue((folder / "rationale.md").is_file())
            self.assertIn(f"  ok   {d['name']}: docs/design/concepts/{d['name']}/index.html, rationale.md, 0 screenshot(s)", out)
            self.assertIn(SCREEN, w.calls[DIRECTIONS.index(d)]["prompt"])
        self.assertNotIn("FAIL", out)
        self.assertIn("open the index.html files", out)
        self.assertFalse((self.p.root / ".weld" / "runs").exists(), "no run is made")

    def test_scripted_worker_from_a_json_file(self):
        """--script feeds plain JSON answers: no page gets written, so every concept fails and says why."""
        script = self.p.root / "script.json"
        script.write_text(json.dumps([{"rationale": lines_for("x"), "summary": "s"}] * 3))
        code, out = self.main(["design", str(self.p.root), SCREEN, "--worker", "fake", "--script", str(script)])
        self.assertEqual(code, 1)
        for d in DIRECTIONS:
            self.assertIn(f"  FAIL {d['name']}: index.html is missing", out)

    def test_one_failed_concept_fails_the_command_and_says_to_run_it_again(self):
        w = FakeWorker([designer(), designer(rationale=lines_for("x")[:3]), designer()])
        code, out = self.main(["design", str(self.p.root), SCREEN, "--worker", "fake"], w)
        self.assertEqual(code, 1)
        bad = DIRECTIONS[1]["name"]
        fail = [l for l in out.splitlines() if l.startswith("  FAIL ")]
        self.assertEqual(len(fail), 1, out)
        self.assertIn(bad, fail[0])
        self.assertIn("3 non-empty rationale line(s), not 5", fail[0])
        self.assertIn(f"  ok   {DIRECTIONS[0]['name']}:", out)
        last = out.strip().splitlines()[-1]
        self.assertIn("run `weld design` again", last)
        self.assertIn("only the missing or broken concepts", last)

        # running it again redoes only the broken one; the other two are kept
        w2 = FakeWorker([designer()])
        code, out = self.main(["design", str(self.p.root), SCREEN, "--worker", "fake"], w2)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(w2.calls), 1)
        self.assertIn(DIRECTIONS[1]["brief"], w2.calls[0]["prompt"])
        self.assertIn(f"  kept {DIRECTIONS[0]['name']}: docs/design/concepts/{DIRECTIONS[0]['name']}/index.html", out)
        self.assertIn(f"  ok   {bad}:", out)

    def test_again_redoes_all_three(self):
        self.main(["design", str(self.p.root), SCREEN, "--worker", "fake"], FakeWorker([designer()] * 3))
        w = FakeWorker([designer()] * 3)
        code, out = self.main(["design", str(self.p.root), SCREEN, "--worker", "fake", "--again"], w)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(w.calls), 3)
        self.assertNotIn("  kept ", out)

    def test_no_screenshot_command_warns_and_still_passes(self):
        code, out = self.main(["design", str(self.p.root), SCREEN, "--worker", "fake"], FakeWorker([designer()] * 3))
        self.assertEqual(code, 0, out)
        warn = [l for l in out.splitlines() if l.startswith("  warn ")]
        self.assertEqual(len(warn), 1, out)
        self.assertIn("no pictures were taken", warn[0])
        self.assertIn("[commands] screenshot", warn[0])
        self.assertIn("weld.toml", warn[0])

    def test_screenshots_are_counted_and_a_failing_command_fails(self):
        shooter = self.p.root / "shoot.py"
        shooter.write_text("import os, sys, pathlib\nassert os.environ['WELD_SCREENSHOT_PAGE'].endswith('index.html')\n"
                           "out = pathlib.Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)\n"
                           "(out / 'desktop-light.png').write_bytes(b'png'); (out / 'phone-dark.png').write_bytes(b'png')\n")
        toml = self.p.root / "weld.toml"
        toml.write_text(toml.read_text().replace("test = 'true'\n", f"test = 'true'\nscreenshot = '{sys.executable} shoot.py'\n"))
        code, out = self.main(["design", str(self.p.root), SCREEN, "--worker", "fake"], FakeWorker([designer()] * 3))
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count(", 2 screenshot(s)"), 3, out)
        self.assertNotIn("  warn ", out)
        for d in DIRECTIONS:
            self.assertTrue((concept_dir(self.p.root, d["name"]) / "shots" / "desktop-light.png").is_file())

        (self.p.root / "broken.py").write_text("print('chrome fell over'); raise SystemExit(3)\n")
        toml.write_text(toml.read_text().replace("shoot.py", "broken.py"))
        code, out = self.main(["design", str(self.p.root), SCREEN, "--worker", "fake"], FakeWorker([]))
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("  FAIL "), 3, out)
        self.assertIn("the screenshot command exited 3", out)
        self.assertIn("chrome fell over", out)

    def test_no_path_means_the_current_directory_and_the_word_is_the_screen(self):
        args = {}
        def fake_worker(a, project):
            args.update(screen=a.screen, path=a.path, root=project.root)
            return FakeWorker([designer()] * 3)
        here = os.getcwd()
        os.chdir(self.p.root)
        self.addCleanup(os.chdir, here)
        out = io.StringIO()
        with mock.patch.object(cli, "_worker", fake_worker), contextlib.redirect_stdout(out):
            code = cli.main(["design", "x", "--worker", "fake"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual((args["screen"], args["path"], args["root"]), ("x", ".", self.p.root.resolve()))
        self.assertTrue((concept_dir(self.p.root, DIRECTIONS[0]["name"]) / "index.html").is_file())

    def test_missing_factory_toml_uses_the_project_load_message(self):
        (self.p.root / "weld.toml").unlink()
        with self.assertRaises(FileNotFoundError) as e:
            self.main(["design", str(self.p.root), SCREEN, "--worker", "fake"], FakeWorker([]))
        self.assertIn("weld init", str(e.exception))

    def test_docs_name_the_command(self):
        self.assertIn('weld design [path] "what the screen is for"', cli.__doc__)
        readme = (ROOT / "docs" / "manual.md").read_text()
        section = readme[readme.index("## Design concepts: weld design"):]
        section = section[:section.index("\n## ", 1)]
        for text in [d["name"] for d in DIRECTIONS] + ["docs/design/concepts/NAME/index.html", "rationale.md", "shots/",
                                                      "WELD_SCREENSHOT_PAGE", "--again", "real data"]:
            self.assertIn(text, section)


if __name__ == "__main__":
    unittest.main()
