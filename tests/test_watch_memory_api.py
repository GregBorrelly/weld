"""The dashboard's memory endpoints: the index, one entry, a run's timeline and the change a merged run made.
All are read-only GETs on the loopback server; anything unknown or malformed is a 404."""
from __future__ import annotations

import http.client
import importlib.util
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from weld import memory
from weld.state import RunState, Store
from weld.watch import DIFF_LIMIT, event_text, make_server

REPO = Path(__file__).resolve().parent.parent


def load_script():
    spec = importlib.util.spec_from_file_location("screenshot_script_memory_api", REPO / "scripts" / "screenshot.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


class Served(unittest.TestCase):
    """A make_server on `self.root` (set by setUp before calling serve)."""

    def serve(self):
        self.server = make_server(self.root, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def req(self, method: str, path: str, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            c.request(method, path, body=body)
            r = c.getresponse()
            return r.status, r, r.read()
        finally:
            c.close()

    def get_json(self, path: str):
        status, r, body = self.req("GET", path)
        self.assertEqual(status, 200, path)
        self.assertTrue(r.getheader("Content-Type").startswith("application/json"))
        return json.loads(body)


class FixtureEndpoints(Served):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "fixture"
        load_script().make_fixture(self.root)
        self.serve()

    def test_memory_index_newest_first(self):
        entries = self.get_json("/api/memory")["entries"]
        # each entry also carries `tokens` (added at request time, not stored); everything else is the index
        plain = [{k: v for k, v in e.items() if k != "tokens"} for e in entries]
        self.assertEqual(plain, memory.index(self.root))
        self.assertGreaterEqual(len(entries), 3)
        ended = [e["ended"] for e in entries]
        self.assertEqual(ended, sorted(ended, reverse=True))
        for e in entries:
            self.assertEqual(set(e), set(memory.INDEX_FIELDS) | {"tokens"})

    def test_one_entry(self):
        rid = memory.index(self.root)[0]["id"]
        self.assertEqual(self.get_json(f"/api/memory/{rid}"), memory.load(self.root, rid))

    def test_unknown_or_malformed_entry_is_404(self):
        for path in ("/api/memory/20990101-000000-zzzz", "/api/memory/..%2Findex", "/api/memory/.hidden",
                     "/api/memory/a/b", "/api/memory/", "/api/memory/index.jsonl"):
            with self.subTest(path):
                self.assertEqual(self.req("GET", path)[0], 404)

    def test_run_events_in_plain_words(self):
        store = Store(self.root, create=False)
        for p in sorted((self.root / ".weld" / "runs").iterdir()):
            with self.subTest(p.name):
                events = store.events(p.name)
                got = self.get_json(f"/api/runs/{p.name}/events")["events"]
                self.assertEqual(got, [{"t": e["t"], "event": e["event"], "text": event_text(e)} for e in events])
                self.assertTrue(got)

    def test_events_of_a_malformed_or_unknown_run_is_404(self):
        for path in ("/api/runs/..%2F..%2Fetc/events", "/api/runs/.x/events", "/api/runs/a%20b/events",
                     "/api/runs/20990101-000000-zzzz/events", "/api/runs//events"):
            with self.subTest(path):
                self.assertEqual(self.req("GET", path)[0], 404)

    def test_diff_without_merge_sha_is_404(self):
        # the fixture is not a git repository and its entries record no merge commit
        for line in memory.index(self.root):
            with self.subTest(line["outcome"]):
                self.assertEqual(self.req("GET", f"/api/runs/{line['id']}/diff")[0], 404)
        self.assertEqual(self.req("GET", "/api/runs/20990101-000000-zzzz/diff")[0], 404)

    def test_head_answers_without_a_body(self):
        status, r, body = self.req("HEAD", "/api/memory")
        self.assertEqual((status, body), (200, b""))
        self.assertGreater(int(r.getheader("Content-Length")), 0)

    def test_writes_are_refused_and_change_nothing(self):
        before = {str(p): p.stat().st_mtime_ns for p in self.root.rglob("*")}
        rid = memory.index(self.root)[0]["id"]
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            for path in ("/api/memory", f"/api/memory/{rid}"):
                with self.subTest(method=method, path=path):
                    status, r, _ = self.req(method, path, body=b"{}")
                    self.assertEqual(status, 405)
                    self.assertEqual(r.getheader("Allow"), "GET, HEAD")
        self.assertEqual({str(p): p.stat().st_mtime_ns for p in self.root.rglob("*")}, before)

    def test_bound_to_loopback_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        code = make_server.__code__
        self.assertNotIn("host", code.co_varnames[:code.co_argcount])


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class DiffEndpoint(Served):
    """A real git repository with a merge commit, recorded as an entry's merge_sha."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.email", "t@example.com")
        git(root, "config", "user.name", "T")
        (root / "app.py").write_text("def add(a, b):\n    return a + b\n")
        git(root, "add", "app.py")
        git(root, "commit", "-qm", "start")
        git(root, "checkout", "-qb", "factory/x")
        (root / "app.py").write_text("def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n")
        (root / "big.txt").write_text("".join(f"line {i:07d} of a long file\n" for i in range(12000)))
        git(root, "add", "-A")
        git(root, "commit", "-qm", "sub")
        git(root, "checkout", "-q", "main")
        (root / "README").write_text("readme\n")
        git(root, "add", "README")
        git(root, "commit", "-qm", "readme")
        git(root, "merge", "-q", "--no-ff", "-m", "merge factory/x", "factory/x")
        self.sha = git(root, "rev-parse", "HEAD")
        self.store = Store(root)
        self.merged = self.entry("20261216-100000-aaaa", "merged", self.sha)
        self.unmerged = self.entry("20261216-110000-bbbb", "failed", "")
        self.serve()

    def entry(self, rid: str, phase: str, sha: str) -> str:
        state = RunState(id=rid, project="p", brief="add sub", created=1_700_000_000.0, phase=phase)
        e = memory.facts(self.root, state, [])
        e["merge_sha"] = sha
        memory.write(self.root, e)
        return rid

    def test_diff_of_the_merge_commit(self):
        d = self.get_json(f"/api/runs/{self.merged}/diff")
        self.assertEqual(d["sha"], self.sha)
        self.assertIn("app.py", d["stat"])
        self.assertNotIn("README", d["stat"])            # only what the merge brought in, against its first parent
        self.assertIn("+def sub(a, b):", d["patch"])
        self.assertIn("+    return a - b", d["patch"])

    def test_a_long_patch_is_cut(self):
        d = self.get_json(f"/api/runs/{self.merged}/diff")
        full = git(self.root, "diff", f"{self.sha}^1", self.sha)
        self.assertGreater(len(full), DIFF_LIMIT)
        self.assertEqual(DIFF_LIMIT, 200000)
        self.assertEqual(len(d["patch"]), DIFF_LIMIT)
        self.assertTrue(d["cut"])
        self.assertTrue(full.startswith(d["patch"]))

    def test_a_short_patch_is_whole(self):
        git(self.root, "checkout", "-qb", "factory/y")
        (self.root / "app.py").write_text("def add(a, b):\n    return b + a\n")
        git(self.root, "commit", "-qam", "small")
        git(self.root, "checkout", "-q", "main")
        git(self.root, "merge", "-q", "--no-ff", "-m", "merge factory/y", "factory/y")
        sha = git(self.root, "rev-parse", "HEAD")
        rid = self.entry("20261216-120000-cccc", "merged", sha)
        d = self.get_json(f"/api/runs/{rid}/diff")
        self.assertFalse(d["cut"])
        self.assertEqual(d["patch"].rstrip("\n"), git(self.root, "diff", f"{sha}^1", sha))

    def test_no_merge_sha_or_no_entry_is_404(self):
        self.assertEqual(self.req("GET", f"/api/runs/{self.unmerged}/diff")[0], 404)
        self.assertEqual(self.req("GET", "/api/runs/20261216-130000-dddd/diff")[0], 404)
        self.assertEqual(self.req("GET", "/api/runs/..%2Fx/diff")[0], 404)

    def test_a_sha_that_is_not_a_commit_id_never_reaches_git(self):
        rid = self.entry("20261216-140000-eeee", "merged", "--output=/tmp/x")
        self.assertEqual(self.req("GET", f"/api/runs/{rid}/diff")[0], 404)


if __name__ == "__main__":
    unittest.main()
