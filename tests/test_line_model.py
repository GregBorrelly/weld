"""f2: `weld/line.py` turns one run, its event log and the jobs into the line's stations, tokens, lanes,
counts and table rows, and `snapshot()` exposes it as `snap["line"]`."""
from __future__ import annotations

import ast
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

from weld import watch
from weld.line import FULL_LANES, KINDS, STATES, line_model
from weld.state import Feature, RunState, Store
from weld.watch import STALL_SECONDS, focus_run, snapshot

REPO = Path(__file__).resolve().parent.parent
NOW = 1_800_000_000.0
MODEL_KEYS = {"mode", "run", "caption", "ceiling", "lanes", "lanes_text", "compressed", "stations", "tokens",
              "counts", "counts_text", "table_rows", "source", "team"}
STATION_KEYS = {"id", "kind", "lane", "label", "state", "count"}
TOKEN_KEYS = {"item", "feature", "title", "state", "at", "lane", "step", "who", "doing", "attempt", "since",
              "event", "waits_for"}
ROW_KEYS = {"group", "item", "work", "step", "who", "doing", "attempt", "since", "state"}


def feat(fid, status="pending", after=(), title=None, verdicts=0, attempts=0):
    return {"id": fid, "title": title or f"Feature {fid}", "status": status, "attempts": attempts,
            "after": list(after) if after is not None else None, "verdicts_count": verdicts}


def run(features=(), phase="building", rid="r1", note="", **extra):
    r = {"id": rid, "title": f"Run {rid}", "phase": phase, "note": note, "features": list(features),
         "station": "build" if phase == "building" else None, "created": NOW - 1000, "on_line": True,
         "active": None, "activity": "", "activity_t": None, "last_event_t": None}
    r.update(extra)
    return r


def model(r, events=(), ceiling=30, jobs=(), also=(), now=NOW):
    return line_model(r, list(events), now, ceiling, STALL_SECONDS, list(jobs), list(also))


def fresh(t=NOW - 10):
    """A recent event, so nothing looks stalled."""
    return [{"t": t, "event": "agent.activity", "role": "builder", "what": "Edit x"}]


def token(m, fid):
    return next(t for t in m["tokens"] if t["feature"] == fid)


class ShapeTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(STATES, ("active", "slow", "passed", "failed", "idle"))
        self.assertEqual(FULL_LANES, 6)
        self.assertEqual(KINDS, ("research", "design", "pm", "backlog", "plan", "review", "split", "build", "judge",
                                 "combine", "merge", "main"))

    def check_shape(self, m):
        self.assertEqual(set(m), MODEL_KEYS)
        self.assertIn(m["mode"], ("idle", "run", "paused", "waiting", "job", "product", "choosing"))
        self.assertTrue(m["caption"])
        for s in m["stations"]:
            self.assertEqual(set(s), STATION_KEYS)
            self.assertIn(s["kind"], KINDS)
            self.assertIn(s["state"], ("active", "slow", "done", "idle"))
            self.assertEqual(s["count"], sum(t["at"] == s["id"] for t in m["tokens"]))
        ids = {s["id"] for s in m["stations"]}
        for t in m["tokens"]:
            self.assertEqual(set(t), TOKEN_KEYS)
            self.assertIn(t["state"], STATES)
            self.assertIn(t["at"], ids)
        for ln in m["lanes"]:
            self.assertEqual(set(ln), {"index", "busy", "features"})
        for row in m["table_rows"]:
            self.assertEqual(set(row), ROW_KEYS)
            self.assertIn(row["group"], ("run", "also", "jobs", "you"))
            self.assertIn(row["state"], STATES)
        self.assertEqual(set(m["counts"]), set(STATES))
        if m["run"] is not None:
            self.assertEqual(set(m["run"]), {"id", "title", "phase"})

    def test_every_key_and_value_set(self):
        feats = [feat("f1", "passed", verdicts=1), feat("f2", "building", attempts=1), feat("f3", "evaluating"),
                 feat("f4", after=["f2", "f3"]), feat("f5", "failed", verdicts=2), feat("f6", "skipped")]
        job = {"id": "j1", "kind": "design", "title": "a design", "status": "running", "line": "design: 1 of 3",
               "started": NOW - 60}
        other = run([feat("f1", "building")], rid="r2")
        waiting = run([feat("f1", "passed")], phase="awaiting-merge", rid="r3")
        for r in (run(feats), None, run([]), run(feats, phase="planning"), run(feats, phase="awaiting-merge"),
                  run(feats, note="paused: budget"), run([feat(f"f{i}") for i in range(9)])):
            with self.subTest(r=r and r["phase"]):
                self.check_shape(model(r, fresh(), jobs=[job], also=[other, waiting]))

    def test_station_order_full_and_compressed(self):
        m = model(run([feat("f1"), feat("f2")]), ceiling=2)
        self.assertEqual([s["id"] for s in m["stations"]],
                         ["backlog", "plan", "review", "split", "build-0", "judge-0", "build-1", "judge-1",
                          "combine", "merge", "main"])
        self.assertEqual(m["stations"][4]["label"], "Build · lane 1")
        m = model(run([feat(f"f{i}") for i in range(8)]), ceiling=30)
        self.assertEqual([s["id"] for s in m["stations"]],
                         ["backlog", "plan", "review", "split", "build", "judge", "combine", "merge", "main"])


class ImportTests(unittest.TestCase):
    def test_line_imports_only_the_stdlib(self):
        tree = ast.parse((REPO / "weld" / "line.py").read_text())
        names = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "no relative imports")
                names.append(node.module or "")
        for name in names:
            self.assertNotIn("weld", name)
            top = name.split(".")[0]
            self.assertIn(top, sys.stdlib_module_names | {"__future__"}, name)

    def test_stall_seconds_stays_in_watch(self):
        self.assertIsInstance(watch.STALL_SECONDS, int)
        self.assertNotIn("STALL_SECONDS", (REPO / "weld" / "line.py").read_text())


class LaneTests(unittest.TestCase):
    def test_four_independent_features_two_lanes(self):
        m = model(run([feat(f"f{i}") for i in range(1, 5)]), ceiling=2)
        self.assertEqual(len(m["lanes"]), 2)
        self.assertEqual(m["lanes"][0]["features"], ["f1", "f3"])
        self.assertEqual(m["lanes"][1]["features"], ["f2", "f4"])
        self.assertFalse(m["compressed"])

    def test_ceiling_one_gives_one_lane(self):
        m = model(run([feat(f"f{i}") for i in range(1, 5)]), ceiling=1)
        self.assertEqual(len(m["lanes"]), 1)
        self.assertEqual(m["lanes_text"], "1 lane in use · up to 1 at once")

    def test_eight_lanes_are_compressed(self):
        m = model(run([feat(f"f{i}") for i in range(1, 9)]), ceiling=30)
        self.assertEqual(len(m["lanes"]), 8)
        self.assertTrue(m["compressed"])
        self.assertEqual(token(m, "f1")["at"], "split")

    def test_after_none_is_one_lane(self):
        m = model(run([feat(f"f{i}", after=None) for i in range(1, 5)]), ceiling=30)
        self.assertEqual(len(m["lanes"]), 1)
        self.assertEqual(m["lanes_text"], "1 lane in use · up to 30 at once")

    def test_dependency_levels(self):
        feats = [feat("f1"), feat("f2", after=["f1"]), feat("f3", after=["f1"]), feat("f4", after=["f2", "f3"])]
        m = model(run(feats), ceiling=30)
        self.assertEqual(len(m["lanes"]), 2)
        self.assertEqual(m["lanes_text"], "2 lanes in use · up to 30 at once")

    def test_open_batch_sets_lanes(self):
        feats = [feat("f1"), feat("f2", "building"), feat("f3", "building"), feat("f4")]
        events = [{"t": NOW - 5, "event": "batch.start", "features": ["f3", "f2"]}]
        m = model(run(feats), events, ceiling=2)
        self.assertEqual(token(m, "f3")["lane"], 0)
        self.assertEqual(token(m, "f2")["lane"], 1)
        self.assertEqual(token(m, "f3")["at"], "build-0")
        self.assertTrue(m["lanes"][0]["busy"] and m["lanes"][1]["busy"])

    def test_closed_batch_is_ignored(self):
        feats = [feat("f1", "building"), feat("f2", "building")]
        events = [{"t": NOW - 9, "event": "batch.start", "features": ["f2", "f1"]},
                  {"t": NOW - 5, "event": "batch.done", "features": {}}]
        m = model(run(feats), events, ceiling=2)
        self.assertEqual(token(m, "f1")["lane"], 0)


class StatusTableTests(unittest.TestCase):
    def check(self, f, phase, at, state, step, ceiling=1, events=None):
        m = model(run([f], phase=phase), fresh() if events is None else events, ceiling=ceiling)
        t = m["tokens"][0]
        self.assertEqual((t["at"], t["state"], t["step"]), (at, state, step))
        return t

    def test_pending_never_started(self):
        t = self.check(feat("f1"), "building", "split", "idle", "not started")
        self.assertIsNone(t["since"])
        self.assertIsNone(t["event"])
        self.assertIsNone(t["lane"])

    def test_pending_sent_back(self):
        events = fresh() + [{"t": NOW - 30, "event": "feature.unlanded", "feature": "f1", "why": "did not combine"}]
        events.sort(key=lambda e: e["t"])
        t = self.check(feat("f1", verdicts=1, after=None), "building", "split", "slow", "not started", events=events)
        self.assertEqual(t["event"], "feature.unlanded")
        self.assertEqual(t["since"], NOW - 30)

    def test_building(self):
        t = self.check(feat("f1", "building", attempts=2), "building", "build-0", "active", "building")
        self.assertEqual((t["who"], t["attempt"], t["lane"]), ("the builder", 2, 0))

    def test_building_compressed(self):
        feats = [feat(f"f{i}", "building") for i in range(1, 9)]
        m = model(run(feats), fresh(), ceiling=30)
        self.assertEqual(token(m, "f1")["at"], "build")
        self.assertEqual(token(m, "f1")["lane"], 0)

    def test_building_stalled_is_slow(self):
        events = [{"t": NOW - STALL_SECONDS - 1, "event": "agent.start", "role": "builder"}]
        self.check(feat("f1", "building"), "building", "build-0", "slow", "building", events=events)
        m = model(run([feat("f1", "building")]), events)
        self.assertEqual(next(s for s in m["stations"] if s["id"] == "build-0")["state"], "slow")

    def test_evaluating(self):
        t = self.check(feat("f1", "evaluating"), "building", "judge-0", "active", "judging")
        self.assertEqual(t["who"], "the evaluator")

    def test_evaluating_stalled_is_slow(self):
        events = [{"t": NOW - STALL_SECONDS, "event": "agent.start", "role": "evaluator"}]
        self.check(feat("f1", "evaluating"), "building", "judge-0", "slow", "judging", events=events)

    def test_passed_merged(self):
        self.check(feat("f1", "passed"), "merged", "main", "passed", "merged")

    def test_passed_awaiting_merge(self):
        self.check(feat("f1", "passed"), "awaiting-merge", "merge", "passed", "waiting to merge")

    def test_passed_otherwise(self):
        self.check(feat("f1", "passed"), "building", "combine", "passed", "combining")

    def test_failed(self):
        feats = [feat("f1"), feat("f2", "failed", verdicts=2)]
        m = model(run(feats), fresh(), ceiling=2)
        t = token(m, "f2")
        self.assertEqual((t["at"], t["state"], t["step"]), ("judge-1", "failed", "failed"))

    def test_skipped(self):
        self.check(feat("f1", "skipped"), "building", "combine", "idle", "skipped")

    def test_waits_for_lists_unfinished_after_ids(self):
        feats = [feat("f1", "passed"), feat("f2", "building"), feat("f3", "evaluating"),
                 feat("f4", after=["f1", "f2", "f3"])]
        t = token(model(run(feats), fresh(), ceiling=2), "f4")
        self.assertEqual(t["waits_for"], ["f2", "f3"])
        self.assertEqual(t["step"], "waiting for f2, f3")

    def test_waits_for_after_none_is_every_earlier(self):
        feats = [feat("f1", "passed"), feat("f2", "building"), feat("f3", after=None)]
        self.assertEqual(token(model(run(feats), fresh()), "f3")["waits_for"], ["f2"])

    def test_waits_for_empty_unless_pending(self):
        feats = [feat("f1"), feat("f2", "building", after=["f1"])]
        self.assertEqual(token(model(run(feats), fresh()), "f2")["waits_for"], [])

    def test_counts(self):
        feats = [feat("f1", "passed"), feat("f2", "building"), feat("f3", "building"), feat("f4")]
        m = model(run(feats), fresh(), ceiling=2)
        self.assertEqual(m["counts"], {"active": 2, "slow": 0, "passed": 1, "failed": 0, "idle": 1})
        self.assertEqual(m["counts_text"], "2 being worked on · 1 passed · 1 not started")


class EventLogTests(unittest.TestCase):
    def test_token_events_come_from_the_log(self):
        feats = [feat("f1", "passed"), feat("f2", "building"), feat("f3", "evaluating"), feat("f4"),
                 feat("f5", verdicts=1)]
        events = [{"t": NOW - 100, "event": "batch.start", "features": ["f1", "f2", "f3"]},
                  {"t": NOW - 90, "event": "agent.start", "role": "builder", "feature": "f1"},
                  {"t": NOW - 80, "event": "feature.passed", "feature": "f1", "score": 8},
                  {"t": NOW - 70, "event": "agent.start", "role": "builder", "feature": "f2"},
                  {"t": NOW - 60, "event": "agent.start", "role": "evaluator", "feature": "f3"},
                  {"t": NOW - 50, "event": "feature.unlanded", "feature": "f5"},
                  {"t": NOW - 40, "event": "agent.activity", "role": "builder", "what": "Edit x"}]
        m = model(run(feats), events, ceiling=3)
        seen = 0
        for t in m["tokens"]:
            if t["event"] is None:
                self.assertIsNone(t["since"])
                continue
            seen += 1
            self.assertTrue(any(e["event"] == t["event"] and e.get("feature") == t["feature"] and e["t"] == t["since"]
                                for e in events), t)
        self.assertEqual(seen, 4)
        self.assertEqual(token(m, "f1")["event"], "feature.passed")


class EdgeCaseTests(unittest.TestCase):
    def test_empty_log(self):
        feats = [feat("f1", "passed"), feat("f2", "building"), feat("f3")]
        m = model(run(feats), [])
        self.assertTrue(all(t["since"] is None and t["event"] is None for t in m["tokens"]))
        self.assertEqual(token(m, "f2")["state"], "active")

    def test_run_without_features(self):
        m = model(run([]), [])
        self.assertEqual(m["tokens"], [])
        self.assertEqual(len(m["lanes"]), 1)
        self.assertFalse(any(r["group"] == "run" for r in m["table_rows"]))
        self.assertEqual(model(run([], phase="planning"), [])["stations"][1]["state"], "active")

    def test_no_run(self):
        m = model(None, [])
        self.assertEqual(m["mode"], "idle")
        self.assertIsNone(m["run"])
        self.assertTrue(all(s["state"] == "idle" for s in m["stations"]))
        self.assertEqual(m["caption"], "Nothing is on the line right now.")

    def test_running_job_without_a_run(self):
        job = {"id": "j1", "kind": "design", "status": "running", "line": "design: designer 2 of 3, 4 minutes in"}
        m = model(None, [], jobs=[job, {"id": "j0", "kind": "exam", "status": "done"}])
        self.assertEqual(m["mode"], "job")
        self.assertEqual(m["caption"], "design: designer 2 of 3, 4 minutes in")
        self.assertTrue(all(s["state"] == "idle" for s in m["stations"]))

    def test_paused_run(self):
        m = model(run([feat("f1", "building")], note="paused: daily budget of $20.00 reached; resumes tomorrow"), fresh())
        self.assertEqual(m["mode"], "paused")
        self.assertTrue(m["caption"].startswith("Paused"))
        self.assertEqual(m["caption"], "Paused: daily budget of $20.00 reached")
        self.assertEqual(next(s for s in m["stations"] if s["id"] == "build-0")["state"], "slow")

    def test_awaiting_spec(self):
        m = model(run([feat("f1")], phase="awaiting-spec"), fresh())
        self.assertEqual(m["mode"], "waiting")
        self.assertEqual(m["caption"], "Waiting for you: the plan needs a yes")
        states = {s["id"]: s["state"] for s in m["stations"]}
        self.assertEqual((states["plan"], states["review"], states["merge"]), ("done", "slow", "idle"))

    def test_merged_run_is_done_everywhere(self):
        m = model(run([feat("f1", "passed")], phase="merged"), fresh())
        self.assertTrue(all(s["state"] == "done" for s in m["stations"]), m["stations"])

    def test_building_caption(self):
        m = model(run([feat(f"f{i}") for i in range(4)]), fresh())
        self.assertEqual(m["caption"], 'Building 4 features of "Run r1"')


class TableRowTests(unittest.TestCase):
    def test_groups_in_order(self):
        long_title = "A" * 40 + " feature title that runs on well past any short limit at all ok"
        self.assertGreaterEqual(len(long_title), 90)
        job = {"id": "j1", "kind": "design", "title": "the first screen", "status": "running", "line": "design: 1",
               "started": NOW - 60}
        other = run([feat("f1", "building")], rid="r2", phase="planning", station="plan")
        waiting = run([feat("f1", "passed")], phase="awaiting-merge", rid="r3")
        m = model(run([feat("f1", "building", title=long_title), feat("f2")]), fresh(), jobs=[job],
                  also=[waiting, other])
        groups = [r["group"] for r in m["table_rows"]]
        self.assertEqual(groups, ["run", "run", "also", "jobs", "you"])
        self.assertIn(long_title, m["table_rows"][0]["work"])
        self.assertIn("f1", m["table_rows"][0]["work"])
        self.assertEqual(m["table_rows"][2]["item"], "r2")
        self.assertEqual(m["table_rows"][3]["item"], "j1")
        self.assertEqual(m["table_rows"][4]["item"], "r3")
        self.assertEqual(m["table_rows"][4]["state"], "slow")

    def test_no_run_group_without_features(self):
        m = model(None, [], also=[run([], rid="r2")])
        self.assertEqual([r["group"] for r in m["table_rows"]], ["also"])

    def test_no_ellipsis_in_doing(self):
        r = run([feat("f1", "building")], activity="builder: editing a very long path…",
                active={"role": "builder", "feature": "f1"})
        self.assertEqual(model(r, fresh())["tokens"][0]["doing"], "editing a very long path")


def _state(rid, phase, created, features=(), note=""):
    return RunState(id=rid, project="p", brief=f"Run {rid}", created=created, phase=phase, features=list(features),
                    note=note)


class SnapshotTests(unittest.TestCase):
    def write(self, root, states, toml=None):
        if toml is not None:
            (root / "weld.toml").write_text(toml)
        store = Store(root)
        for s in states:
            store.dir(s.id).mkdir(parents=True, exist_ok=True)
            store.save(s)
            (store.dir(s.id) / "events.jsonl").write_text(json.dumps({"t": s.created, "run": s.id,
                                                                      "event": "run.created"}) + "\n")

    def test_line_without_runs_folder(self):
        with tempfile.TemporaryDirectory() as d:
            snap = snapshot(Path(d), now=NOW)
        self.assertEqual(snap["line"]["mode"], "idle")
        self.assertEqual(snap["line"]["ceiling"], 1)
        for key in ("generated", "stall_after_s", "runs", "feed", "jobs", "status", "now", "summary", "next_up"):
            self.assertIn(key, snap)

    def test_features_carry_after_and_verdicts_count(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            fs = [Feature("f1", "One", ["ok"], status="passed", verdicts=[{"pass": True, "score": 8}], after=[]),
                  Feature("f2", "Two", ["ok"], after=None), Feature("f3", "Three", ["ok"], after=["f1"])]
            self.write(root, [_state("r1", "building", NOW - 50, fs)])
            snap = snapshot(root, now=NOW)
        feats = {f["id"]: f for f in snap["runs"][0]["features"]}
        self.assertEqual((feats["f1"]["after"], feats["f1"]["verdicts_count"]), ([], 1))
        self.assertEqual((feats["f2"]["after"], feats["f2"]["verdicts_count"]), (None, 0))
        self.assertEqual(feats["f3"]["after"], ["f1"])
        self.assertEqual(snap["line"]["run"]["id"], "r1")

    def test_ceiling_from_project(self):
        toml = ('[project]\nname = "p"\nscenarios = "scenarios"\nbacklog = "BACKLOG.md"\n'
                '[commands]\ntest = "true"\n[agents]\nparallel_builders = 3\n')
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "BACKLOG.md").write_text("# Backlog\n")
            fs = [Feature(f"f{i}", f"F{i}", ["ok"], after=[]) for i in range(5)]
            self.write(root, [_state("r1", "building", NOW - 50, fs)], toml)
            snap = snapshot(root, now=NOW)
        self.assertEqual(snap["line"]["ceiling"], 3)
        self.assertEqual(len(snap["line"]["lanes"]), 3)

    def test_bad_project_gives_ceiling_one(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.write(root, [_state("r1", "building", NOW - 50)], "this is not toml [[[")
            snap = snapshot(root, now=NOW)
        self.assertEqual(snap["line"]["ceiling"], 1)

    def test_focus_run_order(self):
        def r(rid, phase, created, note=""):
            return {"id": rid, "phase": phase, "created": created, "note": note}
        build = r("b", "building", 1)
        plan = r("p", "planning", 5)
        paused = r("z", "building", 9, "paused: budget")
        spec = r("s", "awaiting-spec", 10)
        merged = r("m", "merged", 11)
        self.assertIs(focus_run([build, plan, paused, spec, merged]), build)
        self.assertIs(focus_run([plan, paused, spec, merged]), plan)
        self.assertIs(focus_run([paused, spec, merged]), paused)
        self.assertIs(focus_run([spec, merged]), spec)
        self.assertIsNone(focus_run([merged]))
        self.assertIs(focus_run([build, r("b2", "building", 2)])["id"], "b2")

    def test_also_is_other_runs_on_the_line(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.write(root, [_state("r1", "building", NOW - 50, [Feature("f1", "One", ["ok"], status="building")]),
                              _state("r2", "planning", NOW - 40), _state("r3", "merged", NOW - 30),
                              _state("r4", "awaiting-merge", NOW - 20)])
            snap = snapshot(root, now=NOW)
        rows = snap["line"]["table_rows"]
        self.assertEqual([(r["group"], r["item"]) for r in rows],
                         [("run", "r1:f1"), ("also", "r2"), ("you", "r4")])


class FixtureTests(unittest.TestCase):
    def test_fixture_line(self):
        spec = importlib.util.spec_from_file_location("screenshot_script_line", REPO / "scripts" / "screenshot.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            mod.make_fixture(Path(d))
            snap = snapshot(Path(d))
            bild = next(r for r in snap["runs"] if r["id"].endswith("bild"))
            events = Store(Path(d), create=False).events(bild["id"])
        if not any(e.get("event") == "batch.start" for e in events):
            self.skipTest("the fixture has no parallel run yet (f1)")
        line = snap["line"]
        self.assertEqual(line["mode"], "run")
        self.assertTrue(line["run"]["id"].endswith("bild"))
        self.assertEqual(len(line["lanes"]), 2)
        got = {t["feature"]: t for t in line["tokens"]}
        self.assertEqual((got["f2"]["at"], got["f2"]["state"]), ("build-0", "active"))
        self.assertEqual((got["f3"]["at"], got["f3"]["state"]), ("judge-1", "active"))
        self.assertEqual((got["f1"]["at"], got["f1"]["state"]), ("combine", "passed"))
        self.assertEqual((got["f4"]["at"], got["f4"]["waits_for"]), ("split", ["f2", "f3"]))


if __name__ == "__main__":
    unittest.main()
