"""Spec slices: builders and evaluators get a summary and their feature's part of the spec, with a logged fallback."""
from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from weld import roles
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.state import Feature, RunState

from test_factory import make_repo
from test_parallel import RoleWorker, own_files, plan

WHOLE = "WHOLE-SPEC-TEXT covers SUBTRACT-ONLY-NOTES and MULTIPLY-ONLY-NOTES."
SUMMARY = "SUMMARY-PARAGRAPH about two small functions."


def sliced_plan(f1_spec: str | None = "SUBTRACT-ONLY-NOTES: edit sub.py", f2_spec: str | None = "MULTIPLY-ONLY-NOTES: edit mul.py",
                summary: str | None = SUMMARY) -> dict:
    p = plan(("f1", "subtract-feature", []), ("f2", "multiply-feature", ["f1"]))
    p["spec"] = WHOLE
    if summary is not None:
        p["summary"] = summary
    for feature, spec in zip(p["features"], (f1_spec, f2_spec)):
        if spec is not None:
            feature["spec"] = spec
    return p


def run(plan_: dict, **kw):
    w = RoleWorker(plan_, own_files)
    f = Factory(Project.load(make_repo()), w, Gates(), say=lambda *_: None, **kw)
    s = f.resume(f.start("Add two functions"))
    return f, s, w


def sliced_events(f: Factory, s: RunState) -> list[dict]:
    return [e for e in f.store.events(s.id) if e["event"] == "spec.sliced"]


def prompts(w: RoleWorker, role: str, title: str) -> list[str]:
    return [c["prompt"] for c in w.of(role) if title in c["prompt"]]


class SchemaAndStateTests(unittest.TestCase):
    def test_schema_has_optional_summary_and_feature_spec(self):
        props = roles.PLAN_SCHEMA["properties"]
        self.assertEqual(props["summary"]["type"], "string")
        self.assertEqual(props["features"]["items"]["properties"]["spec"]["type"], "string")
        self.assertNotIn("summary", roles.PLAN_SCHEMA["required"])
        self.assertNotIn("spec", props["features"]["items"]["required"])

    def test_planner_prompt_asks_for_both(self):
        text = (Path(roles.__file__).parent / "prompts" / "planner.md").read_text()
        self.assertIn('"summary"', text)
        self.assertIn('"spec"', text)

    def test_defaults_and_old_state_loads(self):
        self.assertEqual(Feature(id="f1", title="t", acceptance=[]).spec, "")
        old = json.loads(RunState(id="r", project="p", brief="b", created=0.0).to_json())
        del old["spec_summary"]
        s = RunState.from_json(json.dumps(old))
        self.assertEqual(s.spec_summary, "")
        feats = [{k: v for k, v in json.loads(json.dumps(vars(Feature(id="f1", title="t", acceptance=[])))).items() if k != "spec"}]
        old["features"] = feats
        self.assertEqual(RunState.from_json(json.dumps(old)).features[0].spec, "")


class SlicingTests(unittest.TestCase):
    def test_every_feature_with_a_spec_gets_summary_and_its_own_part(self):
        f, s, w = run(sliced_plan())
        self.assertEqual(s.phase, "merged")
        for role in ("builder", "evaluator"):
            [p] = prompts(w, role, "subtract-feature")
            self.assertIn("Summary of the whole spec:", p)
            self.assertIn(SUMMARY, p)
            self.assertIn("SUBTRACT-ONLY-NOTES", p)
            self.assertNotIn("MULTIPLY-ONLY-NOTES", p)
            self.assertNotIn("WHOLE-SPEC-TEXT", p)
        events = sliced_events(f, s)
        self.assertTrue(all(e["sliced"] and e["why"] == "" for e in events))
        self.assertEqual(sorted((e["feature"], e["role"]) for e in events),
                         [("f1", "builder"), ("f1", "evaluator"), ("f2", "builder"), ("f2", "evaluator")])

    def test_a_feature_without_a_spec_gets_the_whole_spec(self):
        f, s, w = run(sliced_plan(f2_spec=None))
        [b1] = prompts(w, "builder", "subtract-feature")
        self.assertIn("Summary of the whole spec:", b1)
        self.assertNotIn("WHOLE-SPEC-TEXT", b1)
        for role in ("builder", "evaluator"):
            [p] = prompts(w, role, "multiply-feature")
            self.assertIn("WHOLE-SPEC-TEXT", p)
            self.assertNotIn("Summary of the whole spec:", p)
        for e in sliced_events(f, s):
            if e["feature"] == "f1":
                self.assertTrue(e["sliced"])
            else:
                self.assertFalse(e["sliced"])
                self.assertEqual(e["why"], "feature has no spec")
                self.assertEqual(e["chars"], e["whole_chars"])

    def test_a_plan_without_a_summary_gives_the_whole_spec(self):
        f, s, w = run(sliced_plan(summary=None))
        for c in w.of("builder") + w.of("evaluator"):
            self.assertIn("WHOLE-SPEC-TEXT", c["prompt"])
        events = sliced_events(f, s)
        self.assertEqual(len(events), 4)
        self.assertTrue(all(not e["sliced"] and e["why"] == "plan has no summary" for e in events))

    def test_without_slices_gives_the_whole_spec(self):
        f, s, w = run(sliced_plan(), without={"slices"})
        for c in w.of("builder") + w.of("evaluator"):
            self.assertIn("WHOLE-SPEC-TEXT", c["prompt"])
            self.assertNotIn("Summary of the whole spec:", c["prompt"])
        events = sliced_events(f, s)
        self.assertEqual(len(events), 4)
        self.assertTrue(all(not e["sliced"] and e["why"] == "off for this run" for e in events))

    def test_events_carry_the_documented_keys_and_sizes(self):
        f, s, _ = run(sliced_plan())
        for e in sliced_events(f, s):
            for key in ("feature", "role", "sliced", "chars", "whole_chars", "why"):
                self.assertIn(key, e)
            self.assertEqual(e["whole_chars"], len(WHOLE))
            self.assertLess(e["chars"], e["whole_chars"] + len(SUMMARY) + 100)

    def test_plan_slices_event_lists_both_groups_once(self):
        f, s, _ = run(sliced_plan(f2_spec=None))
        [e] = [e for e in f.store.events(s.id) if e["event"] == "plan.slices"]
        self.assertEqual((e["summary"], e["with_spec"], e["without_spec"]), (True, ["f1"], ["f2"]))

    def test_state_keeps_summary_and_feature_spec(self):
        f, s, _ = run(sliced_plan())
        saved = f.store.load(s.id)
        self.assertEqual(saved.spec_summary, SUMMARY)
        self.assertEqual([x.spec for x in saved.features], ["SUBTRACT-ONLY-NOTES: edit sub.py", "MULTIPLY-ONLY-NOTES: edit mul.py"])


class WholeSpecStillShownTests(unittest.TestCase):
    def test_reviewer_and_spec_gate_see_the_whole_spec(self):
        shown: list[str] = []

        class Gate(Gates):
            def passes(self, gate: str, summary: str) -> str:
                shown.append(summary)
                return "yes"

        w = RoleWorker(copy.deepcopy(sliced_plan()), own_files)
        f = Factory(Project.load(make_repo()), w, Gate(), say=lambda *_: None)
        f.resume(f.start("Add two functions"))
        for c in w.of("reviewer"):
            self.assertIn("WHOLE-SPEC-TEXT", c["prompt"])
            self.assertNotIn("Summary of the whole spec:", c["prompt"])
        spec_gate = [t for t in shown if "--- spec for run" in t]
        self.assertEqual(len(spec_gate), 1)
        self.assertIn("WHOLE-SPEC-TEXT", spec_gate[0])
        self.assertNotIn("Summary of the whole spec:", spec_gate[0])


if __name__ == "__main__":
    unittest.main()
