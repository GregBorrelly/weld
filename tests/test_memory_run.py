"""The run writes its memory when it ends, and gives what earlier runs learned to the planner and the builder.

Every test drives a Factory with FakeWorker in a throwaway git repository. The run's own sessions come from one
FakeWorker; the summariser's session, when there is one, from another, so the run's answers stay in their order.
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from weld import memory, recall, roles
from weld.budget import Budget
from weld.cli import main
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory, Stop
from weld.state import Store
from weld.worker import FakeWorker, Result

from test_factory import APPROVE, PASS, PLAN, builder, make_repo

BRIEF = "Add subtract to app.py"
SUMMARY = {"summary": "The run added subtract to app.py. The evaluator passed it at once.", "decisions": ["subtract takes two numbers"]}
NO_PLAN = {"spec": "nothing", "features": []}          # the planner's answer with no features: the plan fails


def factory(root: Path, answers: list, summaries: list | None = None, gates: Gates | None = None, **kw) -> Factory:
    summariser = FakeWorker(summaries if summaries is not None else [SUMMARY])
    return Factory(Project.load(root), FakeWorker(answers), gates or Gates(), say=lambda *_: None, summariser=summariser, **kw)


def entries(root: Path) -> list[Path]:
    d = memory.memory_dir(root)
    return sorted(p for p in d.glob("*.json")) if d.exists() else []


def index_lines(root: Path) -> list[dict]:
    path = memory.memory_dir(root) / "index.jsonl"
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


def events(f: Factory, run_id: str, name: str) -> list[dict]:
    return [e for e in f.store.events(run_id) if e["event"] == name]


def cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(list(argv))
    return code, out.getvalue()


def entry(run_id: str, title: str, summary: str, ended: float, outcome: str = "merged") -> dict:
    """A hand-made memory entry, as an earlier run would have left it."""
    return {"id": run_id, "item": title, "title": title, "outcome": outcome, "note": "", "started": ended - 60, "ended": ended,
            "duration_s": 60.0, "cost_usd": 0.1, "summary": summary, "decisions": [], "plan_rounds": 1, "features": [],
            "sent_back": [], "files": ["app.py"], "diff_stat": "", "merge_sha": "", "used": [], "used_by": []}


class EndedRunTests(unittest.TestCase):
    def test_a_merged_run_leaves_one_entry_one_index_line_and_a_written_event(self):
        root = make_repo()
        f = factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start(BRIEF))
        self.assertEqual(s.phase, "merged")
        self.assertEqual([p.name for p in entries(root)], [f"{s.id}.json"])
        e = memory.load(root, s.id)
        self.assertEqual(e["outcome"], "merged")
        self.assertEqual(e["summary"], SUMMARY["summary"])
        self.assertEqual(e["decisions"], SUMMARY["decisions"])
        self.assertEqual(e["files"], ["app.py"])
        self.assertTrue(e["merge_sha"])
        self.assertEqual([l["id"] for l in index_lines(root)], [s.id])
        written = events(f, s.id, "memory.written")
        self.assertEqual(len(written), 1)
        self.assertEqual((written[0]["id"], written[0]["outcome"], written[0]["replaced"]), (s.id, "merged", False))
        call = f.summariser.calls[0]                      # one session, no tools, three turns, the summary's schema
        self.assertEqual(len(f.summariser.calls), 1)
        self.assertEqual((call["tools"], call["max_turns"], call["schema"]), ([], 3, memory.SUMMARY_SCHEMA))

    def test_the_summarisers_cost_is_in_the_log_but_not_in_the_entry_or_the_run(self):
        root = make_repo()
        f = factory(root, [PLAN, APPROVE, builder(), PASS])
        spent_before = f.budget.spent
        s = f.resume(f.start(BRIEF))
        done = events(f, s.id, "agent.done")
        mine = [d for d in done if d["role"] == "summariser"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["cost_usd"], 0.01)
        run_cost = round(sum(d["cost_usd"] for d in done if d["role"] != "summariser"), 4)
        self.assertEqual(run_cost, 0.04)                  # planner, reviewer, builder, evaluator
        self.assertEqual(memory.load(root, s.id)["cost_usd"], run_cost)
        self.assertAlmostEqual(s.cost_usd, run_cost)
        self.assertAlmostEqual(f.store.load(s.id).cost_usd, run_cost)
        self.assertAlmostEqual(f.budget.spent - spent_before, 0.05, msg="the summariser is charged to the day's budget")

    def test_a_failed_plan_leaves_a_failed_entry(self):
        root = make_repo()
        f = factory(root, [NO_PLAN])
        with self.assertRaises(Stop):
            f.start(BRIEF)
        s = f.last_run
        self.assertEqual(s.phase, "failed")
        self.assertEqual([p.name for p in entries(root)], [f"{s.id}.json"])
        self.assertEqual(memory.load(root, s.id)["outcome"], "failed")
        self.assertEqual(len(index_lines(root)), 1)
        self.assertEqual(len(events(f, s.id, "memory.written")), 1)

    def test_a_merge_answered_no_leaves_a_stopped_entry(self):
        root = make_repo()
        f = factory(root, [PLAN, APPROVE, builder(), PASS], gates=Gates({"merge"}, ask=lambda q: "no"))
        with contextlib.redirect_stdout(io.StringIO()):   # the gate prints its summary
            s = f.resume(f.start(BRIEF))
        self.assertEqual(s.phase, "stopped")
        self.assertEqual([p.name for p in entries(root)], [f"{s.id}.json"])
        self.assertEqual(memory.load(root, s.id)["outcome"], "stopped")
        self.assertEqual(memory.load(root, s.id)["note"], "merge rejected; branch left in place")
        self.assertEqual(memory.load(root, s.id)["files"], ["app.py"], "the files come from the run's branch")
        self.assertEqual(len(index_lines(root)), 1)
        self.assertEqual(len(events(f, s.id, "memory.written")), 1)

    def test_a_budget_pause_leaves_no_entry(self):
        root = make_repo()
        f = factory(root, [PLAN, APPROVE, builder(), PASS], budget=Budget(1.0, 1.0))
        s = f.start(BRIEF)
        self.assertEqual(s.phase, "planning")
        self.assertIsNotNone(f.paused)
        self.assertEqual(entries(root), [])
        self.assertEqual(events(f, s.id, "memory.written"), [])
        self.assertEqual(f.summariser.calls, [])

    def test_a_gate_answered_wait_leaves_no_entry(self):
        root = make_repo()
        f = factory(root, [PLAN, APPROVE, builder(), PASS], gates=Gates({"spec"}, ask=lambda q: "wait"))
        with contextlib.redirect_stdout(io.StringIO()):
            s = f.resume(f.start(BRIEF))
        self.assertEqual(s.phase, "awaiting-spec")
        self.assertEqual(entries(root), [])
        self.assertEqual(events(f, s.id, "memory.written"), [])
        self.assertEqual(f.summariser.calls, [])

    def test_an_exams_case_run_writes_no_memory(self):
        root = make_repo()
        store = Store(root, runs_dir=root / ".weld" / "exams" / "x" / "runs")
        f = factory(root, [NO_PLAN], store=store)
        with self.assertRaises(Stop):
            f.start(BRIEF)
        self.assertEqual(entries(root), [])
        self.assertEqual(f.summariser.calls, [])

    def test_nothing_under_factory_shows_in_git_status(self):
        root = make_repo()
        f = factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start(BRIEF))
        self.assertTrue(memory.load(root, s.id))
        status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=root,
                                capture_output=True, text=True, check=True).stdout
        self.assertEqual([l for l in status.splitlines() if ".weld" in l], [])


class FailedPlanStopTests(unittest.TestCase):
    """Whatever happens to the memory, a failed plan stops the run in the same way."""

    def stop_message(self, f: Factory) -> str:
        with self.assertRaises(Stop) as cm:
            f.start(BRIEF)
        return str(cm.exception)

    def test_the_same_stop_when_writing_raises_or_the_summariser_fails(self):
        plain = self.stop_message(factory(make_repo(), [NO_PLAN]))
        self.assertTrue(plain.startswith("the planner gave no usable plan"))

        root = make_repo()
        f = factory(root, [NO_PLAN])
        with mock.patch("weld.memory.write", side_effect=RuntimeError("disk full")):
            self.assertEqual(self.stop_message(f), plain)
        failed = events(f, f.last_run.id, "memory.failed")
        self.assertEqual(len(failed), 1)
        self.assertIn("disk full", failed[0]["error"])
        self.assertEqual(entries(root), [])
        self.assertEqual(f.last_run.phase, "failed")
        self.assertEqual(f.store.load(f.last_run.id).note, plain)

        root = make_repo()
        f = factory(root, [NO_PLAN], summaries=[Result(text="", cost_usd=0.02, turns=1, ok=False, error="it broke")])
        self.assertEqual(self.stop_message(f), plain)
        e = memory.load(root, f.last_run.id)
        self.assertEqual(e["summary"], memory.fallback(e)["summary"])
        self.assertTrue(e["summary"].startswith("Add subtract to app.py: failed. 0 of 0 features passed."))
        self.assertEqual(e["decisions"], [])
        self.assertEqual(f.store.load(f.last_run.id).note, plain)

    def run_cli(self, f: Factory) -> tuple[int, str]:
        with mock.patch("weld.cli._factory", return_value=f):
            return cli("run", str(f.p.root), "-b", BRIEF)

    def test_factory_run_prints_stopped_and_returns_1_in_all_three_cases(self):
        f = factory(make_repo(), [NO_PLAN])
        code, out = self.run_cli(f)
        plain = f.last_run.note
        self.assertEqual((code, out.strip()), (1, f"stopped: {plain}"))
        self.assertTrue(memory.load(f.p.root, f.last_run.id))

        f = factory(make_repo(), [NO_PLAN])
        with mock.patch("weld.memory.write", side_effect=RuntimeError("disk full")):
            code, out = self.run_cli(f)
        self.assertEqual((code, out.strip()), (1, f"stopped: {plain}"))

        f = factory(make_repo(), [NO_PLAN], summaries=[Result(text="", cost_usd=0, turns=0, ok=False, error="it broke")])
        code, out = self.run_cli(f)
        self.assertEqual((code, out.strip()), (1, f"stopped: {plain}"))
        self.assertEqual(memory.load(f.p.root, f.last_run.id)["decisions"], [])


class PromptTests(unittest.TestCase):
    def test_with_no_memory_the_prompts_are_exactly_as_before(self):
        root = make_repo()
        self.assertFalse(memory.memory_dir(root).exists())
        f = factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start(BRIEF))
        p = f.p
        planner = roles.prompt("planner", name=p.name, test=p.test, protected=", ".join(p.protected_paths()), brief=BRIEF,
                               scenarios=roles.scenarios_text(p))
        feat = s.features[0]
        builder_ = roles.prompt("builder", name=p.name, test=p.test, checks="; ".join(p.check) or "none", protected=", ".join(p.protected_paths()),
                                spec=s.spec, feature_id=feat.id, feature_title=feat.title,
                                acceptance="\n".join(f"- {a}" for a in feat.acceptance), feedback="")
        calls = f.worker.calls
        self.assertEqual(calls[0]["prompt"], planner + "" + Factory.SLANTS[0])   # no feedback in the first round
        self.assertEqual(calls[2]["prompt"], builder_)
        self.assertEqual(events(f, s.id, "memory.read"), [])

    def six_entries(self, root: Path) -> list[str]:
        """Six earlier runs about subtract, each summary 90 words long, so only four fit in 400 words."""
        ids = []
        now = time.time()
        for i in range(6):
            rid = f"20261201-10000{i}-000{i}"
            words = " ".join(["subtract"] + [f"filler{i}w{n}" for n in range(89)])
            memory.write(root, entry(rid, f"Subtract work {i}", words, ended=now - 1000 + i))
            ids.append(rid)
        return ids

    @staticmethod
    def learned(prompt: str) -> list[str]:
        """The summary lines of the memory block in a prompt."""
        after = prompt.split(recall.HEAD, 1)[1]
        return [l for l in after.splitlines() if l.startswith("- Subtract work ")]

    def test_relevant_entries_are_given_to_the_planner_and_the_builder(self):
        root = make_repo()
        self.six_entries(root)
        f = factory(root, [PLAN, APPROVE, builder(), PASS])
        s = f.resume(f.start(BRIEF))
        self.assertEqual(s.phase, "merged")
        planner, builder_ = f.worker.calls[0]["prompt"], f.worker.calls[2]["prompt"]
        for prompt in (planner, builder_):
            self.assertIn("What earlier runs learned", prompt)
            lines = self.learned(prompt)
            self.assertTrue(1 <= len(lines) <= 5)
            self.assertLessEqual(sum(len(l.split("): ", 1)[1].split()) for l in lines), 400)
        reads = events(f, s.id, "memory.read")
        by_role = {e["role"]: e for e in reads}
        self.assertEqual(sorted(by_role), ["builder", "planner"])
        shown = lambda prompt: [l[2:].split(" (", 1)[0] for l in self.learned(prompt)]
        titles = {e["id"]: e["title"] for e in memory.index(root)}
        self.assertEqual([titles[i] for i in by_role["planner"]["ids"]], shown(planner))
        self.assertEqual([titles[i] for i in by_role["builder"]["ids"]], shown(builder_))
        self.assertEqual(by_role["builder"]["feature"], "f1")
        self.assertNotIn("feature", by_role["planner"])
        self.assertNotIn(s.id, by_role["planner"]["ids"])
        self.assertEqual(memory.load(root, s.id)["used"], sorted(set(by_role["planner"]["ids"]) | set(by_role["builder"]["ids"])))

    def test_a_run_that_read_an_entry_is_recorded_on_both_sides(self):
        root = make_repo()
        a = factory(root, [PLAN, APPROVE, builder(), PASS])
        sa = a.resume(a.start(BRIEF))
        self.assertEqual(memory.load(root, sa.id)["used"], [])
        b = factory(root, [NO_PLAN], summaries=[{"summary": "Nothing was planned.", "decisions": []}])
        with self.assertRaises(Stop):
            b.start("Make subtract in app.py check its arguments")
        sb = b.last_run
        self.assertEqual(memory.load(root, sb.id)["used"], [sa.id])
        self.assertEqual(memory.load(root, sa.id)["used_by"], [sb.id])
        self.assertEqual(memory.load(root, sa.id)["outcome"], "merged", "the entry it read is otherwise unchanged")


class ReplaceTests(unittest.TestCase):
    def test_a_stopped_entry_is_replaced_when_the_run_is_carried_on_to_merge(self):
        root = make_repo()
        f = factory(root, [PLAN, APPROVE, builder(), PASS], summaries=[SUMMARY, SUMMARY],
                    gates=Gates({"merge"}, ask=lambda q: "no"))
        with contextlib.redirect_stdout(io.StringIO()):
            s = f.resume(f.start(BRIEF))
        self.assertEqual(memory.load(root, s.id)["outcome"], "stopped")
        path = memory.memory_dir(root) / f"{s.id}.json"
        old = json.loads(path.read_text())
        old["used_by"] = ["20261215-090000-abcd"]          # a later run read it meanwhile
        path.write_text(json.dumps(old))
        s.phase = "merged"
        f._remember(s)
        self.assertEqual([p.name for p in entries(root)], [f"{s.id}.json"])
        e = memory.load(root, s.id)
        self.assertEqual(e["outcome"], "merged")
        self.assertEqual(e["used_by"], ["20261215-090000-abcd"])
        self.assertEqual([l["id"] for l in index_lines(root)], [s.id])
        self.assertEqual(memory.index(root)[0]["outcome"], "merged")
        self.assertEqual([w["replaced"] for w in events(f, s.id, "memory.written")], [False, True])

    def test_a_final_entry_is_not_written_again_and_costs_no_session(self):
        root = make_repo()
        f = factory(root, [PLAN, APPROVE, builder(), PASS], summaries=[SUMMARY, SUMMARY])
        s = f.resume(f.start(BRIEF))
        before = (memory.memory_dir(root) / f"{s.id}.json").read_text()
        f.resume(s)                                        # a merged run resumed: nothing to do
        self.assertEqual((memory.memory_dir(root) / f"{s.id}.json").read_text(), before)
        self.assertEqual(len(f.summariser.calls), 1)
        self.assertEqual(len(events(f, s.id, "memory.written")), 1)


class CliSummariserTests(unittest.TestCase):
    def test_the_real_worker_writes_summaries_and_a_scripted_one_does_not(self):
        from weld import cli as climod
        from weld.worker import Worker
        root = make_repo()
        args = SimpleNamespace(worker="claude", gate="", budget=None, model=None)
        f = climod._factory(args, Project.load(root))
        self.assertIsInstance(f.summariser, Worker)
        self.assertIs(f.summariser, f.worker)
        args = SimpleNamespace(worker="fake", script=None, gate="", budget=None, model=None)
        self.assertIsNone(climod._factory(args, Project.load(root)).summariser)


if __name__ == "__main__":
    unittest.main()
