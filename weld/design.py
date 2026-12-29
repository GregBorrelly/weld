"""Design concepts before design code: three designer sessions, three art directions, three standalone mock-ups.

Each direction gets a fresh designer session that knows only its own brief. The designer writes one standalone
`index.html` with made-up data into `docs/design/concepts/<name>/`; the factory writes the designer's five-line
rationale next to it as `rationale.md`, then photographs the page with the project's `[commands] screenshot` command
(in its page mode, `WELD_SCREENSHOT_PAGE`). Nothing is wired to live data (`live_requests`: a page that fetches or
loads from `/api/` is broken, the text `/api/` in made-up data is not), and no run, branch or commit is made: the
person keeps what they like and commits it. A concept that is already complete is kept, unless `again` is set, so
running the command again re-checks every existing concept with the current rules, keeps and re-photographs those
that pass without a designer session, and redoes only what is missing or broken.

Once all three concepts are complete and photographed, `choose` plays a round-robin of blind juries (see `jury.py`)
over each concept's first screenshot: every pair of directions is shown to three fresh judges, nine sessions in all.
`write_decision` records the winner, the standings and every judge's reason in `docs/design/decision.md`. That file
is the person's to overrule: an existing one is kept and not judged again unless `again` is asked for.

Given a `jobs.Job`, `run_design` and `choose` also log to the job: a `job.progress` "designer" n of 3 with the
direction's name before each direction, a "judge" n of 9 before each judge session, and every session through
`jobs.run_session` (agent.start/activity/done with its cost). `job_result` is what `weld design` closes its job with.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

from . import jobs, jury, roles
from .project import Project

DIRECTIONS = (
    {"name": "editorial", "title": "Editorial typography",
     "brief": "Treat the screen like the opening spread of a printed magazine. Oversized display type carries the "
              "headline numbers, a strict multi-column grid sets the rhythm, and colour is restrained to paper, ink "
              "and a single accent used only where something needs attention."},
    {"name": "living-diagram", "title": "A living diagram of the pipeline",
     "brief": "Draw the pipeline itself as an animated SVG or canvas flow: plan, review, build, judge, merge. Work "
              "items travel along it as moving tokens, pile up where they wait, and glow or stall where something is "
              "wrong, so the state of the factory reads as motion rather than as text."},
    {"name": "instrument-panel", "title": "A data-dense instrument panel",
     "brief": "Build a cockpit of instruments: gauges for the live figures, sparklines for every trend, and tight "
              "tabular monospace numbers packed into a precise grid. Density is the point; every pixel carries a "
              "reading, and alignment keeps it legible."},
)

DESIGN_SCHEMA = {
    "type": "object",
    "properties": {
        "rationale": {"type": "array", "items": {"type": "string"}, "minItems": 5, "maxItems": 5,
                      "description": "Five lines, each one design choice and why it serves the screen."},
        "summary": {"type": "string"},
    },
    "required": ["rationale", "summary"],
}

CONCEPTS = Path("docs") / "design" / "concepts"


def concept_dir(root: Path, name: str) -> Path:
    return Path(root) / CONCEPTS / name


def designer_prompt(p: Project, screen: str, direction: dict) -> str:
    """The prompt for one fresh designer session: only this direction's title and brief, never the other two."""
    return roles.prompt("designer", name=p.name, screen=screen, title=direction["title"], brief=direction["brief"],
                        folder=(CONCEPTS / direction["name"]).as_posix())


def designer_tools(p: Project) -> list[str]:
    """Read and write files, no shell: a designer has nothing to run."""
    return ["Read", "Glob", "Grep", "Write", "Edit"]


def _rationale_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


LIVE_REQUESTS = (
    re.compile(r"fetch\([^)\n]{0,80}\)?"),
    re.compile(r"(?:\bnew\s+)?\bXMLHttpRequest\b(?:\s*\([^)\n]{0,80}\))?"),
    re.compile(r"(?:\bnew\s+)?\bEventSource\b(?:\s*\([^)\n]{0,80}\))?"),
    re.compile(r"\b(?:src|href)\s*=\s*[\"']?[^\"'\s>]*/api/[^\"'\s>]*[\"']?", re.IGNORECASE),
)


def live_requests(html: str) -> list[str]:
    """The requests a page makes, as the text that makes them; empty when it makes none.

    A concept must show made-up data, so a page that fetches, opens an XMLHttpRequest or EventSource, or loads a
    `src`/`href` from `/api/` is wired to live data. The bare text `/api/` is not a request: a made-up feature title
    such as "Status and /api/runs list jobs" in a table cell or a JS string is just data, and failing a concept for
    it once threw out a good design.
    """
    found: list[str] = []
    for pattern in LIVE_REQUESTS:
        for m in pattern.finditer(html):
            text = " ".join(m.group(0).split())
            if text not in found:
                found.append(text)
    return found


def concept_problems(folder: Path) -> list[str]:
    """What keeps a concept from being complete; empty when it is."""
    folder = Path(folder)
    problems = []
    page = folder / "index.html"
    if not page.is_file():
        problems.append(f"{page.name} is missing")
    else:
        html = page.read_text(errors="replace")
        if not html.strip():
            problems.append(f"{page.name} is empty")
        elif "<html" not in html.lower():
            problems.append(f"{page.name} has no <html> element")
        requests = live_requests(html)
        if requests:
            problems.append(f"{page.name} makes a request ({', '.join(requests[:3])}), which wires it to live data; "
                            f"a concept uses inline made-up data, so remove the request and write the data into the page")
    rationale = folder / "rationale.md"
    if not rationale.is_file():
        problems.append(f"{rationale.name} is missing")
    else:
        count = len(_rationale_lines(rationale.read_text(errors="replace")))
        if count != 5:
            problems.append(f"{rationale.name} holds {count} non-empty line(s), not 5")
    return problems


def _clean(item: str) -> str:
    return " ".join(item.split())


def rationale_from(answer: dict | None) -> tuple[list[str], str | None]:
    """The five cleaned rationale lines from the designer's answer, or ([], the problem)."""
    if not isinstance(answer, dict):
        return [], "the designer's answer was not JSON with a rationale"
    items = answer.get("rationale")
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        return [], "the designer's answer has no rationale list of strings"
    lines = [_clean(i) for i in items]
    if len(lines) != 5 or not all(lines):
        return [], f"the designer gave {sum(1 for l in lines if l)} non-empty rationale line(s), not 5"
    return lines, None


def write_rationale(folder: Path, lines: list[str]) -> None:
    """Write `rationale.md`, one stripped line per item, inner newlines collapsed to spaces."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "rationale.md").write_text("".join(_clean(l) + "\n" for l in lines))


def shoot_concept(p: Project, folder: Path) -> tuple[int, str, list[Path]]:
    """Photograph the concept's page with the project's screenshot command in page mode; PNGs go to `shots/`.

    Old PNGs in `shots/` are removed first. With no screenshot command nothing runs: (0, "", []).
    """
    folder = Path(folder)
    if not p.screenshot:
        return 0, "", []
    shots = folder / "shots"
    shots.mkdir(parents=True, exist_ok=True)
    for old in shots.glob("*.png"):
        old.unlink()
    env = {**os.environ, "WELD_SCREENSHOT_PAGE": str((folder / "index.html").absolute())}
    proc = subprocess.run(f"{p.screenshot} {shlex.quote(str(shots))}", shell=True, cwd=p.root, env=env,
                          capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or ""), sorted(shots.glob("*.png"))


def _tail(text: str, n: int = 300) -> str:
    return text.strip()[-n:] or "(no output)"


def _session(job, worker, cwd, prompt, *, role: str, **kw):
    """One worker session, through the job's log when there is a job."""
    if job is None:
        return worker.run(cwd, prompt, **kw)
    return jobs.run_session(job, worker, cwd, prompt, role=role, **kw)


class _JudgeWorker:
    """Hands each judge session of the round-robin to the job's log, with its "judge n of `of`" progress first.

    `jury.compare` is unchanged: it only sees a worker, so its blind temporary folder and prompt stay as they are.
    """

    def __init__(self, worker, job, of: int):
        self.worker, self.job, self.of, self.n = worker, job, of, 0

    def run(self, cwd, prompt, **kw):
        self.n += 1
        self.job.progress("judge", self.n, self.of)
        return jobs.run_session(self.job, self.worker, cwd, prompt, role="judge", **kw)


def run_design(p: Project, worker, screen: str, *, say=print, model: str | None = None,
               again: bool = False, job=None) -> list[dict]:
    """Make each direction's concept in turn, then photograph it; one result dict per direction, in order.

    A complete concept is kept without a session unless `again` is set. Each result is
    {"name", "ok", "kept", "problems", "shots"}; a failed session or screenshot is a problem of that concept only.
    """
    results = []
    for n, d in enumerate(DIRECTIONS, 1):
        if job is not None:
            job.progress("designer", n, len(DIRECTIONS), d["name"])
        folder = concept_dir(p.root, d["name"])
        problems: list[str] = []
        kept = not again and not concept_problems(folder)
        if kept:
            say(f"  {d['name']}: re-checked, already complete, kept")
        else:
            say(f"  {d['name']}: designing ({d['title']})")
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "rationale.md").unlink(missing_ok=True)   # a stale one must not pass for this session's answer
            res = _session(job, worker, p.root, designer_prompt(p, screen, d), role="designer",
                           tools=designer_tools(p), max_turns=p.max_turns_for("planner"),
                           model=model or p.model_for("planner"), schema=DESIGN_SCHEMA)
            if not res.ok:
                problems.append(f"the designer session failed: {_tail(res.error or res.text)}")
            else:
                lines, problem = rationale_from(res.json())
                if problem:
                    problems.append(problem)
                else:
                    write_rationale(folder, lines)
            problems += [x for x in concept_problems(folder) if not (problems and x.startswith("rationale.md"))]
        shots: list[Path] = []
        if not problems:
            code, output, shots = shoot_concept(p, folder)
            if code != 0:
                problems.append(f"the screenshot command exited {code}: {_tail(output)}")
        results.append({"name": d["name"], "ok": not problems, "kept": kept, "problems": problems, "shots": shots})
    return results


DECISION = Path("docs") / "design" / "decision.md"
OVERRULE = "A person may overrule this decision by editing this file: change the Winner line and say why."
TIEBREAK = ("Standings rank the concepts by pairs won, then by total judge votes across all pairings, then by the "
            "order of the directions (" + ", ".join(d["name"] for d in DIRECTIONS) + ") as the last tiebreak. "
            "An undecided pairing is won by neither concept, but its votes still count.")


def decision_path(root: Path) -> Path:
    return Path(root) / DECISION


def jury_question(screen: str) -> str:
    """The question every judge of the round-robin is asked, built from what the screen is for."""
    return (f"Which picture better serves this screen: {screen}? Prefer the one that is clear at a glance, "
            f"beautifully crafted and memorable.")


def why_no_decision(p: Project, results: list[dict]) -> str | None:
    """Why the round-robin cannot run on these results, with what to do; None when it can."""
    failed = [r["name"] for r in results if not r["ok"]]
    if failed:
        return (f"no decision was made: {', '.join(failed)} did not complete; fix the FAIL lines and run "
                f"`weld design` again, and the jury compares the three concepts once all are complete")
    if not p.screenshot:
        return ("no decision was made: the jury compares screenshots and none were taken; set `[commands] screenshot` "
                "in weld.toml, then run `weld design` again")
    missing = [r["name"] for r in results if not r["shots"]]
    if missing:
        return (f"no decision was made: the screenshot command wrote no PNG for {', '.join(missing)}; check that "
                f"`[commands] screenshot` writes PNGs into the folder it is given, then run `weld design` again")
    return None


def choose(p: Project, worker, screen: str, results: list[dict], *, say=print, model: str | None = None,
           rng=None, job=None) -> dict | None:
    """A round-robin jury over the three concepts; None, with no judge started, unless all are ok with a screenshot.

    Each concept is shown by its first screenshot (sorted). The three pairs of DIRECTIONS are each a 3-session
    `jury.compare` against the project's `[design] references` that exist, nine judge sessions in all. Returns
    {"screen", "question", "references", "pairings", "standings", "winner"}; `winner` is None when not one judge
    cast a vote, because then the standings would be the tiebreak alone.
    """
    if why_no_decision(p, results) is not None:
        return None
    by_name = {r["name"]: r for r in results}
    names = [d["name"] for d in DIRECTIONS]
    pictures = {n: sorted(by_name[n]["shots"])[0] for n in names}
    references = []
    for ref in p.design_references:
        if Path(ref).is_file():
            references.append(Path(ref))
        else:
            say(f"  warn reference {ref} does not exist, skipped; add the file or remove it from `[design] references`")
    question = jury_question(screen)
    pairs = ((0, 1), (0, 2), (1, 2))
    if job is not None:
        worker = _JudgeWorker(worker, job, of=3 * len(pairs))
    wins = {n: 0 for n in names}
    votes = {n: 0 for n in names}
    pairings = []
    for i, j in pairs:
        a, b = names[i], names[j]
        say(f"  jury: {a} against {b}")
        res = jury.compare(worker, pictures[a], pictures[b], question, references, sessions=3, rng=rng, model=model)
        side = {"A": a, "B": b}
        votes[a] += res["votes"]["A"]
        votes[b] += res["votes"]["B"]
        winner = side.get(res["winner"])
        if winner:
            wins[winner] += 1
        pairings.append({"a": a, "b": b, "votes": {a: res["votes"]["A"], b: res["votes"]["B"]}, "winner": winner,
                         "judges": [{"vote": side.get(jd["vote"]), "reason": jd["reason"], "error": jd["error"]}
                                    for jd in res["judges"]]})
    order = sorted(names, key=lambda n: (-wins[n], -votes[n], names.index(n)))
    standings = [{"name": n, "wins": wins[n], "votes": votes[n]} for n in order]
    return {"screen": screen, "question": question, "references": references, "pairings": pairings,
            "standings": standings, "winner": order[0] if sum(votes.values()) else None}


def _shown(path: Path, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return str(path)


def write_decision(root: Path, decision: dict) -> Path:
    """Write `docs/design/decision.md`: the winner, the question, standings, every judge's reason, the references."""
    root = Path(root)
    lines = ["# Design decision", "", f"Winner: {decision['winner']}", "", OVERRULE, "",
             f"Screen: {decision['screen']}", "", f"Question asked of every judge: {decision['question']}", "",
             "## Standings", "", TIEBREAK, ""]
    for place, s in enumerate(decision["standings"], 1):
        lines.append(f"{place}. {s['name']}: {s['wins']} pair(s) won, {s['votes']} judge vote(s)")
    lines += ["", "## Pairings", ""]
    for pr in decision["pairings"]:
        a, b = pr["a"], pr["b"]
        result = f"{pr['winner']} wins" if pr["winner"] else "undecided"
        lines += [f"### {a} against {b}: {pr['votes'][a]} to {pr['votes'][b]}, {result}", ""]
        for k, jd in enumerate(pr["judges"], 1):
            if jd["vote"]:
                lines.append(f"- judge {k} chose {jd['vote']}: {jd['reason']}")
            else:
                lines.append(f"- judge {k} cast no vote: {jd['error']}")
        lines.append("")
    lines += ["## References", ""]
    if decision["references"]:
        lines += [f"- {_shown(r, root)}" for r in decision["references"]]
    else:
        lines.append("No reference screenshots were shown; the judges compared the concepts with each other only.")
    path = decision_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


def decision_winner(root: Path) -> str | None:
    """The Winner line of docs/design/decision.md as it stands (a person may have overruled it); None without one."""
    path = decision_path(root)
    if not path.is_file():
        return None
    m = re.search(r"^Winner:[ \t]*(\S[^\n]*?)[ \t]*$", path.read_text(errors="replace"), re.MULTILINE)
    return m.group(1) if m else None


def job_result(root: Path, results: list[dict]) -> dict:
    """What `weld design` closes its job with: each concept's page and pictures, the winner and the decision file.

    Paths are relative to the project so the dashboard can link them. The winner and decision are those of
    docs/design/decision.md as it stands after the command, whether this command wrote it or kept an existing one.
    """
    concepts = [{"name": r["name"], "ok": r["ok"], "page": (CONCEPTS / r["name"] / "index.html").as_posix(),
                 "shots": [_shown(s, root) for s in r["shots"]]} for r in results]
    written = decision_path(root).is_file()
    return {"concepts": concepts, "winner": decision_winner(root) if written else None,
            "decision": DECISION.as_posix() if written else None}
