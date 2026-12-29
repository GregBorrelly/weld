"""The product team: a researcher, a design reviewer and a product manager who keep the factory's roadmap.

With `--propose`, the factory chooses its own work. On its own the proposer sees only the backlog and the last runs,
so it keeps choosing more of whatever it did last. With `[product] review_every = N` in weld.toml, every N runs
(and before the first proposal) three read-only sessions run first:

- the researcher searches the web for the product's users and competitors and brings back sourced findings;
- the design reviewer looks at full-page screenshots of the product as it is on the main branch today;
- the product manager reads both, every run so far and the previous roadmap, and writes a ranked, balanced roadmap.

The roadmap goes to `.weld/product/roadmap.md` (with the inputs beside it) and into every proposal prompt until the
next review. A failed researcher or design reviewer does not stop the review: the product manager is told that input
is missing. A failed product manager keeps the previous roadmap. The review is logged as its own probe run,
`(product review)`, so its cost shows up like any other.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from . import gitops, roles

REVIEW_BRIEF = "(product review)"
SKIP_BRIEFS = ("(proposal)", REVIEW_BRIEF)

FINDINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {"type": "array", "items": {"type": "object", "properties": {
            "finding": {"type": "string"}, "source": {"type": "string"}, "suggests": {"type": "string"}},
            "required": ["finding", "source", "suggests"]}},
        "summary": {"type": "string"},
    },
    "required": ["findings", "summary"],
}
ISSUES_SCHEMA = {
    "type": "object",
    "properties": {
        "issues": {"type": "array", "items": {"type": "object", "properties": {
            "screen": {"type": "string"}, "problem": {"type": "string"}, "evidence": {"type": "string"},
            "severity": {"type": "string"}}, "required": ["screen", "problem", "evidence", "severity"]}},
        "summary": {"type": "string"},
    },
    "required": ["issues", "summary"],
}
ROADMAP_SCHEMA = {
    "type": "object",
    "properties": {
        "roadmap": {"type": "array", "items": {"type": "object", "properties": {
            "title": {"type": "string"}, "kind": {"type": "string"}, "brief": {"type": "string"},
            "evidence": {"type": "string"}}, "required": ["title", "kind", "brief", "evidence"]}},
        "summary": {"type": "string"},
    },
    "required": ["roadmap", "summary"],
}


def folder(store_root: Path) -> Path:
    return store_root / "product"


def researcher_tools(p) -> list[str]:
    return roles.planner_tools(p) + ["WebSearch", "WebFetch"]


def real_runs(store) -> list:
    """The runs that built something (not proposal or review probes), oldest first."""
    return [s for s in sorted(store.list_runs(), key=lambda s: s.created) if s.brief not in SKIP_BRIEFS]


def read_meta(store_root: Path) -> dict:
    try:
        return json.loads((folder(store_root) / "review.json").read_text())
    except (OSError, ValueError):
        return {}


def is_due(p, store) -> bool:
    """A review is due when it is switched on and there is no roadmap yet, or N runs have started since the last one."""
    if p.product_review_every <= 0:
        return False
    meta = read_meta(store.root)
    if not meta or not (folder(store.root) / "roadmap.md").exists():
        return True
    return len(real_runs(store)) - int(meta.get("runs", 0)) >= p.product_review_every


def roadmap_block(store_root: Path) -> str:
    """What the proposer is told about the roadmap; empty when there is none."""
    path = folder(store_root) / "roadmap.md"
    if not path.exists():
        return ""
    meta = read_meta(store_root)
    when = time.strftime("%d %b %H:%M", time.localtime(meta["at"])) if meta.get("at") else "earlier"
    return (f"The product manager's roadmap, written {when} from web research, a design review of the product and every "
            f"run so far (runs started since then: check the recent runs above to see which items are done):\n"
            f"{path.read_text().strip()}")


def history_text(store) -> str:
    rows = [f"- {s.id}: {s.phase}, {s.summary()}, ${s.cost_usd:.2f}: {s.brief[:240]}" for s in real_runs(store)]
    return "\n".join(rows) or "(no runs yet)"


def render_roadmap(data: dict) -> str:
    lines = []
    for i, item in enumerate(data.get("roadmap", []), 1):
        lines.append(f"{i}. **{item.get('title', '').strip()}** ({item.get('kind', '').strip()})\n"
                     f"   {item.get('brief', '').strip()}\n   Evidence: {item.get('evidence', '').strip()}")
    summary = str(data.get("summary", "")).strip()
    return ("\n".join(lines) + (f"\n\nWhy this order: {summary}" if summary else "")).strip() + "\n"


def _json(r) -> dict | None:
    if not r.ok:
        return None
    try:
        return r.json()
    except Exception:
        return None


def _main_shots(f, probe, out: Path) -> tuple[list[Path], str]:
    """Full-page screenshots of the main branch, taken in a throwaway worktree so the person's checkout stays clean."""
    p = f.p
    if not p.screenshot:
        return [], "This project has no screenshot command, so there are no pictures. Review the product from its code and say so."
    wt = f.store.dir(probe.id) / "main-wt"
    branch = f"weld/{probe.id}-shots"
    try:
        gitops.add_worktree(p.root, wt, branch)
        if p.install:
            f._sh(wt, p.install, 1800)
        old = os.environ.get("WELD_SHOTS_FULL")
        os.environ["WELD_SHOTS_FULL"] = "1"     # a screenshot script that knows it takes whole pages, not the first screen
        try:
            code, output = f._sh_step(probe, "screenshot command", wt, f"{p.screenshot} {str(out)!r}")
        finally:
            if old is None:
                os.environ.pop("WELD_SHOTS_FULL", None)
            else:
                os.environ["WELD_SHOTS_FULL"] = old
    finally:
        gitops.remove_worktree(p.root, wt)
        gitops.git(p.root, "branch", "-D", branch, check=False)
        shutil.rmtree(wt, ignore_errors=True)
    paths = sorted(out.glob("*.png"))
    if not paths:
        return [], f"The screenshot command took no pictures (exit {code}). Its output tail:\n{output[-500:]}\nReview from the code and say so."
    note = "" if code == 0 else f"\nThe screenshot command reported page errors (exit {code}); that is a finding too:\n{output[-800:]}"
    return paths, "Screenshots of the main branch as it is now (absolute paths):\n" + "\n".join(f"- {x}" for x in paths) + note


def review(f) -> dict | None:
    """Run the product team and write the roadmap. Returns the product manager's answer, or None when it failed."""
    p, store = f.p, f.store
    out = folder(store.root)
    out.mkdir(parents=True, exist_ok=True)
    backlog = p.backlog.read_text() if p.backlog and p.backlog.exists() else "(none)"
    scenarios = roles.scenarios_text(p)
    history = history_text(store)
    probe = store.new_run(p.name, REVIEW_BRIEF)
    f.say("product review: researcher, design reviewer, product manager")
    try:
        r = f.agent(probe, "researcher", p.root,
                    roles.prompt("researcher", name=p.name, backlog=backlog, scenarios=scenarios, history=history),
                    researcher_tools(p), FINDINGS_SCHEMA)
        research = _json(r)
        (out / "research.json").write_text(json.dumps(research or {"failed": (r.error or r.text)[-500:]}, indent=2))

        shots_dir = (store.dir(probe.id) / "shots").resolve()
        shots_dir.mkdir(parents=True, exist_ok=True)
        paths, shots = _main_shots(f, probe, shots_dir)
        r = f.agent(probe, "design_reviewer", p.root,
                    roles.prompt("design_reviewer", name=p.name, scenarios=scenarios, shots=shots),
                    roles.planner_tools(p), ISSUES_SCHEMA)
        design = _json(r)
        (out / "design.json").write_text(json.dumps(design or {"failed": (r.error or r.text)[-500:]}, indent=2))

        previous = (out / "roadmap.md").read_text() if (out / "roadmap.md").exists() else "(none yet)"
        r = f.agent(probe, "product_manager", p.root,
                    roles.prompt("product_manager", name=p.name, backlog=backlog, scenarios=scenarios, history=history,
                                 roadmap=previous,
                                 research=json.dumps(research, indent=1) if research else "(the researcher failed; there are no findings)",
                                 design=json.dumps(design, indent=1) if design else "(the design reviewer failed; there are no issues)"),
                    roles.planner_tools(p), ROADMAP_SCHEMA)
        plan = _json(r)
        if not plan or not plan.get("roadmap"):
            f.say("product review: the product manager gave no roadmap; the previous one stays")
            return None
        (out / "roadmap.md").write_text(render_roadmap(plan))
        (out / "review.json").write_text(json.dumps({"at": time.time(), "runs": len(real_runs(store)), "probe": probe.id,
                                                    "research": bool(research), "design": bool(design)}))
        f.say(f"product review: roadmap of {len(plan['roadmap'])} items")
        return plan
    finally:
        probe.phase = "stopped"
        probe.note = "product review"
        store.save(probe)
