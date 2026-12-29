"""Delivering as a pull request: the run's branch is pushed and a pull request opened; main is never touched."""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from weld import gitops, watch
from weld.gates import Gates
from weld.project import Project, config_path, set_deliver
from weld.run import Factory
from weld.worker import FakeWorker
from tests.test_factory import APPROVE, GIT, PASS, PLAN, builder, make_repo

URL = "https://github.com/someone/app/pull/7"


def add_origin(root: Path) -> Path:
    """A bare repository beside `root`, added as its origin: a real remote to push to."""
    bare = Path(tempfile.mkdtemp(prefix="factory-test-origin-")) / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(GIT + ["remote", "add", "origin", str(bare)], cwd=root, check=True)
    return bare


class Recorder:
    """Stands in for `gitops.open_pr`: records the call; can be told to fail the first time."""

    def __init__(self, fail_first: str = ""):
        self.calls, self.fail = [], fail_first

    def __call__(self, root, branch, base, title, body):
        self.calls.append({"root": root, "branch": branch, "base": base, "title": title, "body": body})
        if self.fail:
            message, self.fail = self.fail, ""
            raise RuntimeError(message)
        return URL


class DeliverPrTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()
        self.real = gitops.open_pr
        self.pr = gitops.open_pr = Recorder()
        self.addCleanup(setattr, gitops, "open_pr", self.real)

    def factory(self, answers, **kw):
        return Factory(Project.load(self.root), FakeWorker(answers), Gates(), say=lambda *_: None, **kw)

    def run_it(self, **kw):
        f = self.factory([PLAN, APPROVE, builder(), PASS], **kw)
        return f, f.resume(f.start("Add subtract"))

    def test_the_branch_is_pushed_a_pull_request_opened_and_main_left_alone(self):
        bare = add_origin(self.root)
        before, main = gitops.head(self.root), gitops.current_branch(self.root)
        f, s = self.run_it(deliver="pr")
        self.assertEqual((s.phase, s.note), ("pr-opened", URL))
        self.assertEqual(gitops.head(self.root), before)                       # nothing was merged
        self.assertNotIn("subtract", (self.root / "app.py").read_text())
        pushed = gitops.git(bare, "rev-parse", s.branch)
        self.assertEqual(pushed, gitops.git(self.root, "rev-parse", s.branch))
        self.assertIn("subtract", gitops.git(bare, "show", f"{s.branch}:app.py"))
        (call,) = self.pr.calls
        self.assertEqual((call["branch"], call["base"], call["title"]), (s.branch, main, "Add subtract"))
        body = call["body"]
        for words in ("## What was asked", "> Add subtract", "## What was built", "| ✅ | **f1** subtract | passed | 1 | 1 of 1 criteria met |",
                      "## How it was checked", "Nothing was merged", "<details><summary>Acceptance criteria and the judge's evidence</summary>",
                      "app.py:4 subtract returns a - b", "<details><summary>The plan the builders worked from</summary>", "Add subtract(a, b).",
                      f"run `{s.id}`", "1 of 1 features"):
            self.assertIn(words, body)
        self.assertLess(body.index("## What was built"), body.index("<details>"))      # the summary first, the detail folded away
        self.assertFalse(Path(s.worktree).exists())
        events = [e for e in f.store.events(s.id) if e["event"] == "run.pr_opened"]
        self.assertEqual([(e["url"], e["branch"], e["base"]) for e in events], [(URL, s.branch, main)])
        self.assertNotIn("run.merged", [e["event"] for e in f.store.events(s.id)])

    def test_the_config_file_chooses_it_and_the_flag_overrides_it(self):
        add_origin(self.root)
        path = config_path(self.root)
        before = path.read_text()
        self.assertEqual(Project.load(self.root).deliver, "merge")
        set_deliver(self.root, "pr")
        self.assertEqual(Project.load(self.root).deliver, "pr")
        self.assertEqual(path.read_text().replace('deliver = "pr"\n', ""), before)     # nothing else in the file moved
        set_deliver(self.root, "merge")
        set_deliver(self.root, "pr")
        self.assertEqual(path.read_text().count("deliver ="), 1)
        subprocess.run(GIT + ["commit", "-q", "-am", "deliver as pull requests"], cwd=self.root, check=True)
        _, s = self.run_it()
        self.assertEqual(s.phase, "pr-opened")
        _, s = self.run_it(deliver="merge")                                    # the flag wins over the file
        self.assertEqual(s.phase, "merged")
        with self.assertRaises(ValueError):
            set_deliver(self.root, "email")
        path.write_text(path.read_text().replace('deliver = "pr"', 'deliver = "fax"'))
        with self.assertRaisesRegex(ValueError, 'deliver must be "merge" or "pr"'):
            Project.load(self.root)

    def test_without_a_remote_the_run_waits_and_resume_delivers_once_there_is_one(self):
        f, s = self.run_it(deliver="pr")
        self.assertEqual(s.phase, "awaiting-merge")
        self.assertIn("no remote named origin", s.note)
        self.assertIn(f"weld resume {s.id}", s.note)
        self.assertEqual(self.pr.calls, [])
        add_origin(self.root)
        g = self.factory([], deliver="pr")
        self.assertEqual(g.resume(g.store.load(s.id)).phase, "pr-opened")

    def test_when_the_pull_request_cannot_be_opened_the_branch_is_pushed_and_resume_finishes(self):
        bare = add_origin(self.root)
        self.pr.fail = "the gh command is not installed (https://cli.github.com), so no pull request was opened"
        f, s = self.run_it(deliver="pr")
        self.assertEqual(s.phase, "awaiting-merge")
        self.assertIn("is pushed, but the pull request could not be opened", s.note)
        self.assertIn("gh command is not installed", s.note)
        self.assertTrue(gitops.git(bare, "rev-parse", s.branch))
        g = self.factory([], deliver="pr")
        self.assertEqual(g.resume(g.store.load(s.id)).phase, "pr-opened")
        self.assertEqual(len(self.pr.calls), 2)

    def test_a_refused_push_says_so_and_stays_resumable(self):
        subprocess.run(GIT + ["remote", "add", "origin", "/no/such/place.git"], cwd=self.root, check=True)
        _, s = self.run_it(deliver="pr")
        self.assertEqual(s.phase, "awaiting-merge")
        self.assertIn(f"pushing {s.branch} failed", s.note)
        self.assertEqual(self.pr.calls, [])

    def test_the_backlog_item_is_ticked_on_the_branch_and_not_taken_again(self):
        bare = add_origin(self.root)
        f = self.factory([PLAN, APPROVE, builder(), PASS], deliver="pr")
        self.assertEqual(f.next_backlog_item(), "Add subtract")
        s = f.resume(f.start(f.next_backlog_item()))
        self.assertEqual(s.phase, "pr-opened")
        self.assertIn("- [ ] Add subtract", (self.root / "BACKLOG.md").read_text())          # main: untouched
        self.assertIn("- [x] Add subtract", gitops.git(bare, "show", f"{s.branch}:BACKLOG.md"))   # the pull request ticks it
        self.assertEqual(f.next_backlog_item(), "Add multiply")                              # and the loop moves on

    def test_the_dashboard_says_a_pull_request_waits(self):
        add_origin(self.root)
        _, s = self.run_it(deliver="pr")
        snap = watch.snapshot(self.root)
        run = next(r for r in snap["runs"] if r["id"] == s.id)
        self.assertEqual(run["badge"], "pr-opened")
        self.assertIn(f'"Add subtract" is a pull request waiting for you: {URL}', [a["text"] for a in snap["attention"]])
        self.assertTrue(any("pull request opened" in f["text"] for f in snap["feed_sentences"]))


class SignInTests(unittest.TestCase):
    """Nobody signed in: the run pauses at once with what to do, and the saved sign-in is found from any shell."""

    def test_a_worker_that_is_not_signed_in_pauses_the_run_without_retrying(self):
        from weld.worker import Result, transient_kind
        error = ("Failed to authenticate: this login reached its time limit and cannot be renewed. Run `claude auth login` to sign in "
                 "again, or use `claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs")
        self.assertEqual(transient_kind(error), "sign-in")
        self.assertEqual(transient_kind("API Error: 401 unauthorized"), "auth")          # a passing fault is still retried
        calls, slept = [], []

        class NotSignedIn:
            def run(self, cwd, prompt, **kw):
                calls.append(1)
                return Result(text="", cost_usd=0, turns=1, ok=False, error=error)

        root = make_repo()
        f = Factory(Project.load(root), NotSignedIn(), Gates(), say=lambda *_: None, sleep=slept.append)
        from weld.pause import PausedByPerson  # noqa: F401  (only to show which pause this is not)
        try:
            state = f.start("Add subtract")
        except Exception as e:                       # a pause surfaces as the run's own Pause
            state = f.last_run
            self.assertIn("not signed in", str(e))
        self.assertEqual((len(calls), slept), (1, []))                                  # one try, no waiting
        state = f.store.load(state.id)
        self.assertEqual(state.phase, "planning")                                       # paused where it was, resumable
        self.assertIn("Claude is not signed in", state.note)
        self.assertIn("weld token", state.note)
        self.assertIn(f"weld resume {state.id}", state.note)

    def test_weld_token_saves_a_sign_in_only_its_owner_can_read_and_the_worker_uses_it(self):
        from weld import worker
        home = Path(tempfile.mkdtemp(prefix="factory-test-weldhome-"))
        saved = os.environ.get("WELD_HOME")
        os.environ["WELD_HOME"] = str(home)
        self.addCleanup(lambda: os.environ.pop("WELD_HOME", None) if saved is None else os.environ.__setitem__("WELD_HOME", saved))
        self.assertEqual(worker.saved_env(), {})
        path = worker.save_token("  tok-abc123  ")
        self.assertEqual(path, home / "env")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(worker.saved_env(), {"CLAUDE_CODE_OAUTH_TOKEN": "tok-abc123"})
        with self.assertRaises(ValueError):
            worker.save_token("two words")
        path.write_text("CLAUDE_CODE_OAUTH_TOKEN=tok-abc123\nPATH=/evil\nLD_PRELOAD=x\n# a comment\n")
        self.assertEqual(worker.saved_env(), {"CLAUDE_CODE_OAUTH_TOKEN": "tok-abc123"})   # nothing but the sign-in names is read
        exe = home / "fakeclaude"
        exe.write_text('#!/bin/sh\nprintf \'{"type":"result","subtype":"success","is_error":false,"result":"%s","total_cost_usd":0,"num_turns":1}\\n\' "$CLAUDE_CODE_OAUTH_TOKEN"\n')
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        had = os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        self.addCleanup(lambda: had is not None and os.environ.__setitem__("CLAUDE_CODE_OAUTH_TOKEN", had))
        r = worker.Worker(binary=str(exe)).run(home, "hello", tools=[], max_turns=1, timeout=30)
        self.assertEqual((r.ok, r.text), (True, "tok-abc123"))                           # the saved sign-in reached the program
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "from-the-shell"
        r = worker.Worker(binary=str(exe)).run(home, "hello", tools=[], max_turns=1, timeout=30)
        self.assertEqual(r.text, "from-the-shell")                                        # a shell that has its own keeps it
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)


class BaselineTests(unittest.TestCase):
    """Tests that fail before any work: the run ends at once, having started no agent."""

    def test_a_failing_test_command_stops_the_run_before_any_agent_and_says_what_to_do(self):
        from weld.run import Stop
        root = make_repo(test_cmd='sh -c "echo NO TESTS RAN; exit 5"')
        calls = []

        class Never:
            def run(self, *a, **k):
                calls.append(1)
                raise AssertionError("no agent may be started")

        f = Factory(Project.load(root), Never(), Gates(), say=lambda *_: None, check_baseline=True)
        with self.assertRaises(Stop) as stopped:
            f.start("Add subtract")
        self.assertEqual(calls, [])
        s = f.store.load(f.last_run.id)
        self.assertEqual((s.phase, s.cost_usd), ("failed", 0))
        for words in ("the tests do not pass yet, before any work", "exits 5 (NO TESTS RAN)", "weld.toml under [commands] test", "--no-baseline"):
            self.assertIn(words, s.note)
        self.assertIn("tests do not pass yet", str(stopped.exception))
        self.assertEqual([e["code"] for e in f.store.events(s.id) if e["event"] == "baseline.failed"], [5])
        feed = [x["text"] for x in watch.snapshot(root)["feed_sentences"]]
        self.assertTrue(any("was not started: the tests do not pass yet" in x for x in feed), feed)

    def test_passing_tests_let_the_run_go_on_and_the_check_can_be_turned_off(self):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates(), say=lambda *_: None, check_baseline=True)
        self.assertEqual(f.resume(f.start("Add subtract")).phase, "merged")
        broken = make_repo(test_cmd="false")
        g = Factory(Project.load(broken), FakeWorker([PLAN, APPROVE]), Gates(), say=lambda *_: None)      # as --no-baseline
        self.assertEqual(g.start("Fix the tests").phase, "awaiting-spec")      # planned: it was not stopped at the door


class LineLabelTests(unittest.TestCase):
    def test_a_repo_that_delivers_pull_requests_ends_its_line_in_push_and_pull_request(self):
        root = make_repo()
        labels = lambda: [s["label"] for s in watch.snapshot(root)["line"]["stations"]][-2:]
        self.assertEqual(labels(), ["Merge", "Main"])
        set_deliver(root, "pr")
        snap = watch.snapshot(root)
        self.assertEqual(snap["deliver"], "pr")
        self.assertEqual(labels(), ["Push", "Pull request"])
        self.assertIn("Pull request", [l["text"] for l in snap["line"]["geometry"]["labels"]])   # the web page draws the same words


class OpenPrTests(unittest.TestCase):
    """`gitops.open_pr` against a stand-in `gh` on the PATH that records how it was called."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factory-test-gh-"))
        self.log = self.dir / "calls.log"
        self.addCleanup(os.environ.__setitem__, "PATH", os.environ["PATH"])

    def gh(self, script: str) -> None:
        exe = self.dir / "gh"
        exe.write_text(f'#!/bin/sh\necho "$@" >> "{self.log}"\n{script}\n')
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        os.environ["PATH"] = f"{self.dir}{os.pathsep}{os.environ['PATH']}"

    def test_it_creates_one_with_the_body_on_stdin_and_returns_the_url(self):
        self.gh(f'if [ "$2" = "view" ]; then exit 1; fi\ncat > "{self.dir}/body.txt"\necho "Creating pull request"\necho "{URL}"')
        self.assertEqual(gitops.open_pr(self.dir, "weld/x", "main", "A title", "the body"), URL)
        self.assertEqual((self.dir / "body.txt").read_text(), "the body")
        self.assertIn("pr create --head weld/x --base main --title A title --body-file -", self.log.read_text())

    def test_one_already_open_is_reused(self):
        self.gh(f'if [ "$2" = "view" ]; then echo "{URL} OPEN"; exit 0; fi\nexit 9')
        self.assertEqual(gitops.open_pr(self.dir, "weld/x", "main", "t", "b"), URL)
        self.assertNotIn("create", self.log.read_text())

    def test_a_failure_carries_ghs_own_words(self):
        self.gh('if [ "$2" = "view" ]; then exit 1; fi\necho "error: not logged in" >&2\nexit 4')
        with self.assertRaisesRegex(RuntimeError, "not logged in"):
            gitops.open_pr(self.dir, "weld/x", "main", "t", "b")

    def test_without_gh_it_says_how_to_get_it(self):
        os.environ["PATH"] = str(self.dir)                     # an empty folder: no gh, and no git either
        with self.assertRaisesRegex(RuntimeError, "gh command is not installed"):
            gitops.open_pr(self.dir, "weld/x", "main", "t", "b")


if __name__ == "__main__":
    unittest.main()


class NewestWorkerTests(unittest.TestCase):
    """Two installs of the worker program on the PATH: the newest is used, wherever it sits."""

    def test_the_newest_install_wins_and_the_older_one_is_named(self):
        from weld import worker
        old, new = Path(tempfile.mkdtemp(prefix="factory-test-old-")), Path(tempfile.mkdtemp(prefix="factory-test-new-"))
        for d, version in ((old, "2.0.30"), (new, "2.1.325")):
            exe = d / "fakeclaude"
            exe.write_text(f'#!/bin/sh\necho "{version} (Claude Code)"\n')
            exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        saved = os.environ["PATH"]
        self.addCleanup(os.environ.__setitem__, "PATH", saved)
        os.environ["PATH"] = f"{old}{os.pathsep}{new}{os.pathsep}{saved}"        # the old one first, as Homebrew leaves it
        w = worker.Worker(binary="fakeclaude")
        self.assertEqual(w.available(), str(new / "fakeclaude"))
        self.assertEqual(w.shadowed(), [f"{old / 'fakeclaude'} (2.0.30)"])
        os.environ["PATH"] = f"{old}{os.pathsep}{saved}"                         # only one: it is used, and nothing is run to compare
        self.assertEqual(w.available(), str(old / "fakeclaude"))
        self.assertEqual(w.shadowed(), [])
        self.assertIsNone(worker.Worker(binary="no-such-program-here").available())
        self.assertEqual(worker.Worker(binary=str(new / "fakeclaude")).available(), str(new / "fakeclaude"))   # a path is taken as given
