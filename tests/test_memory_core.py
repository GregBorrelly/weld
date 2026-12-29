"""The factory's memory, its core: facts from a run's records, the summariser call, redaction, writing and the index."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from weld import memory
from weld.state import Feature, RunState
from weld.worker import FakeWorker, Result

T0 = 1_700_000_000.0


def run_state(phase: str = "failed", **kw) -> RunState:
    f1 = Feature(id="f1", title="Add the thing", acceptance=["a", "b"], status="passed", attempts=2, verdicts=[
        {"pass": False, "score": 5, "summary": "tests fail", "issues": ["fix the tests"], "scenarios": [],
         "criteria": [{"n": 1, "criterion": "a", "met": True, "evidence": "tests/test_a.py"},
                      {"n": 2, "criterion": "b", "met": False, "evidence": "b is missing"}]},
        {"pass": True, "score": 10, "summary": "all good", "issues": [], "evaluator_pass": True,
         "criteria": [{"n": 1, "criterion": "a", "met": True, "evidence": "tests/test_a.py"},
                      {"n": 2, "criterion": "b", "met": True, "evidence": "factory/b.py:3"}]},
    ])
    f2 = Feature(id="f2", title="Another", acceptance=["c"], status="failed", attempts=1, verdicts=[
        {"pass": False, "score": 0, "summary": "check failed", "issues": ["the check exits 1"], "scenarios": []},
    ])
    d = dict(id="20261216-120000-abcd", project="p", brief="  Make   the thing\nwith more detail", created=T0,
             phase=phase, features=[f1, f2], note="")
    d.update(kw)
    return RunState(**d)


def events() -> list[dict]:
    return [
        {"t": T0 + 1, "event": "run.created"},
        {"t": T0 + 2, "event": "agent.start", "role": "planner"},
        {"t": T0 + 3, "event": "agent.done", "role": "planner", "cost_usd": 0.25},
        {"t": T0 + 4, "event": "spec.reviewed", "approve": False},
        {"t": T0 + 5, "event": "spec.reviewed", "approve": True},
        {"t": T0 + 6, "event": "agent.done", "role": "builder", "cost_usd": 1.125},
        {"t": T0 + 10.04, "event": "agent.done", "role": "evaluator", "cost_usd": 0.5},
    ]


def with_memory_events(evs: list[dict]) -> list[dict]:
    """The same log with the memory's own events and a summariser session mixed in, before and after the end."""
    out = list(evs)
    out.insert(2, {"t": T0 + 2.5, "event": "memory.read", "role": "planner", "ids": ["20261201-000000-bbbb", "20261130-000000-aaaa"]})
    out.insert(5, {"t": T0 + 5.5, "event": "memory.read", "role": "builder", "feature": "f1", "ids": ["20261201-000000-bbbb"]})
    out += [{"t": T0 + 50, "event": "agent.start", "role": "summariser"},
            {"t": T0 + 60, "event": "agent.done", "role": "summariser", "cost_usd": 0.9},
            {"t": T0 + 61, "event": "memory.written", "id": "x", "outcome": "failed", "replaced": False}]
    return out


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


class FactsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_memory_and_summariser_events_change_nothing(self):
        plain = memory.facts(self.root, run_state(), events())
        mixed = memory.facts(self.root, run_state(), with_memory_events(events()))
        for k in ("ended", "duration_s", "cost_usd", "plan_rounds"):
            self.assertEqual(plain[k], mixed[k], k)
        self.assertEqual(mixed["ended"], T0 + 10.04)
        self.assertEqual(mixed["duration_s"], 10.0)
        self.assertEqual(mixed["cost_usd"], round(0.25 + 1.125 + 0.5, 4))
        self.assertEqual(mixed["plan_rounds"], 2)

    def test_no_events_ends_at_creation(self):
        f = memory.facts(self.root, run_state(), [{"t": T0 + 9, "event": "memory.written"}])
        self.assertEqual((f["ended"], f["duration_s"], f["cost_usd"]), (T0, 0.0, 0.0))

    def test_used_features_and_sent_back(self):
        f = memory.facts(self.root, run_state(note="nothing passed"), with_memory_events(events()))
        self.assertEqual(f["used"], ["20261130-000000-aaaa", "20261201-000000-bbbb"])
        self.assertEqual(memory.facts(self.root, run_state(), events())["used"], [])
        self.assertEqual(f["title"], "Make the thing")
        self.assertEqual(f["item"], run_state().brief)
        self.assertEqual((f["outcome"], f["note"], f["started"]), ("failed", "nothing passed", T0))
        self.assertEqual([x["id"] for x in f["features"]], ["f1", "f2"])
        f1 = f["features"][0]
        self.assertEqual((f1["title"], f1["status"], f1["attempts"]), ("Add the thing", "passed", 2))
        self.assertEqual(len(f1["verdicts"]), 2)
        self.assertEqual(f1["verdicts"][0], {"pass": False, "score": 5, "summary": "tests fail", "issues": ["fix the tests"],
                                             "criteria": [{"n": 1, "criterion": "a", "met": True, "evidence": "tests/test_a.py"},
                                                          {"n": 2, "criterion": "b", "met": False, "evidence": "b is missing"}]})
        self.assertEqual(f1["verdicts"][1]["criteria"][1]["evidence"], "factory/b.py:3")
        self.assertEqual(f["features"][1]["verdicts"][0]["criteria"], [])
        self.assertEqual(f["sent_back"], [
            {"feature": "f1", "attempt": 1, "summary": "tests fail", "issues": ["fix the tests"]},
            {"feature": "f2", "attempt": 1, "summary": "check failed", "issues": ["the check exits 1"]},
        ])
        self.assertEqual((f["summary"], f["decisions"], f["used_by"], f["merge_sha"]), ("", [], [], ""))

    def test_title_is_cut_at_80_without_ellipsis(self):
        t = memory.title_of("word " * 40)
        self.assertEqual(len(t), 80)
        self.assertNotIn("…", t)

    def test_no_repo_no_branch_no_sha(self):
        f = memory.facts(self.root, run_state(), events())            # not even a git repository
        self.assertEqual((f["files"], f["diff_stat"]), ([], ""))
        git(self.root, "init", "-q")
        f = memory.facts(self.root, run_state(phase="stopped"), events())
        self.assertEqual((f["files"], f["diff_stat"]), ([], ""))

    def test_merged_run_lists_the_merge_commit_files(self):
        root = self.root
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.email", "t@example.com")
        git(root, "config", "user.name", "T")
        (root / "a.txt").write_text("a\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "first")
        git(root, "checkout", "-q", "-b", "weld/20261216-120000-abcd")
        (root / "pkg").mkdir()
        (root / "pkg" / "b.py").write_text("x = 1\n")
        (root / "a.txt").write_text("a\nb\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "work")
        git(root, "checkout", "-q", "main")
        (root / "c.txt").write_text("c\n")                           # main moves on, so the merge is a real one
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "other")
        branch_facts = memory.facts(root, run_state(phase="stopped"), events())
        self.assertEqual(sorted(branch_facts["files"]), ["a.txt", "pkg/b.py"])
        git(root, "merge", "-q", "--no-ff", "-m", "merge", "weld/20261216-120000-abcd")
        sha = git(root, "rev-parse", "--short", "HEAD")
        evs = events() + [{"t": T0 + 11, "event": "run.merged", "sha": sha}]
        f = memory.facts(root, run_state(phase="merged"), evs)
        self.assertEqual(sorted(f["files"]), ["a.txt", "pkg/b.py"])
        self.assertIn("pkg/b.py", f["diff_stat"])
        self.assertTrue(f["diff_stat"])
        self.assertEqual(f["merge_sha"], sha)

    def test_git_error_gives_nothing(self):
        git(self.root, "init", "-q")
        evs = events() + [{"t": T0 + 11, "event": "run.merged", "sha": "deadbeef"}]
        f = memory.facts(self.root, run_state(phase="merged"), evs)
        self.assertEqual((f["files"], f["diff_stat"]), ([], ""))


class SummariseTests(unittest.TestCase):
    def facts(self, **kw) -> dict:
        f = memory.facts(Path(tempfile.gettempdir()), run_state(), events())
        f["files"] = ["a.py", "b.py", "c.py"]
        f.update(kw)
        return f

    def test_session_answer_is_used(self):
        w = FakeWorker([{"summary": "It added a thing.  It failed f2.", "decisions": ["Use stdlib only."]}])
        call = lambda prompt: w.run(Path("."), prompt, tools=[], max_turns=3, schema=memory.SUMMARY_SCHEMA)
        out = memory.summarise(call, self.facts(), "THE SPEC TEXT")
        self.assertEqual(out, {"summary": "It added a thing. It failed f2.", "decisions": ["Use stdlib only."]})
        prompt = w.calls[0]["prompt"]
        for text in ("THE SPEC TEXT", "tests fail", "fix the tests", "factory/b.py:3", "failed", "three to five"):
            self.assertIn(text, prompt)
        self.assertNotIn("{spec}", prompt)
        self.assertNotIn("{features}", prompt)

    def test_fallback(self):
        want = {"summary": "Make the thing: failed. 1 of 2 features passed. 3 files changed.", "decisions": []}

        def boom(prompt):
            raise RuntimeError("budget spent")

        self.assertEqual(memory.summarise(boom, self.facts(), "spec"), want)
        bad = Result(text='{"summary": "x", "decisions": []}', cost_usd=0.1, turns=1, ok=False, error="it broke")
        self.assertEqual(memory.summarise(lambda p: bad, self.facts(), "spec"), want)
        for text in ("not json at all", '{"decisions": []}', '{"summary": "", "decisions": []}', '{"summary": "x", "decisions": "no"}'):
            r = Result(text=text, cost_usd=0.1, turns=1, ok=True)
            self.assertEqual(memory.summarise(lambda p, r=r: r, self.facts(), "spec"), want, text)

    def test_fallback_carries_the_note(self):
        out = memory.summarise(lambda p: None, self.facts(note="nothing passed"), "spec")
        self.assertEqual(out["summary"], "Make the thing: failed. 1 of 2 features passed. 3 files changed. nothing passed.")

    def test_schema(self):
        self.assertEqual(memory.SUMMARY_SCHEMA["required"], ["summary", "decisions"])
        self.assertEqual(memory.SUMMARY_SCHEMA["properties"]["decisions"]["type"], "array")

    def test_prompt_file_says_what_to_use(self):
        text = (Path(memory.__file__).parent / "prompts" / "summariser.md").read_text()
        self.assertIn("Use only the spec, the verdicts", text)
        self.assertIn("diff stat", text)
        self.assertIn("three to five", text)


class RedactTests(unittest.TestCase):
    ENV = {"API_TOKEN": "abcd1234efgh", "MY_KEY": "short", "GIT_AUTHOR_NAME": "Greg Somebody", "HOME": "/home/someone"}

    def test_redact(self):
        key = "sk-ant-" + "abcdefghijkl"
        obj = {"a": "token abcd1234efgh here", "abcd1234efgh": ["xxabcd1234efghyy", "https://u:abcd1234efgh@host/x"],
               "n": 3, "nested": {"k": "short and Greg Somebody", "key": f"the key {key}!"}, "home": "/home/someone"}
        out = memory.redact(obj, env=self.ENV)
        self.assertEqual(out["a"], "token [redacted] here")
        self.assertIn("abcd1234efgh", out)                            # keys are left as they are
        self.assertEqual(out["abcd1234efgh"], ["xx[redacted]yy", "https://u:[redacted]@host/x"])
        self.assertEqual(out["n"], 3)
        self.assertEqual(out["nested"]["k"], "short and Greg Somebody")
        self.assertEqual(out["nested"]["key"], "the key [redacted]!")
        self.assertEqual(out["home"], "/home/someone")
        self.assertEqual(obj["a"], "token abcd1234efgh here")       # a copy: the original is untouched

    def test_secret_names(self):
        env = {"GITHUB_AUTH": "aaaaaaaaaa", "db_password": "bbbbbbbbbb", "X_CREDENTIALS": "cccccccccc",
               "GIT_AUTHOR_EMAIL": "dddddddddd", "PATH": "eeeeeeeeee"}
        self.assertEqual(sorted(memory.secrets(env)), ["aaaaaaaaaa", "bbbbbbbbbb", "cccccccccc"])


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dir = self.root / ".weld" / "memory"

    def tearDown(self):
        self.tmp.cleanup()

    def entry(self, rid="20261216-120000-abcd", outcome="merged", ended=T0, **kw) -> dict:
        e = {"id": rid, "title": "t " + rid, "outcome": outcome, "ended": ended, "duration_s": 1.0, "cost_usd": 0.5,
             "summary": "s", "files": ["a.py"], "used": [], "used_by": [], "features": []}
        e.update(kw)
        return e

    def index_lines(self) -> list[dict]:
        return [json.loads(l) for l in (self.dir / "index.jsonl").read_text().splitlines()]

    def test_first_write_then_final(self):
        for rid, outcome in (("20261216-120006-abcd", "merged"), ("20261216-120007-abcd", "failed")):
            self.assertTrue(memory.write(self.root, self.entry(rid, outcome)))
            path = self.dir / f"{rid}.json"
            self.assertTrue(path.exists())
            lines = [l for l in self.index_lines() if l["id"] == rid]
            self.assertEqual(len(lines), 1)
            self.assertEqual(set(lines[0]), set(memory.INDEX_FIELDS))
            before = (path.read_text(), (self.dir / "index.jsonl").read_text())
            self.assertFalse(memory.write(self.root, self.entry(rid, "stopped", summary="other")))
            self.assertEqual((path.read_text(), (self.dir / "index.jsonl").read_text()), before)
        self.assertEqual(len(self.index_lines()), 2)
        self.assertEqual(memory.load(self.root, "20261216-120006-abcd")["outcome"], "merged")
        self.assertIsNone(memory.load(self.root, "20990101-000000-ffff"))

    def test_stopped_is_replaced(self):
        rid = "20261216-120000-abcd"
        memory.write(self.root, self.entry("20261215-000000-aaaa", "failed", ended=T0 - 5))
        self.assertTrue(memory.write(self.root, self.entry(rid, "stopped", used_by=["20261217-000000-cccc"])))
        self.assertTrue(memory.write(self.root, self.entry(rid, "merged", ended=T0 + 9, summary="new",
                                                           used_by=["20261218-000000-dddd"])))
        e = memory.load(self.root, rid)
        self.assertEqual((e["outcome"], e["summary"]), ("merged", "new"))
        self.assertEqual(e["used_by"], ["20261217-000000-cccc", "20261218-000000-dddd"])
        lines = [l for l in self.index_lines() if l["id"] == rid]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["outcome"], "merged")
        self.assertEqual(len(self.index_lines()), 2)
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

    def test_write_redacts(self):
        import os
        os.environ["MEMORY_TEST_SECRET_TOKEN"] = "zzzz9999yyyy"
        try:
            memory.write(self.root, self.entry(summary="leaked zzzz9999yyyy", item="sk-ant-abcdefghijklmn"))
        finally:
            del os.environ["MEMORY_TEST_SECRET_TOKEN"]
        text = (self.dir / "20261216-120000-abcd.json").read_text() + (self.dir / "index.jsonl").read_text()
        self.assertNotIn("zzzz9999yyyy", text)
        self.assertNotIn("sk-ant-abcdefghijklmn", text)
        self.assertIn("leaked [redacted]", text)

    def test_index(self):
        self.assertEqual(memory.index(self.root), [])                 # no .weld/memory at all
        self.assertFalse(self.dir.exists())
        memory.write(self.root, self.entry("20261216-000001-aaaa", ended=T0 + 1))
        memory.write(self.root, self.entry("20261216-000003-cccc", ended=T0 + 3))
        with (self.dir / "index.jsonl").open("a") as f:
            f.write("{not json\n")
            f.write("[1, 2]\n")
        memory.write(self.root, self.entry("20261216-000002-bbbb", ended=T0 + 2))
        self.assertEqual([l["id"] for l in memory.index(self.root)],
                         ["20261216-000003-cccc", "20261216-000002-bbbb", "20261216-000001-aaaa"])

    def test_index_last_line_per_id_wins(self):
        memory.write(self.root, self.entry("20261216-000001-aaaa", ended=T0 + 1))
        with (self.dir / "index.jsonl").open("a") as f:
            f.write(json.dumps({"id": "20261216-000001-aaaa", "outcome": "failed", "ended": T0 + 1}) + "\n")
        lines = memory.index(self.root)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["outcome"], "failed")


if __name__ == "__main__":
    unittest.main()
