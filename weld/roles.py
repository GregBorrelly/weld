"""The three roles and what each may do.

Planner: reads the project, turns a brief into a spec and a feature list. Read-only.
Reviewer: a fresh session that reads the spec as a skeptical colleague would, before anything is built.
         Read-only. Where a person used to approve the spec, this agent does, and sends it back when it is thin.
Builder: makes one feature in the worktree, runs the tests, commits. May edit anything but the
         protected paths (scenarios, the contract file, whatever the project lists).
Evaluator: a fresh session with no memory of the build. Reads the diff, runs the tests and checks,
         grades the feature against its acceptance criteria and the holdout scenarios. Read-only,
         and tuned to be skeptical: it is told that its job is to find what is wrong.

Each role gets its prompt from `prompts/<role>.md` with the blanks filled in, and a JSON schema for
its answer, so the factory parses a structure rather than prose.
"""
from __future__ import annotations

import re
from pathlib import Path

from .project import Project

PROMPTS = Path(__file__).parent / "prompts"

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "spec": {"type": "string", "description": "The product spec in markdown: goal, scope, what is out of scope, design notes."},
        "summary": {"type": "string", "description": "Optional: one paragraph on the whole spec, given to builders and evaluators beside their own feature's part of it."},
        "features": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "spec": {"type": "string", "description": "Optional: the part of the spec this feature needs (files, interfaces, conventions), copied from the spec."},
                    "title": {"type": "string"},
                    "acceptance": {"type": "array", "items": {"type": "string"}},
                    "visual": {"type": "boolean", "description": "True when the feature changes what a person sees."},
                    "after": {"type": "array", "items": {"type": "string"},
                              "description": "Ids of the earlier features this one needs built first. [] when it needs none. Leave out when unsure."},
                },
                "required": ["id", "title", "acceptance"],
            },
        },
    },
    "required": ["spec", "features"],
}

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "pass": {"type": "boolean"},
        "score": {"type": "integer", "minimum": 0, "maximum": 10},
        "issues": {"type": "array", "items": {"type": "string"}},
        "scenarios": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "satisfied": {"type": "boolean"}, "note": {"type": "string"}},
                "required": ["name", "satisfied"],
            },
        },
        "summary": {"type": "string"},
        "rubric": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "score": {"type": "integer", "minimum": 0, "maximum": 10}, "evidence": {"type": "string"}},
                "required": ["name", "score", "evidence"],
            },
        },
        "criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"n": {"type": "integer", "minimum": 1}, "criterion": {"type": "string"},
                               "met": {"type": "boolean"}, "evidence": {"type": "string"}},
                "required": ["n", "met", "evidence"],
            },
        },
    },
    "required": ["pass", "score", "issues", "summary", "criteria"],
}

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "approve": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["approve", "issues", "summary"],
}

AREAS_SCHEMA = {
    "type": "object",
    "properties": {
        "spec": {"type": "string", "description": "The overall spec in markdown: goal, scope, out of scope, and what the areas share."},
        "areas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "One lower-case word, used as a prefix for feature ids."},
                    "scope": {"type": "string", "description": "What this area builds, and the files it owns."},
                    "must_not_touch": {"type": "string", "description": "Files and behaviour that belong to other areas."},
                    "needs": {"type": "array", "items": {"type": "string"}, "description": "Names of areas that must be built before this one. [] for none."},
                },
                "required": ["name", "scope"],
            },
        },
    },
    "required": ["spec", "areas"],
}

PROPOSE_SCHEMA = {
    "type": "object",
    "properties": {"brief": {"type": "string"}, "why": {"type": "string"}},
    "required": ["brief", "why"],
}


def _bash(cmd: str) -> str:
    return f"Bash({cmd}:*)"


def planner_tools(p: Project) -> list[str]:
    return ["Read", "Glob", "Grep", _bash("git log"), _bash("git status")]


def reviewer_tools(p: Project) -> list[str]:
    return planner_tools(p)


def builder_tools(p: Project) -> list[str]:
    """The builder may run the project's own commands. A compound one (`a && b`) is also allowed part by part, because
    Claude Code checks each part of a command on its own: with only the whole string allowed, a builder could run
    neither half (found 17 Dec 2026 on Page to Piano, whose test is `npm run -s test:web && .venv/bin/python ...`:
    builders could not run the tests and handed in work they had never seen pass). `[commands] builder_may_run` adds
    a project's further prefixes, such as a single-test runner or `mkdir -p`."""
    tools = ["Read", "Edit", "Write", "Glob", "Grep", _bash("git add"), _bash("git commit"), _bash("git status"), _bash("git diff"), _bash("git log")]
    for cmd in [p.test, *p.check, *([p.install] if p.install else []), *p.builder_may_run]:
        for rule in [_bash(cmd), *(_bash(seg) for seg in split_command(cmd))]:
            if rule not in tools:
                tools.append(rule)
    return tools


def resolver_tools(p: Project) -> list[str]:
    return builder_tools(p) + [_bash("git merge")]


_OPERATORS = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")


def split_command(cmd: str) -> list[str]:
    """Split a shell command into its subcommands on `&&`, `||`, `;` and `|`, stripped, empty parts dropped.

    `2>&1` holds none of these operators, so it stays inside its segment. This is not a shell parser: quoting is ignored.
    """
    return [part.strip() for part in _OPERATORS.split(cmd or "") if part.strip()]


def allows(tools: list[str], command: str) -> bool:
    """Whether the Bash rules in `tools` let `command` run: a conservative model of Claude Code's prefix matching.

    Every segment of the command (see `split_command`) must be covered by some rule. `Bash(p:*)` covers a segment
    equal to `p` or starting with `p` and a space; `Bash(x)` covers only a segment exactly equal to `x`.
    An empty command is never allowed.
    """
    prefixes, exact = [], set()
    for t in tools or []:
        if not (isinstance(t, str) and t.startswith("Bash(") and t.endswith(")")):
            continue
        body = t[5:-1]
        if body.endswith(":*"):
            prefixes.append(body[:-2])
        else:
            exact.add(body)
    segments = split_command(command if isinstance(command, str) else "")
    if not segments:
        return False
    return all(seg in exact or any(p and (seg == p or seg.startswith(p + " ")) for p in prefixes) for seg in segments)


def _abs(worktree: Path) -> str:
    return str(Path(worktree).absolute())


def evaluator_tools(p: Project, shots_dir: Path | None = None, worktree: Path | None = None, trust: bool = True) -> list[str]:
    """`trust` (with a `test_one` command) also lets the evaluator run a single test module.

    `shots_dir` adds a Read rule for the attempt's screenshots, which live outside the worktree.

    "Read(/" + "/abs/path" + "/**)" gives `Read(//abs/path/**)`, the form Claude Code uses for an absolute path.
    `worktree` adds an exact `Bash(cd <worktree>)` rule, so the evaluator may type `cd <worktree> && <test>`.
    """
    tools = ["Read", "Glob", "Grep", _bash("git diff"), _bash("git log"), _bash("git show"), _bash(p.test)] + [_bash(c) for c in p.check]
    for cmd in [p.test, *p.check]:       # each segment of a compound configured command, as Claude Code checks each on its own
        tools += [r for r in dict.fromkeys(_bash(seg) for seg in split_command(cmd)) if r not in tools]
    # A deliberate widening: these let the evaluator end a command with `| tail -40` or `| head -50`, but Claude Code's
    # rules cannot say "only after a pipe", so they also allow `tail /any/file` on its own. That grants no new reach:
    # the evaluator already has the unscoped Read tool, which reads any path, and tail/head only read.
    tools += [_bash("tail"), _bash("head")]
    if trust and p.test_one:
        tools.append(_bash(p.test_one))
    if worktree is not None:             # exact rules; the resolved path too, as macOS shows /private/var for /var
        tools += [f"Bash(cd {path})" for path in dict.fromkeys([_abs(worktree), str(Path(worktree).resolve())])]
    if shots_dir is not None:
        tools.append("Read(/" + str(shots_dir) + "/**)")
    return tools


def trust_text(p: Project) -> str:
    """Tells the evaluator the factory's own test run is authoritative; it goes in through `{test_result}`, as the prompt file is protected."""
    one = (f" with `{p.test_one} tests.test_<topic>`" if p.test_one else "")
    return (f"The factory ran the whole test command `{p.test}` in this worktree just now and it exited 0. That result is "
            "authoritative: do not run the whole test command again. Run only individual tests you have a specific reason "
            f"to doubt{one}, and say in your summary which ones you ran and why, or that you ran none.")


def allowed_commands_text(p: Project, worktree: Path, base: str, trust: bool = False) -> str:
    """The exact commands the evaluator may run, one per line in backticks; it reaches the evaluator through `{test_result}`.

    With `trust` (and a `test_one` command) the single-module form is added after the usual text, so the text without
    it stays an exact prefix of the text with it.
    """
    tail = " 2>&1 | tail -60"
    cmds = [p.test + tail] if p.test.strip() else []
    cmds += [c + tail for c in p.check]
    if p.test.strip():
        cmds.append(f"cd {_abs(worktree)} && {p.test}{tail}")
    cmds += [f"git diff {base}..HEAD", "git log", "git show"]
    lines = "\n".join(f"- `{c}`" for c in cmds)
    text = ("Commands you may run (these exact forms; the same command without 2>&1 or without the tail also works):\n"
            f"{lines}\n"
            "Any other command is blocked: the factory logs every blocked call, and the run report lists them.")
    if trust and p.test_one:
        text += ("\nOne more form is allowed, for running a single test module:\n"
                 f"- `{p.test_one} tests.test_<topic>{tail}`")
    return text


RUBRIC = ("usefulness", "hierarchy", "craft", "originality", "consistency")
RUBRIC_PASS = 7

_RUBRIC_MEANING = {
    "usefulness": "does the first screen answer what the person came to find out?",
    "hierarchy": "hierarchy and clarity: does the eye land on what matters first, and is it clear what everything is?",
    "craft": "spacing, alignment, type, and no truncated or overflowing text.",
    "originality": "does it look designed for this product rather than like a template?",
    "consistency": "consistency: do the parts look like one product, across the pictures and with the rest of the product?",
}


def rubric_text() -> str:
    """The design rubric for visual features; the factory enforces it, so the evaluator is told the rule up front."""
    parts = "\n".join(f"- {name}: {_RUBRIC_MEANING[name]}" for name in RUBRIC)
    return ("This feature is visual. Score the pictures on this design rubric, each part from 0 to 10 (a score out of ten) "
            "with one sentence of evidence naming what you saw:\n"
            f"{parts}\n"
            'Put the scores in a `rubric` array of {"name", "score", "evidence"} objects, one per part, named as above. '
            f"Any score under {RUBRIC_PASS} fails the attempt, whatever your `pass` says, and a missing part counts as 0.")


def enforce_rubric(verdict: dict) -> dict:
    """Fail a visual feature's verdict on any rubric part under 7, or missing, so the rule does not rest on the evaluator's own pass.

    Entries match by casefolded prefix ("Hierarchy and clarity" is hierarchy); the evidence becomes the builder's issues.
    """
    entries = [e for e in verdict.get("rubric") or [] if isinstance(e, dict) and isinstance(e.get("name"), str)]
    issues = list(verdict.get("issues") or [])
    failed = False
    for name in RUBRIC:
        entry = next((e for e in entries if e["name"].strip().casefold().startswith(name)), None)
        score, evidence = 0, "no score given"
        if entry is not None:
            try:
                score = int(entry.get("score"))
            except (TypeError, ValueError):
                score = 0
            evidence = str(entry.get("evidence") or "no evidence given")
        if score < RUBRIC_PASS:
            failed = True
            issues.append(f"{name} {score}/10: {evidence}")
    if failed:
        verdict = {**verdict, "pass": False, "issues": issues}
    return verdict


def criteria_text(acceptance: list[str]) -> str:
    """What the evaluator is told about per-criterion verdicts; it goes in through `{test_result}`, as the prompt file is protected.

    It names the required `criteria` array and its fields, says that a missing entry makes the verdict unusable, and says
    that the factory, not the evaluator, decides `pass` and `score`.
    """
    count = len(acceptance or [])
    return ("Per-criterion verdict (required): your JSON answer must also hold a `criteria` array with exactly one entry per "
            f"numbered acceptance criterion above ({count} in all), each an object "
            '{"n": <the criterion\'s number>, "met": true or false, "evidence": "..."}. '
            "The evidence is a file and line, a test name, or a command you ran and its output. "
            "A missing entry, or one with blank evidence, makes the verdict unusable and fails the attempt. "
            "The factory computes `pass` itself (every criterion met and no scenario unsatisfied) and computes the score "
            "from the share of criteria met; the `pass` and `score` you give are recorded only as your own opinion and decide nothing.")


def _usable_entry(entry, total: int) -> bool:
    if not isinstance(entry, dict):
        return False
    n, evidence = entry.get("n"), entry.get("evidence")
    return (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= total
            and isinstance(evidence, str) and bool(evidence.strip()))


def _counting_entries(verdict: dict, total: int) -> dict[int, dict]:
    found: dict[int, dict] = {}
    entries = verdict.get("criteria")
    for entry in entries if isinstance(entries, list) else []:
        if _usable_entry(entry, total) and entry["n"] not in found:
            found[entry["n"]] = entry
    return found


def missing_criteria(verdict: dict, acceptance: list[str]) -> list[int]:
    """The numbers (1-based, ascending) of the criteria that have no counting entry in the evaluator's verdict, by the rule of judge_criteria."""
    total = len(acceptance or [])
    found = _counting_entries(verdict, total)
    return [n for n in range(1, total + 1) if n not in found]


def judge_criteria(verdict: dict, acceptance: list[str]) -> dict:
    """Compute pass and score from the evaluator's per-criterion entries; returns a new dict and never mutates `verdict`.

    An entry counts for criterion n when its `n` is an int (not a bool) in 1..len(acceptance) and its evidence is a
    non-blank string; the first such entry for each n wins. If any criterion has no counting entry, the verdict is
    unusable: pass False, score 0, `unusable` True, and a first issue naming the missing criteria by number and text.
    Otherwise `criteria` is normalised to one entry per criterion in order, pass is every criterion met and no scenario
    unsatisfied, and score is round(10 * met / total) (10 or 0 by pass when there are no criteria). Either way the
    evaluator's own pass and score are kept as `evaluator_pass` and `evaluator_score`.
    """
    acceptance = list(acceptance or [])
    total = len(acceptance)
    found = _counting_entries(verdict, total)
    issues = list(verdict.get("issues") or [])
    out = {**verdict, "evaluator_score": verdict.get("score"), "evaluator_pass": verdict.get("pass")}
    missing = [n for n in range(1, total + 1) if n not in found]
    if missing:
        named = ", ".join(f'{n} ("{acceptance[n - 1]}")' for n in missing)
        issue = f"The evaluator's verdict gave no entry with evidence for criteria {named}; the attempt is judged again."
        out.update({"pass": False, "score": 0, "unusable": True, "issues": [issue] + issues})
        return out
    criteria = []
    for n in range(1, total + 1):
        entry = found[n]
        criteria.append({"n": n, "criterion": acceptance[n - 1], "met": entry.get("met") is True, "evidence": entry["evidence"]})
    met = sum(1 for c in criteria if c["met"])
    scenarios_ok = not any(isinstance(s, dict) and not s.get("satisfied") for s in verdict.get("scenarios") or [])
    passed = met == total and scenarios_ok
    score = round(10 * met / total) if total else (10 if passed else 0)
    for c in criteria:
        if not c["met"]:
            text = f"criterion {c['n']} not met: {c['criterion']}: {c['evidence']}"
            if text not in issues:
                issues.append(text)
    out.update({"pass": passed, "score": score, "criteria": criteria, "issues": issues})
    return out


def screenshots_text(paths: list[Path], output: str, visual: bool = False) -> str:
    """What the evaluator is told about the screenshot step; it goes in through `{test_result}`, as the prompt file is protected."""
    if not paths:
        tail = output[-500:].rstrip() or "(no output)"
        return ("Screenshots: the screenshot command ran and exited 0 but no pictures were taken. Its output tail:\n"
                f"{tail}\n"
                "Judge the feature's visual criteria from the code instead, and say in your summary that you could not see the page.")
    lines = "\n".join(f"- {p}" for p in paths)
    return ("Screenshots the factory took after the tests passed (absolute paths):\n"
            f"{lines}\n"
            "Open each picture with the Read tool. Judge the pictures against the feature's visual acceptance criteria and the "
            "scenarios it touches, and name in your summary what you saw in each picture. The pictures were made by the "
            "worktree's own code (scripts/screenshot.py and whatever it runs, which the builder may have changed), so a "
            "picture that does not match the code or the criteria is a finding."
            + ("\n\n" + rubric_text() if visual else ""))


def prompt(role: str, **fill: str) -> str:
    text = (PROMPTS / f"{role}.md").read_text()
    return re.sub(r"\{(\w+)\}", lambda m: fill.get(m.group(1), m.group(0)), text)   # one pass: filled text is never scanned again


def scenarios_text(p: Project) -> str:
    files = p.scenario_files()
    if not files:
        return "(this project has no holdout scenarios yet)"
    parts = []
    for f in files:
        parts.append(f"### {f.relative_to(p.scenarios).as_posix()}\n{f.read_text().strip()}")
    return "\n\n".join(parts)
