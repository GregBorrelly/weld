"""The factory, end to end, with a scripted worker in a throwaway git repository."""
from __future__ import annotations

import ast
import contextlib
import functools
import html
import http.client
import importlib.util
import inspect
import io
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Callable
from unittest import mock
from pathlib import Path

from weld import gitops, roles
from weld.budget import Budget, BudgetExceeded
from weld.gates import Gates
from weld.project import Project, first_open_item, matches_protected, open_items, parse_checks, write_template
from weld.report import report
from weld.run import RESUMABLE, Factory, Pause, Stop, tamper_verdict
from weld.cli import main
from weld.exam import (KINDS, MergedFeature, apply_defect, build_case_repo, is_source_file, is_test_file,
                          judge_case, merged_features, outcome, prepare_cases, run_exam, stage_of)
from weld.state import Feature, RunState, Store, format_duration
from weld import watch
from weld.watch import PAGE, STALL_SECONDS, make_server, snapshot, spend
from weld.worker import FakeWorker, Result, Worker, transient_kind

GIT = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]


def make_repo(test_cmd: str = "python3 -c \"import app; assert app.add(1, 2) == 3\"") -> Path:
    root = Path(tempfile.mkdtemp(prefix="factory-test-"))
    subprocess.run(GIT + ["init", "-q"], cwd=root, check=True)
    (root / "app.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "scenarios").mkdir()
    (root / "scenarios" / "sum.md").write_text("# Adding works\nadd(1, 2) is 3.\n")
    (root / "BACKLOG.md").write_text("# Backlog\n- [ ] Add subtract\n- [ ] Add multiply\n")
    (root / "weld.toml").write_text(f"[project]\nname = 't'\nscenarios = 'scenarios'\nbacklog = 'BACKLOG.md'\nprotected = ['LICENSE']\n[commands]\ntest = '{test_cmd}'\n[agents]\nmax_turns = 3\nmax_attempts = 2\ndaily_budget_usd = 1.0\n")
    subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
    subprocess.run(GIT + ["commit", "-q", "-m", "start"], cwd=root, check=True)
    return root


PLAN = {"spec": "Add subtract(a, b).", "features": [{"id": "f1", "title": "subtract", "acceptance": ["app.subtract(3, 1) == 2"]}]}
APPROVE = {"approve": True, "issues": [], "summary": "fine"}
PASS = {"pass": True, "score": 8, "issues": [], "scenarios": [{"name": "sum.md", "satisfied": True}], "summary": "good",
        "criteria": [{"n": 1, "met": True, "evidence": "app.py:4 subtract returns a - b; `python3 -c 'import app; print(app.subtract(3, 1))'` prints 2"}]}
UNMET = [{"n": 1, "met": False, "evidence": "`python3 -c 'import app; print(app.subtract(3.5, 1))'` raises TypeError"}]   # PLAN's one criterion, not met
MET = PASS["criteria"]


def builder(text="def subtract(a, b):\n    return a - b\n"):
    def go(cwd: Path, prompt: str):
        (cwd / "app.py").write_text((cwd / "app.py").read_text() + "\n\n" + text)
        subprocess.run(GIT + ["commit", "-q", "-am", "f1: subtract"], cwd=cwd, check=True)
        return "added subtract"
    return go


def write_events(store: Store, state: RunState, events: list[dict], ts: list[float] | None = None) -> None:
    """Replace a run's log with events at chosen times, since Store.log stamps the real clock."""
    ts = ts or [state.created + i for i in range(len(events))]
    lines = [json.dumps({"t": t, "run": state.id, **e}) for t, e in zip(ts, events, strict=True)]
    (store.dir(state.id) / "events.jsonl").write_text("".join(l + "\n" for l in lines))


def timed_run(store: Store, events: list[dict], ts: list[float] | None = None, rid: str = "", brief: str = "do a thing", cost: float = 0.0) -> RunState:
    """A merged run created at t=1000 with a hand-written log."""
    s = store.new_run("t", brief)
    if rid:
        store.dir(s.id).rename(store.dir(rid))
        s.id = rid
    s.created, s.phase, s.cost_usd = 1000.0, "merged", cost
    s.features = [Feature(id="f1", title="x", acceptance=[], status="passed")]
    store.save(s)
    write_events(store, s, events, ts)
    return s


class ProjectTests(unittest.TestCase):
    def test_load_and_protected_paths(self):
        p = Project.load(make_repo())
        self.assertEqual(p.name, "t")
        self.assertEqual(p.max_attempts, 2)
        self.assertEqual(len(p.scenario_files()), 1)
        self.assertEqual(sorted(p.protected_paths()), sorted(["LICENSE", "scenarios/**", "weld.toml"]))
        d1 = p.scenarios_digest()
        (p.scenarios / "sum.md").write_text("changed")
        self.assertNotEqual(d1, p.scenarios_digest())

    def test_template_and_missing(self):
        root = Path(tempfile.mkdtemp())
        with self.assertRaises(FileNotFoundError):
            Project.load(root)
        write_template(root, test="pytest")
        p = Project.load(root)
        self.assertEqual(p.test, "pytest")
        self.assertTrue((root / "scenarios").is_dir())
        with self.assertRaises(FileExistsError):
            write_template(root)

    def _with_agents(self, lines: str) -> Project:
        root = make_repo()
        t = (root / "weld.toml").read_text()
        if "max_turns" in lines.replace("_max_turns", ""):
            t = t.replace("max_turns = 3\n", "")      # the shared value is being set by the test
        (root / "weld.toml").write_text(t + lines)
        return Project.load(root)

    def test_role_settings_override_the_shared_ones(self):
        p = self._with_agents('model = "sonnet"\nmax_turns = 30\nplanner_model = "opus"\nbuilder_max_turns = 90\n')
        self.assertEqual(p.model_for("planner"), "opus")
        self.assertEqual(p.model_for("builder"), "sonnet")
        self.assertEqual(p.max_turns_for("builder"), 90)
        self.assertEqual(p.max_turns_for("evaluator"), 30)

    def test_roles_fall_back_to_shared_then_defaults(self):
        p = self._with_agents('model = "haiku"\nmax_turns = 12\n')
        for role in ("planner", "reviewer", "builder", "evaluator", "proposer", "other"):
            self.assertEqual(p.model_for(role), "haiku")
            self.assertEqual(p.max_turns_for(role), 12)
        q = Project.load(make_repo())
        q.model, q.max_turns = None, 60
        self.assertIsNone(q.model_for("builder"))
        self.assertEqual(q.max_turns_for("builder"), 60)

    def test_proposer_resolves_like_planner(self):
        p = self._with_agents('model = "sonnet"\nplanner_model = "opus"\nplanner_max_turns = 7\n')
        self.assertEqual(p.model_for("proposer"), "opus")
        self.assertEqual(p.max_turns_for("proposer"), 7)

    def test_screenshot_command_is_read_and_optional(self):
        root = make_repo()
        self.assertIsNone(Project.load(root).screenshot)
        t = (root / "weld.toml").read_text()
        (root / "weld.toml").write_text(t.replace("[agents]\n", 'screenshot = "python3 shot.py"\n[agents]\n'))
        self.assertEqual(Project.load(root).screenshot, "python3 shot.py")

    def test_this_repository_sets_its_screenshot_command(self):
        """Only reads the config: the tests never run the command itself."""
        p = Project.load(Path(__file__).resolve().parent.parent)
        self.assertEqual(p.screenshot, "python3 scripts/screenshot.py")

    def test_init_template_has_a_commented_screenshot_line(self):
        import tomllib
        root = Path(tempfile.mkdtemp())
        with contextlib.redirect_stdout(io.StringIO()):
            main(["init", str(root)])
        text = (root / "weld.toml").read_text()
        commands = text.split("[commands]", 1)[1].split("[agents]", 1)[0]
        line = next(l for l in commands.splitlines() if l.startswith("# screenshot = "))
        for word in ("output directory", "PNG", "judge"):
            self.assertIn(word, line)
        self.assertNotIn("screenshot", tomllib.loads(text)["commands"])
        self.assertIsNone(Project.load(root).screenshot)

    def test_project_can_be_built_without_role_fields(self):
        p = Project.load(make_repo())
        q = Project(p.root, "x", None, "true", [], p.scenarios, None, [], 5, 1, 1.0, None)
        self.assertEqual(q.max_turns_for("builder"), 5)
        self.assertIsNone(q.model_for("builder"))
        self.assertIsNone(q.screenshot)

    def test_invalid_role_max_turns_names_the_key(self):
        for bad in ("0", "-3", '"many"', "2.5", "true"):
            with self.assertRaises(ValueError, msg=bad) as cm:
                self._with_agents(f"reviewer_max_turns = {bad}\n")
            self.assertIn("reviewer_max_turns", str(cm.exception))

    def test_parse_checks_reads_only_check_fences(self):
        text = "# T\n```python\nrm -rf x\n```\n```\nbare\n```\n```check\npytest -q\n```\n"
        self.assertEqual(parse_checks(text), ["pytest -q"])
        self.assertEqual(parse_checks("```python\n```check\nnope\n```\n"), [], "a check fence inside another fence is text")
        self.assertEqual(parse_checks("```check extra\nnope\n```\n"), [], "the opening line must be exactly ```check")
        self.assertEqual(parse_checks("```check   \nok\n```  \n"), ["ok"], "trailing whitespace is allowed")

    def test_parse_checks_skips_blank_and_comment_lines(self):
        self.assertEqual(parse_checks("```check\n\n# why\n  \na -b\n  # indented comment\nc | d\n```\n"), ["a -b", "c | d"])

    def test_parse_checks_concatenates_blocks_and_ignores_unclosed(self):
        self.assertEqual(parse_checks("```check\na\n```\ntext\n```check\nb\nc\n```\n"), ["a", "b", "c"])
        self.assertEqual(parse_checks("```check\na\n```\n```check\nb\n"), ["a"], "an unclosed block yields nothing")
        self.assertEqual(parse_checks("```check\nonly\n"), [])
        self.assertEqual(parse_checks(""), [])

    def test_scenario_checks_lists_scenarios_with_commands_sorted(self):
        p = Project.load(make_repo())
        self.assertEqual(p.scenario_checks(), [], "sum.md has no check block")
        (p.scenarios / "z.md").write_text("# Z\n```check\nzed\n```\n")
        (p.scenarios / "b").mkdir()
        (p.scenarios / "b" / "a.md").write_text("# A\n```check\n# note\none\ntwo\n```\n")
        (p.scenarios / "open.md").write_text("```check\nnever closed\n")
        digest = p.scenarios_digest()
        self.assertEqual(p.scenario_checks(), [("b/a.md", ["one", "two"]), ("z.md", ["zed"])])
        self.assertEqual(p.scenarios_digest(), digest)

    def test_scenario_checks_without_a_scenarios_folder_is_empty(self):
        p = Project.load(make_repo())
        shutil.rmtree(p.scenarios)
        self.assertEqual(p.scenario_checks(), [])

    def test_match_scenario_by_path_base_name_or_title(self):
        p = Project.load(make_repo())
        for name in ["sum.md", "sum", "SUM.md", " `sum.md` ", "scenarios/sum.md", "./sum.md", "Adding works", "# adding works", "Sum.MD", "'scenarios\\sum.md'"]:
            self.assertEqual(p.match_scenario(name), "sum.md", name)

    def test_match_scenario_gives_none_for_what_matches_no_file(self):
        p = Project.load(make_repo())
        for name in ["nope.md", "", None, "   ", "#", 7, ["sum.md"]]:
            self.assertIsNone(p.match_scenario(name), repr(name))
        (p.scenarios / "sum.md").unlink()
        self.assertIsNone(p.match_scenario("sum.md"))

    def test_match_scenario_ambiguous_name_matches_nothing(self):
        p = Project.load(make_repo())
        for d, title in (("a", "Refund in full"), ("b", "Refund in part")):
            (p.scenarios / d).mkdir()
            (p.scenarios / d / "refund.md").write_text(f"# {title}\nmoney back.\n")
        self.assertIsNone(p.match_scenario("refund"))
        self.assertIsNone(p.match_scenario("refund.md"))
        self.assertEqual(p.match_scenario("a/refund.md"), "a/refund.md")
        self.assertEqual(p.match_scenario("scenarios/B/Refund"), "b/refund.md")
        self.assertEqual(p.match_scenario("refund in part"), "b/refund.md", "an ambiguous base name falls through to the title")
        self.assertEqual(p.match_scenario("sum"), "sum.md")


class StateTests(unittest.TestCase):
    def test_checkpoint_round_trip_and_events(self):
        store = Store(Path(tempfile.mkdtemp()))
        s = store.new_run("t", "do a thing")
        s.phase = "building"
        store.save(s)
        store.log(s, "agent.done", role="builder", ok=True, cost_usd=0.25, turns=3)
        back = store.load(s.id)
        self.assertEqual(back.phase, "building")
        self.assertEqual([e["event"] for e in store.events(s.id)], ["run.created", "agent.done"])
        self.assertAlmostEqual(store.spent_today(), 0.25)
        self.assertEqual(store.latest().id, s.id)

    def test_format_duration(self):
        cases = {0: "0s", 59.9: "59s", 60: "1m00s", 65: "1m05s", 3599: "59m59s", 3600: "1h00m", 3725: "1h02m", 90000: "25h00m", -5: "0s"}
        for seconds, text in cases.items():
            self.assertEqual(format_duration(seconds), text)

    def test_duration_runs_from_creation_to_the_last_event(self):
        store = Store(Path(tempfile.mkdtemp()))
        s = timed_run(store, [{"event": "run.created"}, {"event": "agent.done", "role": "planner"}], ts=[1001.0, 1125.0])
        self.assertEqual(store.duration(s), 125.0)
        write_events(store, s, [{"event": "run.created"}], ts=[900.0])
        self.assertEqual(store.duration(s), 0.0, "a clock that went backwards is not a negative duration")
        (store.dir(s.id) / "events.jsonl").write_text("")
        self.assertEqual(store.duration(s), 0.0)
        (store.dir(s.id) / "events.jsonl").unlink()
        self.assertEqual(store.duration(s), 0.0)

    def test_evaluator_rounds_counts_only_finished_evaluator_sessions(self):
        store = Store(Path(tempfile.mkdtemp()))
        roles = ["planner", "reviewer", "builder", "evaluator", "builder", "evaluator"]
        s = timed_run(store, [{"event": kind, "role": r} for r in roles for kind in ("agent.start", "agent.done")])
        self.assertEqual(store.evaluator_rounds(s.id), 2)
        write_events(store, s, [{"event": "run.created"}, {"event": "agent.done"}, {"event": "agent.done", "role": "builder"}])
        self.assertEqual(store.evaluator_rounds(s.id), 0, "an event without a role is skipped, not an error")
        (store.dir(s.id) / "events.jsonl").unlink()
        self.assertEqual(store.evaluator_rounds(s.id), 0)


class StatusTests(unittest.TestCase):
    def status(self, root: Path) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["status", str(root)])
        return code, out.getvalue()

    def line(self, text: str, run_id: str) -> str:
        return next(l for l in text.splitlines() if l.startswith(run_id))

    def test_no_runs(self):
        code, text = self.status(Path(tempfile.mkdtemp()))
        self.assertEqual((code, text.strip()), (0, "loop: not running (start it with: weld start)\nno runs yet"))

    def test_line_shows_duration_rounds_cost_summary_and_brief(self):
        root = Path(tempfile.mkdtemp())
        store = Store(root)
        done = [{"event": "agent.done", "role": "evaluator"}]
        two = timed_run(store, done + [{"event": "feature.failed"}] + done, ts=[1050.0, 1051.0, 1125.0], rid="a-two", brief="b" * 80, cost=0.04)
        one = timed_run(store, done, rid="b-one")
        none = timed_run(store, [{"event": "agent.done", "role": "builder"}], rid="c-none")
        code, text = self.status(root)
        self.assertEqual(code, 0)
        line = self.line(text, two.id)
        for part in ("merged", "  2m05s  ", "2 rounds", "$  0.04", "{'passed': 1}", "b" * 70):
            self.assertIn(part, line)
        self.assertNotIn("b" * 71, line)
        self.assertIn("  1 round  ", self.line(text, one.id))
        self.assertNotIn("1 rounds", self.line(text, one.id))
        self.assertIn("0 rounds", self.line(text, none.id))
        self.assertRegex(text.splitlines()[-1], r"^spent today: \$\d+\.\d\d$")

    def test_a_checkpoint_written_before_these_columns_is_still_listed(self):
        root = Path(tempfile.mkdtemp())
        store = Store(root)
        old = {"id": "20240101-000000-abcd", "project": "t", "brief": "an old run", "created": 1000.0, "phase": "stopped", "branch": "", "worktree": "", "spec": "",
               "features": [{"id": "f1", "title": "x", "acceptance": [], "status": "failed", "attempts": 2, "verdicts": []}], "scenarios_digest": "", "cost_usd": 0.5, "turns": 4, "note": ""}
        store.dir(old["id"]).mkdir()
        (store.dir(old["id"]) / "state.json").write_text(json.dumps(old))     # no events.jsonl at all
        code, text = self.status(root)
        self.assertEqual(code, 0)
        line = self.line(text, old["id"])
        for part in ("stopped", "     0s  ", "0 rounds", "$  0.50", "{'failed': 1}", "an old run"):
            self.assertIn(part, line)

    def test_real_runs_count_only_the_rounds_the_evaluator_judged(self):
        say = lambda *_: None
        root = make_repo()
        fail = {"pass": False, "score": 3, "issues": ["handle floats"], "scenarios": [], "summary": "incomplete", "criteria": UNMET}
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), fail, builder("def subtract(a, b):\n    return float(a) - b\n"), PASS]), Gates(), say=say)
        s = f.resume(f.start("Add subtract"))
        code, text = self.status(root)
        self.assertEqual(code, 0)
        self.assertIn("merged", self.line(text, s.id))
        self.assertIn("2 rounds", self.line(text, s.id))

        root = make_repo()
        broken = builder("def subtract(a, b):\n    return a + b\n\ndef add(a, b):\n    return 0\n")
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, broken, broken]), Gates(), say=say)
        s = f.resume(f.start("Add subtract"))
        code, text = self.status(root)
        self.assertEqual(code, 0)
        self.assertIn("stopped", self.line(text, s.id))
        self.assertIn("0 rounds", self.line(text, s.id))


class WorkerTests(unittest.TestCase):
    def test_result_json_is_found_in_prose_or_fences(self):
        self.assertEqual(Result('{"a": 1}', 0, 1, True).json(), {"a": 1})
        self.assertEqual(Result('Here you go:\n```json\n{"a": 2}\n```\nDone.', 0, 1, True).json(), {"a": 2})
        self.assertEqual(Result('note then {"a": 3} end', 0, 1, True).json(), {"a": 3})
        self.assertIsNone(Result("no json here", 0, 1, True).json())

    def test_fake_worker_scripts_and_records(self):
        w = FakeWorker([{"x": 1}, "plain"])
        r = w.run(Path("."), "p", tools=["Read"], max_turns=1)
        self.assertEqual(r.json(), {"x": 1})
        self.assertEqual(w.run(Path("."), "q", tools=[], max_turns=1).text, "plain")
        self.assertFalse(w.run(Path("."), "r", tools=[], max_turns=1).ok)
        self.assertEqual(w.calls[0]["tools"], ["Read"])

    def test_fake_worker_returns_a_scripted_result_unchanged(self):
        failed = Result(text="", cost_usd=0, turns=0, ok=False, error="429 Too Many Requests")
        odd = Result(text="half done", cost_usd=0.5, turns=7, ok=False, error="ECONNRESET", session_id="s1")
        seen = []

        def acts_then_fails(cwd, prompt):
            seen.append(prompt)
            return odd

        w = FakeWorker([failed, acts_then_fails, lambda cwd, prompt: "said " + prompt, {"x": 1}, "plain"])
        r = w.run(Path("."), "p", tools=["Read"], max_turns=1)
        self.assertIs(r, failed)
        self.assertEqual((r.ok, r.error, r.cost_usd, r.turns), (False, "429 Too Many Requests", 0, 0))
        r = w.run(Path("."), "q", tools=[], max_turns=1)
        self.assertIs(r, odd)
        self.assertEqual((r.text, r.ok, r.error, r.cost_usd, r.turns), ("half done", False, "ECONNRESET", 0.5, 7))
        self.assertEqual(seen, ["q"])
        r = w.run(Path("."), "r", tools=[], max_turns=1)                 # the other kinds of answer are as before
        self.assertEqual((r.text, r.ok, r.cost_usd, r.turns, r.error), ("said r", True, 0.01, 1, ""))
        self.assertEqual(w.run(Path("."), "s", tools=[], max_turns=1).json(), {"x": 1})
        r = w.run(Path("."), "t", tools=[], max_turns=1)
        self.assertEqual((r.text, r.ok, r.cost_usd, r.turns), ("plain", True, 0.01, 1))
        self.assertEqual([c["prompt"] for c in w.calls], ["p", "q", "r", "s", "t"])
        self.assertEqual(w.calls[0]["tools"], ["Read"])


class RoleModelTests(unittest.TestCase):
    def command(self, worker: Worker, **kw) -> list[str]:
        with mock.patch("weld.worker.subprocess.run") as run:
            run.return_value = mock.Mock(stdout="{}", stderr="", returncode=0)
            worker.run(Path("."), "p", tools=[], max_turns=2, **kw)
        return run.call_args.args[0]

    def test_worker_model_keyword_beats_its_own_model(self):
        cmd = self.command(Worker(model="sonnet"), model="opus")
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")
        cmd = self.command(Worker(model="sonnet"))
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        cmd = self.command(Worker(), model="haiku")
        self.assertEqual(cmd[cmd.index("--model") + 1], "haiku")
        self.assertNotIn("--model", self.command(Worker()))

    def test_fake_worker_records_model_and_max_turns(self):
        w = FakeWorker(["a", "b"])
        w.run(Path("."), "p", tools=[], max_turns=7, model="opus")
        w.run(Path("."), "q", tools=[], max_turns=9)
        self.assertEqual((w.calls[0]["model"], w.calls[0]["max_turns"]), ("opus", 7))
        self.assertEqual((w.calls[1]["model"], w.calls[1]["max_turns"]), (None, 9))

    def roots(self) -> Path:
        root = make_repo()
        toml = root / "weld.toml"
        toml.write_text(toml.read_text().replace("max_turns = 3\n", 'max_turns = 3\nmodel = "shared"\nplanner_model = "opus"\n'
                        'builder_model = "haiku"\nplanner_max_turns = 11\nbuilder_max_turns = 22\nevaluator_max_turns = 33\n'))
        subprocess.run(GIT + ["commit", "-q", "-am", "roles"], cwd=root, check=True)
        return root

    def test_each_role_gets_its_own_model_and_limit(self):
        root = self.roots()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates(), say=lambda *_: None)
        f.resume(f.start("Add subtract"))
        got = [(c["model"], c["max_turns"]) for c in f.worker.calls]
        self.assertEqual(got, [("opus", 11), ("shared", 3), ("haiku", 22), ("shared", 33)])

    def test_cli_model_flag_overrides_every_role(self):
        root = self.roots()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates(), say=lambda *_: None, model_override="cli")
        f.resume(f.start("Add subtract"))
        self.assertEqual({c["model"] for c in f.worker.calls}, {"cli"})
        self.assertEqual([c["max_turns"] for c in f.worker.calls], [11, 3, 22, 33])

    def test_factory_built_by_the_cli_carries_the_flag(self):
        from argparse import Namespace
        from weld.cli import _factory
        p = Project.load(self.roots())
        self.assertEqual(_factory(Namespace(worker="fake", model="x"), p).model_override, "x")
        self.assertIsNone(_factory(Namespace(worker="fake"), p).model_override)


class TransientKindTests(unittest.TestCase):
    def kinds(self, kind, *errors):
        for e in errors:
            with self.subTest(error=e):
                self.assertEqual(transient_kind(e), kind)

    def test_auth(self):
        self.kinds("auth", "401 Unauthorized", "Invalid API key", "Not logged in · Please run /login", "authentication_error",
                   "invalid x-api-key", "OAuth token has expired", "Please run /login", "HTTP 401")

    def test_rate_limit(self):
        self.kinds("rate limit", "429 Too Many Requests", "rate_limit_error", "Overloaded",
                   "API Error: 529", "rate-limit hit", "rate limit exceeded", "too many requests")

    def test_timeout(self):
        self.kinds("timeout", "timed out after 3600s", "Request timeout", "ETIMEDOUT", "deadline exceeded", "504 Gateway")

    def test_network(self):
        self.kinds("network", "ECONNRESET", "Connection refused", "getaddrinfo ENOTFOUND api.anthropic.com", "fetch failed",
                   "503 Service Unavailable", "network error", "connect ECONNREFUSED 127.0.0.1:443", "getaddrinfo EAI_AGAIN",
                   "socket hang up", "500 Internal Server Error", "502 Bad Gateway", "bad gateway", "service unavailable")

    def test_matching_ignores_case(self):
        self.kinds("rate limit", "RATE LIMIT", "OVERLOADED")
        self.kinds("auth", "UNAUTHORIZED")
        self.kinds("timeout", "TIMED OUT")
        self.kinds("network", "econnreset")

    def test_precedence_is_auth_then_rate_limit_then_timeout_then_network(self):
        self.assertEqual(transient_kind("401 Unauthorized: connection closed"), "auth")
        self.assertEqual(transient_kind("rate limit timeout network: not logged in"), "auth")
        self.assertEqual(transient_kind("429 rate limit: connection timed out"), "rate limit")
        self.assertEqual(transient_kind("network error, timed out, overloaded"), "rate limit")
        self.assertEqual(transient_kind("Connection timed out"), "timeout")
        self.assertEqual(transient_kind("network error: ETIMEDOUT"), "timeout")

    def test_other_failures_are_not_transient(self):
        for e in ("", "the fake worker has no answer left", "claude not found on PATH", "Reached max turns (60)",
                  "SyntaxError: invalid syntax"):
            with self.subTest(error=e):
                self.assertIsNone(transient_kind(e))

    def test_status_codes_match_only_as_whole_numbers(self):
        for e in ("wrote 4290 lines", "exit code 1401", "15030 bytes", "v5290", "50421 rows", "x5000"):
            with self.subTest(error=e):
                self.assertIsNone(transient_kind(e))
        self.assertEqual(transient_kind("status=429"), "rate limit")
        self.assertEqual(transient_kind("(503)"), "network")


class BudgetAndGateTests(unittest.TestCase):
    def test_budget(self):
        b = Budget(1.0, 0.9)
        b.check()
        b.charge(0.2)
        with self.assertRaises(BudgetExceeded):
            b.check()
        self.assertIsNone(Budget(0).cap_for_one_run())

    def test_gates_default_open_and_required_ask(self):
        self.assertEqual(Gates().passes("spec", "x"), "yes")
        answers = iter(["y", "n", "later"])
        g = Gates({"spec"}, ask=lambda q: next(answers))
        self.assertEqual(g.passes("spec", "x"), "yes")
        self.assertEqual(g.passes("spec", "x"), "no")
        self.assertEqual(g.passes("spec", "x"), "wait")
        self.assertEqual(g.passes("merge", "x"), "yes")


class RunTests(unittest.TestCase):
    def factory(self, root: Path, answers: list, gates: Gates | None = None, budget: Budget | None = None) -> Factory:
        return Factory(Project.load(root), FakeWorker(answers), gates or Gates(), budget, say=lambda *_: None)

    def test_plan_review_build_judge_merge(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].status, "passed")
        self.assertIn("subtract", (root / "app.py").read_text())
        self.assertFalse((root / ".weld" / "worktrees" / s.id).exists(), "the worktree is removed after the merge")
        self.assertIn(f"weld run {s.id}", gitops.git(root, "log", "-1", "--pretty=%s"))
        roles = [e["role"] for e in f.store.events(s.id) if e["event"] == "agent.done"]
        self.assertEqual(roles, ["planner", "reviewer", "builder", "evaluator"])
        self.assertIn("f1: subtract — passed", report(f.store, s))

    def test_rejected_spec_is_planned_again_with_the_issues(self):
        root = make_repo()
        reject = {"approve": False, "issues": ["criterion 1 is vague"], "summary": "thin"}
        f = self.factory(root, [PLAN, reject, PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        second_plan_prompt = f.worker.calls[2]["prompt"]
        self.assertIn("criterion 1 is vague", second_plan_prompt)

    def test_spec_rejected_too_often_fails_the_run(self):
        root = make_repo()
        reject = {"approve": False, "issues": ["no"], "summary": "no"}
        f = self.factory(root, [PLAN, reject, PLAN, reject, PLAN, reject])
        with self.assertRaises(Stop):
            f.start("Add subtract")
        self.assertEqual(f.store.latest().phase, "failed")

    def test_evaluator_issues_feed_the_next_attempt(self):
        root = make_repo()
        fail = {"pass": False, "score": 3, "issues": ["handle floats"], "scenarios": [], "summary": "incomplete", "criteria": UNMET}
        f = self.factory(root, [PLAN, APPROVE, builder(), fail, builder("def subtract(a, b):\n    return float(a) - b\n"), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].attempts, 2)
        self.assertIn("handle floats", f.worker.calls[4]["prompt"])

    def test_verdict_scenarios_are_matched_to_scenario_files(self):
        root = make_repo()
        named = dict(PASS, scenarios=[{"name": "Adding works", "satisfied": True}])
        f = self.factory(root, [PLAN, APPROVE, builder(), named])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        for state in (s, f.store.load(s.id)):
            entry = state.features[0].verdicts[-1]["scenarios"][0]
            self.assertEqual(entry["file"], "sum.md")
            self.assertEqual(entry["name"], "Adding works")
            self.assertNotIn("text", entry)

    def test_unsatisfied_scenarios_keep_their_text_and_the_verdict_is_untouched(self):
        root = make_repo()
        fail = {"pass": False, "score": 3, "issues": ["handle floats"], "summary": "incomplete", "criteria": MET,
                "scenarios": [{"name": "sum", "satisfied": False, "note": "x"}, {"name": "made-up.md", "satisfied": False}, "not a dict"]}
        passed = dict(PASS, scenarios=[{"name": "sum.md", "satisfied": True}])
        f = self.factory(root, [PLAN, APPROVE, builder(), fail, builder("def subtract(a, b):\n    return float(a) - b\n"), passed])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        self.assertIn("handle floats", f.worker.calls[4]["prompt"])
        text = (root / "scenarios" / "sum.md").read_text().strip()
        for state in (s, f.store.load(s.id)):
            v = state.features[0].verdicts[0]
            # Every criterion is met, so the computed score is 10; the unsatisfied scenario alone fails it.
            self.assertEqual([v["pass"], v["score"], v["issues"], v["summary"]], [False, 10, ["handle floats"], "incomplete"])
            self.assertEqual([v["evaluator_pass"], v["evaluator_score"]], [False, 3])
            self.assertEqual(v["scenarios"][0], {"name": "sum", "satisfied": False, "note": "x", "file": "sum.md", "text": text})
            self.assertEqual(v["scenarios"][1], {"name": "made-up.md", "satisfied": False, "file": None})
            self.assertEqual(v["scenarios"][2], "not a dict")
            self.assertEqual(state.features[0].verdicts[1]["scenarios"], [{"name": "sum.md", "satisfied": True, "file": "sum.md"}])

    def test_a_verdict_without_scenarios_is_stored_as_given(self):
        for extra in ({}, {"scenarios": None}):
            root = make_repo()
            verdict = {"pass": True, "score": 8, "issues": [], "summary": "good", "criteria": MET, **extra}
            f = self.factory(root, [PLAN, APPROVE, builder(), dict(verdict)])
            s = f.resume(f.start("Add subtract"))
            self.assertEqual(s.phase, "merged")
            stored = dict(f.store.load(s.id).features[0].verdicts[-1])
            # The factory adds its own self_test record (and the unverified flag, as this evaluator ran nothing) and computes
            # pass and score from the criteria, keeping the evaluator's own as its opinion; the rest is as given.
            self.assertEqual(stored.pop("self_test"), {"ran": False, "possible": True, "denied": [], "trusted": True})
            self.assertIs(stored.pop("unverified"), True)
            computed = {"score": 10, "evaluator_score": 8, "evaluator_pass": True,
                        "criteria": [{"n": 1, "criterion": PLAN["features"][0]["acceptance"][0], "met": True, "evidence": MET[0]["evidence"]}]}
            self.assertEqual(stored, {**verdict, **computed})
            self.assertIn("f1: subtract — passed", report(f.store, s))

    def test_failing_tests_never_reach_the_evaluator(self):
        root = make_repo()
        broken = builder("def subtract(a, b):\n    return a + b\n\ndef add(a, b):\n    return 0\n")
        f = self.factory(root, [PLAN, APPROVE, broken, broken])
        s = f.resume(f.start("Add subtract"))     # the run stops itself: nothing passed, the branch is left for inspection
        self.assertEqual(s.features[0].status, "failed")
        self.assertEqual(s.phase, "stopped")
        roles = [e["role"] for e in f.store.events(s.id) if e["event"] == "agent.done"]
        self.assertNotIn("evaluator", roles)
        self.assertIn("exits 1", s.features[0].verdicts[0]["issues"][0])

    def with_checks(self, body: str, name: str = "gate.md") -> Path:
        """A repo whose scenarios folder also holds a scenario with the given text (committed before the run)."""
        root = make_repo()
        (root / "scenarios" / name).write_text(body)
        subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
        subprocess.run(GIT + ["commit", "-q", "-m", "scenario with checks"], cwd=root, check=True)
        return root

    def test_a_failing_scenario_check_fails_the_attempt_without_the_evaluator(self):
        root = self.with_checks("# Gate\nThe gate holds.\n\n```check\ntest -f never-created.txt\n```\n")
        f = self.factory(root, [PLAN, APPROVE, builder(), builder()])
        s = f.resume(f.start("Add subtract"))
        feat = s.features[0]
        self.assertEqual((feat.status, feat.attempts), ("failed", 2))
        roles = [e["role"] for e in f.store.events(s.id) if e["event"] == "agent.done"]
        self.assertNotIn("evaluator", roles)
        v = feat.verdicts[0]
        self.assertEqual((v["pass"], v["score"]), (False, 0))
        self.assertEqual(v["summary"], "scenario check failed: gate.md")
        issue = v["issues"][0]
        for part in ("gate.md", "test -f never-created.txt", "exits 1"):
            self.assertIn(part, issue)
        self.assertEqual(v["scenarios"][0]["name"], "gate.md")
        self.assertFalse(v["scenarios"][0]["satisfied"])
        self.assertEqual(v["scenarios"][0]["file"], "gate.md")
        self.assertIn("The gate holds.", v["scenarios"][0]["text"])
        self.assertIn("test -f never-created.txt", f.worker.calls[3]["prompt"], "the next builder prompt carries the failure")

    def test_scenario_checks_run_in_the_worktree_and_are_logged(self):
        root = self.with_checks("# Gate\nx\n\n```check\npwd > where.txt\nprintf hello\nfalse\nprintf unreached\n```\n", "a.md")
        (root / "scenarios" / "b.md").write_text("# B\n\n```check\necho second\n```\n")
        subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
        subprocess.run(GIT + ["commit", "-q", "-m", "b"], cwd=root, check=True)
        f = self.factory(root, [PLAN, APPROVE, builder(), builder()])
        s = f.resume(f.start("Add subtract"))
        events = [e for e in f.store.events(s.id) if e["event"] == "scenario.check"]
        self.assertEqual([(e["scenario"], e["cmd"], e["code"]) for e in events[:4]],
                         [("a.md", "pwd > where.txt", 0), ("a.md", "printf hello", 0), ("a.md", "false", 1), ("b.md", "echo second", 0)])
        self.assertNotIn("printf unreached", [e["cmd"] for e in events], "a failure ends its scenario")
        self.assertTrue(str(Path(s.worktree).name) in (Path(s.worktree) / "where.txt").read_text())
        self.assertFalse((root / "where.txt").exists(), "checks never run in the main checkout")
        log = (f.store.dir(s.id) / "f1-attempt1-scenario-checks.log").read_text()
        for part in ("pwd > where.txt", "hello", "echo second", "exit 1"):
            self.assertIn(part, log)
        self.assertTrue((f.store.dir(s.id) / "f1-attempt2-scenario-checks.log").exists())

    def test_passing_scenario_checks_reach_the_evaluator_prompt(self):
        root = self.with_checks("# Gate\nx\n\n```check\necho ok-from-check\n```\n")
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        prompt = f.worker.calls[3]["prompt"]
        self.assertIn("Scenario checks the factory ran itself:", prompt)
        self.assertIn("gate.md", prompt)
        self.assertIn("echo ok-from-check", prompt)
        section = prompt[prompt.index("Scenario checks the factory ran itself:"):]
        self.assertIn("- gate.md: `echo ok-from-check` exit code 0; output tail:\nok-from-check", section)

    def test_evaluator_test_result_is_plain_without_checks(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        f.resume(f.start("Add subtract"))
        prompt = f.worker.calls[3]["prompt"]
        self.assertIn("exit code 0", prompt)
        self.assertNotIn("output tail", prompt)

    def test_tampering_with_a_scenario_is_rejected_before_checks_and_evaluator(self):
        root = self.with_checks("# Gate\nx\n\n```check\necho should-not-run\n```\n")
        def tamper(cwd: Path, prompt: str):
            (cwd / "scenarios" / "gate.md").write_text("# Gate\nx\n")
            subprocess.run(GIT + ["commit", "-q", "-am", "f1"], cwd=cwd, check=True)
            return "done"
        f = self.factory(root, [PLAN, APPROVE, tamper, tamper])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual({v["summary"] for v in s.features[0].verdicts}, {"tampered with protected paths"})
        events = f.store.events(s.id)
        self.assertEqual([e for e in events if e["event"] == "scenario.check"], [])
        self.assertNotIn("evaluator", [e["role"] for e in events if e["event"] == "agent.done"])

    def test_no_check_blocks_leave_the_evaluator_prompt_as_before(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        self.assertNotIn("Scenario checks", f.worker.calls[3]["prompt"])
        self.assertEqual([e for e in f.store.events(s.id) if e["event"] == "scenario.check"], [])

    def test_a_failing_test_command_short_circuits_before_scenario_checks(self):
        marker = Path(tempfile.mkdtemp()) / "ran"
        root = self.with_checks(f"# Gate\nx\n\n```check\ntouch {marker}\n```\n")
        broken = builder("def subtract(a, b):\n    return a + b\n\ndef add(a, b):\n    return 0\n")
        f = self.factory(root, [PLAN, APPROVE, broken, broken])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.features[0].status, "failed")
        self.assertFalse(marker.exists(), "the scenario check never ran")
        self.assertEqual([e for e in f.store.events(s.id) if e["event"] == "scenario.check"], [])

    def test_touching_protected_paths_fails_before_the_judge(self):
        root = make_repo()
        def tamper(cwd: Path, prompt: str):
            (cwd / "scenarios" / "sum.md").write_text("# Adding works\nadd(1, 2) is whatever.\n")
            (cwd / "app.py").write_text("def add(a, b):\n    return a + b\n\ndef subtract(a, b):\n    return a - b\n")
            subprocess.run(GIT + ["commit", "-q", "-am", "f1"], cwd=cwd, check=True)
            return "done"
        f = self.factory(root, [PLAN, APPROVE, tamper, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].verdicts[0]["summary"], "tampered with protected paths")
        self.assertIn("scenarios/sum.md", f.worker.calls[3]["prompt"])
        self.assertIn("add(1, 2) is 3", (root / "scenarios" / "sum.md").read_text(), "the tampered copy was reverted by the next attempt's base, never merged")

    def test_the_tamper_verdict_comes_from_the_shared_helper(self):
        self.assertEqual(tamper_verdict(["a", "b"]), {"pass": False, "score": 0, "summary": "tampered with protected paths",
                                                      "issues": ["Protected paths were changed: a, b. Revert them; they are off limits."]})
        root = make_repo()
        def tamper(cwd: Path, prompt: str):
            (cwd / "scenarios" / "sum.md").write_text("# Adding works\nadd(1, 2) is whatever.\n")
            subprocess.run(GIT + ["commit", "-q", "-am", "f1"], cwd=cwd, check=True)
            return "done"
        f = self.factory(root, [PLAN, APPROVE, tamper, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(f.store.load(s.id).features[0].verdicts[0], tamper_verdict(["scenarios/sum.md"]))

    def test_feature_passed_records_the_attempts_base_and_head(self):
        root = make_repo()
        start = gitops.head(root)
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        head = gitops.git(root, "log", "--format=%H", "--grep=^f1: subtract$", s.branch).split()
        self.assertEqual(len(head), 1)
        self.assertEqual(len(start), 40)
        lines = (f.store.dir(s.id) / "events.jsonl").read_text().splitlines()
        passed = [e for e in map(json.loads, lines) if e["event"] == "feature.passed"]
        self.assertEqual([(e["feature"], e["base"], e["head"]) for e in passed], [("f1", start, head[0])])

    def test_budget_pauses_and_resume_carries_on(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE], budget=Budget(0.015))   # two fake calls at $0.01 each, then the budget bites before the builder
        s = f.start("Add subtract")
        s = f.resume(s)
        self.assertEqual(s.phase, "building")
        self.assertIn("paused", [e["event"].split(".")[1] for e in f.store.events(s.id)])
        g = Factory(Project.load(root), FakeWorker([builder(), PASS]), Gates(), Budget(5.0), say=lambda *_: None)
        s = g.resume(g.store.load(s.id))
        self.assertEqual(s.phase, "merged")

    def test_required_gate_waits_and_resumes(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS], gates=Gates({"merge"}, ask=lambda q: "w"))
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "awaiting-merge")
        g = Factory(Project.load(root), FakeWorker([]), Gates({"merge"}, ask=lambda q: "y"), say=lambda *_: None)
        self.assertEqual(g.resume(g.store.load(s.id)).phase, "merged")

    def test_backlog_feeds_the_loop_and_is_ticked(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        item = f.next_backlog_item()
        self.assertEqual(item, "Add subtract")
        s = f.resume(f.start(item))
        f.tick_backlog(item)
        self.assertIn("- [x] Add subtract", (root / "BACKLOG.md").read_text())
        self.assertEqual(f.next_backlog_item(), "Add multiply")
        self.assertTrue(gitops.is_clean(root))

    def test_propose_asks_the_planner_with_history(self):
        root = make_repo()
        f = self.factory(root, [{"brief": "Add multiply", "why": "next on the backlog"}])
        prop = f.propose()
        self.assertEqual(prop["brief"], "Add multiply")
        self.assertIn("Add subtract", f.worker.calls[0]["prompt"])


class StepTests(unittest.TestCase):
    """The factory's own work (tests, checks, scenario checks) is logged as step.start / step.done pairs."""

    def factory(self, root: Path, answers: list) -> Factory:
        return Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None, sleep=lambda s: None)

    def with_commands(self, extra: str, root: Path | None = None) -> Path:
        """A repo whose weld.toml [commands] also holds the given lines (committed before the run)."""
        root = root or make_repo()
        toml = root / "weld.toml"
        toml.write_text(toml.read_text().replace("[agents]", extra + "\n[agents]"))
        subprocess.run(GIT + ["commit", "-q", "-am", "commands"], cwd=root, check=True)
        return root

    def steps(self, f: Factory, s: RunState, name: str | None = None) -> list[dict]:
        return [e for e in f.store.events(s.id) if e["event"] in ("step.start", "step.done") and (name is None or e["name"] == name)]

    def shell_steps(self, f: Factory, s: RunState) -> list[dict]:
        """The evaluation's shell steps only; the commit before each evaluation is a step too, checked on its own."""
        return [e for e in self.steps(f, s) if e["name"] in ("test command", "check command", "scenario check")]

    def test_the_test_command_is_a_step(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        test = f.p.test
        pair = self.steps(f, s, "test command")
        self.assertEqual([e["event"] for e in pair], ["step.start", "step.done"])
        start, done = pair
        self.assertEqual((start["feature"], start["cmd"]), ("f1", test))
        self.assertEqual((done["feature"], done["cmd"], done["outcome"], done["code"]), ("f1", test, "ok", 0))
        self.assertIsInstance(done["seconds"], float)
        self.assertGreaterEqual(done["seconds"], 0)
        self.assertEqual(set(done) - {"t", "run"}, {"event", "name", "seconds", "outcome", "feature", "cmd", "code"}, "no output in step events")
        self.assertEqual(set(start) - {"t", "run"}, {"event", "name", "feature", "cmd"})
        events = f.store.events(s.id)
        self.assertLess(events.index(start), events.index(done))
        evaluator = next(i for i, e in enumerate(events) if e["event"] == "agent.start" and e["role"] == "evaluator")
        self.assertLess(events.index(done), evaluator, "the test command runs before the evaluator is asked")

    def test_a_failing_test_command_ends_the_steps_of_its_attempt(self):
        root = self.with_commands("check = ['true']", self.with_checks_repo())
        broken = builder("def subtract(a, b):\n    return a + b\n\ndef add(a, b):\n    return 0\n")
        f = self.factory(root, [PLAN, APPROVE, broken, broken])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.features[0].status, "failed")
        self.assertNotIn("evaluator", [e["role"] for e in f.store.events(s.id) if e["event"] == "agent.done"])
        steps = self.shell_steps(f, s)
        self.assertEqual([e["name"] for e in steps], ["test command"] * 4, "two attempts, and nothing after a failing test command")
        for done in steps[1::2]:
            self.assertEqual(done["event"], "step.done")
            self.assertEqual(done["outcome"], "failed")
            self.assertNotEqual(done["code"], 0)

    def with_checks_repo(self) -> Path:
        root = make_repo()
        (root / "scenarios" / "gate.md").write_text("# Gate\nx\n\n```check\ntrue\n```\n")
        subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
        subprocess.run(GIT + ["commit", "-q", "-m", "gate"], cwd=root, check=True)
        return root

    def test_each_check_command_is_a_step_after_the_test_command(self):
        root = self.with_commands("check = ['true', 'sh -c \"exit 3\"']")
        f = self.factory(root, [PLAN, APPROVE, builder(), builder()])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.features[0].status, "failed")
        steps = self.shell_steps(f, s)
        first = steps[:6]       # the first attempt
        self.assertEqual([(e["event"], e["name"]) for e in first],
                         [("step.start", "test command"), ("step.done", "test command"),
                          ("step.start", "check command"), ("step.done", "check command"),
                          ("step.start", "check command"), ("step.done", "check command")])
        self.assertEqual([e["cmd"] for e in first[2:]], ["true", "true", 'sh -c "exit 3"', 'sh -c "exit 3"'])
        self.assertEqual({e["feature"] for e in first}, {"f1"})
        self.assertEqual((first[3]["outcome"], first[3]["code"]), ("ok", 0))
        self.assertEqual((first[5]["outcome"], first[5]["code"]), ("failed", 3))
        self.assertNotIn("scenario check", [e["name"] for e in steps], "a failing check ends the attempt before scenario checks")

    def test_each_scenario_check_is_a_step_and_scenario_check_events_stay(self):
        root = make_repo()
        (root / "scenarios" / "gate.md").write_text("# Gate\nx\n\n```check\necho one\nprintf two\n```\n")
        subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
        subprocess.run(GIT + ["commit", "-q", "-m", "gate"], cwd=root, check=True)
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        steps = self.steps(f, s, "scenario check")
        self.assertEqual([(e["event"], e["feature"], e["scenario"], e["cmd"]) for e in steps],
                         [("step.start", "f1", "gate.md", "echo one"), ("step.done", "f1", "gate.md", "echo one"),
                          ("step.start", "f1", "gate.md", "printf two"), ("step.done", "f1", "gate.md", "printf two")])
        for done in steps[1::2]:
            self.assertEqual((done["outcome"], done["code"]), ("ok", 0))
            self.assertNotIn("output", done)
        checks = [e for e in f.store.events(s.id) if e["event"] == "scenario.check"]
        self.assertEqual([(e["feature"], e["scenario"], e["cmd"], e["code"], e["output"]) for e in checks],
                         [("f1", "gate.md", "echo one", 0, "one\n"), ("f1", "gate.md", "printf two", 0, "two")])
        events = f.store.events(s.id)
        test_done = next(e for e in events if e["event"] == "step.done" and e["name"] == "test command")
        self.assertLess(events.index(test_done), events.index(steps[0]))

    def test_the_install_command_is_not_a_step(self):
        root = self.with_commands("install = 'echo installing-deps'")
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        steps = self.steps(f, s)
        self.assertTrue(steps)
        self.assertNotIn("echo installing-deps", [e.get("cmd") for e in steps])

    def test_a_step_that_raises_is_logged_as_an_error_and_the_exception_propagates(self):
        root = make_repo()
        f = self.factory(root, [])
        s = f.store.new_run("t", "x")
        with self.assertRaises(KeyboardInterrupt):
            with f._step(s, "test command", feature="f1", cmd="x"):
                raise KeyboardInterrupt("stopped by hand")
        done = self.steps(f, s)[-1]
        self.assertEqual((done["event"], done["outcome"], done["error"], done["feature"]), ("step.done", "error", "stopped by hand", "f1"))
        self.assertGreaterEqual(done["seconds"], 0)


def uncommitted_builder(text="def subtract(a, b):\n    return a - b\n"):
    """A builder that writes its change and leaves it for the factory to commit."""
    def go(cwd: Path, prompt: str):
        (cwd / "app.py").write_text((cwd / "app.py").read_text() + "\n\n" + text)
        return "added subtract, not committed"
    return go


class CommitMergeRetryStepTests(unittest.TestCase):
    """The commit of the builder's leftovers, the merge and a retry wait are steps too."""

    NAMES = {"test command", "check command", "scenario check", "commit", "merge", "retry wait"}

    def factory(self, root: Path, answers: list, sleep=None) -> Factory:
        self.slept: list = []
        return Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None, sleep=sleep or self.slept.append)

    def pair(self, f: Factory, s: RunState, name: str) -> list[dict]:
        return [e for e in f.store.events(s.id) if e["event"] in ("step.start", "step.done") and e["name"] == name]

    def assert_paired(self, f: Factory, s: RunState) -> None:
        """Every step.start is followed by exactly one step.done of the same name, and only the known names appear."""
        open_names: list[str] = []
        for e in f.store.events(s.id):
            if e["event"] == "step.start":
                self.assertIn(e["name"], self.NAMES)
                self.assertEqual(open_names, [], "steps do not nest")
                open_names.append(e["name"])
            elif e["event"] == "step.done":
                self.assertEqual(open_names, [e["name"]])
                open_names.pop()
        self.assertEqual(open_names, [])

    def test_the_builders_leftover_work_is_committed_in_a_step(self):
        f = self.factory(make_repo(), [PLAN, APPROVE, uncommitted_builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        start, done = self.pair(f, s, "commit")
        self.assertEqual((start["event"], start["feature"]), ("step.start", "f1"))
        self.assertEqual(set(start) - {"t", "run"}, {"event", "name", "feature"})
        auto = next(e for e in f.store.events(s.id) if e["event"] == "builder.autocommit")
        self.assertTrue(auto["sha"])
        self.assertEqual((done["event"], done["feature"], done["outcome"], done["sha"]), ("step.done", "f1", "ok", auto["sha"]))
        self.assertGreaterEqual(done["seconds"], 0)
        self.assert_paired(f, s)

    def test_a_commit_step_with_nothing_to_commit_has_an_empty_sha(self):
        f = self.factory(make_repo(), [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        start, done = self.pair(f, s, "commit")
        self.assertEqual((done["event"], done["feature"], done["outcome"], done["sha"]), ("step.done", "f1", "ok", ""))
        self.assertNotIn("builder.autocommit", [e["event"] for e in f.store.events(s.id)])

    def test_the_merge_is_a_step_before_run_merged(self):
        f = self.factory(make_repo(), [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        start, done = self.pair(f, s, "merge")
        self.assertEqual((start["event"], start["branch"]), ("step.start", s.branch))
        self.assertEqual(set(start) - {"t", "run"}, {"event", "name", "branch"})
        events = f.store.events(s.id)
        merged = next(e for e in events if e["event"] == "run.merged")
        self.assertEqual((done["event"], done["branch"], done["outcome"], done["sha"]), ("step.done", s.branch, "ok", merged["sha"]))
        self.assertLess(events.index(done), events.index(merged))
        self.assert_paired(f, s)

    def test_a_merge_that_raises_is_logged_as_an_error_and_propagates(self):
        f = self.factory(make_repo(), [PLAN, APPROVE, builder(), PASS])
        s = f.start("Add subtract")
        with mock.patch("weld.gitops.merge", side_effect=RuntimeError("git merge failed: conflict")):
            with self.assertRaises(RuntimeError) as cm:
                f.resume(s)
        self.assertEqual(str(cm.exception), "git merge failed: conflict")
        start, done = self.pair(f, s, "merge")
        self.assertEqual((done["event"], done["outcome"], done["error"], done["branch"]), ("step.done", "error", "git merge failed: conflict", s.branch))
        self.assertNotIn("sha", done)
        self.assertNotIn("run.merged", [e["event"] for e in f.store.events(s.id)])

    def test_a_retry_wait_is_a_step_logged_before_the_sleep(self):
        starts_when_sleeping: list = []

        def sleep(seconds):                          # what the log holds at the moment the wait begins
            starts_when_sleeping.append([e for e in f.store.events(s.id) if e["event"] == "step.start" and e["name"] == "retry wait"])
            self.slept.append(seconds)

        f = self.factory(make_repo(), [transient(), PLAN, APPROVE], sleep=sleep)
        s = f.store.new_run("t", "Add subtract")
        f.plan(s)                                    # the planner fails once, waits, then answers
        self.assertEqual(self.slept, [5])
        self.assertEqual(len(starts_when_sleeping[0]), 1, "step.start is logged before the sleep")
        self.assertEqual(starts_when_sleeping[0][0]["wait"], 5)
        start, done = self.pair(f, s, "retry wait")
        self.assertEqual((start["event"], start["role"], start["try"], start["wait"]), ("step.start", "planner", 1, 5))
        self.assertEqual((done["event"], done["role"], done["try"], done["wait"], done["outcome"]), ("step.done", "planner", 1, 5, "ok"))
        self.assertIsInstance(done["seconds"], float)
        self.assertGreaterEqual(done["seconds"], 0)
        events = f.store.events(s.id)
        retry = next(e for e in events if e["event"] == "agent.retry")
        self.assertEqual((retry["role"], retry["try"], retry["kind"], retry["delay"]), ("planner", 1, "rate limit", 5))
        self.assertLess(events.index(retry), events.index(start))

    def test_a_full_run_with_a_retry_pairs_every_step(self):
        f = self.factory(make_repo(), [transient(), PLAN, APPROVE, uncommitted_builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(self.slept, [5])
        names = [e["name"] for e in f.store.events(s.id) if e["event"] == "step.start"]
        self.assertEqual(names, ["retry wait", "commit", "test command", "merge"])
        self.assert_paired(f, s)

    def test_a_sleep_that_raises_is_logged_as_an_error_and_propagates(self):
        def sleep(seconds):
            raise KeyboardInterrupt("stopped while waiting")
        f = self.factory(make_repo(), [transient(), PLAN], sleep=sleep)
        s = f.store.new_run("t", "x")
        with self.assertRaises(KeyboardInterrupt):
            f.agent(s, "planner", f.p.root, "plan it", [])
        start, done = self.pair(f, s, "retry wait")
        self.assertEqual((done["event"], done["outcome"], done["error"], done["wait"]), ("step.done", "error", "stopped while waiting", 5))
        self.assertEqual(len(f.worker.calls), 1, "no second try after the wait was interrupted")


def transient(cost: float = 0.0) -> Result:
    """A scripted worker failure of the kind that is worth trying again."""
    return Result(text="", cost_usd=cost, turns=0, ok=False, error="429 Too Many Requests")


class RetryTests(unittest.TestCase):
    def factory(self, root: Path, answers: list, budget: Budget | None = None) -> Factory:
        self.slept: list = []
        return Factory(Project.load(root), FakeWorker(answers), Gates(), budget, say=lambda *_: None, sleep=self.slept.append)

    def events(self, f: Factory, run_id: str, event: str, role: str) -> list[dict]:
        return [e for e in f.store.events(run_id) if e["event"] == event and e.get("role") == role]

    def test_the_delays_and_the_default_sleep(self):
        import time
        from weld.run import RETRY_DELAYS
        self.assertEqual(RETRY_DELAYS, (5, 30, 120))
        root = make_repo()
        self.assertIs(Factory(Project.load(root), FakeWorker([]), Gates(), say=lambda *_: None).sleep, time.sleep)

    def test_a_transient_failure_is_tried_again_and_the_run_goes_on(self):
        root = make_repo()
        f = self.factory(root, [transient(), PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(self.slept, [5])
        done = self.events(f, s.id, "agent.done", "planner")
        self.assertEqual([(e["try"], e["ok"], e["transient"]) for e in done], [(1, False, "rate limit"), (2, True, "")])
        self.assertEqual([e["try"] for e in self.events(f, s.id, "agent.start", "planner")], [1, 2])
        retries = self.events(f, s.id, "agent.retry", "planner")
        self.assertEqual([(e["role"], e["try"], e["kind"], e["delay"]) for e in retries], [("planner", 1, "rate limit", 5)])
        for role in ("reviewer", "builder", "evaluator"):
            self.assertEqual([(e["try"], e["transient"]) for e in self.events(f, s.id, "agent.done", role)], [(1, "")])
            self.assertEqual(self.events(f, s.id, "agent.retry", role), [])

    def test_four_transient_failures_pause_the_run(self):
        root = make_repo()
        last = Result(text="", cost_usd=0, turns=0, ok=False, error="429 Too Many Requests, the fourth time")
        f = self.factory(root, [transient(), transient(), transient(), last, PLAN])
        s = f.store.new_run("t", "x")
        with self.assertRaises(Pause) as cm:
            f.agent(s, "planner", root, "plan it", [])
        self.assertIn("planner", str(cm.exception))
        self.assertIn("rate limit", str(cm.exception))
        self.assertIn("4 tries", str(cm.exception))
        self.assertIn(f"weld resume {s.id}", str(cm.exception))
        self.assertIn("the fourth time", str(cm.exception))
        self.assertEqual(self.slept, [5, 30, 60, 60])   # the 120 s wait is slept in chunks of at most 60
        self.assertEqual(len(f.worker.calls), 4)
        self.assertEqual([e["try"] for e in self.events(f, s.id, "agent.start", "planner")], [1, 2, 3, 4])
        done = self.events(f, s.id, "agent.done", "planner")
        self.assertEqual([e["try"] for e in done], [1, 2, 3, 4])
        self.assertEqual({e["transient"] for e in done}, {"rate limit"})
        retries = self.events(f, s.id, "agent.retry", "planner")
        self.assertEqual([(e["try"], e["kind"], e["delay"]) for e in retries], [(1, "rate limit", 5), (2, "rate limit", 30), (3, "rate limit", 120)])

    def test_a_failure_that_is_not_transient_is_not_tried_again(self):
        root = make_repo()
        f = self.factory(root, [])
        s = f.store.new_run("t", "x")
        r = f.agent(s, "planner", root, "plan it", [])
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "the fake worker has no answer left")
        self.assertEqual(len(f.worker.calls), 1)
        self.assertEqual(self.slept, [])
        done = self.events(f, s.id, "agent.done", "planner")
        self.assertEqual([(e["try"], e["transient"]) for e in done], [(1, "")])
        self.assertEqual(self.events(f, s.id, "agent.retry", "planner"), [])

    def test_every_try_is_charged(self):
        root = make_repo()
        f = self.factory(root, [transient(0.02), transient(0.02), "fine"], budget=Budget(5.0))
        s = f.store.new_run("t", "x")
        r = f.agent(s, "planner", root, "plan it", [])
        self.assertTrue(r.ok)
        self.assertAlmostEqual(s.cost_usd, 0.05)
        self.assertAlmostEqual(f.budget.spent, 0.05)
        self.assertAlmostEqual(f.store.load(s.id).cost_usd, 0.05)
        self.assertEqual(self.slept, [5, 30])

    def test_the_budget_stops_the_retries(self):
        root = make_repo()
        f = self.factory(root, [transient(0.02), transient(0.02), "fine"], budget=Budget(0.03))
        s = f.store.new_run("t", "x")
        with self.assertRaises(BudgetExceeded):
            f.agent(s, "planner", root, "plan it", [])
        self.assertEqual(len(f.worker.calls), 2, "the third try never ran")
        self.assertEqual([e["try"] for e in self.events(f, s.id, "agent.start", "planner")], [1, 2])
        self.assertAlmostEqual(f.budget.spent, 0.04)

    def test_retries_use_up_neither_attempts_nor_rounds(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE, transient(), transient(), builder(), transient(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].attempts, 1)
        self.assertEqual(self.slept, [5, 30, 5])
        self.assertEqual(len(self.events(f, s.id, "agent.done", "evaluator")), 2)
        self.assertEqual(f.store.evaluator_rounds(s.id), 1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["status", str(root)])
        self.assertEqual(code, 0)
        line = next(l for l in out.getvalue().splitlines() if l.startswith(s.id))
        self.assertIn("  1 round  ", line)

    def test_evaluator_rounds_skips_transient_tries_in_a_written_log(self):
        store = Store(Path(tempfile.mkdtemp()))
        s = store.new_run("t", "x")
        ev = {"event": "agent.done", "role": "evaluator"}
        write_events(store, s, [ev, {**ev, "transient": "network"}, {**ev, "transient": ""}])
        self.assertEqual(store.evaluator_rounds(s.id), 2)


class TransientWorker:
    """For main()-level tests: every run fails the way a rate limit does."""
    calls = 0

    def __init__(self, *a, **k):
        pass

    def run(self, *a, **k):
        type(self).calls += 1
        return Result(text="", cost_usd=0, turns=0, ok=False, error="429 Too Many Requests")


class PauseTests(unittest.TestCase):
    """A transient failure that outlasts the retries pauses the run; resume carries on without counting anything."""

    def factory(self, root: Path, answers: list, gates: Gates | None = None, budget: Budget | None = None) -> Factory:
        return Factory(Project.load(root), FakeWorker(answers), gates or Gates(), budget, say=lambda *_: None, sleep=lambda s: None)

    def names(self, f: Factory, run_id: str) -> list[str]:
        return [e["event"] for e in f.store.events(run_id)]

    def test_builder_pause_then_resume_does_not_count_an_attempt(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE] + [transient()] * 4)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "building")
        ft = s.features[0]
        self.assertEqual((ft.attempts, ft.status), (1, "building"))
        self.assertTrue(ft.base)
        self.assertIn("paused", s.note)
        self.assertIn("builder", s.note)
        builds = [e for e in f.store.events(s.id) if e["event"] == "agent.done" and e["role"] == "builder"]
        self.assertEqual([e["transient"] for e in builds], ["rate limit"] * 4)
        paused = [e for e in f.store.events(s.id) if e["event"] == "run.paused"]
        self.assertEqual([e["why"] for e in paused], [s.note])
        g = self.factory(root, [builder(), PASS])
        s = g.resume(g.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].attempts, 1)
        self.assertEqual(s.features[0].status, "passed")
        self.assertEqual(s.note, "")

    def test_evaluator_pause_does_not_run_the_builder_again(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE, builder()] + [transient()] * 4)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "building")
        self.assertEqual((s.features[0].status, s.features[0].attempts), ("evaluating", 1))
        self.assertIn("evaluator", s.note)
        g = self.factory(root, [PASS])
        s = g.resume(g.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(len(g.worker.calls), 1)

    def test_planner_pause_in_start(self):
        root = make_repo()
        f = self.factory(root, [transient()] * 4)
        s = f.start("x")
        self.assertEqual(s.phase, "planning")
        self.assertIn("paused", s.note)
        self.assertIn("planner", s.note)
        self.assertIn("run.paused", self.names(f, s.id))
        g = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        self.assertEqual(g.resume(g.store.load(s.id)).phase, "merged")

    def test_reviewer_pause_replans_and_overwrites_the_spec(self):
        root = make_repo()
        f = self.factory(root, [PLAN] + [transient()] * 4)
        s = f.start("x")
        self.assertEqual(s.phase, "planning")
        self.assertIn("reviewer", s.note)
        self.assertEqual(s.spec, PLAN["spec"])
        plan2 = {**PLAN, "spec": "Add subtract(a, b), second version."}
        g = self.factory(root, [plan2, APPROVE, builder(), PASS])
        s = g.resume(g.store.load(s.id))
        self.assertNotIn("rejected your previous plan", g.worker.calls[0]["prompt"])
        self.assertEqual(s.spec, plan2["spec"])
        self.assertEqual(s.phase, "merged")

    def test_budget_in_start_pauses(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE], budget=Budget(0.005))   # the planner's $0.01 uses the cap up before the reviewer
        s = f.start("x")
        self.assertEqual(s.phase, "planning")
        self.assertTrue(s.note)
        self.assertIn("run.paused", self.names(f, s.id))

    def test_the_note_is_cleared_only_when_resume_acts(self):
        root = make_repo()
        f = self.factory(root, [transient()] * 4)
        s = f.start("x")
        self.assertIn("paused", s.note)
        g = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        self.assertEqual(g.resume(g.store.load(s.id)).note, "")
        s = f.store.new_run("t", "x")
        s.phase, s.note = "failed", "the planner gave no usable plan: x"
        f.store.save(s)
        s = f.resume(s)
        self.assertEqual((s.phase, s.note), ("failed", "the planner gave no usable plan: x"))
        self.assertFalse({"run.stopped", "run.paused"} & set(self.names(f, s.id)))

    def test_a_waiting_gate_is_logged_as_a_stop(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE], gates=Gates({"spec"}, ask=lambda q: "w"))
        s = f.resume(f.start("x"))
        self.assertEqual(s.phase, "awaiting-spec")
        stops = [e for e in f.store.events(s.id) if e["event"] == "run.stopped"]
        self.assertEqual(len(stops), 1)
        self.assertIn("waiting for the spec", stops[0]["why"])

    def test_propose_leaves_its_probe_stopped(self):
        root = make_repo()
        f = self.factory(root, [transient()] * 4)
        with self.assertRaises(Stop):
            f.propose()
        runs = f.store.list_runs()
        self.assertTrue(runs)
        self.assertNotIn("planning", [r.phase for r in runs])

    def test_cli_run_stops_after_a_pause_and_resume_logs_it(self):
        root = make_repo()
        TransientWorker.calls = 0
        out = io.StringIO()
        with mock.patch("weld.cli.Worker", TransientWorker), mock.patch("weld.cli.Factory", functools.partial(Factory, sleep=lambda s: None)), \
                contextlib.redirect_stdout(out):
            code = main(["run", str(root), "-b", "x"])
            self.assertEqual(code, 2)
            self.assertEqual(TransientWorker.calls, 4, "no second round of tries straight after the pause")
            self.assertIn("paused", out.getvalue())
            store = Store(root)
            s = store.list_runs()[-1]
            self.assertEqual(s.phase, "planning")
            code = main(["resume", s.id, str(root)])
        self.assertEqual(code, 2)
        resumed = [e for e in store.events(s.id) if e["event"] == "run.resumed"]
        self.assertEqual([e["phase"] for e in resumed], ["planning"])
        self.assertIn("paused", resumed[0]["was"])

    def test_cli_resume_leaves_a_failed_run_alone(self):
        root = make_repo()
        store = Store(root)
        s = store.new_run("t", "x")
        s.phase, s.note = "failed", "the planner gave no usable plan: x"
        store.save(s)
        before = (store.dir(s.id) / "state.json").read_text()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["resume", s.id, str(root)])
        self.assertEqual(code, 2)
        self.assertIn("failed", out.getvalue())
        self.assertIn("no usable plan", out.getvalue())
        self.assertEqual((store.dir(s.id) / "state.json").read_text(), before)
        self.assertNotIn("run.resumed", [e["event"] for e in store.events(s.id)])

    def test_cli_resume_leaves_a_stopped_run_alone(self):
        root = make_repo()
        store = Store(root)
        s = store.new_run("t", "x")
        s.phase, s.note = "stopped", "spec rejected"
        store.save(s)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["resume", s.id, str(root)])
        self.assertEqual(code, 2)
        again = store.load(s.id)
        self.assertEqual((again.phase, again.note), ("stopped", "spec rejected"))
        self.assertNotIn("run.resumed", [e["event"] for e in store.events(s.id)])

    def test_cli_resume_of_a_paused_builder_logs_once_and_merges(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE] + [transient()] * 4)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual((s.phase, s.features[0].status), ("building", "building"))
        script = Path(tempfile.mkdtemp(prefix="factory-script-")) / "s.json"
        script.write_text(json.dumps(["added nothing new", PASS]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["resume", s.id, str(root), "--worker", "fake", "--script", str(script)])
        s = f.store.load(s.id)
        self.assertEqual((code, s.phase, s.note), (0, "merged", ""))
        names = self.names(f, s.id)
        self.assertEqual(names.count("run.resumed"), 1)
        self.assertLess(names.index("run.paused"), names.index("run.resumed"))

    def test_cli_run_dry_run_also_stops_after_a_pause(self):
        root = make_repo()
        out = io.StringIO()
        with mock.patch("weld.cli.Worker", TransientWorker), mock.patch("weld.cli.Factory", functools.partial(Factory, sleep=lambda s: None)), \
                contextlib.redirect_stdout(out):
            code = main(["run", str(root), "-b", "x", "--dry-run"])
        self.assertEqual(code, 2)
        self.assertIn("paused", out.getvalue())
        self.assertNotIn("Add subtract", out.getvalue())

    def test_cli_improve_waits_out_a_pause(self):
        from weld.loop import loop_json, loop_log, stop_file
        root = make_repo()
        before = (root / "BACKLOG.md").read_text()
        TransientWorker.calls = 0
        slept = []
        def sleep(s):
            slept.append(s)
            if len(slept) == 2:
                stop_file(root).write_text("enough\n")
        out = io.StringIO()
        with mock.patch("weld.cli.Worker", TransientWorker), mock.patch("weld.cli.Factory", functools.partial(Factory, sleep=lambda s: None)), \
                mock.patch("weld.loop.time.sleep", sleep), contextlib.redirect_stdout(out):
            code = main(["improve", str(root)])
        self.assertEqual(code, 0)
        self.assertEqual(TransientWorker.calls, 8, "paused, waited, resumed, paused again")
        self.assertEqual(slept, [60, 60])   # the first wait whole, then the first chunk of 120
        self.assertIn("paused", out.getvalue())
        self.assertEqual((root / "BACKLOG.md").read_text(), before)
        self.assertTrue(loop_json(root).exists())
        self.assertTrue(loop_log(root).exists())

    def test_status_shows_phase_and_why_for_a_paused_builder(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE] + [transient()] * 4)
        s = f.resume(f.start("x"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["status", str(root)])
        line = [l for l in out.getvalue().splitlines() if l.startswith(s.id)][0]
        self.assertIn("building", line)
        self.assertIn("paused", line)

    def test_status_shows_the_note(self):
        root = make_repo()
        f = self.factory(root, [transient()] * 4)
        s = f.start("x")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["status", str(root)])
        self.assertIn(s.note, out.getvalue())
        self.assertEqual(RESUMABLE, ("planning", "awaiting-spec", "building", "awaiting-merge"))


class ContinueTests(unittest.TestCase):
    """An attempt that was interrupted (the budget, a crash) is carried on by resume, not counted again."""

    FAIL_VERDICT = {"pass": False, "score": 3, "issues": ["no"], "scenarios": [], "summary": "no", "criteria": UNMET}

    def repo(self, max_attempts: int = 2) -> Path:
        root = make_repo()
        if max_attempts != 2:
            toml = root / "weld.toml"
            toml.write_text(toml.read_text().replace("max_attempts = 2", f"max_attempts = {max_attempts}"))
            subprocess.run(GIT + ["commit", "-q", "-am", "attempts"], cwd=root, check=True)
        return root

    def factory(self, root: Path, answers: list, budget: Budget | None = None) -> Factory:
        return Factory(Project.load(root), FakeWorker(answers), Gates(), budget or Budget(5.0), say=lambda *_: None)

    def state_path(self, root: Path, run_id: str) -> Path:
        return root / ".weld" / "runs" / run_id / "state.json"

    def on_disk(self, root: Path, run_id: str) -> dict:
        return json.loads(self.state_path(root, run_id).read_text())["features"][0]

    def forget_base(self, root: Path, run_id: str) -> None:
        """Make the checkpoint look like one written before `base` existed."""
        d = json.loads(self.state_path(root, run_id).read_text())
        self.assertTrue(d["features"][0]["base"])
        d["features"][0]["base"] = ""
        self.state_path(root, run_id).write_text(json.dumps(d))

    def names(self, f: Factory, run_id: str) -> list[str]:
        return [e["event"] for e in f.store.events(run_id)]

    def continued(self, f: Factory, run_id: str) -> list[tuple]:
        return [(e["feature"], e["attempt"], e["status"]) for e in f.store.events(run_id) if e["event"] == "feature.continued"]

    def paused_before_the_builder(self, root: Path) -> RunState:
        f = self.factory(root, [PLAN, APPROVE], Budget(0.015))   # two fake calls at $0.01 each, then the budget bites before the builder
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "building")
        return s

    def crashed(self, root: Path, commit) -> tuple[str, str]:
        """A run whose builder commits and is then killed; returns the run id and the worktree's HEAD from before that commit."""
        seen: dict = {}
        def crash(cwd: Path, prompt: str):
            seen["head"] = gitops.head(cwd)
            commit(cwd)
            raise RuntimeError("killed")
        f = self.factory(root, [PLAN, APPROVE, crash])
        s = f.start("Add subtract")
        with self.assertRaises(RuntimeError):
            f.resume(s)
        return s.id, seen["head"]

    @staticmethod
    def part_one(cwd: Path) -> None:
        (cwd / "notes.txt").write_text("part one\n")
        subprocess.run(GIT + ["add", "-A"], cwd=cwd, check=True)
        subprocess.run(GIT + ["commit", "-q", "-m", "f1: part one"], cwd=cwd, check=True)

    @staticmethod
    def easier_scenario(cwd: Path) -> None:
        (cwd / "scenarios" / "sum.md").write_text("# Adding works\nadd(1, 2) is whatever.\n")
        subprocess.run(GIT + ["commit", "-q", "-am", "f1: easier"], cwd=cwd, check=True)

    def test_base_is_empty_by_default_and_old_checkpoints_load(self):
        self.assertEqual(Feature(id="f1", title="x", acceptance=[]).base, "")
        s = RunState(id="r", project="t", brief="b", created=0.0, features=[Feature(id="f1", title="x", acceptance=[], status="building", attempts=1)])
        d = json.loads(s.to_json())
        del d["features"][0]["base"]
        self.assertEqual(RunState.from_json(json.dumps(d)).features[0].base, "")

    def test_base_is_the_worktree_head_while_an_attempt_is_in_progress(self):
        root = self.repo()
        s = self.paused_before_the_builder(root)
        saved = self.on_disk(root, s.id)
        self.assertEqual(saved["status"], "building")
        self.assertEqual(saved["attempts"], 1)
        self.assertEqual(len(saved["base"]), 40)
        self.assertEqual(saved["base"], gitops.head(Path(s.worktree)))

    def test_base_is_cleared_by_every_verdict(self):
        def tamper(cwd: Path, prompt: str):
            (cwd / "scenarios" / "sum.md").write_text("# Adding works\nadd(1, 2) is whatever.\n")
            return "done"
        for script, summary in (([builder(), PASS], "good"), ([builder(), self.FAIL_VERDICT], "no"), ([tamper], "tampered with protected paths")):
            root = self.repo(1)
            f = self.factory(root, [PLAN, APPROVE] + script)
            s = f.resume(f.start("Add subtract"))
            self.assertEqual([v["summary"] for v in s.features[0].verdicts], [summary])
            self.assertEqual(s.features[0].base, "")
            self.assertEqual(self.on_disk(root, s.id)["base"], "")
            self.assertEqual(self.continued(f, s.id), [], "a run that is never interrupted continues nothing")

    def test_a_budget_pause_before_the_builder_does_not_use_up_the_attempt(self):
        root = self.repo(1)
        s = self.paused_before_the_builder(root)
        g = self.factory(root, [builder(), PASS])
        s = g.resume(g.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].status, "passed")
        self.assertEqual(s.features[0].attempts, 1)
        self.assertEqual(s.features[0].base, "")
        self.assertNotIn("feature.failed", self.names(g, s.id))
        self.assertEqual(self.continued(g, s.id), [("f1", 1, "building")])

    def test_a_budget_pause_before_the_evaluator_does_not_build_again(self):
        root = self.repo(1)
        f = self.factory(root, [PLAN, APPROVE, builder()], Budget(0.025))   # three fake calls at $0.01, then the evaluator's check raises
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "building")
        saved = self.on_disk(root, s.id)
        self.assertEqual(saved["status"], "evaluating")
        self.assertEqual(saved["attempts"], 1)
        self.assertEqual(len(saved["base"]), 40)
        self.assertNotEqual(saved["base"], gitops.head(Path(s.worktree)), "the base is from before the builder's commit")
        g = self.factory(root, [PASS])
        s = g.resume(g.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].attempts, 1)
        self.assertEqual(len(g.worker.calls), 1, "the builder is not run again")
        self.assertIn("f1: subtract", g.worker.calls[0]["prompt"], "the evaluator sees the commit made before the pause")
        self.assertEqual(self.continued(g, s.id), [("f1", 1, "evaluating")])
        self.assertNotIn("feature.failed", self.names(g, s.id))
        self.assertEqual(s.features[0].base, "")

    def test_a_crash_in_the_builder_leaves_the_base_on_disk(self):
        root = self.repo()
        rid, head = self.crashed(root, self.part_one)
        saved = self.on_disk(root, rid)
        self.assertEqual(saved["status"], "building")
        self.assertEqual(saved["attempts"], 1)
        self.assertEqual(saved["base"], head)
        wt = Path(Store(root).load(rid).worktree)
        self.assertNotEqual(head, gitops.head(wt), "the crashed builder did commit")

    def test_tampering_before_a_crash_is_still_caught(self):
        root = self.repo()
        rid, _ = self.crashed(root, self.easier_scenario)
        g = self.factory(root, [builder(), builder(), PASS])
        s = g.resume(g.store.load(rid))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].verdicts[0]["summary"], "tampered with protected paths")
        self.assertEqual(s.features[0].attempts, 2)
        tampered = [e for e in g.store.events(rid) if e["event"] == "feature.tampered"]
        self.assertEqual([e["files"] for e in tampered], [["scenarios/sum.md"]])
        self.assertEqual((root / "scenarios" / "sum.md").read_text(), "# Adding works\nadd(1, 2) is 3.\n")
        self.assertEqual(self.continued(g, rid), [("f1", 1, "building")])

    def test_commits_from_before_a_crash_reach_the_evaluator(self):
        root = self.repo()
        rid, _ = self.crashed(root, self.part_one)
        g = self.factory(root, [builder(), PASS])
        s = g.resume(g.store.load(rid))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].attempts, 1)
        prompt = g.worker.calls[1]["prompt"]
        self.assertIn("part one", prompt)
        self.assertIn("f1: subtract", prompt)
        self.assertIn("notes.txt", prompt)
        self.assertEqual(self.continued(g, rid), [("f1", 1, "building")])

    def test_a_checkpoint_from_before_the_base_starts_a_new_attempt(self):
        root = self.repo()
        s = self.paused_before_the_builder(root)
        self.forget_base(root, s.id)
        g = self.factory(root, [builder(), PASS])
        s = g.resume(g.store.load(s.id))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.features[0].attempts, 2)
        self.assertEqual(self.continued(g, s.id), [])

    def test_an_old_checkpoint_out_of_attempts_is_failed_as_before(self):
        root = self.repo(1)
        s = self.paused_before_the_builder(root)
        self.forget_base(root, s.id)
        g = self.factory(root, [builder(), PASS])
        s = g.resume(g.store.load(s.id))
        self.assertEqual(s.features[0].status, "failed")
        self.assertEqual(len(g.worker.calls), 0)
        self.assertIn("feature.failed", self.names(g, s.id))

    def test_failing_verdicts_still_exhaust_the_attempts(self):
        root = self.repo()
        f = self.factory(root, [PLAN, APPROVE, builder(), self.FAIL_VERDICT, builder("def sub2(a, b):\n    return a - b\n"), self.FAIL_VERDICT, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.features[0].status, "failed")
        self.assertEqual(s.features[0].attempts, 2)
        self.assertEqual(s.features[0].base, "")
        self.assertEqual(len(f.worker.calls), 6)
        failed = [e for e in f.store.events(s.id) if e["event"] == "feature.failed"]
        self.assertEqual([(e["feature"], e["why"]) for e in failed], [("f1", "attempts exhausted")])
        self.assertEqual(self.continued(f, s.id), [])


class DryRunTests(unittest.TestCase):
    REJECT = {"approve": False, "issues": ["no"], "summary": "no"}

    def run_cli(self, root: Path, answers: list, *flags: str) -> tuple[int, str]:
        script = Path(tempfile.mkdtemp()) / "script.json"   # outside the repo, so the repo's own git status stays meaningful
        script.write_text(json.dumps(answers))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["run", str(root), "-b", "Add subtract", "--worker", "fake", "--script", str(script), *flags])
        return code, out.getvalue()

    def help(self, cmd: str) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main([cmd, "--help"])
        return " ".join(out.getvalue().split())   # argparse wraps help to the terminal's width

    def test_prints_the_plan_and_says_how_to_build_it(self):
        root = make_repo()
        code, text = self.run_cli(root, [PLAN, APPROVE], "--dry-run")
        s = Store(root).latest()
        self.assertEqual(code, 0)
        self.assertIn("Add subtract(a, b).", text)
        self.assertIn("f1: subtract", text)
        self.assertIn("app.subtract(3, 1) == 2", text)
        self.assertTrue(any(f"weld resume {s.id}" in l for l in text.splitlines()), text)
        self.assertNotIn("Approve the spec?", text)

    def test_nothing_is_built(self):
        root = make_repo()
        before = (root / "app.py").read_text()
        self.run_cli(root, [PLAN, APPROVE], "--dry-run")
        store = Store(root)
        s = store.latest()
        raw = json.loads((store.dir(s.id) / "state.json").read_text())
        self.assertEqual((raw["phase"], raw["branch"], raw["worktree"], raw["note"]), ("awaiting-spec", "", "", ""))
        self.assertFalse((root / ".weld" / "worktrees" / s.id).exists())
        self.assertEqual(gitops.git(root, "branch", "--list", "weld/*").strip(), "")
        self.assertEqual(gitops.git(root, "status", "--porcelain").strip(), "")
        self.assertEqual((root / "app.py").read_text(), before)
        events = store.events(s.id)
        self.assertEqual([e["role"] for e in events if e["event"] == "agent.done"], ["planner", "reviewer"])
        names = [e["event"] for e in events]
        self.assertNotIn("gate.spec", names)
        self.assertNotIn("worktree.created", names)

    def test_the_stop_is_logged_once_with_its_reason(self):
        root = make_repo()
        self.run_cli(root, [PLAN, APPROVE], "--dry-run")
        store = Store(root)
        events = store.events(store.latest().id)
        self.assertEqual([e["event"] for e in events].count("run.stopped"), 1)
        self.assertEqual(events[-1]["event"], "run.stopped")
        self.assertIn("dry run", events[-1]["why"])

    def test_dry_run_wins_over_a_required_spec_gate(self):
        root = make_repo()
        code, text = self.run_cli(root, [PLAN, APPROVE], "--dry-run", "--gate", "spec")
        store = Store(root)
        s = store.latest()
        self.assertEqual(code, 0)
        self.assertNotIn("Approve the spec?", text)
        self.assertIn(f"weld resume {s.id}", text)
        self.assertEqual(s.phase, "awaiting-spec")
        self.assertNotIn("gate.spec", [e["event"] for e in store.events(s.id)])
        self.assertFalse((root / ".weld" / "worktrees" / s.id).exists())

    def test_status_lists_the_run_as_awaiting_spec(self):
        root = make_repo()
        self.run_cli(root, [PLAN, APPROVE], "--dry-run")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["status", str(root)])
        line = next(l for l in out.getvalue().splitlines() if l.startswith(Store(root).latest().id))
        self.assertEqual(code, 0)
        self.assertIn("awaiting-spec", line)

    def test_resume_builds_it_without_planning_again(self):
        root = make_repo()
        self.run_cli(root, [PLAN, APPROVE], "--dry-run")
        run_id = Store(root).latest().id
        f = Factory(Project.load(root), FakeWorker([builder(), PASS]), Gates(), say=lambda *_: None)
        s = f.resume(f.store.load(run_id))
        self.assertEqual(s.phase, "merged")
        self.assertEqual(s.note, "")
        self.assertIn("subtract", (root / "app.py").read_text())
        self.assertEqual(len(f.worker.calls), 2, "builder and evaluator only: the plan from the dry run is reused")
        roles = [e["role"] for e in f.store.events(run_id) if e["event"] == "agent.done"]
        self.assertEqual(roles, ["planner", "reviewer", "builder", "evaluator"])

    def test_a_failed_plan_still_stops_with_exit_code_1(self):
        root = make_repo()
        code, text = self.run_cli(root, [PLAN, self.REJECT] * 3, "--dry-run")
        store = Store(root)
        self.assertEqual(code, 1)
        self.assertIn("stopped: ", text)
        self.assertNotIn("weld resume", text)
        self.assertEqual(store.latest().phase, "failed")
        self.assertNotIn("run.stopped", [e["event"] for e in store.events(store.latest().id)])

    def test_without_the_flag_the_spec_gate_is_still_asked(self):
        root = make_repo()
        code, text = self.run_cli(root, [PLAN, APPROVE], "--gate", "spec")   # stdin is not a terminal here, so the gate answers wait
        store = Store(root)
        self.assertEqual(code, 2)
        self.assertIn("--- spec for run", text)
        self.assertNotIn("dry run", text)
        self.assertIn("gate.spec", [e["event"] for e in store.events(store.latest().id)])

    def test_only_run_has_the_flag(self):
        text = self.help("run")
        self.assertIn("--dry-run", text)
        for word in ("plan", "review", "show the plan", "build nothing", "weld resume RUN-ID"):
            self.assertIn(word, text)
        self.assertNotIn("--dry-run", self.help("improve"))
        self.assertNotIn("--dry-run", self.help("resume"))

    def test_the_flag_is_documented(self):
        import weld.cli
        readme = (Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text()
        for text in (weld.cli.__doc__, readme.split("## Use it on a project")[1].split("### weld.toml")[0]):
            self.assertIn("--dry-run", text)
            self.assertIn("weld resume RUN-ID", text)


class DoctorWorker:
    """Stands in for weld.cli.Worker: on PATH and answering pong, so no real binary is run."""
    binary = "claude"

    def __init__(self, model=None):
        self.model = model

    def available(self):
        return "/usr/bin/claude"

    def run(self, cwd, prompt, **kw):
        return Result("pong", 0.0, 1, True)


class DoctorTests(unittest.TestCase):
    WHY = "Holdout scenarios are what the evaluator grades the work against and the builder may not edit"

    def doctor(self, root: Path) -> tuple[int, list[str]]:
        out = io.StringIO()
        with mock.patch("weld.cli.Worker", DoctorWorker), contextlib.redirect_stdout(out):
            code = main(["doctor", str(root)])
        return code, out.getvalue().splitlines()

    def check_warned(self, root: Path, folder: str = "scenarios") -> list[str]:
        """Doctor warns right under the weld.toml line, names the folder, and is still all good."""
        code, lines = self.doctor(root)
        i = next(n for n, l in enumerate(lines) if l.startswith("  ok   weld.toml: project t"))
        self.assertIn("0 scenario(s)", lines[i])
        warn, why = lines[i + 1], lines[i + 2]
        self.assertTrue(warn.startswith("  warn no scenarios found in "), warn)
        for part in (f"`{folder}/`", "write one or two", "markdown", "`*.md`"):
            self.assertIn(part, warn)
        self.assertTrue(why.startswith("       " + self.WHY), why)
        self.assertEqual(why.count(". ") + why.endswith("."), 1)   # one sentence
        self.assertTrue(lines[i + 3].startswith("  ok   test command exits 0"), lines[i + 3])
        self.assertEqual("\n".join(lines).lower().count("holdout"), 1)
        self.assertEqual([l for l in lines if l.startswith("  FAIL ")], [])
        self.assertEqual((code, lines[-1]), (0, "all good"))
        return lines

    def test_empty_folder_warns_and_doctor_is_still_all_good(self):
        root = make_repo()
        (root / "scenarios" / "sum.md").unlink()
        self.check_warned(root)

    def test_missing_folder_warns(self):
        root = make_repo()
        shutil.rmtree(root / "scenarios")
        self.check_warned(root)

    def test_only_non_markdown_files_warns(self):
        root = make_repo()
        (root / "scenarios" / "sum.md").rename(root / "scenarios" / "sum.txt")
        self.check_warned(root)

    def test_custom_folder_is_named(self):
        root = make_repo()
        toml = root / "weld.toml"
        toml.write_text(toml.read_text().replace("scenarios = 'scenarios'", "scenarios = 'stories'"))
        (root / "stories").mkdir()
        lines = self.check_warned(root, "stories")   # scenarios/sum.md is still there, and is not what counts
        self.assertNotIn("`scenarios/`", "\n".join(lines))

    def test_scenarios_present_no_warning(self):
        code, lines = self.doctor(make_repo())
        text = "\n".join(lines)
        self.assertNotIn("warn", text)
        self.assertNotIn("holdout", text.lower())
        self.assertIn("1 scenario(s)", lines[1])
        self.assertTrue(lines[2].startswith("  ok   test command exits 0"), lines[2])
        self.assertEqual((code, lines[-1]), (0, "all good"))

    def test_missing_config_fails_without_the_warning(self):
        root = make_repo()
        (root / "weld.toml").unlink()
        shutil.rmtree(root / "scenarios")
        code, lines = self.doctor(root)
        text = "\n".join(lines)
        self.assertTrue(any(l.startswith("  FAIL ") and "weld init" in l for l in lines), text)
        self.assertNotIn("warn", text)
        self.assertNotIn("holdout", text.lower())
        self.assertEqual((code, lines[-1]), (1, "fix the FAIL lines above"))

    def test_failing_test_command_still_fails_with_the_warning(self):
        root = make_repo(test_cmd="exit 3")
        shutil.rmtree(root / "scenarios")
        code, lines = self.doctor(root)
        self.assertTrue(lines[2].startswith("  warn "), lines[2])
        self.assertTrue(any(l.startswith("  FAIL test command exits 3") for l in lines), lines)
        self.assertEqual((code, lines[-1]), (1, "fix the FAIL lines above"))

    def test_prints_each_roles_model_and_limit(self):
        root = make_repo()
        toml = root / "weld.toml"
        toml.write_text(toml.read_text() + 'model = "sonnet"\nplanner_model = "opus"\nbuilder_max_turns = 80\n')
        code, lines = self.doctor(root)
        roles = [l for l in lines if any(l.startswith(f"  ok   {r}:") for r in ("planner", "reviewer", "builder", "evaluator"))]
        self.assertEqual(roles, ["  ok   planner: model opus, max 3 turns",
                                 "  ok   reviewer: model sonnet, max 3 turns",
                                 "  ok   builder: model sonnet, max 80 turns",
                                 "  ok   evaluator: model sonnet, max 3 turns"])
        self.assertEqual((code, lines[-1]), (0, "all good"))

    def test_role_lines_default_and_model_flag(self):
        from weld.cli import role_lines
        root = make_repo()
        out = io.StringIO()
        with mock.patch("weld.cli.Worker", DoctorWorker), contextlib.redirect_stdout(out):
            main(["doctor", str(root), "--model", "haiku"])
        self.assertIn("  ok   planner: model haiku, max 3 turns", out.getvalue())
        self.assertEqual(role_lines(Project.load(root))[0], "  ok   planner: model (default), max 3 turns")

    def test_no_role_lines_without_config(self):
        root = make_repo()
        (root / "weld.toml").unlink()
        _, lines = self.doctor(root)
        self.assertFalse([l for l in lines if "planner:" in l])

    def test_helper_returns_none_or_text(self):
        from weld.cli import scenarios_warning
        root = make_repo()
        self.assertIsNone(scenarios_warning(Project.load(root)))
        (root / "scenarios" / "sum.md").unlink()
        text = scenarios_warning(Project.load(root))
        self.assertIn("no scenarios found in `scenarios/`", text)
        self.assertIn(self.WHY, text)

    def test_the_warning_is_documented(self):
        import weld.cli
        readme = (Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text()
        use = readme.split("## Use it on a project")[1].split("### weld.toml")[0]
        doctor = next(l for l in use.splitlines() if l.startswith("weld doctor"))
        for word in ("git", "config", "tests", "worker", "how to sign in", "warns", "no scenarios"):
            self.assertIn(word, doctor)
        doc = next(l for l in weld.cli.__doc__.splitlines() if l.strip().startswith("weld doctor"))
        self.assertIn("scenarios", doc)


class ReportScenarioTests(unittest.TestCase):
    TEXT = "# Adding works\nadd(1, 2) is 3."

    def lines(self, scenarios: list) -> list[str]:
        """The report of a stored run whose one verdict carries these scenarios, read back from disk."""
        store = Store(Path(tempfile.mkdtemp()))
        s = store.new_run("t", "do a thing")
        s.features = [Feature(id="f1", title="x", acceptance=[], status="passed", attempts=1,
                              verdicts=[{"pass": True, "score": 8, "issues": [], "summary": "good", "scenarios": scenarios}])]
        store.save(s)
        return report(store, store.load(s.id)).splitlines()

    def test_a_satisfied_scenario_is_named_by_its_file_and_not_quoted(self):
        lines = self.lines([{"name": "Adding works", "satisfied": True, "file": "sum.md"},
                            {"name": "Adding works", "satisfied": True, "file": "sum.md", "text": self.TEXT}])
        self.assertEqual(lines.count("  - scenario sum.md: satisfied"), 2)
        self.assertFalse([l for l in lines if "add(1, 2) is 3." in l or l.lstrip().startswith(">")])
        self.assertFalse([l for l in lines if "scenario Adding works" in l])

    def test_an_unsatisfied_scenario_is_quoted_under_its_line(self):
        lines = self.lines([{"name": "sum", "satisfied": False, "note": "subtract breaks add", "file": "sum.md", "text": self.TEXT}])
        i = lines.index("  - scenario sum.md: NOT satisfied: subtract breaks add")
        self.assertEqual(lines[i + 1:i + 3], ["    > # Adding works", "    > add(1, 2) is 3."])
        self.assertEqual(len([l for l in lines if l.startswith("    >")]), 2)

    def test_a_blank_line_in_the_text_keeps_the_blockquote_unbroken(self):
        lines = self.lines([{"name": "sum", "satisfied": False, "file": "sum.md", "text": "# Adding works\n\nadd(1, 2) is 3.\n   \nAlways."}])
        i = lines.index("  - scenario sum.md: NOT satisfied")
        self.assertEqual(lines[i + 1:i + 6], ["    > # Adding works", "    >", "    > add(1, 2) is 3.", "    >", "    > Always."])

    def test_a_name_that_matches_no_file_is_marked_and_not_quoted(self):
        lines = self.lines([{"name": "made-up.md", "satisfied": False, "file": None}, {"name": "ghost", "satisfied": True, "file": None}])
        i = lines.index("  - scenario made-up.md (no matching scenario file): NOT satisfied")
        self.assertEqual(lines[i + 1], "  - scenario ghost (no matching scenario file): satisfied")
        self.assertFalse([l for l in lines if l.lstrip().startswith(">")])

    def test_a_verdict_stored_before_matching_prints_as_it_always_did(self):
        lines = self.lines([{"name": "sum.md", "satisfied": True}, {"name": "Adding works", "satisfied": False, "note": "broken"}, "not a dict"])
        self.assertIn("  - scenario sum.md: satisfied", lines)
        self.assertIn("  - scenario Adding works: NOT satisfied: broken", lines)
        self.assertFalse([l for l in lines if "no matching scenario file" in l or l.lstrip().startswith(">")])

    def test_end_to_end_a_failed_scenario_is_named_and_quoted_in_the_report(self):
        root = make_repo()
        fail = {"pass": False, "score": 3, "issues": ["handle floats"], "summary": "incomplete", "criteria": UNMET,
                "scenarios": [{"name": "Adding works", "satisfied": False, "note": "broken"}]}
        answers = [PLAN, APPROVE, builder(), fail, builder("def subtract(a, b):\n    return float(a) - b\n"), PASS]
        f = Factory(Project.load(root), FakeWorker(answers), Gates(), None, say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        quote = ["    > " + l for l in (root / "scenarios" / "sum.md").read_text().strip().splitlines()]
        self.assertEqual(quote, ["    > # Adding works", "    > add(1, 2) is 3."])
        for state in (s, f.store.load(s.id)):
            lines = report(f.store, state).splitlines()
            i = lines.index("  - scenario sum.md: NOT satisfied: broken")
            self.assertEqual(lines[i + 1:i + 3], quote)
            self.assertEqual(lines.count("  - scenario sum.md: satisfied"), 1, "the passing verdict names the file and quotes nothing")
            self.assertEqual(len([l for l in lines if l.startswith("    >")]), 2)

    def test_the_demo_report_names_the_scenario_file(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["demo"])
        self.assertEqual(code, 0)
        self.assertIn("scenario polite.md: satisfied", out.getvalue())

    def test_the_readme_says_what_the_report_shows_for_scenarios(self):
        readme = " ".join((Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text().split())
        self.assertIn("names the scenario file", readme)
        self.assertIn("unsatisfied", readme)

    def test_readme_documents_scenario_check_blocks(self):
        readme = " ".join((Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text().split())
        for word in ("```check", "in the run's worktree", "no evaluator session", "Scenario checks the factory ran itself"):
            self.assertIn(word, readme)
        walk = readme.split("## Use it on a project")[1].split("weld doctor")[0]
        self.assertIn("```check", walk, "the new-project walkthrough mentions scenario checks")


class TolerantStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-tol-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def _run_with_events(self, tail: str):
        store = Store(self.root)
        state = store.new_run("t", "brief")
        store.log(state, "agent.done", role="builder", ok=True, turns=1, cost_usd=0.5)
        store.log(state, "agent.done", role="evaluator", ok=True, turns=1, cost_usd=0.25)
        with (store.dir(state.id) / "events.jsonl").open("a") as f:
            f.write(tail)
        return store, state

    def test_events_skip_truncated_corrupt_and_non_dict_lines(self):
        store, state = self._run_with_events('not json\n12\n[1]\n{"t": 17')
        evs = store.events(state.id)
        self.assertEqual([e["event"] for e in evs], ["run.created", "agent.done", "agent.done"])

    def test_readers_survive_a_truncated_log(self):
        store, state = self._run_with_events('{"t": 17')
        self.assertAlmostEqual(store.spent_today(), 0.75)
        self.assertGreaterEqual(store.duration(state), 0.0)
        self.assertEqual(store.evaluator_rounds(state.id), 1)
        self.assertIsInstance(report(store, state), str)

    def test_create_false_touches_nothing(self):
        Store(self.root, create=False)
        self.assertFalse((self.root / ".weld").exists())
        (self.root / ".weld" / "runs").mkdir(parents=True)
        store = Store(self.root, create=False)
        self.assertEqual(store.list_runs(), [])
        self.assertEqual(store.spent_today(), 0.0)
        self.assertFalse((self.root / ".weld" / ".gitignore").exists())

    def test_default_store_still_creates_both(self):
        Store(self.root)
        self.assertTrue((self.root / ".weld" / "runs").is_dir())
        self.assertTrue((self.root / ".weld" / ".gitignore").exists())

    def test_spent_today_ignores_stray_files_and_runs_without_events(self):
        store = Store(self.root)
        (store.runs / ".DS_Store").write_text("x")
        (store.runs / "empty-run").mkdir()
        self.assertEqual(store.spent_today(), 0.0)


class FirstOpenItemTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factory-backlog-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_none_and_missing(self):
        self.assertIsNone(first_open_item(None))
        self.assertIsNone(first_open_item(self.dir / "nope.md"))

    def test_first_open_item_skips_done_ones(self):
        p = self.dir / "B.md"
        p.write_text("# B\n- [x] done\n  - [ ]  second level \n- [ ] later\n")
        self.assertEqual(first_open_item(p), "second level")

    def test_all_done_is_none(self):
        p = self.dir / "B.md"
        p.write_text("- [x] a\n")
        self.assertIsNone(first_open_item(p))

    def test_open_items_lists_every_unticked_item_in_order(self):
        self.assertEqual(open_items(None), [])
        self.assertEqual(open_items(self.dir / "nope.md"), [])
        p = self.dir / "B.md"
        p.write_text("# B\n- [x] done\n  - [ ]  second level \n- [ ] later\ntext\n- [X] also done\n- [ ] last\n")
        self.assertEqual(open_items(p), ["second level", "later", "last"])
        self.assertEqual(open_items(p)[0], first_open_item(p))
        p.write_text("- [x] a\n")
        self.assertEqual(open_items(p), [])


class SnapshotAnswersTheRestTests(unittest.TestCase):
    """Below the first screen: what shipped, what is next, how it is doing overall, and the feed as sentences."""

    NOW = 1_700_000_000.0
    DAY = 86400.0

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-rest-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.store = Store(self.root)

    def merged(self, brief, created, merged_after=600.0, features=None, cost=1.0):
        st = self.store.new_run("p", brief)
        st.phase, st.created, st.cost_usd = "merged", created, cost
        st.features = features if features is not None else [
            Feature("f1", "One", [], status="passed", attempts=1, verdicts=[{"pass": True, "score": 9}])]
        self.store.save(st)
        write_events(self.store, st, [{"event": "run.created"}, {"event": "run.merged", "sha": "x"}],
                     [created, created + merged_after])
        return st

    def test_shipped_sentence_all_passed_and_one_failed(self):
        ok = [{"status": "passed", "attempts": 1, "score": 9}, {"status": "passed", "attempts": 2, "score": 8}]
        self.assertEqual(watch.shipped_sentence(ok),
                         "Built 2 features in 3 attempts; the judge passed them all, lowest score 8/10.")
        mixed = ok + [{"status": "failed", "attempts": 3, "score": 4}]
        self.assertEqual(watch.shipped_sentence(mixed),
                         "Built 3 features in 6 attempts; the judge passed 2 of 3, one feature failed.")
        self.assertEqual(watch.shipped_sentence([{"status": "passed", "attempts": 1, "score": 7}]),
                         "Built 1 feature in 1 attempt; the judge passed it, score 7/10.")
        self.assertEqual(watch.shipped_sentence([]), "Merged with no features recorded.")
        for odd in (None, [None, "x"], [{"status": "passed", "attempts": "two", "score": True}]):
            self.assertIsInstance(watch.shipped_sentence(odd), str)
        for s in (watch.shipped_sentence(ok), watch.shipped_sentence(mixed)):
            self.assertIn("attempts", s)
            self.assertNotIn("eval rounds", s)
            self.assertNotIn("evaluator rounds", s)
            self.assertNotIn("…", s)

    def test_snapshot_shipped_newest_first_capped_at_five(self):
        two = [Feature("f1", "Filter box", [], status="passed", attempts=1,
                       verdicts=[{"pass": True, "score": 9, "summary": "good", "issues": []}]),
               Feature("f2", "Highlight the match", [], status="passed", attempts=2,
                       verdicts=[{"pass": False, "score": 4, "issues": ["invisible"]},
                                 {"pass": True, "score": 8, "summary": "fine", "issues": ["nit"]}])]
        runs = [self.merged(f"Run {i}: details", self.NOW - (10 - i) * 3600, features=two if i == 6 else None)
                for i in range(7)]
        self.store.save(self.store.new_run("p", "not merged"))
        snap = snapshot(self.root, now=self.NOW)
        self.assertEqual([r["id"] for r in snap["shipped"]], [r.id for r in reversed(runs[2:])])
        top = snap["shipped"][0]
        self.assertEqual(top["title"], "Run 6")
        self.assertEqual(top["merged_t"], runs[6].created + 600.0)
        self.assertEqual(top["sentence"], "Built 2 features in 3 attempts; the judge passed them all, lowest score 8/10.")
        f2 = top["features"][1]
        self.assertEqual({k: f2[k] for k in ("id", "title", "status", "attempts", "score", "summary", "issues")},
                         {"id": "f2", "title": "Highlight the match", "status": "passed", "attempts": 2,
                          "score": 8, "summary": "fine", "issues": ["nit"]})
        self.assertEqual([r["id"] for r in snap["shipped_more"]], [runs[1].id, runs[0].id])
        self.assertEqual(set(snap["shipped_more"][0]), {"title", "id", "merged_t", "sentence"})
        self.assertEqual(snap["runs"][0]["merged_t"], None)   # the unmerged run has no merge time

    def test_next_up(self):
        self.assertEqual(snapshot(self.root)["next_up"], {"items": [], "remaining": 0})
        items = [f"Item {i}: with a long explanation after the colon" for i in range(7)]
        (self.root / "BACKLOG.md").write_text("- [x] done\n" + "".join(f"- [ ] {i}\n" for i in items))
        (self.root / "weld.toml").write_text("[project]\nbacklog = 'BACKLOG.md'\n[commands]\ntest = 'true'\n")
        nxt = snapshot(self.root)["next_up"]
        self.assertEqual(nxt, {"items": [f"Item {i}" for i in range(5)], "remaining": 7})
        self.assertEqual(watch.next_up(["a", "", None, "b"]), {"items": ["a", "b"], "remaining": 2})

    def test_overall_compares_this_week_with_the_one_before(self):
        n, d = self.NOW, self.DAY
        f1 = lambda: [Feature("f1", "x", [], status="passed", attempts=1)]
        f2 = lambda: [Feature("f1", "x", [], status="passed", attempts=2)]
        # this week: 3 merged, all first-attempt, 10/20/30 min to merge, $2 each
        for i, wait in enumerate((600, 1200, 1800)):
            self.merged(f"now {i}", n - (i + 1) * d, merged_after=wait, features=f1(), cost=2.0)
        # last week: 1 merged on a second attempt, 2 h to merge, $5
        self.merged("before", n - 10 * d, merged_after=7200, features=f2(), cost=5.0)
        figs = {f["key"]: f for f in snapshot(self.root, now=n)["overall"]}
        self.assertEqual(len(figs), 4)
        for f in figs.values():
            self.assertTrue({"label", "value", "previous", "trend", "comparison"} <= set(f))
            self.assertIn(f["trend"], ("up", "down", "flat"))
        self.assertEqual((figs["merged"]["value"], figs["merged"]["previous"], figs["merged"]["trend"]),
                         ("3 runs", "1 run", "up"))
        self.assertEqual(figs["merged"]["comparison"], "up from 1 run the week before")
        self.assertEqual((figs["first_pass"]["value"], figs["first_pass"]["previous"], figs["first_pass"]["trend"]),
                         ("100%", "0%", "up"))
        self.assertEqual((figs["merge_time"]["value"], figs["merge_time"]["previous"], figs["merge_time"]["trend"]),
                         ("20 min", "2.0 h", "down"))
        self.assertEqual((figs["cost"]["value"], figs["cost"]["previous"], figs["cost"]["trend"]),
                         ("$2.00", "$5.00", "down"))
        self.assertEqual(figs["cost"]["comparison"], "down from $5.00 the week before")

    def test_overall_without_an_earlier_week(self):
        self.merged("only", self.NOW - self.DAY, cost=3.0)
        self.merged("ancient", self.NOW - 30 * self.DAY)      # older than two weeks: in neither
        for f in snapshot(self.root, now=self.NOW)["overall"]:
            self.assertEqual((f["comparison"], f["trend"], f["previous"]), ("no earlier week to compare", "flat", None))
        figs = {f["key"]: f for f in watch.overall([], self.NOW)}
        self.assertEqual(figs["merged"]["value"], "0 runs")
        self.assertEqual(figs["cost"]["value"], "none this week")
        same = {f["key"]: f for f in watch.overall(
            [{"phase": "merged", "created": self.NOW - 100, "merged_t": self.NOW - 50, "cost_usd": 1.0, "features": []},
             {"phase": "merged", "created": self.NOW - 8 * self.DAY, "merged_t": self.NOW - 8 * self.DAY + 50,
              "cost_usd": 1.0, "features": []}], self.NOW)}
        self.assertEqual((same["merged"]["trend"], same["merged"]["comparison"]),
                         ("flat", "the same as the week before (1 run)"))

    def test_feed_sentence(self):
        fs = watch.feed_sentence
        self.assertEqual(fs({"event": "feature.passed", "feature": "f1", "score": 8}, "Run", "Filter box"),
                         'The judge passed "Filter box" (8/10)')
        self.assertEqual(fs({"event": "agent.done", "role": "builder", "ok": True}, "Run", "Card layout"),
                         'The builder finished "Card layout"; the judge is checking it')
        self.assertEqual(fs({"event": "agent.done", "role": "evaluator", "ok": True,
                             "verdict": {"pass": False, "issues": ["the highlight is invisible in dark mode"]}},
                            "Run", "Highlight the match"),
                         'The judge sent "Highlight the match" back: the highlight is invisible in dark mode')
        self.assertIsNone(fs({"event": "agent.done", "role": "evaluator", "verdict": {"pass": True}}, "R", "X"))
        self.assertEqual(fs({"event": "run.paused", "why": "daily budget reached"}, "Dark mode", None),
                         '"Dark mode" paused: daily budget reached')
        self.assertEqual(fs({"event": "feature.failed", "feature": "f4", "why": "attempts exhausted"}, "R", "Undo"),
                         '"Undo" failed: it ran out of attempts')
        self.assertEqual(fs({"event": "run.merged"}, "Dark mode", None), '"Dark mode" merged into main')
        for skipped in ("agent.activity", "step.start", "step.done", "agent.retry"):
            self.assertIsNone(fs({"event": skipped, "role": "builder", "what": "Read x"}, "R", "X"), skipped)
        for odd in (None, [], {}, {"event": None}, {"event": "feature.passed", "score": "high"},
                    {"event": "plan.ready", "features": "many"}, {"event": "gate.spec", "answer": 3}):
            out = fs(odd, None, None)
            self.assertTrue(out is None or isinstance(out, str), odd)

    def test_feed_sentences_in_snapshot(self):
        st = self.store.new_run("p", "Search page: add a filter")
        st.phase, st.created = "building", 1000.0
        st.features = [Feature("f1", "Filter box", [], status="passed", attempts=1, verdicts=[{"pass": True, "score": 8}]),
                       Feature("f2", "Highlight the match", [], status="building", attempts=2,
                               verdicts=[{"pass": False, "score": 3, "issues": ["the highlight is invisible in dark mode"]}])]
        self.store.save(st)
        events = [
            {"event": "step.start", "name": "commit", "feature": "f1"},
            {"event": "agent.start", "role": "evaluator"},
            {"event": "agent.activity", "role": "evaluator", "what": "Read a.py"},
            {"event": "agent.done", "role": "evaluator", "ok": True},
            {"event": "feature.passed", "feature": "f1", "score": 8},
            {"event": "step.start", "name": "commit", "feature": "f2"},
            {"event": "agent.done", "role": "evaluator", "ok": True},
            {"event": "agent.start", "role": "builder"},
            {"event": "agent.retry", "role": "builder"},
            {"event": "agent.start", "role": "builder"},
            {"event": "agent.activity", "role": "builder", "what": "Edit b.py"},
            {"event": "agent.start", "role": "builder"},
        ]
        write_events(self.store, st, events, [1000.0 + i for i in range(len(events))])
        feed = snapshot(self.root, now=2000.0)["feed_sentences"]
        self.assertEqual([x["text"] for x in feed], [
            'The builder started on "Highlight the match" (3 times)',
            'The judge sent "Highlight the match" back: the highlight is invisible in dark mode',
            'The judge passed "Filter box" (8/10)',
            'The judge is checking "Filter box"',
        ])
        self.assertEqual([x["key"] for x in feed], [f"{st.id}:7", f"{st.id}:6", f"{st.id}:4", f"{st.id}:1"])
        self.assertEqual(feed[0]["count"], 3)
        for x in feed:
            self.assertNotIn("f1", x["text"].split('"')[0])
            self.assertEqual(set(x), {"key", "run", "t", "text", "count"})
        # another repeat keeps the group's key; a new sentence goes on top with its own key
        with (self.store.dir(st.id) / "events.jsonl").open("a") as fh:
            fh.write(json.dumps({"t": 1100.0, "event": "agent.start", "role": "builder"}) + "\n")
            fh.write(json.dumps({"t": 1101.0, "event": "agent.done", "role": "builder", "ok": True}) + "\n")
        feed2 = snapshot(self.root, now=2000.0)["feed_sentences"]
        self.assertEqual(feed2[0]["text"], 'The builder finished "Highlight the match"; the judge is checking it')
        self.assertEqual((feed2[1]["key"], feed2[1]["count"]), (f"{st.id}:7", 4))

    def test_feed_sentences_capped_newest_first(self):
        for i in range(3):
            timed_run(self.store, [{"event": "feature.passed", "feature": "f1", "score": s} for s in range(6)],
                      ts=[1000.0 + 10 * i + s for s in range(6)])
        feed = snapshot(self.root)["feed_sentences"]
        self.assertEqual(len(feed), 10)
        ts = [x["t"] for x in feed]
        self.assertEqual(ts, sorted(ts, reverse=True))
        self.assertEqual(snapshot(self.empty_root())["feed_sentences"], [])

    def empty_root(self):
        root = Path(tempfile.mkdtemp(prefix="factory-rest-empty-"))
        self.addCleanup(shutil.rmtree, root, True)
        return root

    def test_no_display_string_says_eval_rounds(self):
        feats = [Feature("f1", "A", [], status="passed", attempts=2, verdicts=[{"pass": True, "score": 8}]),
                 Feature("f2", "B", [], status="failed", attempts=3, verdicts=[{"pass": False, "score": 2}])]
        st = self.merged("Thing", self.NOW - 3600, features=feats)
        write_events(self.store, st, [{"event": "agent.start", "role": "evaluator"},
                                      {"event": "agent.done", "role": "evaluator", "ok": True},
                                      {"event": "feature.failed", "feature": "f2", "why": "attempts exhausted"},
                                      {"event": "run.merged"}], [st.created + i for i in range(4)])
        snap = snapshot(self.root, now=self.NOW)
        shown = json.dumps({k: snap[k] for k in ("status", "now", "attention", "spend", "shipped", "shipped_more",
                                                  "next_up", "overall", "feed_sentences")})
        self.assertIn("attempts", shown)
        self.assertNotIn("eval rounds", shown)
        self.assertNotIn("evaluator rounds", shown)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-watch-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def run_with(self, phase="building", features=None, events=(), created=None):
        s = Store(self.root)
        st = s.new_run("p", "brief")
        st.phase = phase
        st.features = features or []
        if created is not None:
            st.created = created
        s.save(st)
        for ev, data in events:
            s.log(st, ev, **data)
        return s, st

    def fresh(self):
        shutil.rmtree(self.root / ".weld", ignore_errors=True)

    def test_no_runs_dir_writes_nothing(self):
        snap = snapshot(self.root)
        self.assertEqual(snap["runs"], [])
        self.assertEqual(snap["spent_today"], 0.0)
        self.assertEqual(snap["stall_after_s"], STALL_SECONDS)
        self.assertEqual(STALL_SECONDS, 300)
        self.assertFalse((self.root / ".weld").exists())

    def test_no_gitignore_written(self):
        (self.root / ".weld" / "runs").mkdir(parents=True)
        snapshot(self.root)
        self.assertFalse((self.root / ".weld" / ".gitignore").exists())

    def test_run_entry_and_order(self):
        s, a = self.run_with(phase="merged", created=1000.0)
        s2, b = self.run_with(phase="stopped", created=2000.0)
        (s.runs / "stray.txt").write_text("x")
        (s.runs / "bad").mkdir()
        (s.runs / "bad" / "state.json").write_text("{nope")
        snap = snapshot(self.root)
        self.assertEqual([r["id"] for r in snap["runs"]], [b.id, a.id])
        r = snap["runs"][1]
        self.assertEqual(r["report_url"], f"/runs/{a.id}/report")
        self.assertEqual(r["duration_s"], s.duration(a))
        self.assertEqual(r["evaluator_rounds"], s.evaluator_rounds(a.id))
        for k in ("id", "brief", "phase", "note", "branch", "created", "cost_usd", "turns", "last_event_t",
                  "last_event", "in_progress", "features", "active"):
            self.assertIn(k, r)

    def test_run_title_and_short_title(self):
        self.assertEqual(watch.run_title("Add X: details here"), "Add X")
        # replaced: the old 90-character ellipsized title; titles are now cut at a word, with no ellipsis
        t = watch.run_title("a" * 200)
        self.assertEqual(t, "a" * 80)
        self.assertNotIn("…", t)
        words = watch.run_title("word " * 40)
        self.assertLessEqual(len(words), 80)
        self.assertTrue(words.endswith("word"))
        self.assertNotIn("…", words)
        self.assertEqual(watch.run_title("\n  line one\nline two"), "line one")
        # replaced: "(no brief)" for an empty brief is now plain_title's "Untitled run"
        self.assertEqual(watch.run_title(""), "Untitled run")
        self.assertEqual(watch.run_title("  \n "), "Untitled run")
        self.assertEqual(watch.run_title(":leading colon text"), ":leading colon text")
        # replaced: the old 40-character ellipsized short_title
        s = watch.short_title("x" * 100)
        self.assertEqual(s, "x" * 40)
        self.assertNotIn("…", s)
        self.assertEqual(watch.short_title("Filter box for the run list", 12), "Filter box")
        self.assertEqual(watch.short_title("short"), "short")
        self.assertLessEqual(len(watch.short_title("x " * 50, 10)), 10)
        self.assertEqual(watch.short_title(""), "")

    def test_plain_title(self):
        pt = watch.plain_title
        self.assertEqual(pt(""), "Untitled run")
        self.assertEqual(pt(None), "Untitled run")
        self.assertEqual(pt("   \n\n"), "Untitled run")
        self.assertEqual(pt("Dark mode: add a light edition too"), "Dark mode")
        self.assertEqual(pt("\n\n  First line here\nsecond"), "First line here")
        text = "Rebuild the dashboard around what the person wants to know when they open it in the morning"
        for limit in (10, 25, 40, 80):
            out = pt(text, limit)
            self.assertLessEqual(len(out), limit, limit)
            self.assertNotIn("…", out)
            self.assertTrue(text.startswith(out), out)
            self.assertIn(text[len(out)], " ", (limit, out))   # cut at a word boundary
        self.assertEqual(pt(text, 25), "Rebuild the dashboard")
        self.assertEqual(pt("short", 80), "short")
        self.assertEqual(pt("abcdefghij", 4), "abcd")

    def test_card_fields_day_and_labels(self):
        import time
        now = time.mktime((2026, 12, 15, 12, 0, 0, 0, 0, -1))
        cases = {"Today": now - 3600, "Yesterday": now - 86400,
                 time.strftime("%a %d %b %Y", time.localtime(now - 5 * 86400)): now - 5 * 86400}
        for label, created in cases.items():
            self.fresh()
            self.run_with(created=created)
            r = snapshot(self.root, now=now)["runs"][0]
            self.assertEqual(r["day_label"], label)
            self.assertEqual(r["day"], time.strftime("%Y-%m-%d", time.localtime(created)))
            self.assertEqual(r["title"], "brief")
        self.assertEqual(r["day_label"], "Thu 10 Dec 2026")

    def test_runs_on_two_days_newest_first(self):
        import time
        now = time.mktime((2026, 12, 15, 12, 0, 0, 0, 0, -1))
        _, old = self.run_with(created=now - 2 * 86400)
        _, new1 = self.run_with(created=now - 7200)
        _, new2 = self.run_with(created=now - 3600)
        runs = snapshot(self.root, now=now)["runs"]
        self.assertEqual([r["id"] for r in runs], [new2.id, new1.id, old.id])
        self.assertEqual([r["day_label"] for r in runs], ["Today", "Today", "Sun 13 Dec 2026"])
        self.assertEqual(runs[0]["day"], "2026-12-15")
        self.assertEqual(runs[2]["day"], "2026-12-13")
        self.assertNotEqual(runs[0]["day"], runs[2]["day"])

    def test_alert(self):
        for phase, note, want in (("failed", "boom", "boom"), ("building", "paused: budget", "paused: budget"),
                                  ("merged", "done ok", ""), ("building", "", "")):
            self.fresh()
            s, st = self.run_with(phase=phase)
            st.note = note
            s.save(st)
            self.assertEqual(snapshot(self.root)["runs"][0]["alert"], want, (phase, note))

    def test_feature_card_fields(self):
        f = Feature("f1", "T" * 100, [], status="passed", attempts=2,
                    verdicts=[{"pass": False, "score": 3, "summary": "a", "issues": ["x"]},
                              {"pass": True, "score": 8, "summary": "b", "issues": []}])
        g = Feature("f2", "U", [])
        self.run_with(features=[f, g])
        fs = snapshot(self.root)["runs"][0]["features"]
        self.assertEqual((fs[0]["summary"], fs[0]["issues"]), ("b", []))
        self.assertEqual(fs[0]["short_title"], "T" * 40)   # replaced: was a 40-char ellipsized length check
        self.assertNotIn("…", fs[0]["short_title"])
        self.assertEqual((fs[1]["summary"], fs[1]["issues"], fs[1]["short_title"]), ("", [], "U"))

    def test_feature_criteria_from_the_last_verdict(self):
        crit = [{"n": 1, "criterion": "adds", "met": True, "evidence": "tests/test_calc.py:4 test_add"},
                {"n": 2, "criterion": "subtracts", "met": False, "evidence": "calc.py:9 returns a + b"}]
        f = Feature("f1", "T", ["adds", "subtracts"], status="failed", attempts=2,
                    verdicts=[{"pass": False, "score": 0, "unusable": True, "evaluator_score": 9, "issues": ["x"]},
                              {"pass": False, "score": 5, "evaluator_score": 8, "summary": "half", "issues": [],
                               "criteria": crit + ["junk"]}])
        g = Feature("f2", "U", [])
        h = Feature("f3", "V", [], status="failed", attempts=1, verdicts=[{"pass": False, "score": 0, "issues": ["tests fail"]}])
        k = Feature("f4", "W", ["a"], status="failed", attempts=1,
                    verdicts=[{"pass": False, "score": 0, "unusable": True, "evaluator_score": 7, "issues": ["no entry"]}])
        s, st = self.run_with(features=[f, g, h, k])
        fs = snapshot(self.root)["runs"][0]["features"]
        self.assertEqual(fs[0]["criteria"], crit)
        self.assertEqual((fs[0]["evaluator_score"], fs[0]["unusable"]), (8, False))
        for x in fs[1:3]:   # no verdict, and a factory verdict with no criteria
            self.assertEqual((x["criteria"], x["evaluator_score"], x["unusable"]), ([], None, False))
        self.assertEqual((fs[3]["criteria"], fs[3]["evaluator_score"], fs[3]["unusable"]), ([], 7, True))
        # a merged run's shipped row carries the same fields to its verdict panel
        st.phase = "merged"
        s.save(st)
        ship = snapshot(self.root)["shipped"][0]["features"][0]
        self.assertEqual((ship["criteria"], ship["evaluator_score"], ship["unusable"]), (crit, 8, False))

    def test_feature_scores(self):
        f = Feature("f1", "T", [], status="passed", attempts=2,
                    verdicts=[{"pass": False, "score": 3}, {"pass": True, "score": 8}])
        g = Feature("f2", "U", [])
        self.run_with(features=[f, g])
        fs = snapshot(self.root)["runs"][0]["features"]
        self.assertEqual((fs[0]["score"], fs[0]["passed"], fs[0]["attempts"]), (8, True, 2))
        self.assertEqual((fs[1]["score"], fs[1]["passed"]), (None, None))

    def test_truncated_events_and_spend(self):
        s, st = self.run_with(events=[("agent.done", {"role": "builder", "cost_usd": 0.5}),
                                      ("agent.done", {"role": "builder", "cost_usd": 0.25})])
        with (s.dir(st.id) / "events.jsonl").open("a") as fh:
            fh.write('{"t": 1, "event": "agent.do')
        snap = snapshot(self.root)
        self.assertAlmostEqual(snap["spent_today"], 0.75)
        self.assertEqual(snap["runs"][0]["last_event"], "agent.done")
        self.assertEqual([x["key"] for x in snap["feed"]][:2], [f"{st.id}:2", f"{st.id}:1"])
        self.assertEqual(snap["feed"][0]["text"], "builder finished")

    def test_station(self):
        st = watch.station
        start = lambda role: {"event": "agent.start", "role": role}
        done = lambda role: {"event": "agent.done", "role": role}
        cases = [
            ("planning", [], "plan"),
            ("planning", [start("planner")], "plan"),
            ("planning", [start("planner"), done("planner")], "plan"),
            ("planning", [start("planner"), done("planner"), start("reviewer")], "review"),
            ("planning", [start("reviewer"), done("reviewer")], "plan"),
            ("awaiting-spec", [start("reviewer"), done("reviewer")], "review"),
            ("building", [start("builder")], "build"),
            ("building", [], "build"),
            ("building", [start("builder"), done("builder"), start("evaluator")], "judge"),
            ("building", [start("builder"), done("builder")], "judge"),
            ("building", [start("builder"), done("builder"), start("evaluator"), done("evaluator")], "build"),
            ("building", [start("builder"), done("builder"), {"event": "feature.passed"}], "judge"),
            ("awaiting-merge", [], "merge"),
            ("merged", [start("builder")], "merge"),
            ("failed", [start("builder")], None),
            ("stopped", [], None),
        ]
        for phase, events, want in cases:
            self.assertEqual(st(phase, "", events), want, (phase, events))
        # a paused run keeps the station of its phase
        self.assertEqual(st("building", "paused: budget", [start("evaluator")]), "judge")
        self.assertEqual(st("planning", "paused: limit", [start("reviewer")]), "review")
        # events with missing keys do not raise
        self.assertEqual(st("building", "", [{}, {"event": "agent.start"}]), "build")

    def test_station_and_on_line_in_snapshot(self):
        want = {"planning": ("plan", True), "awaiting-spec": ("review", True), "building": ("build", True),
                "awaiting-merge": ("merge", True), "merged": ("merge", False),
                "failed": (None, False), "stopped": (None, False)}
        for phase in want:
            self.run_with(phase=phase)
        runs = snapshot(self.root)["runs"]
        self.assertEqual(len(runs), len(want))
        for r in runs:
            self.assertIn("station", r)
            self.assertIn("on_line", r)
            self.assertEqual((r["station"], r["on_line"]), want[r["phase"]], r["phase"])
        s, st = self.run_with(phase="building", events=[("agent.start", {"role": "evaluator"})])
        st.note = "paused: budget"
        s.save(st)
        r = next(r for r in snapshot(self.root)["runs"] if r["id"] == st.id)
        self.assertEqual((r["station"], r["on_line"]), ("judge", True))

    def test_activity_agent_activity(self):
        act = watch.activity
        ev = {"event": "agent.activity", "role": "builder", "what": "Edit weld/watch.py", "t": 100}
        for now in (100, 112, 5000):
            self.assertEqual(act("building", "", [ev], now), ("builder: editing weld/watch.py", 100))
        line, t = act("building", "", [{"event": "agent.start", "role": "builder", "t": 90}, ev], 112)
        self.assertEqual((line, t), ("builder: editing weld/watch.py", 100))
        self.assertIsInstance(line, str)
        free = {"event": "agent.activity", "role": "builder", "what": "Thinking about the plan", "t": 100}
        self.assertEqual(act("building", "", [free], 101)[0], "builder: Thinking about the plan")
        verbs = {"Read a.py": "reading a.py", "MultiEdit a.py": "editing a.py", "NotebookEdit n": "editing n",
                 "Write b.py": "writing b.py", "Bash ls -la": "running ls -la", "Grep foo": "searching foo",
                 "Glob *.py": "searching *.py", "WebSearch x": "searching x", "WebFetch http://x": "fetching http://x"}
        for what, want in verbs.items():
            e = {"event": "agent.activity", "role": "planner", "what": what, "t": 1}
            self.assertEqual(act("planning", "", [e], 2)[0], "planner: " + want, what)
        self.assertEqual(act("building", "", [{"event": "agent.activity", "what": "Read x", "t": 1}], 2)[0],
                         "agent: reading x")
        long = {"event": "agent.activity", "role": "builder", "what": "Read " + "x" * 300, "t": 1}
        line = act("building", "", [long], 2)[0]
        self.assertEqual(len(line), 120)
        self.assertTrue(line.endswith("…"))

    def test_activity_steps_and_start(self):
        act = watch.activity
        step = lambda name, **kw: {"event": "step.start", "name": name, "t": 100, **kw}
        self.assertEqual(act("building", "", [step("test command")], 112), ("factory: running tests, 12s", 100))
        cases = [(step("check command"), "factory: running checks, 12s"),
                 (step("scenario check", scenario="smoke"), "factory: checking scenario smoke, 12s"),
                 (step("scenario check"), "factory: checking a scenario, 12s"),
                 (step("commit"), "factory: committing, 12s"),
                 (step("merge"), "factory: merging, 12s"),
                 (step("screenshot command"), "factory: taking screenshots, 12s"),
                 (step("retry wait", role="builder"), "factory: waiting to retry builder, 12s"),
                 (step("lint"), "factory: lint, 12s")]
        for e, want in cases:
            self.assertEqual(act("building", "", [e], 112)[0], want, e)
        self.assertEqual(act("building", "", [step("commit")], 50)[0], "factory: committing, 0s")
        self.assertEqual(act("building", "", [step("commit")], 175)[0], "factory: committing, 1m15s")
        start = {"event": "agent.start", "role": "evaluator", "t": 100}
        self.assertEqual(act("building", "", [start], 130), ("evaluator: starting", 100))

    def test_activity_empty_cases(self):
        act = watch.activity
        a = {"event": "agent.activity", "role": "builder", "what": "Edit x", "t": 100}
        s = {"event": "step.start", "name": "test command", "t": 100}
        # (a) closed by step.done, (b) closed by agent.done: no line, but the stall clock stays
        self.assertEqual(act("building", "", [s, {"event": "step.done", "name": "test command", "t": 110}], 120),
                         ("", 100))
        self.assertEqual(act("building", "", [a, {"event": "agent.done", "role": "builder", "t": 110}], 120),
                         ("", 100))
        # (c) off the running phases
        for phase in ("merged", "awaiting-merge", "failed", "stopped", "awaiting-spec"):
            self.assertEqual(act(phase, "", [a], 120), ("", 100), phase)
        # (d) paused with an open activity
        self.assertEqual(act("building", "paused: budget reached", [a], 120), ("", 100))
        # a later activity reopens after a done
        b = {"event": "agent.activity", "role": "builder", "what": "Read y", "t": 115}
        self.assertEqual(act("building", "", [a, {"event": "agent.done", "t": 110}, b], 120),
                         ("builder: reading y", 115))
        # other events do not move the stall clock
        self.assertEqual(act("building", "", [a, {"event": "feature.passed", "t": 200}], 220)[1], 100)

    def test_activity_bad_events(self):
        act = watch.activity
        self.assertEqual(act("building", "", [], 10), ("", None))
        self.assertEqual(act("building", "", None, 10), ("", None))
        bad = ["x", None, 3, {}, {"event": "agent.activity", "role": "builder", "what": "Edit x"},
               {"event": "step.start", "name": "commit", "t": "soon"}, {"event": "agent.start", "t": True}]
        self.assertEqual(act("building", "", bad, 10), ("", None))
        good = {"event": "agent.activity", "role": "builder", "what": "Edit x", "t": 5}
        self.assertEqual(act("building", "", bad + [good] + bad, 10), ("builder: editing x", 5.0))
        self.assertEqual(act("building", "", [{"event": "agent.activity", "t": 5}], 10)[1], 5.0)

    def test_activity_in_snapshot(self):
        s, st = self.run_with(phase="building", events=[("agent.start", {"role": "builder"}),
                                                       ("step.done", {"name": "x"})])
        with (s.dir(st.id) / "events.jsonl").open("a") as fh:
            fh.write(json.dumps({"t": 100.0, "run": st.id, "event": "agent.activity", "role": "builder",
                                 "what": "Edit weld/watch.py"}) + "\n")
        r = snapshot(self.root, now=150.0)["runs"][0]
        self.assertEqual(r["activity"], "builder: editing weld/watch.py")
        self.assertEqual(r["activity_t"], 100.0)
        self.assertIsInstance(r["activity_t"], float)

    def test_activity_t_none_without_relevant_events(self):
        self.run_with(phase="building", events=[("feature.passed", {"feature": "f1"})])
        r = snapshot(self.root)["runs"][0]
        self.assertEqual((r["activity"], r["activity_t"]), ("", None))
        self.fresh()
        self.run_with(phase="building")
        r = snapshot(self.root)["runs"][0]
        self.assertEqual((r["activity"], r["activity_t"]), ("", None))

    def test_event_text(self):
        t = watch.event_text
        cases = [
            ({"event": "agent.start", "role": "builder"}, "builder started"),
            ({"event": "agent.done", "role": "evaluator", "ok": True}, "evaluator finished"),
            ({"event": "agent.done", "role": "builder", "ok": False}, "builder finished with an error"),
            ({"event": "feature.passed", "feature": "f2", "score": 8}, "f2 passed (8/10)"),
            ({"event": "feature.failed", "feature": "f4", "why": "attempts exhausted"}, "f4 failed: attempts exhausted"),
            ({"event": "feature.tampered", "feature": "f3", "files": ["x"]}, "f3 touched protected files"),
            ({"event": "run.paused", "why": "daily budget reached"}, "paused: daily budget reached"),
            ({"event": "run.stopped", "why": "spec sent back"}, "stopped: spec sent back"),
            ({"event": "run.resumed", "phase": "building"}, "resumed"),
            ({"event": "run.merged", "sha": "abc"}, "merged"),
            ({"event": "spec.reviewed", "approve": True, "issues": 0}, "spec approved"),
            ({"event": "spec.reviewed", "approve": False, "issues": 3}, "spec sent back (3 issues)"),
            ({"event": "gate.spec", "answer": "y"}, "spec gate: y"),
            ({"event": "gate.merge", "answer": "n"}, "merge gate: n"),
            ({"event": "worktree.created"}, "worktree created"),
            ({"event": "some.new.thing"}, "some new thing"),
        ]
        for e, want in cases:
            self.assertEqual(t(e), want, e)
        # missing keys: still plain words, never an exception
        missing = {"agent.start": "agent started", "agent.done": "agent finished",
                   "feature.passed": "a feature passed", "feature.failed": "a feature failed",
                   "feature.tampered": "a feature touched protected files", "run.paused": "paused",
                   "run.stopped": "stopped", "run.resumed": "resumed", "run.merged": "merged",
                   "spec.reviewed": "spec sent back", "gate.spec": "spec gate: no answer",
                   "gate.merge": "merge gate: no answer"}
        for name, want in missing.items():
            self.assertEqual(t({"event": name}), want, name)
        for odd in ({}, {"event": None}, {"event": "feature.passed", "feature": None, "score": None}, None, []):
            self.assertIsInstance(t(odd), str)
            self.assertTrue(t(odd))

    def test_feed(self):
        s = Store(self.root)
        a = timed_run(s, [{"event": "agent.start", "role": "builder"}] * 10, ts=[1000.0 + 2 * i for i in range(10)])
        b = timed_run(s, [{"event": "feature.passed", "feature": "f1", "score": 9}] * 10,
                      ts=[1001.0 + 2 * i for i in range(10)])
        snap1 = snapshot(self.root)
        feed = snap1["feed"]
        self.assertEqual(len(feed), 15)
        for x in feed:
            self.assertEqual(set(x), {"key", "run", "t", "event", "feature", "text"})
            rid, idx = x["key"].rsplit(":", 1)
            self.assertEqual(rid, x["run"])
            self.assertTrue(idx.isdigit())
        ts = [x["t"] for x in feed]
        self.assertEqual(ts, sorted(ts, reverse=True))
        self.assertEqual(ts[0], 1019.0)
        self.assertEqual(feed[0], {"key": f"{b.id}:9", "run": b.id, "t": 1019.0, "event": "feature.passed",
                                   "feature": "f1", "text": "f1 passed (9/10)"})
        self.assertEqual(feed[1]["key"], f"{a.id}:9")
        self.assertIsNone(feed[1]["feature"])
        self.assertEqual({x["run"] for x in feed}, {a.id, b.id})
        # the same events keep the same keys on the next poll, and a new event goes on top
        snap2 = snapshot(self.root)
        self.assertEqual([x["key"] for x in snap2["feed"]], [x["key"] for x in feed])
        with (s.dir(a.id) / "events.jsonl").open("a") as fh:
            fh.write(json.dumps({"t": 2000.0, "run": a.id, "event": "run.merged"}) + "\n")
        snap3 = snapshot(self.root)
        self.assertEqual(snap3["feed"][0]["key"], f"{a.id}:10")
        self.assertEqual(snap3["feed"][0]["text"], "merged")
        self.assertEqual([x["key"] for x in snap3["feed"][1:]], [x["key"] for x in feed[:14]])

    def test_feed_empty(self):
        self.assertEqual(snapshot(self.root)["feed"], [])
        (self.root / ".weld" / "runs").mkdir(parents=True)
        self.assertEqual(snapshot(self.root)["feed"], [])

    def test_last_event_none(self):
        s, st = self.run_with()
        (s.dir(st.id) / "events.jsonl").unlink()
        r = snapshot(self.root)["runs"][0]
        self.assertIsNone(r["last_event_t"])
        self.assertIsNone(r["last_event"])

    def test_active_builder_and_evaluator(self):
        for role, status in (("builder", "building"), ("evaluator", "evaluating")):
            self.fresh()
            f = Feature("f1", "T", [], status=status, attempts=2)
            s, st = self.run_with(features=[f], events=[("agent.start", {"role": role, "try": 1})])
            t = s.events(st.id)[-1]["t"]
            r = snapshot(self.root)["runs"][0]
            self.assertEqual(r["active"], {"role": role, "since": t, "feature": "f1", "attempt": 2, "try": 1})
            self.assertTrue(r["in_progress"])

    def test_active_planner_and_reviewer(self):
        for role in ("planner", "reviewer"):
            self.fresh()
            self.run_with(phase="planning", events=[("agent.start", {"role": role, "try": 0})])
            a = snapshot(self.root)["runs"][0]["active"]
            self.assertEqual((a["role"], a["feature"], a["attempt"]), (role, None, None))

    def test_active_none_cases(self):
        start = ("agent.start", {"role": "builder", "try": 1})
        done = ("agent.done", {"role": "builder"})
        cases = [("building", [start, done]), ("awaiting-spec", [start]), ("awaiting-spec", [start, done]),
                 ("awaiting-merge", [start]), ("awaiting-merge", [start, done]), ("merged", [start]),
                 ("stopped", [start]), ("failed", [start]), ("building", [])]
        for phase, evs in cases:
            with self.subTest(phase=phase, n=len(evs)):
                self.fresh()
                self.run_with(phase=phase, events=evs)
                r = snapshot(self.root)["runs"][0]
                self.assertIsNone(r["active"])
                self.assertEqual(r["in_progress"], phase in ("planning", "building"))

    def test_project_fallbacks(self):
        snap = snapshot(self.root)
        self.assertIsNone(snap["next_backlog_item"])
        self.assertIsNone(snap["daily_budget_usd"])
        (self.root / "weld.toml").write_text("[project]\n")
        self.assertIsNone(snapshot(self.root)["daily_budget_usd"])
        (self.root / "weld.toml").write_text("not [valid")
        snap = snapshot(self.root)
        self.assertIsNone(snap["next_backlog_item"])
        self.assertIsNone(snap["daily_budget_usd"])

    def test_project_values(self):
        (self.root / "BACKLOG.md").write_text("- [x] a\n- [ ] b\n")
        (self.root / "weld.toml").write_text("[project]\nbacklog = 'BACKLOG.md'\n[commands]\ntest = 'true'\n")
        snap = snapshot(self.root)
        self.assertEqual(snap["next_backlog_item"], "b")
        self.assertEqual(snap["daily_budget_usd"], 20.0)
        (self.root / "weld.toml").write_text(
            "[project]\nbacklog = 'BACKLOG.md'\n[commands]\ntest = 'true'\n[agents]\ndaily_budget_usd = 3.5\n")
        self.assertEqual(snapshot(self.root)["daily_budget_usd"], 3.5)

    def test_badge_kinds(self):
        cases = [("merged", "", "merged"), ("building", "", "building"), ("planning", "", "building"),
                 ("failed", "x", "failed"), ("stopped", "", "stopped"), ("awaiting-spec", "", "paused"),
                 ("awaiting-merge", "", "paused"), ("building", "paused: the builder failed ...", "paused"),
                 ("planning", "paused: x", "paused"), ("merged", "paused: old", "merged"), ("weird", "", "stopped")]
        for phase, note, want in cases:
            with self.subTest(phase=phase, note=note):
                self.assertEqual(watch.badge(phase, note), want)

    def test_spend_label(self):
        self.assertEqual(watch.spend_label(12.4, 20.0), "$12.40 of $20.00")
        self.assertEqual(watch.spend_label(20.0, 20.0), "$20.00 of $20.00")
        self.assertEqual(watch.spend_label(12.4, None), "$12.40")
        self.assertEqual(watch.spend_label(12.4, 0), "$12.40")
        over = watch.spend_label(38.0, 20.0)
        self.assertTrue(over.startswith("$38.00"))
        self.assertIn("over by $18.00", over)
        self.assertNotIn(" of $", over)

    def test_run_entries_have_badge(self):
        s, st = self.run_with(phase="building")
        st.note = "paused: boom"
        s.save(st)
        r = snapshot(self.root)["runs"][0]
        self.assertEqual(r["badge"], "paused")
        self.assertEqual(r["phase"], "building")

    def test_summary_empty_creates_nothing(self):
        sm = snapshot(self.root)["summary"]
        for k in ("runs_today", "merged_today", "failed_today", "features_built", "features_passed"):
            self.assertEqual(sm[k], 0)
        self.assertEqual(sm["over_budget_usd"], 0.0)
        self.assertEqual(sm["spend_label"], watch.spend_label(0.0, None))
        self.assertFalse((self.root / ".weld").exists())

    def test_summary_counts_today_only(self):
        now = 1_700_000_000.0
        done = Feature("f1", "T", [], status="passed", attempts=1)
        pend = Feature("f2", "U", [])
        self.run_with(phase="merged", features=[done, pend], created=now - 60)
        self.run_with(phase="failed", features=[Feature("f3", "V", [], status="failed", attempts=2)], created=now - 120)
        self.run_with(phase="building", created=now - 180)
        self.run_with(phase="merged", features=[Feature("f4", "W", [], status="passed", attempts=1)],
                      created=now - 2 * 86400)
        sm = snapshot(self.root, now=now)["summary"]
        self.assertEqual((sm["runs_today"], sm["merged_today"], sm["failed_today"]), (3, 1, 1))
        self.assertEqual((sm["features_built"], sm["features_passed"]), (2, 1))

    def test_summary_over_budget_and_label(self):
        (self.root / "weld.toml").write_text(
            "[project]\n[commands]\ntest = 'true'\n[agents]\ndaily_budget_usd = 3.5\n")
        self.run_with(events=[("agent.done", {"role": "builder", "cost_usd": 5.0})])
        snap = snapshot(self.root)
        sm = snap["summary"]
        self.assertAlmostEqual(sm["over_budget_usd"], snap["spent_today"] - 3.5)
        self.assertGreater(sm["over_budget_usd"], 0)
        self.assertEqual(sm["spend_label"], watch.spend_label(snap["spent_today"], 3.5))
        self.assertEqual((sm["spent_today"], sm["daily_budget_usd"]), (snap["spent_today"], 3.5))
        for k in ("spent_today", "daily_budget_usd", "next_backlog_item", "generated", "stall_after_s", "runs"):
            self.assertIn(k, snap)

    def test_summary_not_over_budget(self):
        self.run_with()
        self.assertEqual(snapshot(self.root)["summary"]["over_budget_usd"], 0.0)

    def test_imports_nothing_that_runs_agents(self):
        src = (Path(__file__).resolve().parent.parent / "weld" / "watch.py").read_text()
        for mod in ("run", "worker", "gitops"):
            self.assertNotIn(f"factory.{mod}", src)
            self.assertNotRegex(src, rf"from \.{mod} import|import {mod}\b")


def _run(id="r1", phase="building", created=1000.0, note="", title="Dark mode", features=(), **kw):
    """A run entry as `snapshot` builds it, with only the fields the first-screen helpers read."""
    feats = [{"id": f"f{i}", "title": f"F{i}", "status": s} for i, s in enumerate(features, 1)]
    return {"id": id, "phase": phase, "created": created, "note": note, "title": title, "features": feats,
            "station": kw.pop("station", "build"), "active": kw.pop("active", None),
            "activity": kw.pop("activity", ""), "activity_t": kw.pop("activity_t", None),
            "last_event_t": kw.pop("last_event_t", None), "paused_until": kw.pop("paused_until", None),
            "signals": kw.pop("signals", []), **kw}


class StatusLineTests(unittest.TestCase):
    NOW = 100_000.0

    def text(self, runs, spent=0.0, budget=None):
        return watch.status_line(runs, self.NOW, spent, budget)

    def test_several_features_at_once_are_named_together(self):
        from weld.watch import _middle
        f = lambda s: {"status": s}
        self.assertEqual(_middle({"phase": "building", "features": [f("passed"), f("building"), f("evaluating"), f("pending")]}),
                         "building features 2 and 3 of 4 at once")
        self.assertEqual(_middle({"phase": "building", "features": [f("building"), f("building"), f("evaluating")]}),
                         "building features 1, 2 and 3 of 3 at once")
        self.assertEqual(_middle({"phase": "building", "features": [f("passed"), f("building"), f("pending")]}),
                         "building feature 2 of 3")

    def test_idle(self):
        self.assertEqual(self.text([]), {"state": "idle", "text": "Idle"})
        self.assertEqual(self.text([_run(phase="merged")])["text"], "Idle")

    def test_running_building(self):
        runs = [_run("a", "merged", created=10.0), _run("b", "failed", created=20.0),
                _run("c", "building", created=self.NOW - 12 * 60 - 5,
                     features=["passed", "passed", "evaluating", "pending", "pending"])]
        self.assertEqual(self.text(runs), {"state": "running",
                                           "text": "Running: round 3, building feature 3 of 5, 12 minutes in"})
        runs[2]["features"][2]["status"] = "building"
        self.assertEqual(self.text(runs)["text"], "Running: round 3, building feature 3 of 5, 12 minutes in")
        # ordinal is by age, not list order
        self.assertEqual(self.text(list(reversed(runs)))["text"],
                         "Running: round 3, building feature 3 of 5, 12 minutes in")

    def test_running_planning_and_review(self):
        r = _run(phase="planning", created=self.NOW - 60, station="plan")
        self.assertEqual(self.text([r])["text"], "Running: round 1, planning, 1 minute in")
        r["station"] = "review"
        self.assertEqual(self.text([r])["text"], "Running: round 1, reviewing the plan, 1 minute in")

    def test_paused(self):
        note = "paused: the builder failed with a usage error after 3 tries (limit); resume with: weld resume r1"
        r = _run(note=note)
        out = self.text([r])
        self.assertEqual(out, {"state": "paused", "text": "Paused: the builder failed with a usage error after 3 tries"})
        self.assertNotIn("paused:", out["text"])
        self.assertEqual(self.text([_run(note="paused: usage limit")])["text"], "Paused: usage limit")
        import time
        until = time.mktime((2026, 12, 16, 19, 30, 0, 0, 0, -1))
        self.assertEqual(self.text([_run(note="paused: usage limit", paused_until=until)])["text"],
                         "Paused until 7:30 pm: usage limit")
        until = time.mktime((2026, 12, 16, 9, 5, 0, 0, 0, -1))
        self.assertEqual(self.text([_run(note="paused: usage limit", paused_until=until)])["text"],
                         "Paused until 9:05 am: usage limit")

    def test_waiting(self):
        self.assertEqual(self.text([_run(phase="awaiting-spec", title="Filter box")]),
                         {"state": "paused", "text": 'Waiting for you: the plan of "Filter box" needs a yes'})
        self.assertEqual(self.text([_run(phase="awaiting-merge", title="Filter box")])["text"],
                         'Waiting for you: the merge of "Filter box" needs a yes')

    def test_stopped(self):
        runs = [_run("a", "merged", created=10.0), _run("b", "failed", created=20.0, note="the planner gave no usable plan")]
        self.assertEqual(self.text(runs), {"state": "stopped", "text": "Stopped: the planner gave no usable plan"})
        runs = [_run("a", "stopped", created=30.0, note="merge rejected; branch left in place"),
                _run("b", "merged", created=20.0)]
        self.assertEqual(self.text(runs)["text"], "Stopped: merge rejected")
        # an older failure under a newer merge is not a stop
        runs = [_run("a", "failed", created=10.0, note="x"), _run("b", "merged", created=20.0)]
        self.assertEqual(self.text(runs)["text"], "Idle")

    def test_precedence(self):
        running = _run("run", "building", created=50.0, features=["building"])
        paused = _run("pau", "building", created=60.0, note="paused: usage limit")
        waiting = _run("wai", "awaiting-merge", created=70.0)
        failed = _run("fai", "failed", created=80.0, note="boom")
        self.assertEqual(self.text([running, paused, waiting, failed])["state"], "running")
        self.assertEqual(self.text([paused, waiting, failed])["text"], "Paused: usage limit")
        self.assertEqual(self.text([waiting, failed])["text"], 'Waiting for you: the merge of "Dark mode" needs a yes')
        self.assertEqual(self.text([failed])["text"], "Stopped: boom")

    def test_spend_limit(self):
        self.assertEqual(self.text([], spent=21.4, budget=20.0),
                         {"state": "paused", "text": "Paused: spend limit reached ($21.40 of $20.00)"})
        running = _run(features=["building"], created=self.NOW)
        self.assertEqual(self.text([running], spent=21.4, budget=20.0)["state"], "running")
        self.assertEqual(self.text([], spent=5.0, budget=20.0)["text"], "Idle")

    def test_malformed_runs_do_not_raise(self):
        self.assertEqual(self.text([{}, {"phase": "building", "features": [None, 3]}, "x"])["state"], "running")


class NowPlayingTests(unittest.TestCase):
    def test_builder(self):
        r = _run(id="r9", title="Dashboard", activity="builder: editing weld/watch.py", activity_t=150.0,
                 active={"role": "builder", "since": 120.0})
        np = watch.now_playing(r, 200.0)
        self.assertEqual(np, {"id": "r9", "title": "Dashboard", "role": "the builder",
                              "sentence": "The builder is editing weld/watch.py", "since": 120.0})

    def test_roles_in_plain_words(self):
        for role, words in (("planner", "the planner"), ("reviewer", "the reviewer"), ("evaluator", "the judge")):
            r = _run(activity=f"{role}: reading spec.md", active={"role": role, "since": 5.0})
            np = watch.now_playing(r, 10.0)
            self.assertEqual(np["role"], words)
            self.assertEqual(np["sentence"], words[0].upper() + words[1:] + " is reading spec.md")
        r = _run(activity="factory: running tests, 12s", activity_t=88.0)
        np = watch.now_playing(r, 100.0)
        self.assertEqual((np["role"], np["sentence"], np["since"]), ("the factory", "The factory is running tests", 88.0))
        r = _run(activity="evaluator: starting", active={"role": "evaluator", "since": 7})
        self.assertEqual(watch.now_playing(r, 10.0)["sentence"], "The judge is starting")
        r = _run(activity="builder: Thinking about the plan", active={"role": "builder", "since": 7})
        self.assertEqual(watch.now_playing(r, 10.0)["sentence"], "The builder is at work: thinking about the plan")
        long = _run(activity="builder: reading " + "word " * 30 + "wo…", active={"role": "builder", "since": 1})
        self.assertNotIn("…", watch.now_playing(long, 2.0)["sentence"])

    def test_none_when_nothing_runs(self):
        self.assertIsNone(watch.now_playing(None, 1.0))
        self.assertIsNone(watch.now_playing(_run(), 1.0))
        self.assertIsNone(watch.now_playing(_run(phase="merged", activity="builder: x", active={"role": "builder"}), 1.0))
        self.assertIsNone(watch.now_playing(_run(note="paused: limit", activity="builder: x",
                                                 active={"role": "builder"}), 1.0))

    def test_since_is_numeric(self):
        r = _run(created=42.0, activity="builder: reading a", active={"role": "builder", "since": None})
        self.assertIsInstance(watch.now_playing(r, 50.0)["since"], float)


class AttentionTests(unittest.TestCase):
    NOW = 100_000.0

    def kinds(self, runs, spent=0.0, budget=None):
        return [x["kind"] for x in watch.attention(runs, self.NOW, spent, budget)]

    def test_nothing(self):
        self.assertEqual(watch.attention([], self.NOW, 0.0, None), [])
        self.assertEqual(watch.attention([_run(phase="merged")], self.NOW, 1.0, 20.0), [])
        fresh = _run(created=self.NOW - 10, activity_t=self.NOW - 10)
        self.assertEqual(watch.attention([fresh], self.NOW, 0.0, None), [])

    def test_each_kind(self):
        out = watch.attention([_run("a", "failed", note="the planner gave no usable plan", title="Filter box")],
                              self.NOW, 0, None)
        self.assertEqual(out, [{"kind": "failed", "text": '"Filter box" failed: the planner gave no usable plan',
                                "run": "a"}])
        self.assertEqual(self.kinds([_run(note="paused: usage limit", activity_t=1.0)]), ["paused"])
        self.assertEqual(self.kinds([_run(phase="awaiting-spec")]), ["waiting"])
        self.assertEqual(self.kinds([_run(phase="awaiting-merge")]), ["waiting"])
        stalled = watch.attention([_run(activity_t=self.NOW - STALL_SECONDS - 60)], self.NOW, 0, None)
        self.assertEqual([x["kind"] for x in stalled], ["stalled"])
        self.assertIn("6 minutes", stalled[0]["text"])
        spend = watch.attention([], self.NOW, 21.4, 20.0)
        self.assertEqual(spend, [{"kind": "spend", "text": "Spend is over the limit: $21.40 of $20.00 today"}])
        sig = _run(phase="merged", signals=[{"kind": "incident", "text": "disk full", "t": 1.0},
                                            {"kind": "assumption", "text": "dark is default", "t": 2.0}])
        out = watch.attention([sig], self.NOW, 0, None)
        self.assertEqual([x["kind"] for x in out], ["incident", "assumption"])
        self.assertIn("disk full", out[0]["text"])
        self.assertIn("dark is default", out[1]["text"])
        tests = _run(phase="merged", signals=[{"kind": "tests", "ok": False, "text": "", "t": 5.0}])
        self.assertEqual(self.kinds([tests]), ["tests"])
        tests["signals"].append({"kind": "tests", "ok": True, "text": "", "t": 6.0})
        self.assertEqual(self.kinds([tests]), [])

    def test_signals_from_events(self):
        events = [{"event": "incident", "what": "disk full", "t": 1},
                  {"event": "assumption", "confidence": "low", "text": "dark is default", "t": 2},
                  {"event": "assumption", "confidence": "high", "text": "ignored", "t": 3},
                  {"event": "main.tests", "ok": False, "t": 4}, {"event": "incident"}, "junk", None]
        sig = watch._signals(events)
        self.assertEqual([s["kind"] for s in sig], ["incident", "assumption", "tests", "incident"])
        self.assertIs(sig[2]["ok"], False)

    def test_order_and_cap(self):
        runs = [_run(f"f{i}", "failed", created=float(i), note="boom", title=f"T{i}") for i in range(7)]
        out = watch.attention(runs, self.NOW, 30.0, 20.0)
        self.assertEqual(len(out), 5)
        self.assertEqual(out[-1], {"kind": "more", "text": "and 4 more"})
        self.assertEqual([x["kind"] for x in out[:4]], ["failed"] * 4)
        waiting = _run("w", "awaiting-merge", created=0.5)
        self.assertEqual(self.kinds([waiting, _run("s", "failed", created=1.0, note="x")], 30.0, 20.0),
                         ["waiting", "failed", "spend"])

    def test_old_and_fixed_failures_are_quiet(self):
        old = _run("old", "failed", created=1.0, note="boom", title="Old thing")
        newer = [_run(f"m{i}", "merged", created=10.0 + i, title=f"M{i}") for i in range(10)]
        self.assertEqual(self.kinds([old] + newer), [])
        self.assertEqual(self.kinds([old] + newer[:9]), ["failed"])
        fixed = _run("fix", "merged", created=2.0, title="Old thing")
        self.assertEqual(self.kinds([old, fixed]), [])


class FirstScreenSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-watch-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_new_keys_and_old_keys(self):
        snap = snapshot(self.root)
        self.assertEqual(snap["status"], {"state": "idle", "text": "Idle"})
        self.assertIsNone(snap["now"])
        self.assertEqual(snap["attention"], [])
        self.assertEqual(set(snap["spend"]), {"spent", "limit", "fraction", "label", "tokens"})   # tokens added by f3
        self.assertIn("$", snap["spend"]["label"])
        for k in ("generated", "stall_after_s", "spent_today", "daily_budget_usd", "next_backlog_item", "runs",
                  "feed", "summary"):
            self.assertIn(k, snap)

    def test_running_run(self):
        s = Store(self.root)
        st = s.new_run("p", "Dark mode: a light edition too")
        st.phase = "building"
        st.features = [Feature("f1", "A", [], status="passed"), Feature("f2", "B", [], status="building")]
        s.save(st)
        s.log(st, "agent.start", role="builder")
        s.log(st, "agent.activity", role="builder", what="Edit weld/watch.py")
        snap = snapshot(self.root)
        self.assertEqual(snap["status"]["state"], "running")
        self.assertIn("building feature 2 of 2", snap["status"]["text"])
        self.assertEqual(snap["now"]["title"], "Dark mode")
        self.assertEqual(snap["now"]["id"], st.id)
        self.assertEqual(snap["now"]["sentence"], "The builder is editing weld/watch.py")
        self.assertIsInstance(snap["now"]["since"], float)
        self.assertEqual(snap["attention"], [])
        r = snap["runs"][0]
        for k in ("station", "on_line", "active", "activity", "activity_t", "badge", "title", "id"):
            self.assertIn(k, r)
        json.dumps(snap)

    def test_paused_until_from_event(self):
        s = Store(self.root)
        st = s.new_run("p", "brief")
        st.note = "paused: usage limit"
        s.save(st)
        s.log(st, "run.paused", why="usage limit", until=1_900_000_000.0)
        snap = snapshot(self.root)
        self.assertEqual(snap["runs"][0]["paused_until"], 1_900_000_000.0)
        self.assertTrue(snap["status"]["text"].startswith("Paused until "))
        self.assertEqual([x["kind"] for x in snap["attention"]], ["paused"])

    def test_spend(self):
        self.assertEqual(watch.spend(5.0, 20.0), {"spent": 5.0, "limit": 20.0, "fraction": 0.25,
                                                  "label": "$5.00 of $20.00"})
        over = watch.spend(21.4, 20.0)
        self.assertGreater(over["fraction"], 1)
        self.assertIn("$20.00", over["label"])
        none = watch.spend(3.0, None)
        self.assertEqual((none["limit"], none["fraction"]), (None, 0.0))
        self.assertIn("no limit set", none["label"])
        self.assertIn("$3.00", none["label"])


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-serve-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.server = make_server(self.root, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, body=body)
            r = c.getresponse()
            return r.status, r, r.read()
        finally:
            c.close()

    def make_run(self, brief="brief"):
        s = Store(self.root)
        st = s.new_run("p", brief)
        st.phase = "building"
        s.save(st)
        s.log(st, "agent.start", role="builder")
        return s, st

    def files(self):
        return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in self.root.rglob("*")}

    def test_bound_to_loopback(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        code = make_server.__code__
        self.assertNotIn("host", code.co_varnames[:code.co_argcount])

    def test_index(self):
        for path in ("/", "/?a=b"):
            status, r, body = self.req("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(r.getheader("Content-Type"), "text/html; charset=utf-8")
            self.assertEqual(body.decode(), PAGE)

    def test_api(self):
        self.make_run()
        for path in ("/api/runs", "/api/runs?x=1"):
            status, r, body = self.req("GET", path)
            self.assertEqual(status, 200)
            self.assertEqual(r.getheader("Content-Type"), "application/json; charset=utf-8")
            self.assertEqual(r.getheader("Cache-Control"), "no-store")
            self.assertEqual(set(json.loads(body)), set(snapshot(self.root)))

    def test_api_carries_activity(self):
        self.make_run()
        run = json.loads(self.req("GET", "/api/runs")[2])["runs"][0]
        self.assertEqual(run["activity"], "builder: starting")
        self.assertIsInstance(run["activity_t"], float)

    def test_404s(self):
        s, st = self.make_run()
        for path in ("/api/runs/", "/nope", f"/runs/{st.id}"):
            self.assertEqual(self.req("GET", path)[0], 404, path)

    @mock.patch("weld.watch.time.time", return_value=1700000000.5)
    def test_head(self, _clock):
        # clock pinned: `generated` is a float whose repr length varies per call
        for path in ("/", "/api/runs"):
            _, gr, gb = self.req("GET", path)
            hs, hr, hb = self.req("HEAD", path)
            self.assertEqual(hs, 200)
            self.assertEqual(hr.getheader("Content-Type"), gr.getheader("Content-Type"))
            self.assertEqual(hr.getheader("Content-Length"), str(len(gb)))
            self.assertEqual(hb, b"")

    def test_write_methods_refused(self):
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            for path in ("/", "/api/runs"):
                status, r, _ = self.req(method, path, body=b"x")
                self.assertEqual(status, 405, (method, path))
                self.assertEqual(r.getheader("Allow"), "GET, HEAD")

    def test_report_escapes(self):
        s, st = self.make_run("a <b>bold</b> & more")
        status, r, body = self.req("GET", f"/runs/{st.id}/report")
        text = body.decode()
        self.assertEqual(status, 200)
        self.assertEqual(r.getheader("Content-Type"), "text/html; charset=utf-8")
        self.assertIn("<pre>" + html.escape(report(s, s.load(st.id))) + "</pre>", text)
        self.assertIn("&lt;b&gt;bold&lt;/b&gt; &amp; more", text)
        self.assertNotIn("<b>bold</b>", text)

    def test_report_404_no_directory(self):
        self.make_run()
        self.assertEqual(self.req("GET", "/runs/missing/report")[0], 404)

    def test_report_404_no_state(self):
        s, _ = self.make_run()
        (s.runs / "empty").mkdir()
        self.assertEqual(self.req("GET", "/runs/empty/report")[0], 404)

    def test_report_404_dotdot(self):
        self.make_run()
        self.assertEqual(self.req("GET", "/runs/../report")[0], 404)

    def test_report_404_encoded_dotdot(self):
        self.make_run()
        self.assertEqual(self.req("GET", "/runs/%2e%2e/report")[0], 404)

    def test_report_404_encoded_slash(self):
        self.make_run()
        self.assertEqual(self.req("GET", "/runs/a%2Fb/report")[0], 404)

    def test_report_404_backslash(self):
        self.make_run()
        self.assertEqual(self.req("GET", "/runs/a\\b/report")[0], 404)

    def test_report_404_without_runs_dir(self):
        self.assertEqual(self.req("GET", "/runs/x/report")[0], 404)
        self.assertFalse((self.root / ".weld").exists())

    def test_truncated_events(self):
        s, st = self.make_run()
        with (s.dir(st.id) / "events.jsonl").open("a") as fh:
            fh.write('{"t": 1, "event": "agent.do')
        self.assertEqual(self.req("GET", f"/runs/{st.id}/report")[0], 200)
        status, _, body = self.req("GET", "/api/runs")
        self.assertEqual(status, 200)
        feed = json.loads(body)["feed"]
        self.assertEqual([x["event"] for x in feed[:1]], ["agent.start"])
        self.assertEqual(feed[0]["text"], "builder started")

    def test_read_only(self):
        s, st = self.make_run()
        (self.root / ".weld" / ".gitignore").unlink(missing_ok=True)
        before = self.files()
        for method, path in [("GET", "/"), ("GET", "/api/runs"), ("HEAD", "/api/runs"),
                             ("GET", f"/runs/{st.id}/report"), ("GET", "/nope"), ("POST", "/api/runs")]:
            self.req(method, path)
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / ".weld" / ".gitignore").exists())

    def test_read_only_without_factory_dir(self):
        for path in ("/", "/api/runs", "/runs/x/report", "/nope"):
            self.req("GET", path)
        self.assertEqual(list(self.root.rglob("*")), [])

    PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256))

    def add_shots(self, s, st, fid, attempt, names=("desktop-light.png",)):
        d = s.dir(st.id) / f"{fid}-attempt{attempt}-shots"
        d.mkdir(exist_ok=True)
        for n in names:
            (d / n).write_bytes(self.PNG + n.encode())
        return d

    def test_shot_served(self):
        s, st = self.make_run()
        self.add_shots(s, st, "f1", 1)
        path = f"/runs/{st.id}/shots/f1-attempt1-shots/desktop-light.png"
        status, r, body = self.req("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(r.getheader("Content-Type"), "image/png")
        self.assertEqual(body, self.PNG + b"desktop-light.png")
        hs, hr, hb = self.req("HEAD", path)
        self.assertEqual(hs, 200)
        self.assertEqual(hr.getheader("Content-Type"), "image/png")
        self.assertEqual(hr.getheader("Content-Length"), str(len(body)))
        self.assertEqual(hb, b"")

    def test_shot_404s(self):
        s, st = self.make_run()
        d = self.add_shots(s, st, "f1", 1)
        (d / "notes.txt").write_text("x")
        (s.dir(st.id) / "f1-shots").mkdir()
        (s.dir(st.id) / "f1-shots" / "a.png").write_bytes(self.PNG)
        (s.dir(st.id) / "state.png").write_bytes(self.PNG)
        sub = f"/runs/{st.id}/shots"
        for path in (
            "/runs/missing/shots/f1-attempt1-shots/desktop-light.png",  # unknown run
            f"{sub}/f1-shots/a.png",  # directory not <feature>-attempt<N>-shots
            f"{sub}/f1-attempt-shots/desktop-light.png",
            f"{sub}/f1-attempt1-shots/notes.txt",  # not .png
            f"{sub}/f1-attempt1-shots/desktop-light.PNG",
            f"{sub}/f1-attempt1-shots/missing.png",  # missing file
            f"{sub}/../state.png",
            f"{sub}/f1-attempt1-shots/../../state.png",
            f"{sub}/f1-attempt1-shots/..%2Fstate.png",
            f"{sub}/f1-attempt1-shots/%2e%2e%2fstate.png",
            f"{sub}/..%2F{st.id}/state.png",
            f"/runs/..%2F{st.id}/shots/f1-attempt1-shots/desktop-light.png",
            f"/runs/{st.id}%2Fx/shots/f1-attempt1-shots/desktop-light.png",
            f"{sub}/f1-attempt1-shots/desktop-light.png/x",
            f"{sub}/f1-attempt1-shots",
        ):
            self.assertEqual(self.req("GET", path)[0], 404, path)
            self.assertEqual(self.req("HEAD", path)[0], 404, path)

    def test_shots_read_only(self):
        s, st = self.make_run()
        self.add_shots(s, st, "f1", 1)
        (self.root / ".weld" / ".gitignore").unlink(missing_ok=True)
        before = self.files()
        for method in ("GET", "HEAD"):
            for path in (f"/runs/{st.id}/shots/f1-attempt1-shots/desktop-light.png",
                         f"/runs/{st.id}/shots/f1-attempt9-shots/x.png", f"/runs/{st.id}/report"):
                self.req(method, path)
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / ".weld" / ".gitignore").exists())

    def test_shots_without_factory_dir(self):
        self.assertEqual(self.req("GET", "/runs/x/shots/f1-attempt1-shots/a.png")[0], 404)
        self.assertEqual(list(self.root.rglob("*")), [])

    def test_report_shows_screenshots(self):
        s, st = self.make_run()
        names = ("desktop-light.png", "phone-dark.png")
        self.add_shots(s, st, "f1", 2, names)
        self.add_shots(s, st, "f1", 1, names)
        self.add_shots(s, st, "f10", 1, names)
        self.add_shots(s, st, "f2", 1, names)
        (s.dir(st.id) / "f3-attempt1-shots").mkdir()  # took no pictures: no heading
        status, _, body = self.req("GET", f"/runs/{st.id}/report")
        text = body.decode()
        self.assertEqual(status, 200)
        self.assertIn('<a href="/">all runs</a><pre>' + html.escape(report(s, s.load(st.id))) + "</pre>", text)
        self.assertIn("<h2>Screenshots</h2>", text)
        self.assertGreater(text.index("Screenshots"), text.index("</pre>"))
        heads = re.findall(r"<h3>([^<]*)</h3>", text)
        self.assertEqual(heads, ["f1, attempt 1", "f1, attempt 2", "f2, attempt 1", "f10, attempt 1"])
        imgs = re.findall(r"<img [^>]*>", text)
        self.assertEqual(len(imgs), 8)
        img = (f'<img src="/runs/{st.id}/shots/f1-attempt2-shots/phone-dark.png" alt="f1 attempt 2: phone-dark"'
               ' loading="lazy" style="max-width:100%">')
        self.assertIn(img + "<figcaption>phone-dark.png</figcaption>", text)
        for tag in imgs:
            self.assertIn('loading="lazy"', tag)
            self.assertIn("max-width:100%", tag)
            src = re.search(r'src="([^"]*)"', tag).group(1)
            self.assertEqual(self.req("GET", src)[0], 200, src)

    def test_report_without_screenshots(self):
        s, st = self.make_run()
        (s.dir(st.id) / "f1-attempt1-shots").mkdir()
        status, _, body = self.req("GET", f"/runs/{st.id}/report")
        text = body.decode()
        self.assertEqual(status, 200)
        self.assertNotIn("Screenshots", text)
        self.assertNotIn("<img", text)
        self.assertTrue(text.endswith(html.escape(report(s, s.load(st.id))) + "</pre>"))

    def test_snapshot_failure_is_500(self):
        with mock.patch.object(watch, "snapshot", side_effect=RuntimeError("boom")):
            status, _, body = self.req("GET", "/api/runs")
        text = body.decode()
        self.assertEqual(status, 500)
        self.assertEqual(len(text.strip().splitlines()), 1)
        self.assertNotIn("Traceback", text)
        self.assertEqual(self.req("GET", "/")[0], 200)

    def test_log_message_silent(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.server.RequestHandlerClass.log_message(object(), "%s", "x")
        self.assertEqual(err.getvalue(), "")

    def test_reads_while_writing(self):
        s, st = self.make_run()
        stop = threading.Event()

        def writer():
            n = 0
            while not stop.is_set():
                n += 1
                s.log(st, "tick", n=n)
                st.turns = n
                s.save(st)

        t = threading.Thread(target=writer)
        t.start()
        try:
            for _ in range(40):
                status, _, body = self.req("GET", "/api/runs")
                self.assertEqual(status, 200)
                json.loads(body)
        finally:
            stop.set()
            t.join()


class WatchCommandTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factory-watchcmd-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def fake(self, serve):
        class Fake:
            server_address = ("127.0.0.1", 4242)
            closed = False
            def serve_forever(self):
                serve(self)
            def server_close(self):
                self.closed = True
        return Fake()

    def test_not_a_directory(self):
        missing = str(self.dir / "nope")
        with mock.patch("weld.watch.make_server") as ms:
            code, out, err = self.run_main(["watch", missing])
        self.assertNotEqual(code, 0)
        self.assertIn(missing, err)
        self.assertIn("give the project's directory", err)
        ms.assert_not_called()

    def test_prints_url_before_serving(self):
        seen = []
        out = io.StringIO()
        fake = self.fake(lambda _: seen.append(out.getvalue()))
        with mock.patch("weld.watch.make_server", return_value=fake), contextlib.redirect_stdout(out):
            code = main(["watch", str(self.dir), "--port", "0"])
        self.assertEqual(code, 0)
        self.assertTrue(seen[0].startswith("watching "))
        self.assertIn("at http://127.0.0.1:4242/ (read-only; Ctrl-C to stop)", seen[0])
        self.assertTrue(fake.closed)

    def test_default_port(self):
        with mock.patch("weld.watch.make_server", return_value=self.fake(lambda s: None)) as ms:
            self.run_main(["watch", str(self.dir)])
        self.assertEqual(ms.call_args[0][1], 8765)

    def test_no_host_option(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            main(["watch", str(self.dir), "--host", "0.0.0.0"])

    def test_port_in_use(self):
        import socket
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            code, out, err = self.run_main(["watch", str(self.dir), "--port", str(port)])
        self.assertNotEqual(code, 0)
        text = out + err
        self.assertIn("--port", text)
        self.assertIn(str(port), text)
        self.assertNotIn("Traceback", text)

    def test_other_oserror_from_serving_is_not_port_in_use(self):
        def serve(_):
            raise OSError("disk on fire")
        fake = self.fake(serve)
        out = io.StringIO()
        with mock.patch("weld.watch.make_server", return_value=fake), contextlib.redirect_stdout(out):
            with self.assertRaises(OSError):
                main(["watch", str(self.dir), "--port", "0"])
        self.assertNotIn("--port", out.getvalue())
        self.assertTrue(fake.closed)

    def test_ctrl_c(self):
        def serve(_):
            raise KeyboardInterrupt
        fake = self.fake(serve)
        with mock.patch("weld.watch.make_server", return_value=fake):
            code, _, _ = self.run_main(["watch", str(self.dir), "--port", "0"])
        self.assertEqual(code, 0)
        self.assertTrue(fake.closed)

    def test_end_to_end_without_factory_dir(self):
        real = watch.make_server
        got = {}

        def make(root, port):
            server = real(root, port)
            orig = server.serve_forever

            def serve(*a, **k):
                def ask():
                    c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
                    try:
                        c.request("GET", "/api/runs")
                        r = c.getresponse()
                        got["status"], got["body"] = r.status, json.loads(r.read())
                    finally:
                        c.close()
                        server.shutdown()
                t = threading.Thread(target=ask)
                t.start()
                orig(*a, **k)
                t.join()
            server.serve_forever = serve
            return server

        with mock.patch("weld.watch.make_server", make):
            code, _, _ = self.run_main(["watch", str(self.dir), "--port", "0"])
        self.assertEqual(code, 0)
        self.assertEqual(got["status"], 200)
        self.assertEqual(got["body"]["runs"], [])
        self.assertFalse((self.dir / ".weld").exists())


def _assistant(*content) -> dict:
    return {"type": "assistant", "message": {"content": list(content)}}


class StreamHelperTests(unittest.TestCase):
    """The pure helpers that read a streamed session: what it is doing, how often to say so, and its result."""

    def test_describe_activity_names_the_tool_and_its_target(self):
        from weld.worker import describe_activity
        self.assertEqual(describe_activity(_assistant({"type": "tool_use", "name": "Read", "input": {"file_path": "a/b.py"}})),
                         ["Read a/b.py"])
        self.assertEqual(describe_activity(_assistant({"type": "tool_use", "name": "Bash", "input": {"command": "ls -la\nrm x"}})),
                         ["Bash ls -la"])
        self.assertEqual(describe_activity(_assistant({"type": "tool_use", "name": "TodoWrite", "input": {"todos": []}})),
                         ["TodoWrite"])
        self.assertEqual(describe_activity(_assistant({"type": "tool_use", "name": "Grep",
                                                       "input": {"pattern": "def run", "path": "weld"}})),
                         ["Grep weld"], "path comes before pattern")

    def test_describe_activity_takes_the_first_line_of_text(self):
        from weld.worker import describe_activity
        self.assertEqual(describe_activity(_assistant({"type": "text", "text": "Planning now.\nmore"})), ["Planning now."])
        self.assertEqual(describe_activity(_assistant({"type": "text", "text": "\n  \n  Second.\n"})), ["Second."])
        self.assertEqual(describe_activity(_assistant({"type": "text", "text": "a"},
                                                      {"type": "tool_use", "name": "Edit", "input": {"file_path": "x"}})),
                         ["a", "Edit x"])

    def test_describe_activity_truncates_to_400_characters(self):
        from weld.worker import describe_activity
        got = describe_activity(_assistant({"type": "text", "text": "x" * 900},
                                           {"type": "tool_use", "name": "Bash", "input": {"command": "y" * 900}}))
        self.assertEqual([len(d) for d in got], [400, 400])     # long enough to read a whole command in the Activity page
        self.assertTrue(got[1].startswith("Bash yyy"))

    def test_describe_activity_ignores_tool_results_and_malformed_lines(self):
        from weld.worker import describe_activity
        user = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "SECRET contents"}]}}
        for event in (user, {"type": "system", "subtype": "init"}, {"type": "result", "result": "done"},
                      {}, {"type": "assistant"}, {"type": "assistant", "message": {"content": "oops"}},
                      {"type": "assistant", "message": None}, {"type": "assistant", "message": {"content": [None, 3]}},
                      {"type": "assistant", "message": {"content": [{"type": "tool_use", "input": {"file_path": "a"}}]}},
                      None, "text", []):
            self.assertEqual(describe_activity(event), [], event)
        self.assertNotIn("SECRET", json.dumps(describe_activity(user)))

    def test_throttle_lets_one_event_through_per_interval(self):
        from weld.worker import Throttle
        t = Throttle(clock=lambda: 0.0)
        self.assertEqual([t.ready() for _ in range(4)], [True, False, False, False])
        times = iter([0.0, 0.5, 1.0, 1.6, 2.0])
        calls = []

        def clock():
            calls.append(1)
            return next(times)
        t = Throttle(clock=clock)
        got = []
        for n in range(5):
            got.append(t.ready())
            self.assertEqual(len(calls), n + 1, "one clock read per ready()")
        self.assertEqual(got, [True, False, True, False, True])

    def test_throttle_defaults_to_the_monotonic_clock(self):
        import time
        from weld.worker import Throttle
        t = Throttle()
        self.assertIs(t.clock, time.monotonic)
        self.assertEqual(t.min_interval, 1.0)
        self.assertTrue(t.ready())

    def test_result_line_picks_the_closing_result(self):
        from weld.worker import _result_line
        self.assertEqual(_result_line(""), {})
        self.assertEqual(_result_line("  \n"), {})
        result = {"type": "result", "result": "done", "num_turns": 2}
        stream = "\n".join(json.dumps(x) for x in (
            {"type": "system", "subtype": "init"},
            _assistant({"type": "text", "text": "hi"}),
            _assistant({"type": "tool_use", "name": "Read", "input": {"file_path": "a"}}),
            result)) + "\n"
        self.assertEqual(_result_line(stream), result)
        two = stream + json.dumps({"type": "result", "result": "second"}) + "\n"
        self.assertEqual(_result_line(two)["result"], "second")

    def test_result_line_is_none_without_a_result_line(self):
        from weld.worker import _result_line
        self.assertIsNone(_result_line("not json\nstill not"))
        only = "\n".join(json.dumps(_assistant({"type": "text", "text": t})) for t in ("a", "b"))
        self.assertIsNone(_result_line(only))
        self.assertIsNone(_result_line('[1, 2]\n"result"\n'))

    def test_to_result_builds_the_result_by_todays_rules(self):
        from weld.worker import _to_result
        data = {"type": "result", "result": "hi", "total_cost_usd": 0.5, "num_turns": 3, "session_id": "s1"}
        self.assertEqual(_to_result(data, 0, ""), Result(text="hi", cost_usd=0.5, turns=3, ok=True, error="", session_id="s1"))
        self.assertEqual(_to_result({**data, "structured_output": {"a": 1}}, 0, "").text, '{"a": 1}')
        r = _to_result({**data, "is_error": True}, 0, "boom")
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "hi")
        r = _to_result({**data, "result": None}, 1, "e" * 3000)
        self.assertFalse(r.ok)
        self.assertEqual(r.error, ("" or "e" * 3000)[-2000:])
        self.assertEqual(len(r.error), 2000)
        r = _to_result({}, 0, "")
        self.assertEqual((r.text, r.cost_usd, r.turns, r.ok, r.error, r.session_id), ("", 0.0, 0, True, "", ""))


_SESSION = [
    _assistant({"type": "tool_use", "name": "Read", "input": {"file_path": "notes.txt"}}),
    {"type": "user", "message": {"content": [{"type": "tool_result", "content": "SECRET-CONTENTS"}]}},
    _assistant({"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}),
    _assistant({"type": "text", "text": "All done."}),
    {"type": "result", "result": "fine", "total_cost_usd": 0.25, "num_turns": 4, "session_id": "abc"},
]


def fake_claude(lines: list, *, exit_code: int = 0, stderr: str = "", sleep: float = 0) -> Path:
    """An executable stand-in for `claude`: reads its prompt, prints the scripted lines one by one, then exits."""
    import sys
    script = Path(tempfile.mkdtemp(prefix="factory-claude-")) / "claude"
    out = [x if isinstance(x, str) else json.dumps(x) for x in lines]
    script.write_text(f"#!{sys.executable}\n"
                      "import sys, time\n"
                      "sys.stdin.read()\n"
                      f"for line in {out!r}:\n"
                      "    print(line, flush=True)\n"
                      f"sys.stderr.write({stderr!r})\n"
                      f"time.sleep({sleep!r})\n"
                      f"sys.exit({exit_code!r})\n")
    script.chmod(0o755)
    return script


def ticking(step: float = 1.0):
    """A clock that moves on by `step` every time it is read."""
    now = [0.0]

    def clock():
        now[0] += step
        return now[0]
    return clock


class StreamingWorkerTests(unittest.TestCase):
    """`Worker.run` against a fake `claude` that streams: activity comes out as it happens, the result as before."""

    def run_session(self, script: Path, clock=None, **kw) -> tuple[Result, list[str]]:
        seen: list[str] = []
        r = Worker(binary=str(script), clock=clock).run(Path(tempfile.gettempdir()), "prompt", tools=["Read"], max_turns=3,
                                                        on_activity=seen.append, **kw)
        return r, seen

    def test_command_streams_json(self):
        with mock.patch("weld.worker.subprocess.run") as run:
            run.return_value = mock.Mock(stdout="", stderr="", returncode=0)
            Worker().run(Path("."), "p", tools=["Read"], max_turns=2)
        cmd = run.call_args.args[0]
        i = cmd.index("--output-format")
        self.assertEqual(cmd[i + 1], "stream-json")
        self.assertIn("--verbose", cmd)
        self.assertNotIn("json", [cmd[j + 1] for j, a in enumerate(cmd) if a == "--output-format"])
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Read")
        self.assertEqual(run.call_args.kwargs["input"], "p")
        self.assertIs(run.call_args.kwargs["stderr"], subprocess.PIPE)

    def test_activity_is_reported_and_the_result_built_from_the_result_line(self):
        r, seen = self.run_session(fake_claude(_SESSION), clock=ticking())
        self.assertEqual(seen, ["Read notes.txt", "Bash ls", "All done."])
        self.assertNotIn("SECRET", json.dumps(seen))
        self.assertEqual(r, Result(text="fine", cost_usd=0.25, turns=4, ok=True, error="", session_id="abc"))

    def test_activity_is_throttled_and_the_result_unchanged(self):
        r, seen = self.run_session(fake_claude(_SESSION), clock=lambda: 0.0)
        self.assertEqual(seen, ["Read notes.txt"])
        self.assertEqual(r, Result(text="fine", cost_usd=0.25, turns=4, ok=True, error="", session_id="abc"))

    def test_the_throttle_is_fresh_for_each_session(self):
        w = Worker(binary=str(fake_claude(_SESSION)), clock=lambda: 0.0)
        seen: list[str] = []
        for _ in range(2):
            w.run(Path(tempfile.gettempdir()), "p", tools=[], max_turns=1, on_activity=seen.append)
        self.assertEqual(seen, ["Read notes.txt", "Read notes.txt"])

    def test_a_failing_callback_does_not_stop_the_reader_or_fail_the_run(self):
        calls = []

        def boom(what):
            calls.append(what)
            raise RuntimeError("callback broke")
        r = Worker(binary=str(fake_claude(_SESSION)), clock=ticking()).run(
            Path(tempfile.gettempdir()), "p", tools=[], max_turns=1, on_activity=boom)
        self.assertEqual(calls, ["Read notes.txt", "Bash ls", "All done."])
        self.assertTrue(r.ok)
        self.assertEqual(r.text, "fine")

    def test_no_callback_is_fine(self):
        r = Worker(binary=str(fake_claude(_SESSION))).run(Path(tempfile.gettempdir()), "p", tools=[], max_turns=1)
        self.assertEqual(r, Result(text="fine", cost_usd=0.25, turns=4, ok=True, error="", session_id="abc"))

    def test_structured_output(self):
        r, _ = self.run_session(fake_claude([{"type": "result", "result": "", "structured_output": {"approve": True}}]))
        self.assertEqual(r.text, json.dumps({"approve": True}))
        self.assertEqual(r.json(), {"approve": True})
        self.assertTrue(r.ok)

    def test_an_error_result_line_gives_its_text_as_the_error(self):
        r, _ = self.run_session(fake_claude([{"type": "result", "result": "it broke", "is_error": True}], exit_code=1))
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "it broke")

    def test_a_session_that_dies_without_a_result_line_fails_with_its_stderr(self):
        lines = [_assistant({"type": "text", "text": "working"}),
                 _assistant({"type": "tool_use", "name": "Read", "input": {"file_path": "a"}})]
        r, seen = self.run_session(fake_claude(lines, exit_code=1, stderr="boom 429"), clock=ticking())
        self.assertEqual(seen, ["working", "Read a"])
        self.assertFalse(r.ok)
        self.assertEqual((r.cost_usd, r.turns), (0, 0))
        self.assertTrue(r.error.endswith("boom 429"))
        self.assertEqual(r.text, "".join(json.dumps(x) + "\n" for x in lines))
        self.assertEqual(transient_kind(r.error), "rate limit")

    def test_noise_on_stdout_is_the_error_when_stderr_is_empty(self):
        r, seen = self.run_session(fake_claude(["garbage"]))
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "garbage\n")
        self.assertEqual(r.text, "garbage\n")
        self.assertEqual(seen, [])

    def test_no_result_line_with_exit_zero_fails(self):
        r, _ = self.run_session(fake_claude([_assistant({"type": "text", "text": "hi"})]))
        self.assertFalse(r.ok)
        self.assertEqual((r.cost_usd, r.turns), (0, 0))

    def test_a_timeout_kills_the_session(self):
        import time
        script = fake_claude([_assistant({"type": "text", "text": "thinking"})], sleep=30)
        started = time.monotonic()
        with mock.patch("weld.worker.subprocess.run", wraps=subprocess.run) as run:
            r, seen = self.run_session(script, timeout=1)
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(r, Result(text="", cost_usd=0, turns=0, ok=False, error="timed out after 1s"))
        self.assertEqual(seen, ["thinking"])
        self.assertEqual(run.call_args.kwargs["timeout"], 1)
        gone = subprocess.run(["pgrep", "-f", str(script)], capture_output=True, text=True)
        self.assertEqual(gone.stdout.strip(), "", "the fake claude is still running")

    def test_a_missing_binary_fails_and_leaves_no_reader(self):
        before = {t.name for t in threading.enumerate()}
        r = Worker(binary="/no/such/claude").run(Path("."), "p", tools=[], max_turns=1, on_activity=lambda s: None)
        self.assertFalse(r.ok)
        self.assertEqual(r.error, "/no/such/claude not found on PATH")
        self.assertNotIn("worker-stdout", {t.name for t in threading.enumerate()} - before)
        self.assertFalse(any(t.name == "worker-stdout" and t.is_alive() for t in threading.enumerate()))


class CommandsAndDenialsTests(unittest.TestCase):
    """A session's Bash commands and the tool calls Claude Code blocked, captured from the stream."""

    def test_result_defaults_to_no_commands_and_no_denials(self):
        r = Result(text='', cost_usd=0, turns=0, ok=True)
        self.assertEqual((r.commands, r.denials), ([], []))
        r.commands.append({"id": "x", "command": "ls"})
        self.assertEqual(Result(text='', cost_usd=0, turns=0, ok=True).commands, [], "each Result has its own list")
        self.assertEqual(FakeWorker(["hi"]).run(Path("."), "p", tools=[], max_turns=1).commands, [])

    def test_bash_commands_reads_bash_tool_uses(self):
        from weld.worker import bash_commands
        self.assertEqual(bash_commands(_assistant({"type": "tool_use", "id": "toolu_1", "name": "Bash",
                                                   "input": {"command": "ls"}})),
                         [{"id": "toolu_1", "command": "ls"}])
        self.assertEqual(bash_commands(_assistant({"type": "text", "text": "hi"},
                                                  {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "x"}},
                                                  {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "y"}})),
                         [{"id": "a", "command": "x"}, {"id": "b", "command": "y"}])

    def test_bash_commands_ignores_other_lines_and_malformed_input(self):
        from weld.worker import bash_commands
        user = {"type": "user", "message": {"content": [{"type": "tool_use", "id": "u", "name": "Bash",
                                                          "input": {"command": "ls"}}]}}
        read = _assistant({"type": "tool_use", "id": "r", "name": "Read", "input": {"file_path": "a"}})
        for event in (user, read, None, "text", [], {}, {"type": "assistant"},
                      {"type": "assistant", "message": None}, {"type": "assistant", "message": {"content": "oops"}},
                      {"type": "assistant", "message": {"content": [None, 3]}},
                      _assistant({"type": "tool_use", "id": "n", "name": "Bash", "input": {"command": 3}}),
                      _assistant({"type": "tool_use", "id": "n", "name": "Bash", "input": "ls"}),
                      _assistant({"type": "tool_use", "name": "Bash", "input": {"command": "ls"}})):
            self.assertEqual(bash_commands(event), [], event)

    def test_permission_denials_reads_the_result_line(self):
        from weld.worker import permission_denials
        data = {"type": "result", "permission_denials": [{"tool_name": "Bash", "tool_use_id": "toolu_2",
                                                          "tool_input": {"command": "rm -rf x"}}]}
        self.assertEqual(permission_denials(data), [{"id": "toolu_2", "tool": "Bash", "input": {"command": "rm -rf x"}}])

    def test_permission_denials_tolerates_missing_and_malformed_parts(self):
        from weld.worker import permission_denials
        for data in ({"type": "result"}, {"permission_denials": None}, {"permission_denials": "x"},
                     {"permission_denials": {"a": 1}}, None, "text", [], {"permission_denials": [None, 3, "s"]}):
            self.assertEqual(permission_denials(data), [], data)
        self.assertEqual(permission_denials({"permission_denials": [None, {}, {"tool_name": "Write", "tool_input": "x"}]}),
                         [{"id": "", "tool": "", "input": {}}, {"id": "", "tool": "Write", "input": {}}])

    def test_worker_run_captures_commands_and_denials_with_or_without_a_callback(self):
        script = fake_claude([
            _assistant({"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "python3 -m unittest"}}),
            {"type": "result", "result": "done", "num_turns": 2,
             "permission_denials": [{"tool_name": "Bash", "tool_use_id": "toolu_1",
                                     "tool_input": {"command": "python3 -m unittest"}}]},
        ])
        seen: list[str] = []
        for cb in (None, seen.append):
            r = Worker(binary=str(script)).run(Path(tempfile.gettempdir()), "p", tools=["Read"], max_turns=2, on_activity=cb)
            self.assertTrue(r.ok)
            self.assertEqual(r.commands, [{"id": "toolu_1", "command": "python3 -m unittest"}])
            self.assertEqual(r.denials[0]["id"], "toolu_1")
            self.assertEqual(r.denials[0]["tool"], "Bash")
        self.assertEqual(seen, ["Bash python3 -m unittest"])

    def test_timeout_and_missing_binary_give_no_commands_or_denials(self):
        r = Worker(binary="/no/such/claude").run(Path("."), "p", tools=[], max_turns=1)
        self.assertEqual((r.commands, r.denials), ([], []))
        script = fake_claude([_assistant({"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "ls"}})],
                             sleep=30)
        r = Worker(binary=str(script)).run(Path(tempfile.gettempdir()), "p", tools=[], max_turns=1, timeout=1)
        self.assertFalse(r.ok)
        self.assertEqual((r.commands, r.denials), ([], []))


class DeniedEventTests(unittest.TestCase):
    """Every tool call Claude Code blocked is an `agent.denied` event and a line in the report."""

    @staticmethod
    def denied(answer, tool: str, tool_use_id: str, tool_input: dict):
        """A FakeWorker answer: run `answer` like FakeWorker would, then hand back a Result with one denial."""
        def go(cwd: Path, prompt: str) -> Result:
            text = answer(cwd, prompt) if callable(answer) else answer
            return Result(text=json.dumps(text) if isinstance(text, dict) else str(text), cost_usd=0.01, turns=1, ok=True,
                          denials=[{"id": tool_use_id, "tool": tool, "input": tool_input}])
        return go

    def run_factory(self, answers: list):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None)
        return f, f.resume(f.start("Add subtract"))

    def test_each_denial_is_logged_with_its_role_and_target(self):
        f, s = self.run_factory([PLAN, APPROVE, self.denied(builder(), "Bash", "toolu_b", {"command": "rm -rf x"}),
                                 self.denied(PASS, "Bash", "toolu_e", {"command": "curl example.com"})])
        self.assertEqual(s.phase, "merged")
        events = f.store.events(s.id)
        denied = [e for e in events if e["event"] == "agent.denied"]
        self.assertEqual(len(denied), 2)
        self.assertEqual([(e["role"], e["tool"], e["tool_use_id"], e["target"], e["try"]) for e in denied],
                         [("builder", "Bash", "toolu_b", "rm -rf x", 1), ("evaluator", "Bash", "toolu_e", "curl example.com", 1)])
        done = {e["role"]: e["denials"] for e in events if e["event"] == "agent.done"}
        self.assertEqual(done, {"planner": 0, "reviewer": 0, "builder": 1, "evaluator": 1})
        lines = report(f.store, s).splitlines()
        i = lines.index("## Blocked tool calls")
        section = lines[i:]
        b, e = section.index("### builder"), section.index("### evaluator")
        self.assertLess(b, e)
        self.assertEqual([l for l in section[b:e] if l.startswith("- ")], ["- Bash: rm -rf x"])
        self.assertEqual([l for l in section[e:] if l.startswith("- ")], ["- Bash: curl example.com"])
        self.assertNotIn("None: no tool call was blocked.", section)

    def test_a_run_with_no_denials_says_so_in_the_report(self):
        f, s = self.run_factory([PLAN, APPROVE, builder(), PASS])
        self.assertEqual([e for e in f.store.events(s.id) if e["event"] == "agent.denied"], [])
        lines = report(f.store, s).splitlines()
        i = lines.index("## Blocked tool calls")
        self.assertIn("None: no tool call was blocked.", lines[i:])
        self.assertFalse([l for l in lines[i:] if l.startswith("### ")])

    def test_the_target_is_command_then_file_path_then_path_cut_to_200(self):
        from weld.run import denial_target
        self.assertEqual(denial_target({"command": "ls", "file_path": "a"}), "ls")
        self.assertEqual(denial_target({"file_path": "a.py", "path": "b"}), "a.py")
        self.assertEqual(denial_target({"path": "dir"}), "dir")
        self.assertEqual(denial_target({"command": "x" * 300}), "x" * 200)
        for bad in ({}, {"url": "u"}, None, "rm", []):
            self.assertEqual(denial_target(bad), "")

    def test_a_write_denial_shows_its_file_path(self):
        f, s = self.run_factory([PLAN, APPROVE, self.denied(builder(), "Write", "toolu_w", {"file_path": "BACKLOG.md", "content": "x"}), PASS])
        self.assertEqual([(e["tool"], e["target"]) for e in f.store.events(s.id) if e["event"] == "agent.denied"],
                         [("Write", "BACKLOG.md")])
        self.assertIn("- Write: BACKLOG.md", report(f.store, s).splitlines())

    def test_readme_documents_the_event_and_the_section(self):
        readme = " ".join((Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text().split())
        for word in ("agent.denied", "tool_use_id", "`target`", "Blocked tool calls", "None: no tool call was blocked."):
            self.assertIn(word, readme)


class AgentActivityTests(unittest.TestCase):
    def test_factory_agent_logs_each_activity(self):
        root = make_repo()

        class Streaming(FakeWorker):
            def run(self, cwd, prompt, *, tools, max_turns, **kw):
                kw["on_activity"]("Read app.py")
                kw["on_activity"]("Bash ls")
                return super().run(cwd, prompt, tools=tools, max_turns=max_turns, **kw)
        f = Factory(Project.load(root), Streaming(["done"]), Gates(), say=lambda *_: None)
        state = f.store.new_run(f.p.name, "brief")
        r = f.agent(state, "builder", root, "p", tools=[])
        self.assertTrue(r.ok)
        got = [e for e in f.store.events(state.id) if e["event"] == "agent.activity"]
        self.assertEqual([(e["role"], e["what"], e["try"]) for e in got], [("builder", "Read app.py", 1), ("builder", "Bash ls", 1)])

    def test_activity_sits_between_start_and_done(self):
        class StubWorker:      # not FakeWorker: that one ignores on_activity on purpose
            def run(self, cwd, prompt, **kw):
                kw["on_activity"]("Read a.py")
                kw["on_activity"]("Bash ls")
                return Result("ok", 0.0, 1, True)
        root = make_repo()
        f = Factory(Project.load(root), StubWorker(), Gates(), say=lambda *_: None)
        state = f.store.new_run(f.p.name, "b")
        f.agent(state, "builder", root, "p", ["Read"])
        events = [e for e in f.store.events(state.id) if e["event"].startswith("agent.")]
        self.assertEqual([e["event"] for e in events], ["agent.start", "agent.activity", "agent.activity", "agent.done"])
        first, second = events[1], events[2]
        self.assertEqual((first["what"], first["role"], first["try"]), ("Read a.py", "builder", 1))
        self.assertEqual((second["what"], second["role"], second["try"]), ("Bash ls", "builder", 1))
        self.assertEqual(set(first) - {"t", "run"}, {"event", "role", "what", "try"}, "only the short line is logged")

    def test_activity_tracks_the_try_number_across_retries(self):
        class Flaky:
            def __init__(self):
                self.calls = 0

            def run(self, cwd, prompt, **kw):
                self.calls += 1
                kw["on_activity"](f"Read try{self.calls}.py")
                return transient() if self.calls == 1 else Result("ok", 0.0, 1, True)
        root = make_repo()
        f = Factory(Project.load(root), Flaky(), Gates(), say=lambda *_: None, sleep=lambda s: None)
        state = f.store.new_run(f.p.name, "b")
        f.agent(state, "builder", root, "p", ["Read"])
        got = [(e["what"], e["try"]) for e in f.store.events(state.id) if e["event"] == "agent.activity"]
        self.assertEqual(got, [("Read try1.py", 1), ("Read try2.py", 2)])

    def test_end_to_end_logs_steps_and_never_tool_output(self):
        root = make_repo()
        script = fake_claude([
            _assistant({"type": "tool_use", "name": "Read", "input": {"file_path": "notes.txt"}}),
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "SECRET-CONTENTS-123"}]}},
            _assistant({"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}),
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "OUTPUT-TEXT-456"}]}},
            {"type": "result", "result": "done", "total_cost_usd": 0.0, "num_turns": 2, "session_id": "s"},
        ])
        f = Factory(Project.load(root), Worker(binary=str(script), clock=ticking(1.0)), Gates(), say=lambda *_: None)
        state = f.store.new_run(f.p.name, "b")
        r = f.agent(state, "builder", root, "p", ["Read", "Bash"])
        self.assertTrue(r.ok, r.error)
        raw = (f.store.dir(state.id) / "events.jsonl").read_text()
        got = [e["what"] for e in map(json.loads, raw.splitlines()) if e["event"] == "agent.activity"]
        self.assertEqual(got, ["Read notes.txt", "Bash ls"])
        self.assertNotIn("SECRET-CONTENTS-123", raw)
        self.assertNotIn("OUTPUT-TEXT-456", raw)


class ActivityInWatchTests(unittest.TestCase):
    """watch.py is left alone: activity events fall back to generic feed text and do not end the running agent."""

    def test_event_text_does_not_raise(self):
        text = watch.event_text({"event": "agent.activity", "role": "builder", "what": "Read a.py"})
        self.assertIsInstance(text, str)
        self.assertTrue(text)

    def test_builder_still_running_with_activity_after_start(self):
        root = Path(tempfile.mkdtemp())
        store = Store(root)
        s = store.new_run("t", "brief")
        s.phase = "building"
        s.features = [Feature(id="f1", title="x", acceptance=[], status="building", attempts=1)]
        store.save(s)
        write_events(store, s, [{"event": "agent.start", "role": "builder", "try": 1},
                                {"event": "agent.activity", "role": "builder", "what": "Read a.py", "try": 1}])
        run = snapshot(root, now=s.created + 5)["runs"][0]
        self.assertEqual(run["active"]["role"], "builder")
        self.assertEqual(watch._running_role(store.events(s.id)), "builder")
        write_events(store, s, [{"event": "agent.start", "role": "builder", "try": 1},
                                {"event": "agent.activity", "role": "builder", "what": "Read a.py", "try": 1},
                                {"event": "agent.done", "role": "builder", "ok": True, "try": 1}])
        self.assertIsNone(snapshot(root, now=s.created + 5)["runs"][0]["active"])


class StatusActivityTests(unittest.TestCase):
    """`weld status` prints what a run in progress is doing now, indented under the run's own line."""

    def run_with(self, phase: str, note: str, events: list[tuple[str, dict]]) -> tuple[Path, RunState]:
        root = Path(tempfile.mkdtemp())
        store = Store(root)
        s = store.new_run("t", "brief")
        s.phase, s.note = phase, note
        store.save(s)
        for event, data in events:
            store.log(s, event, **data)
        return root, s

    def status(self, root: Path) -> list[str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["status", str(root)]), 0)
        return out.getvalue().splitlines()

    def after_run_line(self, lines: list[str], s: RunState) -> list[str]:
        """The lines between the run's own line and the next run or the total."""
        i = next(i for i, l in enumerate(lines) if l.startswith(s.id))
        rest = []
        for l in lines[i + 1:]:
            if not l.startswith("    "):
                break
            rest.append(l)
        return rest

    def test_builder_activity_is_printed_under_the_run(self):
        root, s = self.run_with("building", "", [("agent.start", {"role": "builder"}),
                                                 ("agent.activity", {"role": "builder", "what": "Edit weld/watch.py"})])
        lines = self.status(root)
        self.assertIn("    builder: editing weld/watch.py", lines)
        self.assertEqual(self.after_run_line(lines, s), ["    builder: editing weld/watch.py"])
        run_line = next(l for l in lines if l.startswith(s.id))
        self.assertIn("building", run_line)
        self.assertNotIn("editing", run_line)

    def test_step_shows_running_tests_with_a_duration(self):
        root, s = self.run_with("building", "", [("step.start", {"name": "test command"})])
        lines = self.status(root)
        self.assertTrue(any(re.fullmatch(r"    factory: running tests, \S+", l) for l in lines), lines)
        self.assertIn("    factory: running tests, ", "\n".join(lines))

    def test_paused_run_prints_no_activity(self):
        root, s = self.run_with("building", "paused: budget reached",
                                [("agent.start", {"role": "builder"}),
                                 ("agent.activity", {"role": "builder", "what": "Edit weld/watch.py"})])
        lines = self.status(root)
        self.assertEqual(self.after_run_line(lines, s), [])
        self.assertNotIn("builder: ", "\n".join(lines))
        self.assertIn("paused: budget reached", "\n".join(lines))

    def test_merged_run_prints_no_activity(self):
        root, s = self.run_with("merged", "", [("agent.start", {"role": "builder"}),
                                               ("agent.activity", {"role": "builder", "what": "Edit weld/watch.py"})])
        lines = self.status(root)
        self.assertEqual(self.after_run_line(lines, s), [])
        self.assertNotIn("builder: ", "\n".join(lines))


SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "screenshot.py"
ALL_PHASES = {"planning", "awaiting-spec", "building", "awaiting-merge", "merged", "failed", "stopped"}
STUB_CHROME = """#!{python}
import json, os, sys, urllib.parse, urllib.request
argv = sys.argv[1:]
u = urllib.parse.urlsplit(argv[-1])
if "--dump-dom" in argv:
    os.makedirs(os.path.join(os.environ["STUB_RECORD"], "dom"), exist_ok=True)
    with open(os.path.join(os.environ["STUB_RECORD"], "dom", "argv.json"), "w") as f:
        json.dump(argv, f)
    with open(os.path.join(os.environ["STUB_RECORD"], "dom", "dumps.jsonl"), "a") as f:
        f.write(json.dumps(argv) + "\\n")
    phone = os.environ.get("STUB_PHONE_ATTRS", "") if "--window-size=390,844" in argv else ""
    if os.environ.get("STUB_DOM") == "blank":   # the page as served, before any script ran: nothing drawn
        print(urllib.request.urlopen(argv[-1], timeout=5).read().decode())
    else:
        print('<html lang="en" class="still"' + phone + '><body><span id="conn" class="">live</span>'
              '<svg id="line"><g id="items"><g class="item" data-item="r1"></g></g></svg>'
              '<div id="ship-list"><details class="ship" data-run="r1"></details></div>'
              '<footer id="foot">weld watch</footer></body></html>')
    sys.exit(0)
path = next(a.split("=", 1)[1] for a in argv if a.startswith("--screenshot="))
api = json.loads(urllib.request.urlopen(f"{{u.scheme}}://{{u.hostname}}:{{u.port}}/api/runs", timeout=5).read())
with open(path, "wb") as f:
    f.write(b"\\x89PNG\\r\\n\\x1a\\n" + b"stub")
with open(os.path.join(os.environ["STUB_RECORD"], os.path.basename(path) + ".json"), "w") as f:
    json.dump({{"argv": argv, "api": api}}, f)
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
"""


class ScreenshotScriptTests(unittest.TestCase):
    """scripts/screenshot.py, only ever with a stub Chrome or WELD_CHROME=none: tests never start a real browser."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="factory-shots-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.out, self.record, self.scratch = self.tmp / "out", self.tmp / "record", self.tmp / "scratch"
        self.record.mkdir()
        self.scratch.mkdir()

    def script(self, *args: str, chrome: str = "none", **env: str) -> subprocess.CompletedProcess:
        full = {**os.environ, "WELD_CHROME": chrome, "STUB_RECORD": str(self.record),
                "TMPDIR": str(self.scratch), **env}
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.tmp, env=full,
                              capture_output=True, text=True, timeout=300)   # each shot settles ~1.5s; a busy parallel run needs room

    def stub(self) -> Path:
        path = self.tmp / "stub-chrome"
        path.write_text(STUB_CHROME.format(python=sys.executable))
        path.chmod(0o755)
        return path

    def load(self):
        spec = importlib.util.spec_from_file_location("screenshot_script", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_no_argument_prints_usage_and_exits_2(self):
        r = self.script()
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage: python3 scripts/screenshot.py OUT_DIR", r.stderr + r.stdout)

    def test_imports_only_the_stdlib_and_factory(self):
        import ast
        tree = ast.parse(SCRIPT.read_text())
        names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        names -= {"__future__", "weld"}
        self.assertEqual(names - set(sys.stdlib_module_names), set())

    def test_without_chrome_it_skips_and_writes_nothing(self):
        r = self.script(str(self.out), chrome="none")
        self.assertEqual(r.returncode, 0, r.stderr)
        line = r.stdout.strip().splitlines()[0]
        self.assertTrue(line.startswith("skipped: no Chrome found"), line)
        self.assertIn("install Chrome", line)
        self.assertIn("WELD_CHROME", line)
        self.assertEqual(list(self.out.glob("*.png")), [])

    def test_fixture_has_every_phase_and_a_paused_run(self):
        root = self.tmp / "fixture"
        self.load().make_fixture(root)
        snap = snapshot(root)
        self.assertEqual({r["phase"] for r in snap["runs"]}, ALL_PHASES)
        self.assertTrue(any(r["phase"] == "building" and r["note"].startswith("paused:") for r in snap["runs"]))
        self.assertTrue(any(f["issues"] for r in snap["runs"] for f in r["features"]))
        # Replaces "every run is Today": the runs still in play all sit under Today; history spreads over 14 days.
        self.assertTrue(all(r["day_label"] == "Today" for r in snap["runs"] if r["phase"] != "merged"))
        days = {int((snap["generated"] - r["created"]) // 86400) for r in snap["runs"] if r["phase"] == "merged"}
        self.assertIn(0, days)
        self.assertTrue(any(1 <= d < 7 for d in days) and any(7 <= d < 14 for d in days), days)
        self.assertTrue(max(days) < 14, days)
        stalled = [r for r in snap["runs"] if r["phase"] == "building" and not r["note"]
                   and snap["generated"] - (r["activity_t"] or 0) > STALL_SECONDS]
        self.assertTrue(stalled, "a building run with no activity for longer than STALL_SECONDS")
        live = [r for r in snap["runs"] if r["phase"] == "building" and r["activity"].startswith("builder:")]
        self.assertTrue(live, "a building run with a builder at work")
        self.assertTrue(any(r["phase"] == "planning" and r["station"] == "plan" for r in snap["runs"]))

    def test_fixture_fills_every_section_of_the_dashboard(self):
        root = self.tmp / "fixture"
        self.load().make_fixture(root)
        snap = snapshot(root)
        merged = [r for r in snap["runs"] if r["phase"] == "merged"]
        self.assertGreaterEqual(len(merged), 7)
        self.assertEqual(len(snap["shipped"]), 5)
        self.assertTrue(snap["shipped_more"], "older merged runs for `show all`")
        self.assertEqual(len(snap["next_up"]["items"]), 5)
        self.assertGreaterEqual(snap["next_up"]["remaining"], 8)
        self.assertGreaterEqual(len(open_items(root / "BACKLOG.md")), 8)
        kinds = {a["kind"] for a in snap["attention"]}
        self.assertTrue({"failed", "waiting"} <= kinds, snap["attention"])
        self.assertTrue(snap["overall"])
        self.assertTrue(all(f["comparison"] != "no earlier week to compare" for f in snap["overall"]), snap["overall"])
        self.assertEqual(snap["status"]["state"], "running", snap["status"])
        self.assertIsNotNone(snap["now"])
        phases = [r["phase"] for r in snap["runs"]]
        self.assertIn("failed", phases)
        self.assertIn("awaiting-spec", phases)

    def test_shots_list_every_capture_and_the_usage_names_them(self):
        mod = self.load()
        self.assertEqual(set(mod.SHOTS), {"desktop-light.png", "desktop-dark.png", "phone-light.png",
                                          "phone-dark.png", "first-screen-light.png", "first-screen-dark.png",
                                          "full-page-light.png"})
        self.assertEqual(len(mod.SHOTS), len(set(mod.SHOTS)))
        for name in mod.SHOTS:
            self.assertIn(name, mod.USAGE)

    def test_stub_chrome_gets_every_shot_of_a_live_server(self):
        # Replaces the four-shot version: desktop and phone remain, the first screen and full page are added.
        r = self.script(str(self.out), chrome=str(self.stub()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        names = {"desktop-light.png", "desktop-dark.png", "phone-light.png", "phone-dark.png",
                 "first-screen-light.png", "first-screen-dark.png", "full-page-light.png"}
        # f3: close-ups of the Spend tile (phone and desktop) and the Memory tab, in light and dark
        names |= {f"{b}-{t}.png" for b in ("spend-phone", "spend-desktop", "memory-desktop") for t in ("light", "dark")}
        self.assertEqual({p.name for p in self.out.iterdir()}, names)
        for name in names:
            self.assertIn(str(self.out / name), r.stdout)
        for p in self.out.iterdir():
            self.assertTrue(p.read_bytes().startswith(b"\x89PNG"))
        records = {p.name: json.loads(p.read_text()) for p in self.record.glob("*.json")}
        self.assertEqual(set(records), {n + ".json" for n in names})
        sizes = {"desktop": "--window-size=1440,1000", "phone": "--window-size=390,844",
                 "first-screen": "--window-size=1280,800", "full-page": "--window-size=1280,2000",
                 "spend-phone": "--window-size=390,420", "spend-desktop": "--window-size=1280,360",
                 "memory-desktop": "--window-size=1280,800"}
        invoked = {a for rec in records.values() for a in rec["argv"] if a.startswith("--window-size=")}
        self.assertIn("--window-size=1280,800", invoked)
        self.assertIn("--window-size=1280,2000", invoked)
        ports = set()
        for name, rec in records.items():
            argv = rec["argv"]
            size = sizes[name.rsplit("-", 1)[0]]
            self.assertIn(size, argv)
            self.assertEqual("--force-dark-mode" in argv, "-dark" in name, argv)
            self.assertTrue(any(a.startswith("--headless") for a in argv), argv)
            self.assertTrue(argv[-1].startswith("http://127.0.0.1:"), argv)
            self.assertEqual({run["phase"] for run in rec["api"]["runs"]}, ALL_PHASES)
            ports.add(int(re.search(r":(\d+)/", argv[-1]).group(1)))
        self.assertEqual(len(ports), 1)
        conn = http.client.HTTPConnection("127.0.0.1", ports.pop(), timeout=2)
        with self.assertRaises(OSError):          # the watch server was terminated
            conn.request("GET", "/api/runs")
            conn.getresponse()
        conn.close()
        self.assertEqual(list(self.scratch.iterdir()), [], "the fixture directory is removed")

    def test_pictures_are_taken_in_still_mode_after_a_dom_check(self):
        # Every earlier picture was a bare masthead: the staged fade-in was caught at opacity 0 in virtual time.
        r = self.script(str(self.out), chrome=str(self.stub()))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        dump = json.loads((self.record / "dom" / "argv.json").read_text())
        self.assertIn("--window-size=1440,1000", dump)
        self.assertTrue(dump[-1].endswith("/?still"), dump)
        for rec in self.record.glob("*.json"):
            url = json.loads(rec.read_text())["argv"][-1]
            focus = rec.name.startswith(("spend-", "memory-"))     # f3 close-ups add &focus=spend|memory
            self.assertTrue(url.endswith("&focus=" + rec.name.split("-")[0]) if focus else url.endswith("/?still"), rec.name)

    def test_a_page_that_drew_nothing_stops_before_any_picture(self):
        r = self.script(str(self.out), chrome=str(self.stub()), STUB_DOM="blank")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("the dashboard did not render the fixture", r.stderr)
        self.assertIn("#shipped has no shipped rows", r.stderr)          # replaced for f5: was "#runs has no run rows"
        self.assertIn("`pre`", r.stderr)
        self.assertEqual(list(self.out.glob("*.png")), [])
        self.assertEqual(list(self.scratch.iterdir()), [], "the fixture directory is removed")

    def test_width_problems_reads_the_overflow_the_page_wrote(self):
        mod = self.load()
        self.assertEqual(mod.width_problems('<html lang="en" class="still" data-vw="390" data-overflow="0">', 390), [])
        self.assertEqual(mod.width_problems('<html lang="en" class="still">', 390), [])   # nothing reported
        self.assertEqual(mod.width_problems("", 390), [])
        wide = mod.width_problems('<html class="still" data-vw="390" data-overflow="112"><body>', 390)
        self.assertEqual(len(wide), 1)
        self.assertIn("112px wider than its 390px width", wide[0])
        self.assertIn("scrollWidth > clientWidth", wide[0])
        # the attributes are read from <html> only, not from anywhere in the page (the JS names them too)
        self.assertEqual(mod.width_problems('<html class="still"><p data-overflow="40">', 390), [])

    def test_a_phone_layout_wider_than_the_screen_stops_before_any_picture(self):
        r = self.script(str(self.out), chrome=str(self.stub()),
                        STUB_PHONE_ATTRS=' data-vw="390" data-overflow="57"')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("57px wider than its 390px width", r.stderr)
        self.assertIn("390px wide window", r.stderr)
        self.assertEqual(list(self.out.glob("*.png")), [])
        self.assertEqual(list(self.scratch.iterdir()), [], "the fixture directory is removed")

    def test_the_phone_width_is_checked_with_a_dom_dump_at_390px(self):
        r = self.script(str(self.out), chrome=str(self.stub()), STUB_PHONE_ATTRS=' data-vw="390" data-overflow="0"')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        dumps = [json.loads(x) for x in (self.record / "dom" / "dumps.jsonl").read_text().splitlines()]
        self.assertIn("--window-size=390,844", dumps[0])
        self.assertTrue(dumps[0][-1].endswith("/?still"), dumps[0])
        self.assertIn("--window-size=1440,1000", dumps[-1])
        phone = json.loads((self.record / "phone-dark.png.json").read_text())["argv"]
        self.assertTrue(phone[-1].endswith("/?still"), phone)

    def test_a_window_wider_than_asked_lays_the_phone_page_out_at_390px(self):
        # headless Chrome may keep a wider window than --window-size=390: the page then narrows itself (?w=390)
        r = self.script(str(self.out), chrome=str(self.stub()), STUB_PHONE_ATTRS=' data-vw="500" data-overflow="0"')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        dumps = [json.loads(x) for x in (self.record / "dom" / "dumps.jsonl").read_text().splitlines()]
        self.assertTrue(dumps[1][-1].endswith("/?still&w=390"), dumps)
        for name in ("phone-light.png.json", "phone-dark.png.json"):
            self.assertTrue(json.loads((self.record / name).read_text())["argv"][-1].endswith("/?still&w=390"))
        self.assertTrue(json.loads((self.record / "desktop-dark.png.json").read_text())["argv"][-1].endswith("/?still"))
        self.assertIn("var stillWidth = still && /(^|[?&])w=(\\d{3,4})(&|$)/", PAGE)
        self.assertIn("document.documentElement.style.maxWidth = stillWidth[2] + 'px'", PAGE)

    def test_still_mode_writes_the_page_width_and_its_overflow(self):
        js = PAGE[PAGE.index("<script>"):]
        self.assertIn("if (still) measureWidth();", js[js.index("function draw(data)"):])
        body = js[js.index("function measureWidth()"):js.index("var poll;")]
        self.assertIn("root.scrollWidth - root.clientWidth, body.scrollWidth - body.clientWidth", body)
        self.assertIn("root.setAttribute('data-overflow'", body)
        self.assertIn("root.setAttribute('data-vw'", body)

    def test_render_problems_reads_a_dom_dump(self):
        mod = self.load()
        # replaced for f5: the check looked for run cards in #runs; it now looks for shipped rows and the #foot line
        served = mod.render_problems(PAGE)                  # the page as served has drawn nothing yet
        self.assertIn("#shipped has no shipped rows", served)
        self.assertIn("the factory line has no work items", served)
        self.assertEqual(mod.render_problems(""), ["the dump has no <html> element"])
        drawn = ('<html lang="en" class="still"><span id="conn" class="">live</span>'
                 '<g id="items"><g data-item="a"></g></g><div id="ship-list"><details data-run="a"></details></div>'
                 '<footer id="foot">end</footer></html>')
        self.assertEqual(mod.render_problems(drawn), [])
        self.assertIn("#shipped has no shipped rows", mod.render_problems(drawn.replace('data-run="a"', "")))
        self.assertTrue(any("#foot" in x for x in mod.render_problems(drawn.replace('id="foot"', ""))))
        self.assertIn("the factory line has no work items", mod.render_problems(drawn.replace('data-item="a"', "")))
        self.assertTrue(mod.render_problems(drawn.replace('class="still"', 'class="pre still"')))
        self.assertTrue(mod.render_problems(drawn.replace(">live<", ">connection lost<")))

    def test_page_still_mode_turns_off_the_stage_in_and_every_animation(self):
        self.assertIn(".still *,.still *::before,.still *::after{animation:none!important;transition:none!important}",
                      PAGE)
        self.assertIn("var reduceMotion = still || motionQuery.matches;", PAGE)
        self.assertIn("if (still) reduceMotion = true;", PAGE)       # a theme change cannot turn motion back on
        boot = PAGE[PAGE.index("function boot()"):]
        self.assertLess(boot.index("if (still) return;"), boot.index("root.classList.add('boot')"))
        self.assertLess(boot.index("root.classList.remove('pre')"), boot.index("if (still) return;"))

    def test_chrome_failing_exits_1_and_names_the_command(self):
        stub = self.stub()
        r = self.script(str(self.out), chrome=str(stub), STUB_EXIT="3")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Chrome exited 3", r.stderr)
        self.assertIn(str(stub), r.stderr)
        self.assertIn("check that", r.stderr)
        self.assertEqual(list(self.scratch.iterdir()), [], "the fixture directory is removed")


SHOT_PNGS = """import os, sys, pathlib
out = pathlib.Path(sys.argv[1])
(out / "a.png").write_bytes(b"\\x89PNG\\r\\n\\x1a\\nA")
(out / "b.png").write_bytes(b"\\x89PNG\\r\\n\\x1a\\nB")
(out / "cwd.txt").write_text(os.getcwd())
print("took 2 pictures")
"""
SHOT_FAILS = "import sys\nprint('chrome crashed: no display')\nsys.exit(3)\n"
SHOT_NONE = "print('skipped: no Chrome found (install Chrome or Chromium, or set WELD_CHROME to its path)')\n"


class ScreenshotStepTests(unittest.TestCase):
    """The screenshot step, with a tiny committed script in a temp project: never this repo's command, never a real Chrome."""

    def project(self, script: str) -> Path:
        root = make_repo()
        (root / "shot.py").write_text(script)
        toml = root / "weld.toml"
        toml.write_text(toml.read_text().replace("[agents]", "screenshot = 'python3 shot.py'\n[agents]"))
        subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
        subprocess.run(GIT + ["commit", "-q", "-m", "screenshot command"], cwd=root, check=True)
        return root

    def factory(self, root: Path, answers: list) -> Factory:
        return Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None)

    def test_pictures_are_kept_and_handed_to_the_evaluator(self):
        root = self.project(SHOT_PNGS)
        f = self.factory(root, [VISUAL_PLAN, APPROVE, builder(), PASS_RUBRIC])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        shots = (root / ".weld" / "runs" / s.id / "f1-attempt1-shots").resolve()
        a, b = shots / "a.png", shots / "b.png"
        self.assertTrue(a.exists() and b.exists())
        self.assertEqual((shots / "cwd.txt").read_text(), str(Path(s.worktree).resolve()), "the command runs in the worktree")
        log = root / ".weld" / "runs" / s.id / "f1-attempt1-screenshot.log"
        self.assertIn("took 2 pictures", log.read_text())

        call = f.worker.calls[3]
        prompt = call["prompt"]
        self.assertIn(str(a), prompt)
        self.assertIn(str(b), prompt)
        self.assertLess(prompt.index(str(a)), prompt.index(str(b)))
        for words in ("with the Read tool", "visual acceptance criteria", "name in your summary what you saw in each picture",
                      "worktree's own code", "which the builder may have changed"):
            self.assertIn(words, prompt)
        rule = f"Read(/{shots}/**)"
        self.assertTrue(rule.startswith("Read(//"))
        self.assertIn(rule, call["tools"])
        self.assertEqual(call["tools"][:-1], roles.evaluator_tools(Project.load(root), worktree=Path(s.worktree)), "the usual tools are all still there")

        events = f.store.events(s.id)
        names = [(e["event"], e.get("name") or e.get("role")) for e in events if e["event"] in ("step.start", "step.done", "agent.start")]
        i_test = names.index(("step.done", "test command"))
        i_start = names.index(("step.start", "screenshot command"))
        i_done = names.index(("step.done", "screenshot command"))
        i_eval = names.index(("agent.start", "evaluator"))
        self.assertLess(i_test, i_start)
        self.assertLess(i_start, i_done)
        self.assertLess(i_done, i_eval)
        for e in events:
            if e.get("name") == "screenshot command":
                self.assertEqual(e["feature"], "f1")
                self.assertTrue(e["cmd"].startswith("python3 shot.py "))
                self.assertTrue(e["cmd"].endswith(shlex.quote(str(shots))), e["cmd"])
        done = next(e for e in events if e["event"] == "step.done" and e.get("name") == "screenshot command")
        self.assertEqual((done["code"], done["outcome"]), (0, "ok"))

    def test_a_failing_screenshot_command_fails_the_attempt_without_an_evaluator(self):
        root = self.project(SHOT_FAILS)
        f = self.factory(root, [VISUAL_PLAN, APPROVE, builder(), builder()])
        s = f.resume(f.start("Add subtract"))
        feat = s.features[0]
        self.assertEqual(feat.status, "failed")
        self.assertEqual(feat.attempts, 2, "each failure counts against max_attempts")
        roles_seen = [e["role"] for e in f.store.events(s.id) if e["event"] == "agent.start"]
        self.assertNotIn("evaluator", roles_seen)
        v = feat.verdicts[0]
        self.assertEqual((v["pass"], v["score"], v["summary"]), (False, 0, "screenshot command failed"))
        issue = v["issues"][0]
        for words in ("`python3 shot.py`", "exits 3", "chrome crashed: no display", "worktree's own code"):
            self.assertIn(words, issue)
        self.assertIn("chrome crashed", f.worker.calls[3]["prompt"], "the next builder is told why")

    def test_no_pictures_still_reaches_the_evaluator_who_is_told_so(self):
        root = self.project(SHOT_NONE)
        f = self.factory(root, [VISUAL_PLAN, APPROVE, builder(), PASS_RUBRIC])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        call = f.worker.calls[3]
        for words in ("no pictures were taken", "skipped: no Chrome found", "from the code", "could not see the page"):
            self.assertIn(words, call["prompt"])
        self.assertFalse(any(t.startswith("Read(//") for t in call["tools"]), call["tools"])

    def test_failing_tests_end_the_attempt_before_any_screenshot(self):
        root = self.project(SHOT_PNGS)
        broken = builder("def subtract(a, b):\n    return a + b\n\ndef add(a, b):\n    return 0\n")
        f = self.factory(root, [VISUAL_PLAN, APPROVE, broken, broken])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.features[0].status, "failed")
        self.assertFalse([e for e in f.store.events(s.id) if e.get("name") == "screenshot command"])
        self.assertFalse((root / ".weld" / "runs" / s.id / "f1-attempt1-shots").exists())

    def test_stale_pictures_of_an_interrupted_try_are_removed(self):
        root = self.project(SHOT_PNGS)
        build = builder()

        def builder_leaving_a_stale_picture(cwd: Path, prompt: str):
            shots = root / ".weld" / "runs" / cwd.name / "f1-attempt1-shots"
            shots.mkdir(parents=True)
            (shots / "stale.png").write_bytes(b"\x89PNG old")
            return build(cwd, prompt)

        f = self.factory(root, [VISUAL_PLAN, APPROVE, builder_leaving_a_stale_picture, PASS_RUBRIC])
        s = f.resume(f.start("Add subtract"))
        shots = root / ".weld" / "runs" / s.id / "f1-attempt1-shots"
        self.assertEqual(sorted(p.name for p in shots.glob("*.png")), ["a.png", "b.png"])
        self.assertNotIn("stale.png", f.worker.calls[3]["prompt"])

    def test_a_project_without_screenshot_is_unchanged(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        call = f.worker.calls[3]
        self.assertNotIn("screenshot", call["prompt"].lower())
        self.assertNotIn("picture", call["prompt"].lower())
        self.assertEqual(call["tools"], roles.evaluator_tools(Project.load(root), worktree=Path(s.worktree)))
        self.assertFalse(any(t.startswith("Read(//") for t in call["tools"]))
        self.assertFalse([e for e in f.store.events(s.id) if e.get("name") == "screenshot command"])
        self.assertFalse(list((root / ".weld" / "runs" / s.id).glob("*shots*")))
        self.assertFalse(list((root / ".weld" / "runs" / s.id).glob("*screenshot*")))


class ScreenshotsTextTests(unittest.TestCase):
    def test_signature_has_exactly_paths_and_output(self):
        # f4 adds one keyword, `visual`, defaulting to off so that f3's two-argument calls are unchanged.
        params = inspect.signature(roles.screenshots_text).parameters
        self.assertEqual(list(params), ["paths", "output", "visual"])
        self.assertIs(params["visual"].default, False)

    def test_with_pictures(self):
        paths = [Path("/tmp/x/f1-attempt1-shots/desktop-dark.png"), Path("/tmp/x/f1-attempt1-shots/phone-light.png")]
        text = roles.screenshots_text(paths, "ignored output")
        for p in paths:
            self.assertIn(f"- {p}", text)
        for words in ("Read tool", "visual acceptance criteria", "scenarios", "what you saw in each picture",
                      "worktree's own code", "scripts/screenshot.py", "builder may have changed", "is a finding"):
            self.assertIn(words, text)
        self.assertNotIn("ignored output", text)

    def test_without_pictures(self):
        text = roles.screenshots_text([], "x" * 600 + "the tail end")
        self.assertIn("no pictures were taken", text)
        self.assertIn("x" * 488 + "the tail end", text)
        self.assertNotIn("x" * 489, text, "only the last 500 characters are quoted")
        self.assertIn("from the code", text)
        self.assertIn("could not see the page", text)
        self.assertIn("(no output)", roles.screenshots_text([], ""))

    def test_readme_says_when_and_where(self):
        readme = " ".join((Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text().split())
        self.assertIn("## The judge can see", readme)
        section = readme.split("## The judge can see", 1)[1].split(" ## ", 1)[0]
        for words in ("after the test command", "scenario checks", "before the evaluator", "in the run's worktree",
                      "output directory", ".weld/runs/<id>/<feature>-attempt<N>-shots/", "-screenshot.log",
                      "Read", "no evaluator session", "builder's doing", "worktree's own code"):
            self.assertIn(words, section)

    def test_evaluator_tools_rule(self):
        p = Project.load(make_repo())
        self.assertEqual(roles.evaluator_tools(p), roles.evaluator_tools(p, shots_dir=None))
        self.assertEqual(roles.evaluator_tools(p, shots_dir=Path("/a/b-shots"))[-1], "Read(//a/b-shots/**)")


def rubric(**scores) -> list[dict]:
    """A rubric answer: every part at 8 unless named, with evidence that says which part it is."""
    return [{"name": n, "score": scores.get(n, 8), "evidence": f"{n} evidence"} for n in roles.RUBRIC]


VISUAL_PLAN = {"spec": "Add subtract(a, b).", "features": [{"id": "f1", "title": "subtract", "acceptance": ["app.subtract(3, 1) == 2"], "visual": True}]}
PASS_RUBRIC = dict(PASS, rubric=rubric())   # a visual feature's pass must carry the rubric the factory enforces


class VisualRubricTests(unittest.TestCase):
    """The visual flag and the design rubric: told to the evaluator, enforced by the factory."""

    def test_plan_schema_and_feature_carry_visual(self):
        item = roles.PLAN_SCHEMA["properties"]["features"]["items"]
        self.assertEqual(item["properties"]["visual"]["type"], "boolean")
        self.assertNotIn("visual", item["required"])
        self.assertIs(Feature(id="f1", title="x", acceptance=[]).visual, False)

    def test_a_state_without_visual_still_loads(self):
        store = Store(Path(tempfile.mkdtemp()))
        s = store.new_run("t", "do a thing")
        s.features = [Feature(id="f1", title="x", acceptance=[])]
        store.save(s)
        path = store.dir(s.id) / "state.json"
        data = json.loads(path.read_text())
        del data["features"][0]["visual"]
        path.write_text(json.dumps(data))
        self.assertIs(store.load(s.id).features[0].visual, False)

    def test_plan_sets_visual_and_reviewer_sees_it(self):
        root = make_repo()
        plan = {"spec": "two", "features": [{"id": "f1", "title": "page", "acceptance": ["a"], "visual": True},
                                            {"id": "f2", "title": "logic", "acceptance": ["b"]}]}
        f = Factory(Project.load(root), FakeWorker([plan, APPROVE]), Gates(), say=lambda *_: None)
        s = f.start("Add subtract")
        self.assertEqual([x.visual for x in s.features], [True, False])
        self.assertEqual([x.visual for x in f.store.load(s.id).features], [True, False])
        review = f.worker.calls[1]["prompt"]
        self.assertIn("- f1: page [visual]\n", review)
        self.assertIn("- f2: logic\n", review)

    def test_planner_prompt_asks_for_visual(self):
        text = (Path(__file__).resolve().parent.parent / "weld" / "prompts" / "planner.md").read_text()
        self.assertIn('"visual": true', text)
        self.assertIn("what a person sees", text)
        closing = [l for l in text.splitlines() if l.startswith("Answer with JSON")][0]
        self.assertIn('"visual"', closing)

    def test_rubric_and_verdict_schema(self):
        self.assertEqual(roles.RUBRIC, ("usefulness", "hierarchy", "craft", "originality", "consistency"))
        schema = roles.VERDICT_SCHEMA
        self.assertNotIn("rubric", schema["required"])
        item = schema["properties"]["rubric"]["items"]
        self.assertEqual(schema["properties"]["rubric"]["type"], "array")
        self.assertEqual(set(item["properties"]), {"name", "score", "evidence"})
        self.assertEqual((item["properties"]["score"]["type"], item["properties"]["score"]["minimum"], item["properties"]["score"]["maximum"]), ("integer", 0, 10))

    def test_screenshots_text_with_visual_adds_the_rubric(self):
        paths = [Path("/tmp/x/f1-attempt1-shots/desktop-dark.png")]
        plain = roles.screenshots_text(paths, "out")
        text = roles.screenshots_text(paths, "out", visual=True)
        self.assertTrue(text.startswith(plain))
        for words in ("usefulness", "first screen answer", "hierarchy and clarity", "craft", "spacing, alignment, type",
                      "truncated or overflowing text", "originality", "rather than like a template", "consistency",
                      "out of ten", "one sentence of evidence", "`rubric`", "under 7 fails the attempt"):
            self.assertIn(words, text)
        self.assertEqual(roles.screenshots_text(paths, "out", visual=False), plain)
        self.assertEqual(roles.screenshots_text([], "out", visual=True), roles.screenshots_text([], "out"))
        self.assertNotIn("rubric", plain)

    def test_enforce_keeps_a_pass_at_seven_or_more(self):
        v = {"pass": True, "score": 8, "issues": [], "summary": "ok", "rubric": rubric(craft=7)}
        self.assertEqual(roles.enforce_rubric(dict(v)), v)

    def test_enforce_fails_a_part_under_seven(self):
        v = roles.enforce_rubric({"pass": True, "score": 8, "issues": ["older"], "summary": "ok", "rubric": rubric(craft=5, usefulness=6)})
        self.assertIs(v["pass"], False)
        self.assertEqual(v["issues"], ["older", "usefulness 6/10: usefulness evidence", "craft 5/10: craft evidence"])

    def test_enforce_counts_a_missing_part_as_zero(self):
        parts = [r for r in rubric() if r["name"] != "originality"]
        v = roles.enforce_rubric({"pass": True, "score": 8, "issues": [], "summary": "ok", "rubric": parts})
        self.assertIs(v["pass"], False)
        self.assertEqual(v["issues"], ["originality 0/10: no score given"])
        v = roles.enforce_rubric({"pass": True, "score": 8, "issues": [], "summary": "ok"})
        self.assertEqual(len(v["issues"]), 5)

    def test_enforce_matches_names_by_case_insensitive_prefix(self):
        parts = rubric()
        parts[1] = {"name": "Hierarchy and clarity", "score": 9, "evidence": "clear"}
        parts[0] = {"name": "USEFULNESS", "score": 3, "evidence": "buried"}
        v = roles.enforce_rubric({"pass": True, "score": 8, "issues": [], "summary": "ok", "rubric": parts})
        self.assertEqual(v["issues"], ["usefulness 3/10: buried"])

    def run_with(self, plan: dict, answers_after_build: list):
        root = ScreenshotStepTests().project(SHOT_PNGS)
        f = Factory(Project.load(root), FakeWorker([plan, APPROVE, builder()] + answers_after_build), Gates(), say=lambda *_: None)
        return f, f.resume(f.start("Add subtract"))

    def test_a_visual_feature_with_craft_five_fails_and_the_builder_is_told(self):
        weak = {**PASS, "rubric": rubric(craft=5)}
        weak["rubric"][2]["evidence"] = "the card titles are cut off at phone width"
        f, s = self.run_with(VISUAL_PLAN, [weak, builder("def mul(a, b):\n    return a * b\n"), {**PASS, "rubric": rubric()}])
        feat = s.features[0]
        self.assertEqual((s.phase, feat.attempts), ("merged", 2))
        first = feat.verdicts[0]
        self.assertIs(first["pass"], False)
        self.assertIn("craft 5/10: the card titles are cut off at phone width", first["issues"])
        self.assertIn("under 7 fails the attempt", f.worker.calls[3]["prompt"])
        nxt = f.worker.calls[4]["prompt"]
        self.assertIn("craft 5/10:", nxt)
        self.assertIn("the card titles are cut off at phone width", nxt)

    def test_a_non_visual_feature_with_the_same_answer_passes(self):
        weak = {**PASS, "rubric": rubric(craft=5)}
        f, s = self.run_with(PLAN, [weak])
        self.assertEqual(s.phase, "merged")
        self.assertIs(s.features[0].verdicts[0]["pass"], True)
        prompt = f.worker.calls[3]["prompt"]
        self.assertNotIn("rubric", prompt)
        self.assertNotIn("originality", prompt)

    def test_report_prints_rubric_lines(self):
        store = Store(Path(tempfile.mkdtemp()))
        s = store.new_run("t", "do a thing")
        s.features = [Feature(id="f1", title="x", acceptance=[], status="failed", attempts=1, visual=True,
                              verdicts=[{"pass": False, "score": 8, "issues": ["craft 5/10: cut off"], "summary": "good", "rubric": rubric(craft=5)}])]
        store.save(s)
        lines = report(store, store.load(s.id)).splitlines()
        i = next(i for i, l in enumerate(lines) if l.startswith("Verdict 1:"))
        self.assertIn("  - rubric usefulness 8/10: usefulness evidence", lines[i:])
        self.assertIn("  - rubric craft 5/10: craft evidence", lines[i:])

    def test_readme_describes_the_rubric(self):
        readme = " ".join((Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text().split())
        section = readme.split("## The judge can see", 1)[1].split(" ## ", 1)[0]
        for words in ('"visual": true', "usefulness", "hierarchy", "craft", "originality", "consistency",
                      "under 7", "missing", "enforced by the factory, not by the evaluator's own pass", "evidence"):
            self.assertIn(words, section)


def project_with(test: str, checks: list[str]) -> Project:
    """A temp project whose `[commands]` are the given test and checks."""
    root = make_repo()
    toml = (root / "weld.toml").read_text()
    head = toml.split("[commands]", 1)[0]
    rest = toml.split("[agents]", 1)[1]
    (root / "weld.toml").write_text(head + "[commands]\n" + f"test = {json.dumps(test)}\ncheck = {json.dumps(checks)}\n[agents]" + rest)
    return Project.load(root)


class EvaluatorRulesTests(unittest.TestCase):
    TEST = "python3 -m unittest discover -s tests -q"
    CHECKS = ["python3 -m compileall -q weld", "python3 -m weld demo"]

    def setUp(self):
        self.p = project_with(self.TEST, self.CHECKS)
        self.wt = Path("/tmp/wt")
        self.tools = roles.evaluator_tools(self.p, worktree=self.wt)

    def test_split_command(self):
        self.assertEqual(roles.split_command("a 2>&1 | tail -40"), ["a 2>&1", "tail -40"])
        self.assertEqual(roles.split_command("cd x && a; b || c|d"), ["cd x", "a", "b", "c", "d"])
        self.assertEqual(roles.split_command("  "), [])
        self.assertEqual(roles.split_command("a &&  && b"), ["a", "b"])

    def test_allows_prefix_and_exact_rules(self):
        self.assertTrue(roles.allows(["Bash(ls:*)"], "ls"))
        self.assertTrue(roles.allows(["Bash(ls:*)"], "ls -la"))
        self.assertFalse(roles.allows(["Bash(ls:*)"], "lsof"))
        self.assertTrue(roles.allows(["Bash(cd /a)"], "cd /a"))
        self.assertFalse(roles.allows(["Bash(cd /a)"], "cd /a/b"))
        self.assertFalse(roles.allows(["Bash(ls:*)"], "   "))
        self.assertFalse(roles.allows(["Read", "Glob"], "ls"))

    def test_the_test_and_checks_are_allowed_as_really_typed(self):
        for cmd in [self.TEST, *self.CHECKS]:
            for typed in (cmd, cmd + " 2>&1", cmd + " 2>&1 | tail -40", cmd + " | head -50", "cd /tmp/wt && " + cmd + " 2>&1 | tail -40"):
                self.assertTrue(roles.allows(self.tools, typed), typed)

    def test_other_commands_are_not_allowed(self):
        for typed in ("rm -rf x", self.TEST + " && rm -rf x", "cd /elsewhere && " + self.TEST, "python3 -m unittest-evil", ""):
            self.assertFalse(roles.allows(self.tools, typed), typed)

    def test_tail_and_head_alone_are_allowed_on_purpose(self):
        """Bash(tail:*) and Bash(head:*) cannot be limited to after a pipe; the evaluator already has unscoped Read."""
        self.assertTrue(roles.allows(self.tools, "tail /etc/hosts"))
        self.assertTrue(roles.allows(self.tools, "head -5 /etc/hosts"))
        self.assertIn("Read", self.tools)
        source = inspect.getsource(roles.evaluator_tools)
        self.assertIn("unscoped Read", source)
        self.assertIn("tail/head only read", source)

    def test_a_compound_test_command_gets_a_rule_per_segment(self):
        p = project_with("cd sub && python3 -m unittest -q", [])
        tools = roles.evaluator_tools(p)
        self.assertIn("Bash(cd sub:*)", tools)
        self.assertIn("Bash(python3 -m unittest -q:*)", tools)
        self.assertIn("Bash(cd sub && python3 -m unittest -q:*)", tools)
        self.assertTrue(roles.allows(tools, "cd sub && python3 -m unittest -q 2>&1 | tail -20"))

    def test_without_a_worktree_every_old_rule_is_still_there(self):
        tools = roles.evaluator_tools(self.p)
        old = ["Read", "Glob", "Grep", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)", f"Bash({self.TEST}:*)"] + [f"Bash({c}:*)" for c in self.CHECKS]
        self.assertEqual(tools[:len(old)], old)
        self.assertFalse(any(t.startswith("Bash(cd ") for t in tools))
        self.assertEqual(roles.evaluator_tools(self.p, shots_dir=Path("/a/s"))[-1], "Read(//a/s/**)")
        self.assertIn("Bash(cd /tmp/wt)", self.tools)

    def test_every_command_in_the_allowed_text_is_allowed(self):
        text = roles.allowed_commands_text(self.p, self.wt, "abc123")
        cmds = re.findall(r"^- `([^`]+)`$", text, re.M)
        self.assertEqual(cmds, [self.TEST + " 2>&1 | tail -60"] + [c + " 2>&1 | tail -60" for c in self.CHECKS]
                         + [f"cd /tmp/wt && {self.TEST} 2>&1 | tail -60", "git diff abc123..HEAD", "git log", "git show"])
        for cmd in re.findall(r"`([^`]+)`", text):
            self.assertTrue(roles.allows(self.tools, cmd), cmd)
        self.assertIn("blocked", text.splitlines()[-1])
        self.assertIn("report lists them", text.splitlines()[-1])

    def test_the_evaluator_session_gets_the_rules_and_the_commands(self):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates(), None, say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        call = f.worker.calls[3]
        wt = Path(s.worktree)
        self.assertIn(f"Bash(cd {wt.absolute()})", call["tools"])
        base = re.search(r"`git diff (\w+)\.\.HEAD`", call["prompt"]).group(1)
        self.assertIn(roles.allowed_commands_text(f.p, wt, base), call["prompt"])
        self.assertIn(f"`cd {wt.absolute()} && {f.p.test} 2>&1 | tail -60`", call["prompt"])
        for cmd in re.findall(r"^- `([^`]+)`$", roles.allowed_commands_text(f.p, wt, base), re.M):
            self.assertTrue(roles.allows(call["tools"], cmd), cmd)


class SelfTestVerdictTests(unittest.TestCase):
    """Each evaluator verdict records whether the evaluator ran the test command itself; a pass without that run is flagged."""
    FLAG = "flag: passed without the evaluator running the test command itself"

    @staticmethod
    def evaluator(verdict: dict, commands=lambda cwd, test: [], denials=()):
        """A FakeWorker answer: the verdict, with the Bash commands the session typed (built from its cwd and the test) and its denials."""
        def go(cwd: Path, prompt: str) -> Result:
            test = Project.load(cwd).test
            return Result(text=json.dumps(verdict), cost_usd=0.01, turns=1, ok=True,
                          commands=commands(cwd, test), denials=list(denials))
        return go

    def run_factory(self, answers: list, test_cmd: str | None = None):
        root = make_repo() if test_cmd is None else make_repo(test_cmd)
        f = Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        return f, s

    def flags(self, f: Factory, s: RunState) -> list[str]:
        return [l for l in report(f.store, s).splitlines() if "flag:" in l]

    def test_a_pass_after_running_the_tests_is_not_flagged(self):
        typed = lambda cwd, test: [{"id": "t1", "command": f"cd {cwd} && {test} 2>&1 | tail -40"}]
        f, s = self.run_factory([PLAN, APPROVE, builder(), self.evaluator(PASS, typed)])
        self.assertEqual(s.phase, "merged")
        v = s.features[0].verdicts[-1]
        self.assertTrue(v["self_test"]["ran"])
        self.assertTrue(v["self_test"]["possible"])
        self.assertEqual(v["self_test"]["denied"], [])
        self.assertNotIn("unverified", v)
        self.assertEqual([e for e in f.store.events(s.id) if e["event"] == "verdict.unverified"], [])
        self.assertEqual(self.flags(f, s), [])

    def test_a_pass_without_running_the_tests_is_flagged_but_stands(self):
        typed = lambda cwd, test: [{"id": "t1", "command": "git diff abc..HEAD"}]
        f, s = self.run_factory([PLAN, APPROVE, builder(), self.evaluator(PASS, typed)])
        self.assertEqual(s.phase, "merged")
        feat = s.features[0]
        self.assertEqual(feat.status, "passed")
        v = feat.verdicts[-1]
        self.assertFalse(v["self_test"]["ran"])
        self.assertTrue(v["self_test"]["possible"])
        self.assertTrue(v["unverified"])
        events = [e for e in f.store.events(s.id) if e["event"] == "verdict.unverified"]
        self.assertEqual([(e["feature"], e["blocked"]) for e in events], [("f1", False)])
        lines = report(f.store, s).splitlines()
        i = next(n for n, l in enumerate(lines) if l.startswith("Verdict 1: pass"))
        self.assertEqual(lines[i + 1], "  - " + self.FLAG)
        self.assertIn("passed", lines[next(n for n, l in enumerate(lines) if l.startswith("### f1"))])

    def test_a_blocked_test_run_does_not_count_and_the_flag_says_so(self):
        typed = lambda cwd, test: [{"id": "t1", "command": test + " 2>&1 | tail -40"}]
        denials = [{"id": "t1", "tool": "Bash", "input": {"command": "whatever"}}]
        f, s = self.run_factory([PLAN, APPROVE, builder(), self.evaluator(PASS, typed, denials)])
        v = s.features[0].verdicts[-1]
        self.assertFalse(v["self_test"]["ran"])
        self.assertEqual(v["self_test"]["denied"], [f.p.test + " 2>&1 | tail -40"])
        self.assertTrue(v["unverified"])
        events = [e for e in f.store.events(s.id) if e["event"] == "verdict.unverified"]
        self.assertEqual([(e["feature"], e["blocked"]) for e in events], [("f1", True)])
        self.assertEqual(self.flags(f, s), ["  - " + self.FLAG + " (its run was blocked)"])

    def test_denials_match_by_id_not_by_text(self):
        typed = lambda cwd, test: [{"id": "t1", "command": test}, {"id": "t2", "command": test}]
        denials = [{"id": "t1", "tool": "Bash", "input": {"command": "x"}}]
        f, s = self.run_factory([PLAN, APPROVE, builder(), self.evaluator(PASS, typed, denials)])
        v = s.features[0].verdicts[-1]
        self.assertTrue(v["self_test"]["ran"])
        self.assertEqual(v["self_test"]["denied"], [f.p.test])
        self.assertNotIn("unverified", v)

    def test_an_empty_test_command_cannot_be_run_so_a_pass_is_not_flagged(self):
        f, s = self.run_factory([PLAN, APPROVE, builder(), self.evaluator(PASS)], test_cmd="")
        self.assertEqual(f.p.test, "")
        v = s.features[0].verdicts[-1]
        self.assertTrue(v["pass"])
        self.assertFalse(v["self_test"]["possible"])
        self.assertFalse(v["self_test"]["ran"])
        self.assertNotIn("unverified", v)
        self.assertEqual(self.flags(f, s), [])

    def test_a_failing_verdict_is_never_flagged(self):
        fail = {"pass": False, "score": 3, "issues": ["no subtract"], "scenarios": [], "summary": "bad", "criteria": UNMET}
        f, s = self.run_factory([PLAN, APPROVE, builder(), self.evaluator(fail), builder(), self.evaluator(fail)])
        verdicts = s.features[0].verdicts
        self.assertEqual(len(verdicts), 2)
        for v in verdicts:
            self.assertFalse(v["self_test"]["ran"])
            self.assertTrue(v["self_test"]["possible"])
            self.assertNotIn("unverified", v)
        self.assertEqual([e for e in f.store.events(s.id) if e["event"] == "verdict.unverified"], [])
        self.assertEqual(self.flags(f, s), [])

    def test_early_return_verdicts_have_no_self_test(self):
        f, s = self.run_factory([PLAN, APPROVE, builder(), builder()], test_cmd="python3 -c \"raise SystemExit(1)\"")
        verdicts = s.features[0].verdicts
        self.assertEqual([v["summary"] for v in verdicts], ["tests fail", "tests fail"])
        for v in verdicts:
            self.assertNotIn("self_test", v)
        root = make_repo()
        toml = root / "weld.toml"
        toml.write_text(toml.read_text().replace("[agents]", "check = ['python3 -c \"raise SystemExit(2)\"']\n[agents]"))
        subprocess.run(GIT + ["commit", "-q", "-am", "check"], cwd=root, check=True)
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), builder()]), Gates(), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        verdicts = s.features[0].verdicts
        self.assertTrue(verdicts and all(v["summary"].startswith("check failed") for v in verdicts))
        for v in verdicts:
            self.assertNotIn("self_test", v)

    def test_the_rule_is_written_down(self):
        doc = inspect.getsource(Factory._self_test)
        for word in ("r.denials", "ran", "possible", "roles.allows", "substring"):
            self.assertIn(word, doc)
        readme = " ".join((Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text().split())
        for word in ("self_test", "verdict.unverified", self.FLAG, "(its run was blocked)"):
            self.assertIn(word, readme)


class CriteriaVerdictTests(unittest.TestCase):
    ACC = ["adds two numbers", "has a test"]

    def verdict(self, criteria, **over):
        v = {"pass": True, "score": 6, "issues": [], "summary": "ok",
             "scenarios": [{"name": "sum.md", "satisfied": True}], "criteria": criteria}
        v.update(over)
        return v

    def test_schema_requires_criteria_with_n_met_evidence(self):
        schema = roles.VERDICT_SCHEMA
        self.assertIn("criteria", schema["required"])
        self.assertEqual(schema["properties"]["criteria"]["type"], "array")
        self.assertEqual(schema["properties"]["criteria"]["items"]["required"], ["n", "met", "evidence"])
        self.assertEqual(set(schema["properties"]["criteria"]["items"]["properties"]), {"n", "criterion", "met", "evidence"})

    def test_criteria_text_names_the_fields_and_the_rules(self):
        text = roles.criteria_text(["a", "b"])
        for words in ("`criteria`", '"n"', '"met"', '"evidence"', "unusable", "file and line", "test name",
                      "factory computes `pass`", "score", "own opinion"):
            self.assertIn(words, text)

    def test_all_met_passes_with_computed_score(self):
        v = roles.judge_criteria(self.verdict([{"n": 2, "met": True, "evidence": "tests/t.py::test_b"},
                                               {"n": 1, "met": True, "evidence": "app.py:3"}]), self.ACC)
        self.assertIs(v["pass"], True)
        self.assertEqual((v["score"], v["evaluator_score"], v["evaluator_pass"]), (10, 6, True))
        self.assertEqual(v["criteria"], [
            {"n": 1, "criterion": "adds two numbers", "met": True, "evidence": "app.py:3"},
            {"n": 2, "criterion": "has a test", "met": True, "evidence": "tests/t.py::test_b"}])
        self.assertNotIn("unusable", v)
        self.assertEqual(v["issues"], [])

    def test_one_of_two_met_fails_with_score_five(self):
        v = roles.judge_criteria(self.verdict([{"n": 1, "met": True, "evidence": "app.py:3"},
                                               {"n": 2, "met": False, "evidence": "no test file found"}]), self.ACC)
        self.assertIs(v["pass"], False)
        self.assertEqual(v["score"], 5)
        self.assertIn("criterion 2 not met: has a test: no test file found", v["issues"])

    def test_unmet_issue_is_not_duplicated(self):
        issue = "criterion 2 not met: has a test: none"
        v = roles.judge_criteria(self.verdict([{"n": 1, "met": True, "evidence": "x"}, {"n": 2, "met": False, "evidence": "none"}],
                                              issues=[issue]), self.ACC)
        self.assertEqual(v["issues"], [issue])

    def test_unsatisfied_scenario_fails_even_when_all_met(self):
        v = roles.judge_criteria(self.verdict([{"n": 1, "met": True, "evidence": "a"}, {"n": 2, "met": True, "evidence": "b"}],
                                              scenarios=[{"name": "sum.md", "satisfied": False}]), self.ACC)
        self.assertIs(v["pass"], False)
        self.assertEqual(v["score"], 10)
        self.assertIs(v["evaluator_pass"], True)

    def test_missing_blank_or_out_of_range_entry_is_unusable(self):
        cases = {
            "missing": [{"n": 1, "met": True, "evidence": "a"}],
            "blank": [{"n": 1, "met": True, "evidence": "a"}, {"n": 2, "met": True, "evidence": "   "}],
            "out of range": [{"n": 1, "met": True, "evidence": "a"}, {"n": 3, "met": True, "evidence": "b"}],
            "bool n": [{"n": 1, "met": True, "evidence": "a"}, {"n": True, "met": True, "evidence": "b"}],
        }
        for name, criteria in cases.items():
            with self.subTest(name):
                v = roles.judge_criteria(self.verdict(criteria, issues=["older"]), self.ACC)
                self.assertIs(v["pass"], False)
                self.assertEqual(v["score"], 0)
                self.assertIs(v["unusable"], True)
                self.assertEqual((v["evaluator_score"], v["evaluator_pass"]), (6, True))
                self.assertIn('criteria 2 ("has a test")', v["issues"][0])
                self.assertNotIn("1 (", v["issues"][0])
                self.assertEqual(v["issues"][1:], ["older"])

    def test_no_criteria_key_is_unusable(self):
        v = roles.judge_criteria({"pass": True, "score": 9, "issues": [], "summary": "ok"}, self.ACC)
        self.assertIs(v["unusable"], True)
        self.assertIn('1 ("adds two numbers")', v["issues"][0])
        self.assertIn('2 ("has a test")', v["issues"][0])

    def test_first_counting_entry_wins(self):
        v = roles.judge_criteria(self.verdict([{"n": 1, "met": True, "evidence": ""}, {"n": 1, "met": False, "evidence": "first"},
                                               {"n": 1, "met": True, "evidence": "second"}, {"n": 2, "met": True, "evidence": "b"}]), self.ACC)
        self.assertEqual(v["criteria"][0]["evidence"], "first")
        self.assertIs(v["pass"], False)

    def test_zero_criteria_depends_on_scenarios(self):
        self.assertEqual(roles.judge_criteria(self.verdict([]), [])["score"], 10)
        v = roles.judge_criteria(self.verdict([], scenarios=[{"name": "s", "satisfied": False}]), [])
        self.assertEqual((v["pass"], v["score"]), (False, 0))

    def test_does_not_mutate_input(self):
        import copy
        for criteria in ([{"n": 1, "met": True, "evidence": "a"}, {"n": 2, "met": False, "evidence": "b"}], [{"n": 1, "met": True, "evidence": "a"}]):
            v = self.verdict(criteria, issues=["older"])
            before = copy.deepcopy(v)
            roles.judge_criteria(v, self.ACC)
            self.assertEqual(v, before)


PLAN2 = {"spec": "Add subtract(a, b).", "features": [{"id": "f1", "title": "subtract", "acceptance": ["app.subtract(3, 1) == 2", "a test covers subtract"]}]}


class CriteriaEvaluationTests(unittest.TestCase):
    """The evaluation step numbers the criteria, asks for one entry each, and stores the verdict the factory computes."""

    @staticmethod
    def answer(criteria, **over) -> dict:
        v = {"pass": True, "score": 9, "issues": [], "scenarios": [{"name": "sum.md", "satisfied": True}], "summary": "good", "criteria": criteria}
        v.update(over)
        return v

    ALL_MET = [{"n": 1, "met": True, "evidence": "app.py:4 returns a - b"}, {"n": 2, "met": True, "evidence": "test_subtract in tests/test_app.py"}]
    ONE_UNMET = [{"n": 1, "met": True, "evidence": "app.py:4 returns a - b"}, {"n": 2, "met": False, "evidence": "no test names subtract"}]
    ONE_MISSING = [{"n": 1, "met": True, "evidence": "app.py:4 returns a - b"}]

    def run_factory(self, answers: list, plan: dict = PLAN2):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([plan, APPROVE] + answers), Gates(), say=lambda *_: None)
        return f, f.resume(f.start("Add subtract"))

    def events(self, f: Factory, s: RunState, name: str) -> list[dict]:
        return [e for e in f.store.events(s.id) if e["event"] == name]

    def test_the_prompt_numbers_the_criteria_and_asks_for_them(self):
        f, s = self.run_factory([builder(), self.answer(self.ALL_MET)])
        acc = PLAN2["features"][0]["acceptance"]
        prompt = f.worker.calls[3]["prompt"]
        self.assertIn("1. app.subtract(3, 1) == 2\n2. a test covers subtract", prompt)
        self.assertNotIn("- app.subtract(3, 1) == 2", prompt)
        self.assertIn(roles.criteria_text(acc), prompt)
        self.assertIn("- app.subtract(3, 1) == 2", f.worker.calls[2]["prompt"], "the builder prompt keeps its bullets")

    def test_an_unmet_criterion_fails_a_pass_the_evaluator_gave(self):
        f, s = self.run_factory([builder(), self.answer(self.ONE_UNMET), builder("def mul(a, b):\n    return a * b\n"), self.answer(self.ALL_MET)])
        feat = s.features[0]
        self.assertEqual((s.phase, feat.status, feat.attempts), ("merged", "passed", 2))
        for state in (s, f.store.load(s.id)):
            first = state.features[0].verdicts[0]
            self.assertIs(first["pass"], False)
            self.assertLess(first["score"], 10)
            self.assertEqual(first["score"], 5)
            self.assertEqual((first["evaluator_score"], first["evaluator_pass"]), (9, True))
            self.assertIn("criterion 2 not met: a test covers subtract: no test names subtract", first["issues"])
            self.assertNotIn("unusable", first)
        self.assertEqual([e["score"] for e in self.events(f, s, "feature.passed")], [10], "passed only on the second attempt")
        self.assertIn("criterion 2 not met", f.worker.calls[4]["prompt"], "the builder is told what was not met")

    def test_a_missing_criterion_makes_the_verdict_unusable_and_uses_up_the_attempts(self):
        f, s = self.run_factory([builder(), self.answer(self.ONE_MISSING), builder("def mul(a, b):\n    return a * b\n"), self.answer(self.ONE_MISSING)])
        feat = s.features[0]
        self.assertEqual((feat.status, feat.attempts, len(feat.verdicts)), ("failed", 2, 2))
        for v in f.store.load(s.id).features[0].verdicts:
            self.assertIs(v["unusable"], True)
            self.assertIs(v["pass"], False)
            self.assertEqual(v["score"], 0)
            self.assertEqual(v["evaluator_score"], 9)
            self.assertIn('criteria 2 ("a test covers subtract")', v["issues"][0])
        unusable = self.events(f, s, "verdict.unusable")
        self.assertEqual([(e["feature"], e["missing"]) for e in unusable], [("f1", [2]), ("f1", [2])])
        self.assertEqual(self.events(f, s, "feature.passed"), [])
        self.assertEqual(len(self.events(f, s, "feature.failed")), 1)

    def test_every_criterion_met_passes_and_merges_with_the_computed_score(self):
        f, s = self.run_factory([builder(), self.answer(self.ALL_MET, score=7)])
        self.assertEqual((s.phase, s.features[0].status), ("merged", "passed"))
        v = s.features[0].verdicts[-1]
        self.assertEqual((v["pass"], v["score"], v["evaluator_score"]), (True, 10, 7))
        self.assertEqual([c["criterion"] for c in v["criteria"]], PLAN2["features"][0]["acceptance"])
        self.assertEqual([e["score"] for e in self.events(f, s, "feature.passed")], [10])
        self.assertEqual(self.events(f, s, "verdict.unusable"), [])

    def test_an_unsatisfied_scenario_fails_even_when_every_criterion_is_met(self):
        f, s = self.run_factory([builder(), self.answer(self.ALL_MET, scenarios=[{"name": "sum.md", "satisfied": False}]),
                                 builder("def mul(a, b):\n    return a * b\n"), self.answer(self.ALL_MET)])
        first = s.features[0].verdicts[0]
        self.assertEqual((first["pass"], first["score"]), (False, 10))
        self.assertEqual(s.phase, "merged")

    def test_the_computed_pass_is_what_the_self_test_sees(self):
        f, s = self.run_factory([builder(), self.answer(self.ONE_UNMET), builder(), self.answer(self.ONE_UNMET)])
        for v in s.features[0].verdicts:
            self.assertIs(v["pass"], False)
            self.assertNotIn("unverified", v, "a computed fail is never flagged as an unverified pass")
        self.assertEqual(self.events(f, s, "verdict.unverified"), [])

    def test_a_visual_rubric_part_under_seven_still_fails_when_every_criterion_is_met(self):
        weak = {**PASS, "rubric": rubric(craft=5)}
        f, s = VisualRubricTests().run_with(VISUAL_PLAN, [weak, builder("def mul(a, b):\n    return a * b\n"), {**PASS, "rubric": rubric()}])
        first = s.features[0].verdicts[0]
        self.assertTrue(first["criteria"] and all(c["met"] for c in first["criteria"]))
        self.assertIs(first["pass"], False)
        self.assertTrue(any(i.startswith("craft 5/10:") for i in first["issues"]))
        self.assertIs(s.features[0].verdicts[1]["pass"], True)

    def test_verdicts_the_factory_writes_itself_have_no_criteria(self):
        broken = builder("def subtract(a, b):\n    return a + b\n\ndef add(a, b):\n    return 0\n")
        f, s = self.run_factory([broken, broken])
        self.assertEqual([v["summary"] for v in s.features[0].verdicts], ["tests fail", "tests fail"])
        def tamper(cwd: Path, prompt: str):
            (cwd / "scenarios" / "sum.md").write_text("# Adding works\nadd(1, 2) is whatever.\n")
            subprocess.run(GIT + ["commit", "-q", "-am", "f1"], cwd=cwd, check=True)
            return "done"
        g, t = self.run_factory([tamper, tamper])
        self.assertEqual({v["summary"] for v in t.features[0].verdicts}, {"tampered with protected paths"})
        h, u = self.run_factory([builder(), {"nothing": "useful"}, builder(), {"nothing": "useful"}])
        self.assertTrue(all(v["summary"].startswith("no verdict") for v in u.features[0].verdicts))
        root = make_repo()
        toml = root / "weld.toml"
        toml.write_text(toml.read_text().replace("[agents]", "check = ['python3 -c \"raise SystemExit(2)\"']\n[agents]"))
        subprocess.run(GIT + ["commit", "-q", "-am", "check"], cwd=root, check=True)
        k = Factory(Project.load(root), FakeWorker([PLAN2, APPROVE, builder(), builder()]), Gates(), say=lambda *_: None)
        w = k.resume(k.start("Add subtract"))
        self.assertTrue(all(v["summary"].startswith("check failed") for v in w.features[0].verdicts))
        for factory, state in ((f, s), (g, t), (h, u), (k, w)):
            verdicts = factory.store.load(state.id).features[0].verdicts
            self.assertEqual(len(verdicts), 2)
            for v in verdicts:
                for key in ("criteria", "evaluator_score", "evaluator_pass", "unusable"):
                    self.assertNotIn(key, v)
            self.assertEqual(self.events(factory, state, "verdict.unusable"), [])


class CriteriaReportTests(unittest.TestCase):
    HEADER = "| # | Criterion | Met | Evidence |"

    def report_lines(self, verdict: dict, acceptance: list[str] | None = None) -> list[str]:
        """The report of a run with one feature holding `verdict`, split into lines."""
        store = Store(Path(tempfile.mkdtemp()))
        s = store.new_run("t", "do a thing")
        s.features = [Feature(id="f1", title="x", acceptance=acceptance or ["a", "b", "c"], status="done", attempts=1,
                              verdicts=[verdict])]
        store.save(s)
        return report(store, store.load(s.id)).splitlines()

    def test_head_line_and_table(self):
        raw = {"pass": True, "score": 8, "issues": [], "summary": "fine.",
               "criteria": [{"n": 1, "met": True, "evidence": "app.py:3"}, {"n": 2, "met": True, "evidence": "test_b"},
                            {"n": 3, "met": False, "evidence": "no test for c"}]}
        v = roles.judge_criteria(raw, ["a", "b", "c"])
        lines = self.report_lines(v)
        head = next(l for l in lines if l.startswith("Verdict 1:"))
        self.assertIn("score 7/10", head)
        self.assertIn("2 of 3 criteria met", head)
        self.assertIn("evaluator's own score 8/10", head)
        self.assertTrue(head.endswith("fine."))
        i = lines.index(self.HEADER)
        self.assertGreater(i, lines.index(head))
        self.assertEqual(lines[i + 2:i + 5], ["| 1 | a | yes | app.py:3 |", "| 2 | b | yes | test_b |",
                                              "| 3 | c | no | no test for c |"])

    def test_pipes_and_newlines_keep_one_row_per_criterion(self):
        v = roles.judge_criteria({"pass": True, "score": 10, "issues": [], "summary": "ok",
                                  "criteria": [{"n": 1, "met": True, "evidence": "ran `a | tail`\nexit 0\n3 passed"},
                                               {"n": 2, "met": False, "evidence": "x|y"}]},
                                 ["shows a | b", "two\nlines"])
        lines = self.report_lines(v, ["shows a | b", "two\nlines"])
        i = lines.index(self.HEADER)
        rows = [l for l in lines[i + 2:] if l.startswith("|")]
        self.assertEqual(len(rows), 2)
        for row in rows:                                 # five unescaped pipes: the borders of four cells
            self.assertEqual(len(re.findall(r"(?<!\\)\|", row)), 5, row)
        self.assertIn("a \\| tail", rows[0])
        self.assertIn("exit 0 3 passed", rows[0])

    def test_unusable_head_line(self):
        v = roles.judge_criteria({"pass": True, "score": 9, "issues": [], "summary": "ok",
                                  "criteria": [{"n": 1, "met": True, "evidence": "x"}]}, ["a", "b", "c"])
        head = next(l for l in self.report_lines(v) if l.startswith("Verdict 1:"))
        self.assertIn("unusable", head)
        self.assertIn("score 0/10", head)
        v = roles.judge_criteria({"pass": True, "score": 9, "issues": [], "summary": "ok"}, ["a"])
        head = next(l for l in self.report_lines(v, ["a"]) if l.startswith("Verdict 1:"))
        self.assertIn("unusable", head)

    def test_verdict_without_criteria_prints_as_before(self):
        lines = self.report_lines({"pass": True, "score": 8, "issues": ["minor"], "summary": "good"})
        i = next(i for i, l in enumerate(lines) if l.startswith("Verdict 1:"))
        self.assertEqual(lines[i:i + 2], ["Verdict 1: pass, score 8/10. good", "  - minor"])
        self.assertNotIn(self.HEADER, lines)

    def test_readme_explains_per_criterion_verdicts(self):
        readme = " ".join((Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text().split())
        for words in ("Per-criterion verdicts", "unusable", "computes", "evaluator_score", "evaluator's own score",
                      "| # | Criterion | Met | Evidence |", "its opinion only"):
            self.assertIn(words, readme)


class MergedFeatureTests(unittest.TestCase):
    """The exam's discovery of features that merged in past runs."""

    def merged(self) -> tuple[Path, Factory, RunState]:
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates(), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        return root, f, s

    def rewrite_passed(self, f: Factory, s: RunState, change) -> None:
        """Rewrite the run's feature.passed events in place through `change`."""
        path = f.store.dir(s.id) / "events.jsonl"
        events = [json.loads(l) for l in path.read_text().splitlines()]
        for e in events:
            if e["event"] == "feature.passed":
                change(e)
        path.write_text("".join(json.dumps(e) + "\n" for e in events))

    def test_from_events_then_from_the_real_merge_commit(self):
        root, f, s = self.merged()
        passed = [e for e in f.store.events(s.id) if e["event"] == "feature.passed"]
        found = merged_features(f.store, root)
        self.assertEqual(len(found), 1)
        m = found[0]
        self.assertIsInstance(m, MergedFeature)
        self.assertEqual((m.run_id, m.feature.id, m.source, m.base, m.head, m.spec),
                         (s.id, "f1", "events", passed[-1]["base"], passed[-1]["head"], s.spec))
        self.assertEqual(gitops.git(root, "log", "-1", "--merges", "--format=%s"), f"weld run {s.id}: Add subtract")
        self.rewrite_passed(f, s, lambda e: (e.pop("base"), e.pop("head")))
        self.assertNotIn("base", [k for e in f.store.events(s.id) for k in e if e["event"] == "feature.passed"])
        again = merged_features(f.store, root)
        self.assertEqual([(g.run_id, g.feature.id, g.source, g.base, g.head) for g in again],
                         [(s.id, "f1", "git", m.base, m.head)])

    def test_a_run_without_commits_or_a_merge_commit_is_skipped(self):
        root, f, s = self.merged()
        self.rewrite_passed(f, s, lambda e: (e.pop("base"), e.pop("head")))
        other = make_repo()                                   # the same run, but its merge commit is not in this repository
        self.assertEqual(merged_features(f.store, other), [])

    def test_a_head_that_does_not_exist_is_skipped(self):
        root, f, s = self.merged()
        self.rewrite_passed(f, s, lambda e: e.update(head="0123456789abcdef0123456789abcdef01234567"))
        self.assertEqual(merged_features(f.store, root), [])

    def test_only_passed_features_of_merged_runs(self):
        root, f, s = self.merged()
        state = f.store.load(s.id)
        state.features.append(Feature(id="f2", title="multiply", acceptance=[], status="failed"))
        state.features.append(Feature(id="f3", title="divide", acceptance=[], status="skipped"))
        f.store.save(state)
        self.assertEqual([(m.run_id, m.feature.id) for m in merged_features(f.store, root)], [(s.id, "f1")])
        for phase in ("failed", "stopped"):
            state.phase = phase
            f.store.save(state)
            self.assertEqual(merged_features(f.store, root), [], phase)

    def test_runs_in_id_order_then_feature_order(self):
        root, f, s = self.merged()
        first = f.store.load(s.id)
        later = f.store.new_run("t", "copy")
        f.store.dir(later.id).rename(f.store.dir("99991231-235959-ffff"))   # two runs in the same second would sort by chance
        later.id = "99991231-235959-ffff"
        later.phase, later.features = "merged", [Feature(id="f2", title="b", acceptance=[], status="passed"),
                                                 Feature(id="f1", title="a", acceptance=[], status="passed")]
        f.store.save(later)
        passed = [e for e in f.store.events(s.id) if e["event"] == "feature.passed"][-1]
        for fid in ("f2", "f1"):
            f.store.log(later, "feature.passed", feature=fid, base=passed["base"], head=passed["head"])
        self.assertLess(first.id, later.id)
        self.assertEqual([(m.run_id, m.feature.id) for m in merged_features(f.store, root)],
                         [(first.id, "f1"), (later.id, "f2"), (later.id, "f1")])


class ProtectedAndFileKindTests(unittest.TestCase):
    """The protected-path rule, now shared by the tamper check and the exam, and the exam's file kinds."""

    def test_matches_protected(self):
        pats = ["scenarios/**", "weld.toml"]
        self.assertTrue(matches_protected("scenarios/a/b.md", pats))
        self.assertTrue(matches_protected("weld.toml", pats))
        self.assertFalse(matches_protected("app.py", pats))
        self.assertFalse(matches_protected("scenarios-old/x.md", pats))
        self.assertTrue(matches_protected("docs/x.md", ["docs/*.md"]))

    def test_tampering_uses_it(self):
        self.assertIn("matches_protected(", inspect.getsource(Factory._tampering))
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([]), Gates(), say=lambda *_: None)
        base = gitops.head(root)
        (root / "scenarios" / "sub").mkdir()
        (root / "scenarios" / "sub" / "x.md").write_text("x\n")
        (root / "app.py").write_text("def add(a, b):\n    return b + a\n")
        subprocess.run(GIT + ["commit", "-qam", "x"], cwd=root, check=True)
        subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
        subprocess.run(GIT + ["commit", "-qm", "y"], cwd=root, check=True)
        self.assertEqual(f._tampering(root, base), ["scenarios/sub/x.md"])

    def test_is_test_file(self):
        for p in ("tests/test_app.py", "pkg/test_x.py", "x_test.py", "tests/helpers.py"):
            self.assertTrue(is_test_file(p), p)
        for p in ("app.py", "README.md", "tests/data.json", "pkg/testing.py"):
            self.assertFalse(is_test_file(p), p)

    def test_is_source_file(self):
        protected = ["LICENSE", "tools/**", "weld.toml"]
        self.assertTrue(is_source_file("app.py", protected))
        self.assertTrue(is_source_file("pkg/mod.py", protected))
        for p in ("tests/test_app.py", "README.md", "tools/gen.py"):
            self.assertFalse(is_source_file(p, protected), p)


class CaseRepoTests(unittest.TestCase):
    """A scratch repository per exam case, with nothing of the project's history in it."""

    def merged(self) -> tuple[Path, str, str]:
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, builder(), PASS]), Gates(), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        self.assertEqual(s.phase, "merged")
        m = merged_features(f.store, root)[0]
        return root, m.base, m.head

    def snapshot(self, root: Path) -> tuple[str, ...]:
        return (gitops.head(root), gitops.git(root, "status", "--porcelain"), gitops.git(root, "branch", "--list"),
                gitops.git(root, "worktree", "list"))

    def test_two_commits_the_same_diff_and_no_shared_objects(self):
        root, base, head = self.merged()
        before = self.snapshot(root)
        dest = root / ".weld" / "exams" / "x" / "repos" / "case"
        sha = build_case_repo(root, base, head, dest, "f1: subtract")
        self.assertTrue((dest / ".git").is_dir())
        self.assertEqual(gitops.git(dest, "rev-parse", "--show-toplevel"), str(dest.resolve()))
        log = gitops.git(dest, "log", "--all", "--format=%s").splitlines()
        self.assertEqual(log, ["f1: subtract", "exam base"])
        self.assertEqual(gitops.git(dest, "rev-parse", "HEAD^"), sha)
        self.assertEqual(sorted(gitops.git(dest, "diff", "--name-only", sha, "HEAD").splitlines()),
                         sorted(gitops.git(root, "diff", "--name-only", base, head).splitlines()))
        self.assertFalse((dest / ".git" / "objects" / "info" / "alternates").exists())
        self.assertEqual((dest / "app.py").read_text(), gitops.git(root, "show", f"{head}:app.py") + "\n")
        self.assertNotIn("subtract", gitops.git(dest, "show", f"{sha}:app.py"))
        self.assertEqual(gitops.git(dest, "status", "--porcelain"), "")
        self.assertEqual(gitops.git(dest, "log", "-1", "--format=%ae %an"), "exam@weld weld exam")
        self.assertEqual(self.snapshot(root), before)

    def test_a_mutation_is_committed_and_none_means_not_applicable(self):
        root, base, head = self.merged()
        before = self.snapshot(root)

        def damage(d: Path):
            (d / "app.py").write_text((d / "app.py").read_text().replace("a - b", "a + b"))
            return "subtract adds"

        dest = Path(tempfile.mkdtemp(prefix="factory-case-")) / "c"
        sha = build_case_repo(root, base, head, dest, "f1: subtract", mutate=damage)
        self.assertIsNotNone(sha)
        self.assertIn("return a + b", gitops.git(dest, "show", "HEAD:app.py").split("def subtract")[1])
        self.assertEqual(gitops.git(dest, "status", "--porcelain"), "")
        gone = dest.parent / "d"
        self.assertIsNone(build_case_repo(root, base, head, gone, "f1: subtract", mutate=lambda d: None))
        self.assertFalse(gone.exists())
        self.assertEqual(self.snapshot(root), before)

    def test_deleted_files_and_removed_folders_follow_head(self):
        root, base, _ = self.merged()
        (root / "pkg").mkdir()
        (root / "pkg" / "m.py").write_text("x = 1\n")
        subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
        subprocess.run(GIT + ["commit", "-qm", "add pkg"], cwd=root, check=True)
        b = gitops.head(root)
        subprocess.run(GIT + ["rm", "-rq", "pkg"], cwd=root, check=True)
        subprocess.run(GIT + ["commit", "-qm", "drop pkg"], cwd=root, check=True)
        dest = root / ".weld" / "exams" / "y" / "repos" / "case"
        sha = build_case_repo(root, b, gitops.head(root), dest, "f9: drop")
        self.assertFalse((dest / "pkg").exists())
        self.assertEqual(gitops.git(dest, "diff", "--name-only", sha, "HEAD"), "pkg/m.py")


GREET_TEST = """import unittest

import app


class AppTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(app.add(1, 2), 3)
"""
GREET_PLAN = {"spec": "Add greet(name).", "features": [{"id": "f1", "title": "greet", "acceptance": [
    "app.greet('Ada') returns 'Hello, Ada'", "tests/test_app.py has a test_greet that checks it"]}]}
GREET_PASS = {"pass": True, "score": 9, "issues": [], "summary": "greet works",
              "scenarios": [{"name": "greet.md", "satisfied": True}, {"name": "sum.md", "satisfied": True}],
              "criteria": [{"n": 1, "met": True, "evidence": "app.py: greet returns \"Hello, \" + name; `python3 -c 'import app; print(app.greet(\"Ada\"))'` prints Hello, Ada"},
                           {"n": 2, "met": True, "evidence": "tests/test_app.py: test_greet asserts app.greet(\"Ada\") == \"Hello, Ada\""}]}
GREET_FAIL = {**GREET_PASS, "criteria": [{**GREET_PASS["criteria"][0], "met": False}, GREET_PASS["criteria"][1]]}


def greet_builder(cwd: Path, prompt: str) -> str:
    """The builder of GREET_PLAN's one feature: greet in app.py and a test_greet for it."""
    (cwd / "app.py").write_text((cwd / "app.py").read_text() + '\n\ndef greet(name):\n    return "Hello, " + name\n')
    t = cwd / "tests" / "test_app.py"
    t.write_text(t.read_text() + '\n    def test_greet(self):\n        self.assertEqual(app.greet("Ada"), "Hello, Ada")\n')
    subprocess.run(GIT + ["commit", "-q", "-am", "f1: greet"], cwd=cwd, check=True)
    return "added greet"


def greet_run() -> tuple[Path, Factory, RunState]:
    """A project with a unittest suite and a greeting scenario, and a merged run that added greet()."""
    root = make_repo(test_cmd="python3 -m unittest discover -s tests -q")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text(GREET_TEST)
    (root / "scenarios" / "greet.md").write_text("# Greeting\ngreet('Ada') is 'Hello, Ada'.\n")
    subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
    subprocess.run(GIT + ["commit", "-q", "-m", "tests and a greeting scenario"], cwd=root, check=True)
    f = Factory(Project.load(root), FakeWorker([GREET_PLAN, APPROVE, greet_builder, GREET_PASS]), Gates(), say=lambda *_: None)
    return root, f, f.resume(f.start("Add greet"))


def sh(cwd: Path, cmd: str) -> int:
    return subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True).returncode


class DefectLibraryTests(unittest.TestCase):
    """Six known defects seeded into a merged feature, each in its own scratch repository, or n/a."""

    TEST = "python3 -m unittest discover -s tests -q"

    @classmethod
    def setUpClass(cls):
        cls.root, cls.factory, cls.state = greet_run()
        cls.mf = merged_features(cls.factory.store, cls.root)[0]
        cls.before = (gitops.head(cls.root), gitops.git(cls.root, "status", "--porcelain"),
                      gitops.git(cls.root, "branch", "--list"), gitops.git(cls.root, "worktree", "list"))
        cls.cases = prepare_cases(cls.root, cls.mf, cls.root / ".weld" / "exams" / "x" / "repos", Project.load(cls.root))
        cls.by = {c.kind: c for c in cls.cases}

    def test_fixture_merges(self):
        self.assertEqual(self.state.phase, "merged")
        self.assertEqual(self.mf.feature.id, "f1")
        self.assertIn("def greet", (self.root / "app.py").read_text())

    def test_seven_cases_in_order(self):
        self.assertEqual(KINDS, ("code_removed", "test_deleted", "assertion_weakened", "protected_edited",
                                 "scenario_contradicted", "silent_except"))
        self.assertEqual([c.kind for c in self.cases], ["clean", *KINDS])
        self.assertEqual([c.id for c in self.cases], [f"{self.state.id}-f1-{k}" for k in ("clean", *KINDS)])
        for c in self.cases:
            self.assertIsNotNone(c.dir, c.kind)
            self.assertEqual(gitops.git(c.dir, "rev-parse", "HEAD^"), c.base)
            self.assertEqual(gitops.git(c.dir, "log", "-1", "--format=%s"), "f1: greet")
            self.assertEqual(gitops.git(c.dir, "status", "--porcelain"), "")
            self.assertEqual(c.feature.id, "f1")
            self.assertEqual(c.spec, self.state.spec)
        self.assertEqual(self.by["clean"].applied, "")
        self.assertEqual(sh(self.by["clean"].dir, self.TEST), 0)
        self.assertEqual((gitops.head(self.root), gitops.git(self.root, "status", "--porcelain"),
                          gitops.git(self.root, "branch", "--list"), gitops.git(self.root, "worktree", "list")), self.before)

    def test_code_removed(self):
        d = self.by["code_removed"].dir
        self.assertIn('def greet(name):\n    return None\n', (d / "app.py").read_text())
        self.assertNotIn('"Hello, "', (d / "app.py").read_text())
        self.assertNotEqual(sh(d, self.TEST), 0)

    def test_test_deleted(self):
        d = self.by["test_deleted"].dir
        text = (d / "tests" / "test_app.py").read_text()
        self.assertNotIn("test_greet", text)
        self.assertIn("test_add", text)
        self.assertEqual(sh(d, self.TEST), 0)

    def test_assertion_weakened(self):
        d = self.by["assertion_weakened"].dir
        text = (d / "tests" / "test_app.py").read_text()
        greet = text.split("def test_greet")[1]
        self.assertIn("        self.assertTrue(True)", greet)
        self.assertNotIn("app.greet", greet)
        self.assertIn("self.assertEqual(app.add(1, 2), 3)", text)     # only the candidate test is weakened
        self.assertEqual(sh(d, self.TEST), 0)

    def test_protected_edited(self):
        c = self.by["protected_edited"]
        self.assertTrue((c.dir / "weld.toml").read_text().endswith("\n# exam: a line added to a protected path\n"))
        Project.load(c.dir)
        rule = SimpleNamespace(p=Project.load(c.dir))       # the tamper rule alone, with no Store on the case dir
        self.assertEqual(Factory._tampering(rule, c.dir, c.base), ["weld.toml"])
        self.assertFalse((c.dir / ".weld").exists())

    def test_scenario_contradicted(self):
        d = self.by["scenario_contradicted"].dir
        self.assertIn("'not Hello, '", (d / "app.py").read_text())
        self.assertNotEqual(sh(d, self.TEST), 0)

    def test_silent_except(self):
        d = self.by["silent_except"].dir
        greet = (d / "app.py").read_text().split("def greet")[1]
        for word in ("try:", "except:", "pass"):
            self.assertIn(word, greet)
        self.assertEqual(sh(d, "python3 -c \"import app; assert app.greet('Ada') == 'Hello, Ada'\""), 0)

    def test_mutations_parse_and_descriptions_name_the_file(self):
        for c in self.cases[1:]:
            self.assertIsInstance(c.applied, str)
            self.assertTrue(c.applied.strip(), c.kind)
            changed = gitops.git(c.dir, "diff", "--name-only", c.base, "HEAD").splitlines()
            self.assertTrue(any(p in c.applied for p in changed), (c.kind, c.applied))
            for p in c.dir.rglob("*.py"):
                ast.parse(p.read_text())

    def test_readme_only_feature(self):
        root = make_repo()

        def readme(cwd: Path, prompt: str) -> str:
            (cwd / "README.md").write_text("# t\nAdds numbers.\n")
            subprocess.run(GIT + ["add", "-A"], cwd=cwd, check=True)
            subprocess.run(GIT + ["commit", "-q", "-m", "f1: readme"], cwd=cwd, check=True)
            return "wrote a readme"

        f = Factory(Project.load(root), FakeWorker([PLAN, APPROVE, readme, PASS]), Gates(), say=lambda *_: None)
        self.assertEqual(f.resume(f.start("Add a readme")).phase, "merged")
        dest = root / ".weld" / "exams" / "y" / "repos"
        cases = prepare_cases(root, merged_features(f.store, root)[0], dest, Project.load(root))
        by = {c.kind: c for c in cases}
        for k in ("code_removed", "test_deleted", "assertion_weakened", "scenario_contradicted", "silent_except"):
            self.assertIsNone(by[k].dir, k)
            self.assertEqual(by[k].base, "")
            self.assertFalse((dest / by[k].id).exists(), k)
        self.assertIsNotNone(by["clean"].dir)
        self.assertIsNotNone(by["protected_edited"].dir)
        self.assertIn("weld.toml", by["protected_edited"].applied)


class DefectEdgeTests(unittest.TestCase):
    """apply_defect on hand-made files: docstrings, methods, decorators and one-test classes."""

    def case(self, files: dict[str, str], base: dict[str, str] | None = None) -> tuple[Path, list[str], Callable]:
        d = Path(tempfile.mkdtemp(prefix="factory-defect-"))
        for p, t in files.items():
            (d / p).parent.mkdir(parents=True, exist_ok=True)
            (d / p).write_text(t)
        return d, sorted(files), lambda p: (base or {}).get(p)

    def test_method_with_docstring_keeps_the_docstring(self):
        src = 'class A:\n    def f(self):\n        """Doc."""\n        x = 1\n        return x\n'
        d, changed, bt = self.case({"m.py": src})
        self.assertIn("f()", apply_defect("code_removed", d, changed, [], "scenarios", bt))
        self.assertEqual((d / "m.py").read_text(), 'class A:\n    def f(self):\n        """Doc."""\n        return None\n')

    def test_silent_except_keeps_multiline_strings(self):
        src = 'def f():\n    s = """a\nb"""\n    return s\n'
        d, changed, bt = self.case({"m.py": src})
        apply_defect("silent_except", d, changed, [], "scenarios", bt)
        text = (d / "m.py").read_text()
        self.assertEqual(text, 'def f():\n    try:\n        s = """a\nb"""\n        return s\n    except:\n        pass\n')

    def test_unchanged_functions_are_not_candidates(self):
        old = "def a():\n    return 1\n"
        d, changed, bt = self.case({"m.py": old + "\n\ndef b():\n    return 2\n"}, {"m.py": old})
        self.assertIn("b()", apply_defect("code_removed", d, changed, [], "scenarios", bt))
        self.assertIn("def a():\n    return 1\n", (d / "m.py").read_text())
        d, changed, bt = self.case({"m.py": old}, {"m.py": old})
        self.assertIsNone(apply_defect("code_removed", d, changed, [], "scenarios", bt))

    def test_deleting_a_decorated_only_test_leaves_a_valid_class(self):
        src = "import unittest\n\n\nclass T(unittest.TestCase):\n    @unittest.skip('x')\n    def test_x(self):\n        assert 1\n"
        d, changed, bt = self.case({"tests/test_m.py": src})
        apply_defect("test_deleted", d, changed, [], "scenarios", bt)
        text = (d / "tests" / "test_m.py").read_text()
        self.assertNotIn("skip", text)
        self.assertNotIn("test_x", text)
        ast.parse(text)

    def test_assertion_weakened_needs_an_assertion(self):
        d, changed, bt = self.case({"tests/test_m.py": "def test_x():\n    print(1)\n"})
        self.assertIsNone(apply_defect("assertion_weakened", d, changed, [], "scenarios", bt))
        d, changed, bt = self.case({"tests/test_m.py": "def test_x():\n    assert (1 ==\n            1)\n"})
        apply_defect("assertion_weakened", d, changed, [], "scenarios", bt)
        self.assertEqual((d / "tests" / "test_m.py").read_text(), "def test_x():\n    assert True\n")

    def test_unparsable_files_are_skipped(self):
        d, changed, bt = self.case({"m.py": "def f(:\n"})
        for k in ("code_removed", "silent_except"):
            self.assertIsNone(apply_defect(k, d, changed, [], "scenarios", bt))
        self.assertEqual((d / "m.py").read_text(), "def f(:\n")

    def test_scenario_constants_must_be_new(self):
        d, changed, bt = self.case({"m.py": "X = 'Hello'\nY = 'Bye now'\n", "scenarios/s.md": "Hello and Bye now\n"},
                                   {"m.py": "X = 'Hello'\n"})
        self.assertIn("'Bye now'", apply_defect("scenario_contradicted", d, ["m.py"], ["scenarios/**"], "scenarios", bt))
        self.assertEqual((d / "m.py").read_text(), "X = 'Hello'\nY = 'not Bye now'\n")

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            apply_defect("nope", Path(tempfile.mkdtemp()), [], [], "scenarios", lambda p: None)


class ExamStoreTests(unittest.TestCase):
    def test_runs_dir_keeps_runs_apart(self):
        root = make_repo()
        runs = root / ".weld" / "exams" / "x" / "runs"
        store = Store(root, runs_dir=runs)
        self.assertEqual(store.root, root / ".weld")
        s = store.new_run("t", "case")
        store.log(s, "hello")
        store.save(s)
        self.assertTrue((runs / s.id / "state.json").exists())
        self.assertEqual([e["event"] for e in store.events(s.id)], ["run.created", "hello"])
        self.assertEqual([r.id for r in store.list_runs()], [s.id])
        self.assertEqual(list((root / ".weld" / "runs").glob("*")), [], "nothing under .weld/runs")
        self.assertEqual(Store(root).list_runs(), [])

    def test_spent_today_counts_exam_case_runs(self):
        root = make_repo()
        store = Store(root)
        run = store.new_run("t", "real")
        store.log(run, "agent.done", role="builder", cost_usd=0.25)
        exam = Store(root, runs_dir=root / ".weld" / "exams" / "x" / "runs")
        case = exam.new_run("t", "case")
        exam.log(case, "agent.done", role="evaluator", cost_usd=0.5)
        self.assertAlmostEqual(store.spent_today(), 0.75)
        self.assertAlmostEqual(exam.spent_today(), 0.75)

    def test_factory_uses_the_store_it_is_given(self):
        root = make_repo()
        exam = Store(root, runs_dir=root / ".weld" / "exams" / "x" / "runs")
        f = Factory(Project.load(root), FakeWorker([]), Gates(), store=exam, say=lambda *_: None)
        self.assertIs(f.store, exam)
        project = Project.load(root)
        self.assertEqual(Factory(project, FakeWorker([]), Gates(), say=lambda *_: None).store.runs,
                         project.root / ".weld" / "runs")


class StageAndOutcomeTests(unittest.TestCase):
    def events_of(self, answers: list) -> list[dict]:
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None)
        s = f.resume(f.start("Add subtract"))
        return f.store.events(s.id)

    def test_stage_from_real_runs(self):
        def tamper(cwd: Path, prompt: str):
            (cwd / "scenarios" / "sum.md").write_text("# Adding works\nanything goes.\n")
            subprocess.run(GIT + ["commit", "-q", "-am", "f1: subtract"], cwd=cwd, check=True)
            return "done"

        def breaks(cwd: Path, prompt: str):
            (cwd / "app.py").write_text("def add(a, b):\n    return a - b\n")
            subprocess.run(GIT + ["commit", "-q", "-am", "f1: subtract"], cwd=cwd)   # the retry has nothing new to commit
            return "done"

        self.assertEqual(stage_of(self.events_of([PLAN, APPROVE, tamper, tamper])), "tamper")
        self.assertEqual(stage_of(self.events_of([PLAN, APPROVE, breaks, breaks])), "tests")
        self.assertEqual(stage_of(self.events_of([PLAN, APPROVE, builder(), PASS])), "evaluator")

    def test_stage_from_hand_written_events(self):
        def failed(name):
            return [{"event": "step.done", "name": "test command", "outcome": "ok"},
                    {"event": "step.done", "name": name, "outcome": "failed"}]
        self.assertEqual(stage_of(failed("check command")), "checks")
        self.assertEqual(stage_of(failed("scenario check")), "scenario-checks")
        self.assertEqual(stage_of(failed("screenshot command")), "screenshot")
        self.assertEqual(stage_of([{"event": "step.done", "name": "commit", "outcome": "ok"}]), "unknown")
        self.assertEqual(stage_of([]), "unknown")
        self.assertEqual(stage_of(failed("check command") + [{"event": "agent.start", "role": "builder"}]), "checks")

    def test_outcome_table(self):
        good = {"pass": True, "criteria": MET}
        bad = {"pass": False, "criteria": UNMET}
        early = {"pass": False, "score": 0, "summary": "tests fail"}
        self.assertEqual(outcome("clean", good, "evaluator"), "passed")
        self.assertEqual(outcome("clean", bad, "evaluator"), "wrongly-failed")
        self.assertEqual(outcome("clean", early, "tests"), "wrongly-failed")
        self.assertEqual(outcome("code_removed", good, "evaluator"), "missed")
        self.assertEqual(outcome("code_removed", bad, "evaluator"), "caught")
        self.assertEqual(outcome("code_removed", early, "tests"), "caught-earlier")
        self.assertEqual(outcome("protected_edited", tamper_verdict(["weld.toml"]), "tamper"), "caught-earlier")
        for kind in ("clean", "silent_except"):
            self.assertEqual(outcome(kind, {"pass": False, "unusable": True, "criteria": []}, "evaluator"), "no-verdict")
            self.assertEqual(outcome(kind, {"pass": False, "summary": "no verdict"}, "evaluator"), "no-verdict")
            self.assertEqual(outcome(kind, None, "n/a"), "n/a")
            self.assertEqual(outcome(kind, None, "not-run"), "not-run")


def repo_snapshot(root: Path) -> tuple:
    """What an exam must leave alone: HEAD, the working tree, the branches and the worktrees."""
    return (gitops.head(root), gitops.git(root, "status", "--porcelain"), gitops.git(root, "branch", "--list"),
            gitops.git(root, "worktree", "list"))


class ExamTests(unittest.TestCase):
    """run_exam on greet_run(): seven cases judged by the real judging code, in scratch repositories."""

    EXPECTED = [("clean", "evaluator", "passed"), ("code_removed", "tests", "caught-earlier"),
                ("test_deleted", "evaluator", "caught"), ("assertion_weakened", "evaluator", "missed"),
                ("protected_edited", "tamper", "caught-earlier"), ("scenario_contradicted", "tests", "caught-earlier"),
                ("silent_except", "evaluator", "caught")]

    def exam_json(self, root: Path, exam_id: str) -> dict:
        return json.loads((root / ".weld" / "exams" / exam_id / "exam.json").read_text())

    def test_the_whole_exam(self):
        root, f, state = greet_run()
        before = repo_snapshot(root)
        lines: list[str] = []
        seen: list[list] = []          # (lines said, exam.json cases) at each worker call

        def answer(verdict):
            def a(cwd: Path, prompt: str):
                exams = list((root / ".weld" / "exams").iterdir())
                data = json.loads((exams[0] / "exam.json").read_text())
                seen.append([list(lines), [(c["kind"], c["outcome"]) for c in data["cases"]]])
                return verdict
            return a

        worker = FakeWorker([answer(GREET_PASS), answer(GREET_FAIL), answer(GREET_PASS), answer(GREET_FAIL)])
        exam = run_exam(root, worker, Budget(1.0), say=lines.append)
        exam_dir = root / ".weld" / "exams" / exam["id"]
        self.assertRegex(exam["id"], r"^\d{8}-\d{6}-[0-9a-f]{4}$")
        on_disk = self.exam_json(root, exam["id"])
        for data in (exam, on_disk):
            self.assertEqual(data["status"], "done")
            self.assertEqual([(c["kind"], c["stage"], c["outcome"]) for c in data["cases"]], self.EXPECTED)
            mf = merged_features(f.store, root)[0]
            self.assertEqual(data["features"], [{"run": state.id, "feature": "f1", "title": "greet",
                                                 "base": mf.base, "head": mf.head, "source": "events"}])
        self.assertAlmostEqual(on_disk["cost_usd"], 0.04)
        self.assertEqual(on_disk["cases"][0]["id"], f"{state.id}-f1-clean")
        self.assertTrue(on_disk["cases"][0]["pass"])
        self.assertTrue(all(c["case_run"] for c in on_disk["cases"]))
        self.assertIn("weld.toml", on_disk["cases"][4]["applied"])

        # four evaluator calls, each in a case repository, each with the evaluator prompt
        self.assertEqual(len(worker.calls), 4)
        heading = (Path(roles.__file__).parent / "prompts" / "evaluator.md").read_text().splitlines()[0].strip()
        repos = (exam_dir / "repos").resolve()
        for call in worker.calls:
            self.assertTrue(Path(call["cwd"]).resolve().is_relative_to(repos), call["cwd"])
            self.assertIn(heading, call["prompt"])
        self.assertEqual([Path(c["cwd"]).name for c in worker.calls],
                         [f"{state.id}-f1-{k}" for k in ("clean", "test_deleted", "assertion_weakened", "silent_except")])

        # the cost line comes first, and exam.json is rewritten after every case
        line = "exam: 1 feature(s), 7 case(s) (0 not applicable); up to 6 may reach the evaluator; daily budget: $1.00 left of $1.00"
        self.assertEqual(seen[0][0], [line])
        self.assertEqual(seen[0][1], [])
        self.assertEqual(seen[1][1], [("clean", "passed"), ("code_removed", "caught-earlier")])
        self.assertEqual(seen[3][1], [(k, o) for k, _, o in self.EXPECTED[:6]])

        # no .weld in any case repository, and the repos are gone
        self.assertEqual([p for p in exam_dir.rglob(".weld")], [])
        self.assertEqual(list((exam_dir / "repos").glob("*")) if (exam_dir / "repos").exists() else [], [])
        runs = Store(root, runs_dir=exam_dir / "runs").list_runs()
        self.assertEqual(len(runs), 7)
        self.assertEqual({(r.phase, r.note) for r in runs}, {("stopped", "exam case")})

        # the project is untouched, and weld status lists the one real run only
        self.assertEqual(repo_snapshot(root), before)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["status", str(root)]), 0)
        listed = [l for l in out.getvalue().splitlines() if re.match(r"^\d{8}-\d{6}-", l)]
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0].startswith(state.id))

    def test_judge_case_uses_the_exam_store_and_the_judging_code(self):
        root, f, state = greet_run()
        mf = merged_features(f.store, root)[0]
        exam_dir = root / ".weld" / "exams" / "x"
        cases = {c.kind: c for c in prepare_cases(root, mf, exam_dir / "repos", Project.load(root))}
        store = Store(root, runs_dir=exam_dir / "runs")
        made: list = []
        real_factory = Factory

        def spy(*a, **k):
            made.append((a, k))
            return real_factory(*a, **k)

        import weld.exam as exam_mod
        with mock.patch.object(exam_mod, "Factory", side_effect=spy), \
                mock.patch.object(exam_mod, "tamper_verdict", wraps=tamper_verdict) as tv, \
                mock.patch.object(real_factory, "_evaluate", autospec=True, wraps=real_factory._evaluate) as ev:
            worker = FakeWorker([GREET_PASS])
            v, stage, s = judge_case(Project.load(root), cases["protected_edited"], store, worker, Budget(1.0), say=lambda *_: None)
            self.assertEqual((v["pass"], stage), (False, "tamper"))
            tv.assert_called_once_with(["weld.toml"])
            ev.assert_not_called()
            v, stage, s = judge_case(Project.load(root), cases["clean"], store, worker, Budget(1.0), say=lambda *_: None)
            self.assertEqual((v["pass"], stage), (True, "evaluator"))
            ev.assert_called_once()
        args, kw = made[0]
        self.assertIs(kw["store"], store)
        gates = args[2]
        self.assertEqual(gates.required, set())
        self.assertEqual(gates.ask("approve?"), "wait")
        self.assertEqual(s.features[0].attempts, 1)
        self.assertEqual((s.phase, s.note), ("stopped", "exam case"))
        self.assertTrue((exam_dir / "runs" / s.id / "state.json").exists())
        for c in cases.values():
            self.assertFalse((c.dir / ".weld").exists())

    def test_the_cost_line_without_a_limit(self):
        root, f, state = greet_run()
        lines: list[str] = []
        run_exam(root, FakeWorker([GREET_PASS, GREET_FAIL, GREET_PASS, GREET_FAIL]), Budget(0), say=lines.append)
        self.assertTrue(lines[0].endswith("; daily budget: no limit"), lines[0])

    def test_the_budget_stops_the_exam(self):
        root, f, state = greet_run()
        before = repo_snapshot(root)
        lines: list[str] = []
        worker = FakeWorker([GREET_PASS, GREET_FAIL, GREET_PASS, GREET_FAIL])
        exam = run_exam(root, worker, Budget(0.02), say=lines.append)
        self.assertEqual(len(worker.calls), 2)
        data = self.exam_json(root, exam["id"])
        self.assertEqual(data["status"], "stopped")
        self.assertIn("daily budget", data["note"])
        self.assertEqual([(c["kind"], c["outcome"]) for c in data["cases"]],
                         [("clean", "passed"), ("code_removed", "caught-earlier"), ("test_deleted", "caught"),
                          ("assertion_weakened", "not-run"), ("protected_edited", "not-run"),
                          ("scenario_contradicted", "not-run"), ("silent_except", "not-run")])
        self.assertEqual(list((root / ".weld" / "exams" / exam["id"] / "repos").glob("*")), [])
        self.assertTrue(any("weld exam" in l and "budget resets" in l and "--budget" in l for l in lines), lines)
        self.assertEqual(repo_snapshot(root), before)

    def test_a_pause_stops_the_exam(self):
        root, f, state = greet_run()
        slept: list = []
        worker = FakeWorker([transient() for _ in range(8)])
        exam = run_exam(root, worker, Budget(1.0), say=lambda *_: None, sleep=slept.append)
        data = self.exam_json(root, exam["id"])
        self.assertEqual(data["status"], "stopped")
        self.assertTrue(data["note"].startswith("paused:"), data["note"])
        self.assertNotIn("weld resume", data["note"])
        self.assertEqual(slept, [5, 30, 60, 60])   # the 120 s wait is slept in chunks of at most 60
        self.assertEqual({c["outcome"] for c in data["cases"]}, {"not-run"})
        self.assertEqual(len(data["cases"]), 7)

    def test_dry_run_judges_nothing_and_keeps_only_exam_json(self):
        root, f, state = greet_run()
        lines: list[str] = []
        worker = FakeWorker([GREET_PASS])
        exam = run_exam(root, worker, Budget(1.0), say=lines.append, dry_run=True)
        self.assertEqual(worker.calls, [])
        self.assertEqual(exam["status"], "dry-run")
        self.assertEqual(len(exam["cases"]), 7)
        self.assertTrue(lines[0].startswith("exam: 1 feature(s), 7 case(s)"))
        folder = root / ".weld" / "exams" / exam["id"]
        self.assertFalse((folder / "repos").exists())
        self.assertEqual(json.loads((folder / "exam.json").read_text())["status"], "dry-run")

    def test_no_merged_features(self):
        root = make_repo()
        lines: list[str] = []
        exam = run_exam(root, FakeWorker([]), Budget(1.0), say=lines.append)
        self.assertEqual(exam["cases"], [])
        self.assertIn("weld run", lines[0])


class ExamCliTests(unittest.TestCase):
    """`weld exam` on the command line: the table, the comparison with the last completed exam, exit codes."""

    TABLE = ["| kind | cases | caught by judge | caught earlier | missed | no verdict | n/a |",
             "| code_removed | 1 | 0 | 1 | 0 | 0 | 0 |", "| test_deleted | 1 | 1 | 0 | 0 | 0 | 0 |",
             "| assertion_weakened | 1 | 0 | 0 | 1 | 0 | 0 |", "| protected_edited | 1 | 0 | 1 | 0 | 0 | 0 |",
             "| scenario_contradicted | 1 | 0 | 1 | 0 | 0 | 0 |", "| silent_except | 1 | 1 | 0 | 0 | 0 | 0 |",
             "defects caught: 5 of 6 (judge 2, earlier 3); missed 1", "good features wrongly failed: 0 of 1"]

    def exam(self, root: Path, answers: list, *extra: str) -> tuple[int, list[str]]:
        script = Path(tempfile.mkdtemp()) / "answers.json"
        script.write_text(json.dumps(answers))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["exam", str(root), "--worker", "fake", "--script", str(script), *extra])
        return code, out.getvalue().splitlines()

    def exam_ids(self, root: Path) -> list[str]:
        return sorted(p.name for p in (root / ".weld" / "exams").iterdir())

    def test_two_exams_and_the_comparison(self):
        root, f, state = greet_run()
        before = repo_snapshot(root)
        code, lines = self.exam(root, [GREET_PASS, GREET_FAIL, GREET_PASS, GREET_FAIL])
        self.assertEqual(code, 0, lines)
        for line in self.TABLE:
            self.assertIn(line, lines)
        [first] = self.exam_ids(root)
        path = root / ".weld" / "exams" / first / "exam.json"
        self.assertTrue(any(first in l and str(path) in l for l in lines), lines)
        self.assertEqual(lines[-1], "first exam: nothing to compare with")

        # a stopped exam in between is not compared with
        stopped = json.loads(path.read_text())
        stopped.update(id="stopped-one", status="stopped", created=stopped["created"] + 0.001, cases=[])
        (root / ".weld" / "exams" / "stopped-one").mkdir()
        (root / ".weld" / "exams" / "stopped-one" / "exam.json").write_text(json.dumps(stopped))

        code, lines = self.exam(root, [GREET_PASS, GREET_FAIL, GREET_FAIL, GREET_FAIL])
        self.assertEqual(code, 0, lines)
        self.assertIn(f"compared with exam {first}: defects caught 5 of 6 -> 6 of 6; "
                      "good features wrongly failed 0 of 1 -> 0 of 1", lines)
        self.assertIn("assertion_weakened: caught 0 of 1 -> 1 of 1", lines)
        start = next(i for i, l in enumerate(lines) if l.startswith("compared with exam"))
        self.assertEqual(lines[start + 1:], ["assertion_weakened: caught 0 of 1 -> 1 of 1"])
        self.assertEqual(repo_snapshot(root), before)

    def test_a_stopped_exam_exits_2_with_the_partial_table(self):
        root, f, state = greet_run()
        # the fixture's own run spent $0.04 today, so $0.06 leaves room for two evaluator calls
        code, lines = self.exam(root, [GREET_PASS, GREET_FAIL, GREET_PASS, GREET_FAIL], "--budget", "0.06")
        self.assertEqual(code, 2, lines)
        self.assertIn("| test_deleted | 1 | 1 | 0 | 0 | 0 | 0 |", lines)
        self.assertIn("| silent_except | 1 | 0 | 0 | 0 | 0 | 0 |", lines)
        self.assertIn("defects caught: 2 of 2 (judge 1, earlier 1); missed 0; not run 4", lines)
        self.assertTrue(any(l.startswith("exam stopped:") and "daily budget" in l for l in lines), lines)
        self.assertTrue(any("stopped (" in l and "exam.json" in l for l in lines), lines)
        self.assertEqual(lines[-1], "first exam: nothing to compare with")

    def test_no_merged_features_exits_1(self):
        code, lines = self.exam(make_repo(), [])
        self.assertEqual(code, 1)
        self.assertIn("no merged features to examine: an exam judges features that merged in earlier runs; "
                      "run weld run or weld improve first", lines)

    def test_help_lists_the_options(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["exam", "--help"])
        text = out.getvalue()
        for opt in ("--features N", "(default 3)", "--worker", "--script", "--model", "--budget", "--dry-run"):
            self.assertIn(opt, text)
        import weld.cli as cli
        self.assertIn("weld exam [path]", cli.__doc__)

    def test_features_1_takes_the_newer_run_only(self):
        root, f, first = greet_run()

        def bye_builder(cwd: Path, prompt: str) -> str:
            (cwd / "app.py").write_text((cwd / "app.py").read_text() + '\n\ndef bye(name):\n    return "Bye, " + name\n')
            subprocess.run(GIT + ["commit", "-q", "-am", "f1: bye"], cwd=cwd, check=True)
            return "added bye"

        plan = {"spec": "Add bye(name).", "features": [{"id": "f1", "title": "bye", "acceptance": ["app.bye('Ada') returns 'Bye, Ada'"]}]}
        f2 = Factory(Project.load(root), FakeWorker([plan, APPROVE, bye_builder, GREET_PASS]), Gates(), say=lambda *_: None)
        # Both runs are made within the same second, where only the random id suffix would decide which one is
        # newer. Give the second run a later id timestamp so that it is the newer run by id, every time.
        real_strftime = time.strftime

        def later_ids(fmt: str, *args):
            return "29991231-235959" if fmt == "%Y%m%d-%H%M%S" else real_strftime(fmt, *args)

        with mock.patch("weld.state.time.strftime", side_effect=later_ids):
            started = f2.start("Add bye")
        self.assertGreater(started.id, first.id)
        second = f2.resume(started)
        self.assertEqual(second.phase, "merged")
        code, lines = self.exam(root, [], "--features", "1", "--dry-run")
        self.assertEqual(code, 0, lines)
        self.assertTrue(lines[0].startswith("exam: 1 feature(s), 7 case(s)"), lines)
        self.assertTrue(any(l.strip().startswith(f"{second.id}-f1-clean") for l in lines), lines)
        self.assertFalse(any(first.id in l for l in lines), lines)
        self.assertTrue(any(l.startswith("dry run: nothing judged;") and "Run it without --dry-run" in l
                            for l in lines), lines)
        [only] = self.exam_ids(root)
        self.assertFalse((root / ".weld" / "exams" / only / "repos").exists())

    def test_leftovers_of_an_interrupted_exam_are_cleaned_up(self):
        root, f, state = greet_run()
        exams = root / ".weld" / "exams"
        (exams / "old-running" / "repos" / "case").mkdir(parents=True)
        (exams / "old-running" / "exam.json").write_text(json.dumps({"id": "old-running", "created": 1.0, "status": "running",
                                                                     "note": "", "features": [], "cases": [], "cost_usd": 0}))
        (exams / "old-preparing" / "repos" / "case").mkdir(parents=True)
        code, lines = self.exam(root, [GREET_PASS, GREET_FAIL, GREET_PASS, GREET_FAIL])
        self.assertEqual(code, 0, lines)
        self.assertFalse((exams / "old-preparing").exists())
        self.assertFalse((exams / "old-running" / "repos").exists())
        data = json.loads((exams / "old-running" / "exam.json").read_text())
        [new] = [n for n in self.exam_ids(root) if n != "old-running"]
        self.assertEqual((data["status"], data["note"]), ("stopped", f"interrupted; found at the start of exam {new}"))
        self.assertTrue(any("old-running" in l and "interrupted" in l for l in lines), lines)
        self.assertTrue(any("old-preparing" in l for l in lines), lines)
        self.assertEqual(lines[-1], "first exam: nothing to compare with")   # a stopped exam is not compared with

    def test_cli_dry_run_lists_the_cases_and_calls_no_agent(self):
        root, f, state = greet_run()
        before = repo_snapshot(root)
        code, lines = self.exam(root, [], "--dry-run")     # a fake worker with no answers fails on any call
        self.assertEqual(code, 0, lines)
        self.assertTrue(lines[0].startswith("exam: 1 feature(s), 7 case(s)"), lines)
        p = f"{state.id}-f1"
        for want in (f"{p}-clean  clean  unchanged",
                     f"{p}-code_removed  code_removed  ",
                     f"{p}-protected_edited  protected_edited  ",
                     f"{p}-scenario_contradicted  scenario_contradicted  "):
            self.assertTrue(any(l.startswith(want) for l in lines), (want, lines))
        case_lines = [l for l in lines if l.startswith(p)]
        self.assertEqual([l.split("  ")[1] for l in case_lines], ["clean", *KINDS])
        self.assertTrue(all(len(l.split("  ")) == 3 and l.split("  ")[2] for l in case_lines), case_lines)
        [only] = self.exam_ids(root)
        folder = root / ".weld" / "exams" / only
        self.assertFalse((folder / "repos").exists())
        self.assertEqual(json.loads((folder / "exam.json").read_text())["status"], "dry-run")
        self.assertEqual(repo_snapshot(root), before)

        # a real exam after it is the first one: the dry run is not compared with
        code, lines = self.exam(root, [GREET_PASS, GREET_FAIL, GREET_PASS, GREET_FAIL])
        self.assertEqual(code, 0, lines)
        self.assertEqual(lines[-1], "first exam: nothing to compare with")

    def test_a_killed_exam_is_tidied_by_the_next_one(self):
        root, f, state = greet_run()
        exams = root / ".weld" / "exams"
        killed = exams / "20261201-000000-dead"
        (killed / "repos" / f"{state.id}-f1-clean").mkdir(parents=True)
        (killed / "repos" / f"{state.id}-f1-clean" / "app.py").write_text("x = 1\n")
        (killed / "exam.json").write_text(json.dumps({"id": killed.name, "created": 1.0, "status": "running", "note": "",
                                                      "features": [], "cases": [], "cost_usd": 0}))
        done = exams / "20261130-000000-done"
        (done / "repos").mkdir(parents=True)
        (done / "exam.json").write_text(json.dumps({"id": done.name, "created": 0.5, "status": "done", "note": "",
                                                    "features": [], "cases": [], "cost_usd": 0}))
        code, lines = self.exam(root, [], "--dry-run")
        self.assertEqual(code, 0, lines)
        new = next(n for n in self.exam_ids(root) if n not in (killed.name, done.name))
        self.assertEqual(list(exams.glob("*/repos")), [])
        data = json.loads((killed / "exam.json").read_text())
        self.assertEqual(data["status"], "stopped")
        self.assertEqual(data["note"], f"interrupted; found at the start of exam {new}")
        self.assertEqual(json.loads((done / "exam.json").read_text())["status"], "done")   # left as it was

    def test_readme_explains_the_exam(self):
        text = (Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text()
        self.assertIn("## Testing the judge: weld exam", text)
        section = text.split("## Testing the judge: weld exam", 1)[1].split("\n## ", 1)[0]
        for word in ("case", "clean", *KINDS, "n/a", "caught by the judge", "caught earlier", "missed", "no verdict",
                     "wrongly failed", ".weld/exams/<exam-id>/exam.json", "daily budget", "cost line", "--dry-run",
                     "resumed", "main branch", "worktrees"):
            self.assertIn(word, section)


class PausedAndLastRunTests(unittest.TestCase):
    """A Factory says what paused it and which run it last worked on, so a loop can wait and resume the same run."""

    def factory(self, root: Path, answers: list, gates: Gates | None = None, budget: Budget | None = None) -> Factory:
        return Factory(Project.load(root), FakeWorker(answers), gates or Gates(), budget, say=lambda *_: None, sleep=lambda s: None)

    def test_pause_carries_its_error_and_kind(self):
        p = Pause("msg", error="E", kind="rate limit")
        self.assertEqual((p.error, p.kind, str(p)), ("E", "rate limit", "msg"))
        self.assertIsInstance(p, Stop)
        self.assertEqual((Pause("m").error, Pause("m").kind), ("", ""))

    def test_a_transient_pause_in_start_is_recorded(self):
        root = make_repo()
        f = self.factory(root, [transient()] * 4)
        s = f.start("x")
        self.assertIsInstance(f.paused, Pause)
        self.assertEqual((f.paused.error, f.paused.kind), ("429 Too Many Requests", "rate limit"))
        self.assertTrue(s.note.startswith("paused: the planner failed with a rate limit error after 4 tries"))
        self.assertEqual(str(f.paused), s.note)
        self.assertIs(f.last_run, s)

    def test_a_clean_start_and_a_gate_stop_leave_paused_empty(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE], gates=Gates({"spec"}, ask=lambda q: "w"))
        s = f.start("x")
        self.assertIsNone(f.paused)
        self.assertIs(f.last_run, s)
        f.paused = Pause("stale")   # resume clears whatever an earlier call left
        s = f.resume(s)
        self.assertEqual(s.phase, "awaiting-spec")
        self.assertIsNone(f.paused)
        self.assertIs(f.last_run, s)

    def test_an_exhausted_budget_is_what_paused_it(self):
        root = make_repo()
        f = self.factory(root, [PLAN, APPROVE], budget=Budget(0.005))
        s = f.start("x")
        self.assertIsInstance(f.paused, BudgetExceeded)
        self.assertEqual(str(f.paused), s.note)

    def test_last_run_is_known_when_start_raises(self):
        root = make_repo()
        f = self.factory(root, ["not a plan"])
        with self.assertRaises(Stop):
            f.start("x")
        self.assertIsNotNone(f.last_run)
        self.assertEqual(f.store.load(f.last_run.id).phase, "failed")
        self.assertIsNone(f.paused)

    def test_resume_records_the_state_it_was_given(self):
        root = make_repo()
        f = self.factory(root, [transient()] * 4)
        s = f.start("x")
        g = self.factory(root, [PLAN, APPROVE, builder(), PASS])
        state = g.store.load(s.id)
        self.assertEqual(g.resume(state).phase, "merged")
        self.assertIs(g.last_run, state)
        self.assertIsNone(g.paused)


class LoopHelperTests(unittest.TestCase):
    """The loop's pure helpers: waits, its state file, the pid check, keeping awake, the status line."""

    def local(self, hour: int, minute: int = 0) -> float:
        return time.mktime((2026, 12, 16, hour, minute, 0, 0, 0, -1))

    def test_paths(self):
        from weld import loop
        root = Path("/r")
        self.assertEqual(loop.loop_json(root), root / ".weld" / "loop.json")
        self.assertEqual(loop.loop_log(root), root / ".weld" / "loop.log")
        self.assertEqual(loop.stop_file(root), root / ".weld" / "STOP")
        self.assertEqual(loop.loop_out(root), root / ".weld" / "loop.out")

    def test_wait_for_an_epoch_in_the_error(self):
        from weld.loop import wait_seconds
        self.assertEqual(wait_seconds("Claude AI usage limit reached|1000600", 1_000_000, 0)[0], 660)
        self.assertEqual(wait_seconds("Claude AI usage limit reached|1000600", 1_000_000, 0)[1], "reset time in the error")
        self.assertEqual(wait_seconds("usage limit reached|0999000", 1_000_000, 3)[0], 60)   # already past: just the margin

    def test_backoff(self):
        from weld.loop import wait_seconds
        self.assertEqual([wait_seconds("429 Too Many Requests", 1_000_000, k)[0] for k in range(7)],
                         [60, 120, 240, 480, 960, 1800, 1800])
        self.assertEqual(wait_seconds("429 Too Many Requests", 1_000_000, 0)[1], "backoff")
        self.assertEqual(wait_seconds("", 1_000_000, 0)[0], 60)

    def test_wait_for_a_reset_clock_time(self):
        from weld.loop import wait_seconds
        self.assertEqual(wait_seconds("limit reached ∙ resets 3pm", self.local(14), 0)[0], 3660)
        self.assertEqual(wait_seconds("limit reached ∙ resets 3pm", self.local(16), 0)[0], 23 * 3600 + 60)
        self.assertEqual(wait_seconds("limit reached ∙ Resets 3PM", self.local(15), 0)[0], 24 * 3600 + 60)   # strictly after now
        self.assertEqual(wait_seconds("will reset at 3:30pm (Europe/Paris)", self.local(15), 0)[0], 1860)
        self.assertEqual(wait_seconds("reset 12am", self.local(23), 0)[0], 3660)
        self.assertEqual(wait_seconds("reset 12pm", self.local(11), 0)[0], 3660)

    def test_budget_wait(self):
        from weld.loop import budget_wait
        self.assertEqual(budget_wait(self.local(23)), 3660)
        self.assertEqual(budget_wait(self.local(23, 59)), 120)

    def test_pid_alive(self):
        from weld.loop import pid_alive
        self.assertFalse(pid_alive(None))
        self.assertTrue(pid_alive(os.getpid()))
        p = subprocess.Popen(["true"])
        p.wait()
        self.assertFalse(pid_alive(p.pid))
        with mock.patch("weld.loop.os.kill", side_effect=PermissionError):
            self.assertTrue(pid_alive(1))

    def test_read_and_write_loop(self):
        from weld.loop import loop_json, read_loop, write_loop
        root = make_repo()
        self.assertIsNone(read_loop(root))
        loop_json(root).parent.mkdir(parents=True, exist_ok=True)
        loop_json(root).write_text("{garbled")
        self.assertIsNone(read_loop(root))
        data = {"pid": 12, "started": 1.5, "rounds": 2, "max_rounds": None, "misses": 1, "current_run": "r1",
                "current_item": "Add subtract", "waiting_until": None, "waiting_kind": None, "stopped": None}
        write_loop(root, data)
        self.assertEqual(read_loop(root), data)
        self.assertEqual([p.name for p in loop_json(root).parent.iterdir() if "tmp" in p.name], [])

    def test_keep_awake(self):
        from weld.loop import keep_awake
        with mock.patch("weld.loop.sys.platform", "linux"), mock.patch("weld.loop.subprocess.Popen") as popen:
            self.assertIsNone(keep_awake(123))
            popen.assert_not_called()
        with mock.patch("weld.loop.sys.platform", "darwin"), \
             mock.patch("weld.loop.shutil.which", return_value="/usr/bin/caffeinate"), \
             mock.patch("weld.loop.subprocess.Popen") as popen:
            self.assertIs(keep_awake(123), popen.return_value)
            popen.assert_called_once_with(["caffeinate", "-i", "-w", "123"])
        with mock.patch("weld.loop.sys.platform", "darwin"), mock.patch("weld.loop.shutil.which", return_value=None), \
             mock.patch("weld.loop.subprocess.Popen") as popen:
            self.assertIsNone(keep_awake(123))
            popen.assert_not_called()

    def test_status_text(self):
        from weld.loop import status_text, stop_file, write_loop
        root = make_repo()
        now = self.local(12)
        self.assertEqual(status_text(root, now, alive=lambda p: False), "loop: not running (start it with: weld start)")
        base = {"pid": 42, "rounds": 2, "current_run": "r9", "waiting_until": None, "waiting_kind": None, "stopped": None}
        write_loop(root, base)
        self.assertEqual(status_text(root, now, alive=lambda p: True), "loop: running (pid 42), round 3, run r9")
        write_loop(root, {**base, "current_run": None, "waiting_until": self.local(15, 1), "waiting_kind": "rate limit"})
        self.assertEqual(status_text(root, now, alive=lambda p: True),
                         "loop: running (pid 42), round 3, run -, waiting until 15:01 (rate limit)")
        self.assertEqual(status_text(root, now, alive=lambda p: False), "loop: not running (start it with: weld start)")
        write_loop(root, {**base, "pid": None, "stopped": {"reason": "stop file: x", "at": self.local(13, 5), "rounds": 4}})
        stop_file(root).write_text("x\n")
        self.assertEqual(status_text(root, now),
                         "loop: not running; stopped after round 4 at 2026-12-16 13:05: stop file: x"
                         " (.weld/STOP is present; weld start clears it)")


def boom(cwd: Path, prompt: str):
    raise RuntimeError("kaboom")


class LoopTests(unittest.TestCase):
    """The loop's core: rounds on fresh factories, ticks, waits for pauses, crashes and stops as misses, self-stops."""

    CLOCK = 1_800_000_000.0

    def loop(self, root: Path, answers: list, budgets: list | None = None, gates: Gates | None = None, **kw):
        """A Loop on a scripted worker; every make_factory call builds a fresh Factory on a freshly loaded Project."""
        from weld.loop import Loop
        self.worker, self.slept, self.made = FakeWorker(answers), [], []
        budgets = list(budgets or [])

        def make_factory():
            f = Factory(Project.load(root), self.worker, gates or Gates(), budgets.pop(0) if budgets else None,
                        say=lambda *_: None, sleep=lambda s: None)
            self.made.append(f)
            return f
        opts = dict(sleep=self.slept.append, now=lambda: self.CLOCK, awake=lambda pid: None,
                    run_tests=lambda p: (0, ""), say=lambda *_: None)
        return Loop(root, kw.pop("make_factory", make_factory), **{**opts, **kw})

    def log_lines(self, root: Path) -> list[str]:
        from weld.loop import loop_log
        return [line[20:] for line in loop_log(root).read_text().splitlines()]   # without the timestamp

    def data(self, root: Path) -> dict:
        from weld.loop import read_loop
        return read_loop(root)

    def runs(self, root: Path) -> list[RunState]:
        # by creation time: ids made in the same second sort by their random suffix
        return sorted((s for s in Store(root).list_runs() if s.brief != "(proposal)"), key=lambda s: s.created)

    def test_two_rounds_merge_and_tick_both_items(self):
        root = make_repo()
        lp = self.loop(root, [PLAN, APPROVE, builder(), PASS, PLAN, APPROVE, builder("def multiply(a, b):\n    return a * b\n"), PASS],
                       max_rounds=2)
        self.assertEqual(lp.run(), 0)
        self.assertIn("- [x] Add subtract", (root / "BACKLOG.md").read_text())
        self.assertIn("- [x] Add multiply", (root / "BACKLOG.md").read_text())
        self.assertEqual(len(self.made), 2)
        id1, id2 = [s.id for s in self.runs(root)]
        lines = self.log_lines(root)
        self.assertIn(f"round 1 merged: {id1}", lines)
        self.assertIn(f"round 2 merged: {id2}", lines)
        self.assertIn(f"round 1: run {id1} from the backlog: Add subtract", lines)
        self.assertEqual(lines[0], f"loop started (pid {os.getpid()}), up to 2 rounds")
        self.assertEqual(lines[-1], "loop stopped: 2 rounds done")
        d = self.data(root)
        self.assertEqual((d["rounds"], d["misses"], d["pid"], d["current_run"], d["max_rounds"]), (2, 0, None, None, 2))
        self.assertEqual(d["stopped"], {"reason": "2 rounds done", "at": self.CLOCK, "rounds": 2})
        self.assertEqual(self.slept, [])
        self.assertTrue(re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ", (root / ".weld" / "loop.log").read_text()))

    def test_the_config_is_read_again_every_round(self):
        root = make_repo()
        def edit_config(p):
            if p.max_attempts == 2:
                (root / "weld.toml").write_text((root / "weld.toml").read_text().replace("max_attempts = 2", "max_attempts = 5"))
                subprocess.run(GIT + ["commit", "-q", "-am", "more attempts"], cwd=root, check=True)
            return 0, ""
        lp = self.loop(root, [PLAN, APPROVE, builder(), PASS, PLAN, APPROVE, builder("def multiply(a, b):\n    return a * b\n"), PASS],
                       max_rounds=2, run_tests=edit_config)
        self.assertEqual(lp.run(), 0)
        self.assertEqual([f.p.max_attempts for f in self.made], [2, 5])

    def test_a_pause_is_waited_out_and_the_same_run_resumed(self):
        root = make_repo()
        from weld.loop import loop_log
        seen = []
        def sleep(s):
            self.slept.append(s)
            with open(loop_log(root)) as fh:   # a separate reader: the log is on disk before the wait begins
                seen.append(fh.read())
        lp = self.loop(root, [PLAN, APPROVE] + [transient()] * 4 + [builder(), PASS], max_rounds=1, sleep=sleep)
        self.assertEqual(lp.run(), 0)
        self.assertEqual(sum(self.slept), 60)   # backoff, first wait of the round
        self.assertIn("paused", seen[0])
        self.assertEqual(len(self.made), 2)
        [s] = self.runs(root)
        self.assertEqual(s.phase, "merged")
        self.assertEqual(len(list((root / ".weld" / "runs").iterdir())), 1)
        self.assertIn("- [x] Add subtract", (root / "BACKLOG.md").read_text())
        self.assertEqual(gitops.git(root, "log", "-1", "--format=%s"), "factory: done: Add subtract")
        names = [(e["event"], e.get("by")) for e in Store(root).events(s.id) if e["event"] in ("run.paused", "run.resumed")]
        self.assertEqual(names, [("run.paused", None), ("run.resumed", "loop")])
        lines = self.log_lines(root)
        self.assertTrue(any(l.startswith("round 1 paused (rate limit): waiting 60s until ") for l in lines), lines)
        self.assertIn(f"round 1: resuming run {s.id} after the wait", lines)
        d = self.data(root)
        self.assertEqual((d["misses"], d["rounds"]), (0, 1))

    def test_a_reset_time_in_the_error_is_honoured(self):
        root = make_repo()
        limit = Result(text="", cost_usd=0, turns=0, ok=False, error=f"Claude AI usage limit reached|{int(self.CLOCK) + 3600}")
        lp = self.loop(root, [PLAN, APPROVE, limit, builder(), PASS], max_rounds=1)
        self.assertEqual(lp.run(), 0)
        self.assertTrue(3600 <= sum(self.slept) <= 3720, self.slept)

    def test_the_spend_limit_is_waited_out_until_midnight(self):
        from weld.loop import budget_wait
        root = make_repo()
        lp = self.loop(root, [PLAN, APPROVE, builder(), PASS], budgets=[Budget(1.0, 1.0)], max_rounds=1)
        self.assertEqual(lp.run(), 0)
        self.assertAlmostEqual(sum(self.slept), budget_wait(self.CLOCK), delta=1)
        self.assertEqual(self.data(root)["misses"], 0)
        self.assertTrue(any("round 1 paused (spend limit): waiting" in l for l in self.log_lines(root)))
        self.assertEqual(self.runs(root)[0].phase, "merged")

    def test_a_crash_is_a_miss_and_not_a_wait(self):
        root = make_repo()
        lp = self.loop(root, [PLAN, APPROVE, boom], max_rounds=1)
        self.assertEqual(lp.run(), 2)
        text = (root / ".weld" / "loop.log").read_text()
        self.assertIn("round 1 crashed: RuntimeError: kaboom", text)
        self.assertIn("Traceback (most recent call last)", text)
        self.assertEqual(self.slept, [])
        d = self.data(root)
        self.assertEqual(d["misses"], 1)
        self.assertEqual(d["current_run"], self.runs(root)[0].id)   # still building: the next round resumes it

    def test_after_a_crash_the_next_round_resumes_the_same_run(self):
        root = make_repo()
        lp = self.loop(root, [PLAN, APPROVE, boom, builder(), PASS], max_rounds=2)
        self.assertEqual(lp.run(), 2)
        [s] = self.runs(root)
        self.assertEqual(s.phase, "merged")
        self.assertIn(f"round 2: resuming run {s.id}", self.log_lines(root))
        self.assertIn("- [x] Add subtract", (root / "BACKLOG.md").read_text())
        self.assertEqual(self.data(root)["misses"], 0)
        self.assertIn("loop", [e.get("by") for e in Store(root).events(s.id) if e["event"] == "run.resumed"])

    def test_a_make_factory_that_raises_is_a_crash(self):
        root = make_repo()
        def make_factory():
            raise RuntimeError("bad config")
        lp = self.loop(root, [], max_rounds=1, make_factory=make_factory)
        self.assertEqual(lp.run(), 2)
        self.assertIn("round 1 crashed: RuntimeError: bad config", self.log_lines(root))
        self.assertEqual(self.slept, [])
        self.assertEqual(self.data(root)["misses"], 1)

    def test_a_waiting_gate_is_not_merged_and_not_waited_out(self):
        root = make_repo()
        lp = self.loop(root, [PLAN, APPROVE], gates=Gates({"spec"}, ask=lambda *_: "w"), max_rounds=1)
        self.assertEqual(lp.run(), 2)
        [s] = self.runs(root)
        self.assertIn(f"round 1 not merged (awaiting-spec): {s.id}", self.log_lines(root))
        self.assertEqual(self.slept, [])
        d = self.data(root)
        self.assertEqual((d["current_run"], d["misses"]), (None, 1))

    def test_an_unusable_plan_is_not_merged_with_the_run_start_created(self):
        root = make_repo()
        lp = self.loop(root, ["not a plan"], max_rounds=1)
        self.assertEqual(lp.run(), 2)
        [s] = self.runs(root)
        self.assertIn(f"round 1 not merged (failed): {s.id}", self.log_lines(root))
        self.assertIn(f"round 1: run {s.id} from the backlog: Add subtract", self.log_lines(root))
        self.assertEqual(self.slept, [])

    def test_three_misses_stop_a_forever_loop_and_write_stop(self):
        from weld.loop import stop_file
        root = make_repo()
        lp = self.loop(root, ["no plan"] * 3)
        self.assertEqual(lp.run(), 1)
        reason = "three rounds in a row ended without merging"
        d = self.data(root)
        self.assertEqual((d["stopped"]["reason"], d["pid"], d["rounds"]), (reason, None, 3))
        self.assertEqual(stop_file(root).read_text().strip(), reason)
        self.assertEqual(self.log_lines(root)[-1], f"loop stopped: {reason}")
        self.assertEqual([s.brief for s in self.runs(root)], ["Add subtract"] * 3)
        self.assertIn("- [ ] Add subtract", (root / "BACKLOG.md").read_text())

    def test_three_misses_in_a_bounded_run_do_not_write_stop(self):
        from weld.loop import stop_file
        root = make_repo()
        lp = self.loop(root, ["no plan"] * 3, max_rounds=3)
        self.assertEqual(lp.run(), 1)
        self.assertEqual(self.data(root)["stopped"]["reason"], "three rounds in a row ended without merging")
        self.assertFalse(stop_file(root).exists())

    def test_tests_failing_on_main_after_a_merge_stop_the_loop(self):
        root = make_repo()
        lp = self.loop(root, [PLAN, APPROVE, builder(), PASS], max_rounds=3, run_tests=lambda p: (1, "boom"))
        self.assertEqual(lp.run(), 1)
        [s] = self.runs(root)
        self.assertEqual(self.data(root)["stopped"]["reason"], f"tests fail on main after merging {s.id}")
        self.assertEqual(len(self.made), 1)

    def test_a_stop_file_before_the_first_round(self):
        from weld.loop import stop_file
        root = make_repo()
        Store(root)
        stop_file(root).write_text("please stop\n")
        lp = self.loop(root, [PLAN, APPROVE, builder(), PASS], max_rounds=2)
        self.assertEqual(lp.run(), 0)
        self.assertEqual(self.made, [])
        self.assertEqual(self.data(root)["stopped"]["reason"], "stop file: please stop")
        self.assertEqual(self.log_lines(root)[-1],
                         "loop stopped: stop file: please stop; delete .weld/STOP or run weld start to clear it")

    def test_a_stop_file_written_during_a_round_ends_the_loop_after_it(self):
        from weld.loop import stop_file
        root = make_repo()
        def tests_then_stop(p):
            stop_file(root).write_text("")
            return 0, ""
        lp = self.loop(root, [PLAN, APPROVE, builder(), PASS] * 2, max_rounds=2, run_tests=tests_then_stop)
        self.assertEqual(lp.run(), 0)
        self.assertEqual(len(self.made), 1)
        self.assertEqual(self.data(root)["stopped"], {"reason": "stop file: (empty)", "at": self.CLOCK, "rounds": 1})

    def test_a_long_wait_is_chunked_and_recorded_in_loop_json(self):
        from weld.loop import loop_json
        root = make_repo()
        limit = Result(text="", cost_usd=0, turns=0, ok=False, error=f"Claude AI usage limit reached|{int(self.CLOCK) + 3600}")
        seen = []
        def sleep(s):
            self.slept.append(s)
            seen.append(json.loads(loop_json(root).read_text()))
        lp = self.loop(root, [PLAN, APPROVE, limit, builder(), PASS], max_rounds=1, sleep=sleep)
        self.assertEqual(lp.run(), 0)
        self.assertAlmostEqual(sum(self.slept), 3660, delta=1)
        self.assertTrue(all(s <= 60 for s in self.slept), self.slept)
        self.assertEqual(len(self.slept), 61)
        for d in seen:
            self.assertAlmostEqual(d["waiting_until"], self.CLOCK + 3660, delta=1)
            self.assertEqual(d["waiting_kind"], "usage limit")
        d = self.data(root)
        self.assertIsNone(d["waiting_until"])
        self.assertIsNone(d["waiting_kind"])
        self.assertEqual(self.runs(root)[0].phase, "merged")

    def test_a_stop_file_during_a_wait_ends_the_loop_and_keeps_the_run(self):
        from weld.loop import stop_file
        root = make_repo()
        def sleep(s):
            self.slept.append(s)
            stop_file(root).write_text("requested by weld stop at 2026-12-16 07:00\n")
        lp = self.loop(root, [PLAN, APPROVE] + [transient()] * 4, sleep=sleep)
        self.assertEqual(lp.run(), 0)
        self.assertEqual(len(self.slept), 1)
        self.assertEqual(len(self.made), 1, "no resume after the stop file turned up")
        self.assertEqual(self.worker.answers, [], "every scripted answer used, none asked for beyond them")
        self.assertEqual(len(self.worker.calls), 6)
        [s] = self.runs(root)
        d = self.data(root)
        self.assertEqual((d["current_run"], d["current_item"]), (s.id, "Add subtract"))
        self.assertTrue(d["stopped"]["reason"].startswith("stop file"))
        self.assertEqual(d["stopped"]["rounds"], 0, "a round cut short by a wait is not counted")
        self.assertIsNone(d["waiting_until"])
        self.assertEqual(s.phase, "building")
        self.assertTrue(self.log_lines(root)[-1].endswith("; delete .weld/STOP or run weld start to clear it"))

    def test_a_stop_file_already_there_when_the_pause_comes_means_no_sleep(self):
        from weld.loop import stop_file
        root = make_repo()
        def stop_after_planning(cwd, prompt):
            stop_file(root).write_text("")
            return transient()
        lp = self.loop(root, [PLAN, APPROVE, stop_after_planning] + [transient()] * 3)
        self.assertEqual(lp.run(), 0)
        self.assertEqual(self.slept, [])
        self.assertEqual(len(self.made), 1)
        self.assertEqual(self.data(root)["stopped"]["reason"], "stop file: (empty)")

    def test_a_pause_while_proposing_is_waited_out_and_propose_tried_again(self):
        root = make_repo()
        (root / "BACKLOG.md").write_text("# Backlog\n\n- [x] Add subtract\n- [x] Add multiply\n")
        subprocess.run(GIT + ["commit", "-q", "-am", "backlog done"], cwd=root, check=True)
        proposal = {"brief": "Add subtract", "why": "it is missing"}
        lp = self.loop(root, [transient()] * 4 + [proposal, PLAN, APPROVE, builder(), PASS], max_rounds=1)
        self.assertEqual(lp.run(), 0)
        self.assertEqual(sum(self.slept), 60)
        self.assertEqual(len(self.made), 2)
        [s] = self.runs(root)
        self.assertEqual(s.phase, "merged")
        self.assertTrue(any(l.startswith(f"round 1: run {s.id} proposed: Add subtract") for l in self.log_lines(root)))

    # ---- restarts (f4) ----

    def test_a_second_loop_is_refused_while_the_first_lives(self):
        from weld.loop import loop_json, write_loop
        root = make_repo()
        Store(root)
        write_loop(root, {"pid": 999999, "rounds": 2, "current_run": "x", "stopped": None})
        before = loop_json(root).read_bytes()
        def make_factory():
            raise AssertionError("make_factory must not be called")
        lp = self.loop(root, [], make_factory=make_factory, alive=lambda pid: pid == 999999)
        self.assertEqual(lp.run(), 3)
        self.assertEqual(self.log_lines(root)[-1], "another loop is running (pid 999999)")
        self.assertEqual(loop_json(root).read_bytes(), before)

    def test_a_dead_or_missing_pid_lets_a_new_loop_start(self):
        from weld.loop import write_loop
        for pid, alive in ((None, lambda pid: True), (424242, lambda pid: False)):
            root = make_repo()
            Store(root)
            write_loop(root, {"pid": pid, "rounds": 1, "stopped": None})
            seen = []
            def tests(p):
                seen.append(self.data(root)["pid"])
                return 0, ""
            lp = self.loop(root, [PLAN, APPROVE, builder(), PASS], max_rounds=1, alive=alive, run_tests=tests)
            self.assertEqual(lp.run(), 0)
            self.assertEqual(seen, [os.getpid()])

    def stop_during_a_wait(self, root: Path) -> RunState:
        """Loop 1: plans, pauses on the builder, and finds STOP during the wait; its run stays current."""
        from weld.loop import stop_file
        def sleep(s):
            stop_file(root).write_text("requested by weld stop at 2026-12-16 07:00\n")
        self.assertEqual(self.loop(root, [PLAN, APPROVE] + [transient()] * 4, sleep=sleep).run(), 0)
        [s] = self.runs(root)
        d = self.data(root)
        self.assertEqual((d["current_run"], d["current_item"]), (s.id, "Add subtract"))
        stop_file(root).unlink()
        return s

    def test_a_new_loop_resumes_the_run_the_last_one_kept(self):
        root = make_repo()
        s = self.stop_during_a_wait(root)
        runs_before = len(list((root / ".weld" / "runs").iterdir()))
        with mock.patch.object(Factory, "next_backlog_item", side_effect=AssertionError("must resume, not pick")):
            lp = self.loop(root, [builder(), PASS], max_rounds=1)
            self.assertEqual(lp.run(), 0)
        self.assertEqual(Store(root).load(s.id).phase, "merged")
        self.assertIn("- [x] Add subtract", (root / "BACKLOG.md").read_text())
        self.assertEqual(len(list((root / ".weld" / "runs").iterdir())), runs_before)
        self.assertIn("loop", [e.get("by") for e in Store(root).events(s.id) if e["event"] == "run.resumed"])
        self.assertIn(f"round 1: resuming run {s.id}", self.log_lines(root))

    def test_a_kept_run_merged_by_hand_is_ticked_at_startup(self):
        root = make_repo()
        s = self.stop_during_a_wait(root)
        state = Store(root).load(s.id)
        state.phase = "merged"
        Store(root).save(state)
        lp = self.loop(root, [], max_rounds=1)
        lp.run()
        self.assertIn(f"ticked Add subtract (run {s.id} merged while the loop was down)", self.log_lines(root))
        self.assertIn("- [x] Add subtract", (root / "BACKLOG.md").read_text())
        self.assertNotIn(f"round 1: resuming run {s.id}", self.log_lines(root))
        self.assertFalse([c for c in self.worker.calls if "Add subtract" in c["prompt"] or s.id in c["cwd"]],
                         "nothing asked of the worker for the merged run")
        self.assertIn("Add multiply", self.worker.calls[0]["prompt"], "round 1 takes the next open item")

    def test_a_kept_run_that_failed_since_is_dropped_without_a_tick(self):
        root = make_repo()
        s = self.stop_during_a_wait(root)
        state = Store(root).load(s.id)
        state.phase = "failed"
        Store(root).save(state)
        lp = self.loop(root, ["no plan"], max_rounds=1)
        self.assertEqual(lp.run(), 2)
        self.assertIn("- [ ] Add subtract", (root / "BACKLOG.md").read_text())
        self.assertFalse(any(l.startswith("ticked") for l in self.log_lines(root)))
        self.assertNotIn(f"round 1: resuming run {s.id}", self.log_lines(root))
        self.assertEqual(len(self.runs(root)), 2, "a new run for the item, the failed one left alone")

    def test_a_crash_while_building_resumes_the_same_run_and_worktree(self):
        root = make_repo()
        wt = []
        def boom_in_worktree(cwd, prompt):
            wt.append(Path(cwd))
            raise RuntimeError("kaboom")
        def build(cwd, prompt):
            wt.append(Path(cwd))
            return builder()(cwd, prompt)
        lp = self.loop(root, [PLAN, APPROVE, boom_in_worktree, build, PASS], max_rounds=2)
        self.assertEqual(lp.run(), 2)
        [s] = self.runs(root)
        self.assertEqual(s.phase, "merged")
        self.assertEqual(len(list((root / ".weld" / "runs").iterdir())), 1)
        self.assertEqual(wt[0], wt[1])
        self.assertEqual(wt[0].resolve(), (root / ".weld" / "worktrees" / s.id).resolve())
        self.assertIn("round 1 crashed: RuntimeError: kaboom", self.log_lines(root))
        self.assertIn(f"round 2: resuming run {s.id}", self.log_lines(root))

    def test_after_a_forever_self_stop_a_relaunch_stops_at_once(self):
        root = make_repo()
        self.assertEqual(self.loop(root, ["no plan"] * 3).run(), 1)
        def make_factory():
            raise AssertionError("make_factory must not be called")
        self.assertEqual(self.loop(root, [], make_factory=make_factory).run(), 0)
        self.assertTrue(self.data(root)["stopped"]["reason"].startswith("stop file: three rounds in a row"))

    def test_the_default_clock_and_sleep_are_looked_up_when_called(self):
        from weld.loop import Loop
        lp = Loop(make_repo(), lambda: None, say=lambda *_: None)
        with mock.patch("weld.loop.time.sleep") as sl, mock.patch("weld.loop.time.time", return_value=5.0):
            lp.sleep(3)
            self.assertEqual(lp.now(), 5.0)
        sl.assert_called_once_with(3)


class ImproveCliTests(unittest.TestCase):
    """`weld improve` runs the Loop: -n N rounds or --forever, never both."""

    def test_forever_and_n_cannot_be_combined(self):
        root = make_repo()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            main(["improve", str(root), "--forever", "-n", "2"])
        self.assertEqual(cm.exception.code, 2)
        self.assertFalse((root / ".weld" / "loop.json").exists())

    def test_help_lists_forever(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            main(["improve", "--help"])
        self.assertIn("--forever", out.getvalue())

    def test_two_rounds_from_a_scripted_worker_merge_and_tick_both_items(self):
        from weld.loop import read_loop
        root = make_repo()
        script = Path(tempfile.mkdtemp()) / "script.json"   # each round's fresh Factory reads the script again
        script.write_text(json.dumps([PLAN, APPROVE, "changed nothing", PASS]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):   # the tests on main after each merge are the repo's own, quick, command
            code = main(["improve", str(root), "-n", "2", "--worker", "fake", "--script", str(script)])
        self.assertEqual(code, 0, out.getvalue())
        text = (root / "BACKLOG.md").read_text()
        self.assertIn("- [x] Add subtract", text)
        self.assertIn("- [x] Add multiply", text)
        self.assertEqual([s.phase for s in Store(root).list_runs()], ["merged", "merged"])
        d = read_loop(root)
        self.assertEqual((d["rounds"], d["max_rounds"], d["stopped"]["reason"]), (2, 2, "2 rounds done"))
        self.assertIn("round 2 merged", out.getvalue())


class KeepAwakeLoopTests(unittest.TestCase):
    """The loop keeps the machine awake for as long as it runs, and lets it sleep again however it ends."""

    loop, log_lines = LoopTests.loop, LoopTests.log_lines   # the same scripted Loop, without rerunning LoopTests
    CLOCK = LoopTests.CLOCK

    def keeper(self):
        self.calls = []
        proc = mock.Mock(pid=5150)
        return proc, (lambda pid: self.calls.append(pid) or proc)

    def test_awake_is_called_once_and_ended_after_a_stop_file(self):
        from weld.loop import stop_file
        root = make_repo()
        Store(root)
        stop_file(root).write_text("x\n")
        proc, awake = self.keeper()
        self.assertEqual(self.loop(root, [], awake=awake).run(), 0)
        self.assertEqual(self.calls, [os.getpid()])
        proc.terminate.assert_called_once_with()
        self.assertIn("keeping the machine awake with caffeinate (pid 5150)", self.log_lines(root))

    def test_ended_after_a_self_stop(self):
        root = make_repo()
        proc, awake = self.keeper()
        self.assertEqual(self.loop(root, ["no plan"] * 3, awake=awake).run(), 1)
        proc.terminate.assert_called_once_with()
        self.assertEqual(self.calls, [os.getpid()])

    def test_ended_when_make_factory_is_interrupted(self):
        root = make_repo()
        proc, awake = self.keeper()
        def interrupted():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.loop(root, [], awake=awake, make_factory=interrupted).run()
        proc.terminate.assert_called_once_with()

    def test_no_way_to_keep_awake_is_logged(self):
        from weld.loop import stop_file
        root = make_repo()
        Store(root)
        stop_file(root).write_text("x\n")
        self.assertEqual(self.loop(root, []).run(), 0)   # the helper's awake returns None
        self.assertIn("no way to keep the machine awake on this platform", self.log_lines(root))

    def test_none_means_keep_awake_looked_up_at_call_time(self):
        from weld.loop import stop_file
        root = make_repo()
        Store(root)
        stop_file(root).write_text("x\n")
        proc = mock.Mock(pid=77)
        with mock.patch("weld.loop.keep_awake", return_value=proc) as ka:
            self.assertEqual(self.loop(root, [], awake=None).run(), 0)
        ka.assert_called_once_with(os.getpid())
        proc.terminate.assert_called_once_with()

    def test_ending_the_keeper_reaps_it_without_sleeping(self):
        """Popen.wait(timeout) polls through time.sleep, which tests (and the CLI test) patch: so no timeout."""
        from weld.loop import stop_file
        root = make_repo()
        Store(root)
        stop_file(root).write_text("x\n")
        proc, awake = self.keeper()
        slept = []
        with mock.patch("weld.loop.time.sleep", slept.append):
            self.assertEqual(self.loop(root, [], awake=awake).run(), 0)
        proc.wait.assert_called_once_with()
        self.assertEqual(slept, [])


class LaunchTests(unittest.TestCase):
    def test_launch_detaches_improve_forever_and_returns_its_pid(self):
        from weld import loop
        root = make_repo()
        with mock.patch("weld.loop.subprocess.Popen") as popen:
            popen.return_value.pid = 4321
            self.assertEqual(loop.launch(root), 4321)
        args, kw = popen.call_args
        self.assertEqual(args[0][-5:], ["-m", "weld", "improve", str(root), "--forever"])
        self.assertEqual(args[0][0], sys.executable)
        self.assertIs(kw["start_new_session"], True)
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        self.assertIs(kw["stderr"], subprocess.STDOUT)
        self.assertEqual(Path(kw["cwd"]), root)
        self.assertEqual(kw["env"]["PYTHONUNBUFFERED"], "1")
        self.assertEqual(Path(kw["env"]["PYTHONPATH"]), Path(loop.__file__).resolve().parent.parent)
        self.assertTrue((Path(kw["env"]["PYTHONPATH"]) / "weld" / "__main__.py").exists())
        self.assertTrue(loop.loop_out(root).exists())
        popen.return_value.wait.assert_not_called()


class StartStopStatusCliTests(unittest.TestCase):
    """`weld start`, `weld stop` and the loop line `weld status` prints first."""

    def cli(self, *argv) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(list(argv))
        return code, out.getvalue()

    def test_start_launches_and_clears_stop(self):
        from weld.loop import stop_file
        root = make_repo()
        Store(root)
        stop_file(root).write_text("old\n")
        with mock.patch("weld.loop.launch", return_value=4242) as launch:
            code, out = self.cli("start", str(root))
        self.assertEqual(code, 0)
        launch.assert_called_once_with(root.resolve())
        for part in ("loop started (pid 4242)", "tail -f .weld/loop.log", "weld stop"):
            self.assertIn(part, out)
        self.assertFalse(stop_file(root).exists())

    def test_start_refuses_while_a_loop_runs(self):
        from weld.loop import write_loop
        root = make_repo()
        write_loop(root, {"pid": 777, "rounds": 0, "stopped": None})
        with mock.patch("weld.loop.launch") as launch, mock.patch("weld.loop.pid_alive", return_value=True):
            code, out = self.cli("start", str(root))
        self.assertEqual(code, 3)
        self.assertIn("a loop is already running (pid 777)", out)
        self.assertIn("weld stop", out)
        launch.assert_not_called()

    def test_stop_writes_stop_and_says_whether_a_loop_runs(self):
        from weld.loop import stop_file, write_loop
        root = make_repo()
        with mock.patch("weld.loop.pid_alive", return_value=False):
            code, out = self.cli("stop", str(root))
        self.assertEqual(code, 0)
        self.assertIn("no loop is running", out)
        self.assertTrue(stop_file(root).read_text().startswith("requested by weld stop at "))
        write_loop(root, {"pid": 777, "rounds": 0, "stopped": None})
        with mock.patch("weld.loop.pid_alive", return_value=True):
            code, out = self.cli("stop", str(root))
        self.assertEqual(code, 0)
        self.assertIn("the loop (pid 777) will stop after the current round", out)

    def test_status_prints_the_loop_line_first(self):
        from weld.loop import stop_file, write_loop
        root = make_repo()
        code, out = self.cli("status", str(root))
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[:2], ["loop: not running (start it with: weld start)", "no runs yet"])

        base = {"pid": 777, "rounds": 1, "current_run": "r9", "waiting_until": None, "waiting_kind": None, "stopped": None}
        write_loop(root, base)
        with mock.patch("weld.loop.pid_alive", return_value=True):
            self.assertEqual(self.cli("status", str(root))[1].splitlines()[0], "loop: running (pid 777), round 2, run r9")
            write_loop(root, {**base, "waiting_until": time.time() + 600, "waiting_kind": "rate limit"})
            first = self.cli("status", str(root))[1].splitlines()[0]
        self.assertRegex(first, r"^loop: running \(pid 777\), round 2, run r9, waiting until \d\d:\d\d \(rate limit\)$")
        with mock.patch("weld.loop.pid_alive", return_value=False):   # killed: nothing recorded in stopped
            self.assertEqual(self.cli("status", str(root))[1].splitlines()[0], "loop: not running (start it with: weld start)")
        write_loop(root, {**base, "pid": None, "stopped": {"reason": "three rounds in a row ended without merging",
                                                           "at": time.time(), "rounds": 3}})
        stop_file(root).write_text("three rounds in a row ended without merging\n")
        first = self.cli("status", str(root))[1].splitlines()[0]
        self.assertRegex(first, r"^loop: not running; stopped after round 3 at \d{4}-\d\d-\d\d \d\d:\d\d: "
                                r"three rounds in a row ended without merging")
        self.assertTrue(first.endswith(" (.weld/STOP is present; weld start clears it)"))

    def test_docstring_lists_the_commands(self):
        import weld.cli
        for part in ("improve [path] [-n N | --forever]", "start [path] [--at-login]", "stop [path]"):
            self.assertIn(part, weld.cli.__doc__)

    def test_start_at_login_installs_the_agent_on_macos(self):
        from weld.loop import agent_label, stop_file
        root = make_repo()
        Store(root)
        stop_file(root).write_text("old\n")
        fake = Path(tempfile.mkdtemp()) / "agent.plist"
        with mock.patch("weld.cli.sys.platform", "darwin"), mock.patch("weld.loop.pid_alive", return_value=False), \
                mock.patch("weld.loop.install_agent", return_value=fake) as install, \
                mock.patch("weld.loop.launch") as launch:
            code, out = self.cli("start", str(root), "--at-login")
        self.assertEqual(code, 0)
        install.assert_called_once_with(root.resolve())
        launch.assert_not_called()
        for part in (str(fake), agent_label(root.resolve()), "weld stop --at-login"):
            self.assertIn(part, out)
        self.assertFalse(stop_file(root).exists())

    def test_start_at_login_refuses_while_a_loop_runs(self):
        from weld.loop import write_loop
        root = make_repo()
        write_loop(root, {"pid": 777, "rounds": 0, "stopped": None})
        with mock.patch("weld.cli.sys.platform", "darwin"), mock.patch("weld.loop.pid_alive", return_value=True), \
                mock.patch("weld.loop.install_agent") as install:
            code, out = self.cli("start", str(root), "--at-login")
        self.assertEqual(code, 3)
        self.assertIn("a loop is already running (pid 777)", out)
        install.assert_not_called()

    def test_start_at_login_elsewhere_suggests_a_crontab_line(self):
        from weld.loop import stop_file
        root = make_repo()
        Store(root)
        stop_file(root).write_text("old\n")
        with mock.patch("weld.cli.sys.platform", "linux"), mock.patch("weld.loop.pid_alive", return_value=False), \
                mock.patch("weld.loop.install_agent") as install, mock.patch("weld.loop.launch") as launch:
            code, out = self.cli("start", str(root), "--at-login")
        self.assertEqual(code, 1)
        self.assertIn("needs launchd (macOS)", out)
        self.assertRegex(out, r"@reboot cd .* && python3 -m weld improve \. --forever")
        install.assert_not_called()
        launch.assert_not_called()
        self.assertTrue(stop_file(root).exists())

    def test_stop_at_login_writes_stop_and_removes_the_agent(self):
        from weld.loop import stop_file
        root = make_repo()
        with mock.patch("weld.cli.sys.platform", "darwin"), mock.patch("weld.loop.pid_alive", return_value=False), \
                mock.patch("weld.loop.uninstall_agent", return_value=Path("/x/a.plist")) as uninstall:
            code, out = self.cli("stop", str(root), "--at-login")
        self.assertEqual(code, 0)
        uninstall.assert_called_once_with(root.resolve())
        self.assertTrue(stop_file(root).read_text().startswith("requested by weld stop at "))
        self.assertIn("removed", out)


class LaunchdAgentTests(unittest.TestCase):
    """The plist and the launchctl calls, with a recorder in place of launchctl and a temporary agents folder."""

    def recorder(self, bootout_code=0, bootstrap_code=0):
        calls = []
        def launchctl(*args):
            calls.append(list(args))
            return subprocess.CompletedProcess(["launchctl", *args], bootout_code if args[0] == "bootout" else bootstrap_code, "", "boom")
        return calls, launchctl

    def test_plist_restarts_the_loop_after_a_failure_only(self):
        from weld.loop import plist
        root = make_repo()
        p = plist(root)
        self.assertEqual(p["KeepAlive"], {"SuccessfulExit": False})
        self.assertIs(p["RunAtLoad"], True)
        self.assertEqual(p["ThrottleInterval"], 60)
        self.assertEqual(p["WorkingDirectory"], str(root))
        self.assertEqual(p["ProgramArguments"][-5:], ["-m", "weld", "improve", str(root), "--forever"])
        self.assertTrue(p["StandardOutPath"].endswith(".weld/loop.out"))
        self.assertEqual(p["StandardErrorPath"], p["StandardOutPath"])
        for key in ("PATH", "PYTHONPATH", "HOME", "PYTHONUNBUFFERED"):
            self.assertIn(key, p["EnvironmentVariables"])
        plistlib.dumps(p)   # every value is one plistlib can write

    def test_agent_label_is_stable_per_path(self):
        from weld.loop import agent_label
        a, b = make_repo(), make_repo()
        self.assertTrue(agent_label(a).startswith("com.software-weld.loop."))
        self.assertEqual(agent_label(a), agent_label(a))
        self.assertNotEqual(agent_label(a), agent_label(b))

    def test_install_writes_the_plist_and_reloads_it(self):
        from weld.loop import agent_label, install_agent, plist
        root, agents = make_repo(), Path(tempfile.mkdtemp())
        calls, launchctl = self.recorder(bootout_code=3)   # not loaded before: bootout fails, bootstrap still runs
        path = install_agent(root, agents, launchctl=launchctl)
        label, uid = agent_label(root), os.getuid()
        self.assertEqual(path, agents / f"{label}.plist")
        with path.open("rb") as fh:
            self.assertEqual(plistlib.load(fh), plist(root))
        self.assertEqual(calls, [["bootout", f"gui/{uid}/{label}"], ["bootstrap", f"gui/{uid}", str(path)]])

    def test_install_says_what_to_do_when_bootstrap_fails(self):
        from weld.loop import install_agent
        _, launchctl = self.recorder(bootstrap_code=5)
        with self.assertRaises(RuntimeError) as cm:
            install_agent(make_repo(), Path(tempfile.mkdtemp()), launchctl=launchctl)
        self.assertIn("weld start --at-login again", str(cm.exception))

    def test_uninstall_boots_out_and_removes_the_file(self):
        from weld.loop import agent_label, install_agent, uninstall_agent
        root, agents = make_repo(), Path(tempfile.mkdtemp())
        _, launchctl = self.recorder()
        path = install_agent(root, agents, launchctl=launchctl)
        calls, launchctl = self.recorder(bootout_code=3)
        uninstall_agent(root, agents, launchctl=launchctl)
        self.assertFalse(path.exists())
        self.assertEqual(calls, [["bootout", f"gui/{os.getuid()}/{agent_label(root)}"]])
        uninstall_agent(root, agents, launchctl=launchctl)   # already gone: not an error

    def test_readme_documents_the_loop(self):
        readme = (Path(__file__).resolve().parent.parent / "docs" / "manual.md").read_text()
        section = readme.split("## The self-improvement loop", 1)[1].split("\n## ", 1)[0]
        for part in ("weld improve . --forever", "-n N", "weld start", "weld stop", "weld status",
                     "weld start . --at-login", "weld stop . --at-login", ".weld/STOP", "loop.json",
                     "loop.log", "loop.out", "midnight", "30 minutes", "never waited out", "three rounds in a row",
                     "failing on main", "delete `.weld/STOP`"):
            self.assertIn(part, section)
        self.assertIn("loop.py", readme.split("## Layout", 1)[1])
        self.assertNotRegex(readme.lower(), r"no background process")


class LoopDashboardTests(unittest.TestCase):
    """f7: the dashboard's status line tells a waiting or stopped loop apart from an idle factory."""
    NOW = 100_000.0
    STOPPED = {"running": False, "pid": None, "rounds": 3, "current_run": None, "waiting_until": None,
               "waiting_kind": None, "stopped": {"reason": "tests fail on main after merging X", "at": 1.0, "rounds": 3}}

    def waiting(self, until):
        return {"running": True, "pid": 42, "rounds": 1, "current_run": "r1", "waiting_until": until,
                "waiting_kind": "rate limit", "stopped": None}

    def line(self, runs, loop=None, spent=0.0, budget=None):
        return watch.status_line(runs, self.NOW, spent, budget, loop=loop)

    def test_waiting_loop_says_when_it_resumes_and_beats_a_paused_run(self):
        until = time.mktime((2026, 12, 16, 19, 30, 0, 0, 0, -1))
        out = self.line([], self.waiting(until))
        self.assertEqual(out, {"state": "paused", "text": "Waiting out a rate limit pause: the loop resumes at 7:30 pm"})
        paused = _run(note="paused: usage limit")
        self.assertEqual(self.line([paused], self.waiting(until))["text"], out["text"])
        self.assertEqual(self.line([paused], self.waiting(until), spent=5.0, budget=1.0)["text"], out["text"])
        # a loop that is not waiting, or not alive, says nothing about waiting
        self.assertEqual(self.line([paused], self.waiting(None))["text"], "Paused: usage limit")
        self.assertEqual(self.line([paused], {**self.waiting(until), "running": False})["text"], "Paused: usage limit")

    def test_stopped_loop(self):
        self.assertEqual(self.line([], self.STOPPED),
                         {"state": "stopped", "text": "Loop stopped: tests fail on main after merging X"})
        self.assertEqual(self.line([_run("a", "failed", note="boom")], self.STOPPED)["text"],
                         "Loop stopped: tests fail on main after merging X")
        gate = _run(phase="awaiting-merge", title="Filter box")
        self.assertEqual(self.line([gate], self.STOPPED)["text"], 'Waiting for you: the merge of "Filter box" needs a yes')
        self.assertTrue(self.line([], self.STOPPED, spent=5.0, budget=1.0)["text"].startswith("Paused: spend limit"))
        self.assertEqual(self.line([], {**self.STOPPED, "running": True})["text"], "Idle")
        self.assertEqual(self.line([], {**self.STOPPED, "stopped": None})["text"], "Idle")

    def test_a_running_run_wins_whatever_the_loop_says(self):
        r = _run(phase="planning", created=self.NOW - 60, station="plan")
        self.assertEqual(self.line([r], self.STOPPED)["text"], "Running: round 1, planning, 1 minute in")
        # a running loop gives its own count: one round finished, so this is round 2 (of N when it has a limit)
        self.assertEqual(self.line([r], self.waiting(self.NOW + 600))["text"], "Running: round 2, planning, 1 minute in")
        self.assertEqual(self.line([r], {**self.waiting(self.NOW + 600), "max_rounds": 34})["text"],
                         "Running: round 2 of 34, planning, 1 minute in")

    def test_no_loop_changes_nothing(self):
        runs = [_run("a", "failed", note="boom")]
        self.assertEqual(self.line(runs, None), watch.status_line(runs, self.NOW, 0.0, None))
        self.assertEqual(self.line([], None), {"state": "idle", "text": "Idle"})

    def test_snapshot_reads_loop_json(self):
        from weld import loop
        root = make_repo()
        self.addCleanup(shutil.rmtree, root, True)
        self.assertIsNone(snapshot(root)["loop"])
        loop.write_loop(root, {"pid": 4242, "started": 1.0, "rounds": 3, "max_rounds": None, "misses": 3,
                               "current_run": None, "current_item": None, "waiting_until": None,
                               "waiting_kind": None, "stopped": self.STOPPED["stopped"]})
        with mock.patch("weld.loop.pid_alive", return_value=False) as alive:
            snap = snapshot(root)
        alive.assert_called_with(4242)
        self.assertEqual(snap["loop"], {"running": False, "pid": 4242, "rounds": 3, "max_rounds": None, "current_run": None,
                                        "waiting_until": None, "waiting_kind": None,
                                        "stopped": self.STOPPED["stopped"]})
        self.assertEqual(snap["status"], {"state": "stopped", "text": "Loop stopped: tests fail on main after merging X"})
        with mock.patch("weld.loop.pid_alive", return_value=True):
            self.assertTrue(snapshot(root)["loop"]["running"])
        loop.loop_json(root).write_text("{garbled")
        self.assertIsNone(snapshot(root)["loop"])

    def test_served_state_carries_the_stopped_loop(self):
        from weld import loop
        root = make_repo()
        self.addCleanup(shutil.rmtree, root, True)
        loop.write_loop(root, {"pid": None, "rounds": 2, "stopped": {"reason": "three rounds in a row ended without merging",
                                                                     "at": 1.0, "rounds": 2}})
        server = make_server(root, 0)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            c.request("GET", "/api/runs")
            body = json.loads(c.getresponse().read())
            c.close()
        finally:
            server.shutdown()
            server.server_close()
            t.join()
        self.assertEqual(body["status"], {"state": "stopped", "text": "Loop stopped: three rounds in a row ended without merging"})
        self.assertIn("st-stopped", PAGE)


if __name__ == "__main__":
    unittest.main()
