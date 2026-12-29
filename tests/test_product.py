"""The product team: researcher, design reviewer and product manager keep a roadmap the proposer picks from."""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from weld import product
from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.worker import FakeWorker

from tests.test_factory import GIT, make_repo

RESEARCH = {"findings": [{"finding": "Learners ask for X", "source": "https://example.org/x", "suggests": "build X"}],
            "summary": "people want X"}
DESIGN = {"issues": [{"screen": "home", "problem": "no next step", "evidence": "home-phone.png", "severity": "high"}],
          "summary": "dead ends"}
ROADMAP = {"roadmap": [{"title": "Build X", "kind": "coming back", "brief": "Add X for returning users.",
                        "evidence": "research: Learners ask for X"},
                       {"title": "Fix the home dead end", "kind": "first visit", "brief": "Give home a next step.",
                        "evidence": "design: home-phone.png"}],
           "summary": "Led with coming back; the last runs were all about being found."}
PROPOSAL = {"brief": "Build X", "why": "roadmap item 1"}


def repo(every: int = 2, screenshot: str | None = None) -> Path:
    root = make_repo()
    toml = root / "weld.toml"
    text = toml.read_text()
    if screenshot:
        text = text.replace("[agents]", f"screenshot = '{screenshot}'\n[agents]")
    toml.write_text(text + f"[product]\nreview_every = {every}\n")
    subprocess.run(GIT + ["commit", "-q", "-am", "product"], cwd=root, check=True)
    return root


def factory(root: Path, answers: list) -> Factory:
    return Factory(Project.load(root), FakeWorker(answers), Gates(), say=lambda *_: None, sleep=lambda s: None)


class ProductReviewTests(unittest.TestCase):
    def test_off_by_default_so_propose_is_one_session(self):
        f = factory(make_repo(), [PROPOSAL])
        self.assertEqual(f.propose()["brief"], "Build X")
        self.assertEqual(len(f.worker.calls), 1)
        self.assertNotIn("{roadmap}", f.worker.calls[0]["prompt"])

    def test_first_proposal_runs_the_team_and_the_proposer_sees_the_roadmap(self):
        root = repo()
        f = factory(root, [RESEARCH, DESIGN, ROADMAP, PROPOSAL])
        self.assertEqual(f.propose()["brief"], "Build X")
        roles_seen = [c["schema"] for c in f.worker.calls]
        self.assertEqual(roles_seen[:3], [product.FINDINGS_SCHEMA, product.ISSUES_SCHEMA, product.ROADMAP_SCHEMA])
        self.assertIn("WebSearch", f.worker.calls[0]["tools"])
        self.assertNotIn("WebSearch", f.worker.calls[2]["tools"])
        pm = f.worker.calls[2]["prompt"]
        self.assertIn("Learners ask for X", pm)       # research reaches the product manager
        self.assertIn("no next step", pm)             # so does the design review
        roadmap = (f.store.root / "product" / "roadmap.md").read_text()
        self.assertIn("**Build X** (coming back)", roadmap)
        self.assertIn("Build X", f.worker.calls[3]["prompt"])
        self.assertIn("product manager's roadmap", f.worker.calls[3]["prompt"])
        probes = [s for s in f.store.list_runs() if s.brief == product.REVIEW_BRIEF]
        self.assertEqual([s.phase for s in probes], ["stopped"])
        self.assertTrue(gitops_clean(root))

    def test_not_due_again_until_n_runs_have_started(self):
        root = repo(every=2)
        f = factory(root, [RESEARCH, DESIGN, ROADMAP, PROPOSAL, PROPOSAL])
        f.propose()
        f.propose()                                   # no run started since: only the proposer
        self.assertEqual(len(f.worker.calls), 5)
        f.store.new_run("t", "run one")
        self.assertFalse(product.is_due(f.p, f.store))
        f.store.new_run("t", "run two")
        self.assertTrue(product.is_due(f.p, f.store))

    def test_failed_helpers_are_named_and_a_failed_manager_keeps_the_old_roadmap(self):
        root = repo()
        f = factory(root, ["not json", "not json", ROADMAP, PROPOSAL])
        f.propose()
        pm = f.worker.calls[2]["prompt"]
        self.assertIn("the researcher failed", pm)
        self.assertIn("the design reviewer failed", pm)
        before = (f.store.root / "product" / "roadmap.md").read_text()
        meta = product.read_meta(f.store.root)
        meta["runs"] = -5                              # make it due again
        (f.store.root / "product" / "review.json").write_text(json.dumps(meta))
        f.worker.answers = [RESEARCH, DESIGN, "no roadmap", PROPOSAL]
        f.propose()
        self.assertEqual((f.store.root / "product" / "roadmap.md").read_text(), before)

    def test_design_reviewer_gets_full_page_shots_of_main_from_a_throwaway_worktree(self):
        script = "python3 -c \"import os,sys; open(os.path.join(sys.argv[1], (\\\"full\\\" if os.environ.get(\\\"WELD_SHOTS_FULL\\\") else \\\"top\\\") + \\\"-wide.png\\\"), \\\"wb\\\").write(b\\\"x\\\")\""
        root = repo(screenshot=script)
        f = factory(root, [RESEARCH, DESIGN, ROADMAP, PROPOSAL])
        f.propose()
        dr = f.worker.calls[1]["prompt"]
        self.assertIn("full-wide.png", dr)
        self.assertEqual(subprocess.run(GIT + ["worktree", "list"], cwd=root, capture_output=True, text=True).stdout.count("\n"), 1)
        self.assertNotIn("shots", subprocess.run(GIT + ["branch"], cwd=root, capture_output=True, text=True).stdout)

    def test_review_every_must_be_a_whole_number(self):
        root = make_repo()
        (root / "weld.toml").write_text((root / "weld.toml").read_text() + "[product]\nreview_every = -1\n")
        with self.assertRaises(ValueError):
            Project.load(root)

    def test_product_roles_use_the_planner_model(self):
        root = make_repo()
        (root / "weld.toml").write_text((root / "weld.toml").read_text().replace("[agents]", "[agents]\nplanner_model = 'opus'"))
        p = Project.load(root)
        for role in ("researcher", "design_reviewer", "product_manager"):
            self.assertEqual(p.model_for(role), "opus")


def gitops_clean(root: Path) -> bool:
    from weld import gitops
    return gitops.is_clean(root)


if __name__ == "__main__":
    unittest.main()


class DiagramTests(unittest.TestCase):
    """The dashboard's line says where work comes from and shows the product team at the first station."""

    def probe(self, brief, role=None):
        from weld.line import line_model
        run = {"id": "r", "brief": brief, "title": brief, "phase": "planning", "features": []}
        events = [{"t": 1.0, "event": "agent.start", "role": role}] if role else []
        return line_model(run, events, 2.0, 4, 600, [], [], source="Roadmap")

    def test_product_review_sits_at_the_first_station_and_says_who_is_at_work(self):
        m = self.probe(product.REVIEW_BRIEF, "design_reviewer")
        self.assertEqual(m["mode"], "product")
        self.assertIn("design reviewer", m["caption"])
        states = {s["id"]: s["state"] for s in m["stations"]}
        self.assertEqual(states["backlog"], "active")
        self.assertEqual(states["plan"], "idle")
        self.assertEqual([s["label"] for s in m["stations"] if s["id"] == "backlog"], ["Roadmap"])

    def test_proposal_is_choosing_from_the_roadmap(self):
        m = self.probe("(proposal)", "proposer")
        self.assertEqual(m["mode"], "choosing")
        self.assertIn("from the roadmap", m["caption"])

    def test_work_source(self):
        from weld.watch import work_source
        root = make_repo()
        self.assertEqual(work_source(root, {"brief": "Add subtract"}), "Backlog")
        self.assertEqual(work_source(root, {"brief": "Something it chose"}), "Backlog")
        self.assertEqual(work_source(root, {"brief": "Something it chose"}, [{"event": "run.source", "source": "proposed"}]), "Proposed")
        (root / ".weld" / "product").mkdir(parents=True)
        (root / ".weld" / "product" / "roadmap.md").write_text("1. X\n")
        self.assertEqual(work_source(root, {"brief": "Something it chose"}), "Roadmap")
        self.assertEqual(work_source(root, {"brief": "Add subtract"}), "Backlog")
        self.assertEqual(work_source(None, None), "Backlog")


class TeamOnTheLineTests(unittest.TestCase):
    """With a product review set up, the three agents are always on the line, above the roadmap."""

    def test_team_stations_and_feed(self):
        from weld.line import layout, line_model
        team = {"last": 1.0, "next_in": 2, "note": "roadmap written 14:03 · next review in 2 runs"}
        m = line_model(None, [], 2.0, 4, 600, [], [], source="Roadmap", team=team)
        self.assertEqual([s["id"] for s in m["stations"]][:4], ["research", "design", "pm", "backlog"])
        self.assertTrue(all(s["state"] == "done" for s in m["stations"][:3]))
        g = layout(m)
        self.assertIn("team", [t["id"] for t in g["tracks"]])
        names = {l["text"]: l for l in g["labels"]}
        for n in ("Researcher", "Designer", "Product manager"):
            self.assertIn(n, names)
        self.assertTrue(any("next review in 2 runs" in l["text"] for l in g["labels"]))

    def test_the_agent_at_work_is_lit(self):
        from weld.line import line_model
        run = {"id": "r", "brief": product.REVIEW_BRIEF, "title": "x", "phase": "planning", "features": []}
        m = line_model(run, [{"t": 1, "event": "agent.start", "role": "design_reviewer"}], 2.0, 4, 600, [], [],
                       source="Roadmap", team={"last": None, "next_in": 0, "note": "n"})
        self.assertEqual([s["state"] for s in m["stations"][:3]], ["done", "active", "idle"])

    def test_no_team_without_product_review(self):
        from weld.line import line_model
        m = line_model(None, [], 2.0, 4, 600, [], [])
        self.assertNotIn("research", [s["id"] for s in m["stations"]])
