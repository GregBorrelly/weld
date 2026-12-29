"""A run written up for a person: what was asked, what was built, what the judge said, what it cost."""
from __future__ import annotations

from . import tokens
from .state import RunState, Store


def _scenario(s: dict) -> list[str]:
    """One verdict scenario: the file the factory matched it to, and the scenario's text quoted when it is unsatisfied."""
    name = s.get("name")
    if isinstance(s.get("file"), str):
        name = s["file"]
    elif "file" in s:
        name = f"{name} (no matching scenario file)"
    lines = [f"  - scenario {name}: {'satisfied' if s.get('satisfied') else 'NOT satisfied'}{': ' + s['note'] if s.get('note') else ''}"]
    text = s.get("text")
    if not s.get("satisfied") and isinstance(text, str) and text.strip():
        lines += [f"    > {l}" if l.strip() else "    >" for l in text.splitlines()]
    return lines


def _head(v: dict) -> str:
    """The start of a verdict's head line, up to and including the full stop before the summary.

    A verdict without a `criteria` list reads exactly as it always has: `pass, score 8/10.` A verdict with one also
    says how many criteria were met and, when the evaluator gave one, its own score beside the computed one; an
    unusable verdict (with or without a `criteria` list) says `unusable` in place of the count."""
    head = f"{'pass' if v.get('pass') else 'fail'}, score {v.get('score', '?')}/10"
    criteria = v.get("criteria")
    if not isinstance(criteria, list) and not v.get("unusable"):
        return head + "."
    rows = [c for c in criteria if isinstance(c, dict)] if isinstance(criteria, list) else []
    extra = ["unusable: a criterion had no entry with evidence"] if v.get("unusable") else \
        [f"{sum(1 for c in rows if c.get('met'))} of {len(rows)} criteria met"]
    if v.get("evaluator_score") is not None:
        extra.append(f"evaluator's own score {v['evaluator_score']}/10")
    return f"{head} ({'; '.join(extra)})."


def _cell(value: object) -> str:
    """Text safe inside one markdown table cell: pipes are escaped and line breaks become spaces."""
    return " ".join(str(value if value is not None else "").split()).replace("|", "\\|")


def _criteria_table(v: dict) -> list[str]:
    """The per-criterion table under a verdict, one row per criterion entry; empty when the verdict has no criteria."""
    rows = [c for c in v.get("criteria") or [] if isinstance(c, dict)] if isinstance(v.get("criteria"), list) else []
    if not rows:
        return []
    lines = ["", "| # | Criterion | Met | Evidence |", "|---|---|---|---|"]
    for c in rows:
        lines.append(f"| {_cell(c.get('n', '?'))} | {_cell(c.get('criterion', ''))} | {'yes' if c.get('met') else 'no'} "
                     f"| {_cell(c.get('evidence', ''))} |")
    return lines + [""]


def _tokens_line(events: list[dict]) -> str:
    t = tokens.total(events)
    return f"Tokens: {t['input']} in, {t['cached']} cached, {t['output']} out"


def report(store: Store, state: RunState) -> str:
    events = store.events(state.id)
    lines = [f"# Run {state.id}: {state.brief}", "", f"Phase: **{state.phase}**" + (f" ({state.note})" if state.note else ""),
             f"Cost: ${state.cost_usd:.2f}, {state.turns} agent turns", _tokens_line(events), f"Branch: `{state.branch or '-'}`", ""]
    if state.spec:
        lines += ["## Spec", "", state.spec.strip(), ""]
    lines += ["## Features", ""]
    for f in state.features:
        lines.append(f"### {f.id}: {f.title} — {f.status} ({f.attempts} attempt{'s' if f.attempts != 1 else ''})")
        for a in f.acceptance:
            lines.append(f"- {a}")
        for i, v in enumerate(f.verdicts, 1):
            lines.append(f"\nVerdict {i}: {_head(v)} {v.get('summary', '')}")
            if v.get("unverified"):                       # flagged, not failed: the factory's own test run is the hard gate
                blocked = (v.get("self_test") or {}).get("denied") if isinstance(v.get("self_test"), dict) else None
                lines.append("  - flag: passed without the evaluator running the test command itself" + (" (its run was blocked)" if blocked else ""))
            lines += _criteria_table(v)
            for issue in v.get("issues", []):
                lines.append(f"  - {issue}")
            for r in v.get("rubric", []) or []:
                if isinstance(r, dict):
                    lines.append(f"  - rubric {r.get('name', '?')} {r.get('score', '?')}/10: {r.get('evidence', '')}")
            for s in v.get("scenarios", []) or []:
                if isinstance(s, dict):
                    lines += _scenario(s)
        lines.append("")
    agents = [e for e in events if e["event"] == "agent.done"]
    if agents:
        lines += ["## Agent runs", ""] + [f"- {e['role']}: {'ok' if e['ok'] else 'failed'}, {e['turns']} turns, ${e['cost_usd']:.2f}" for e in agents] + [""]
    lines += tokens.report_lines(events)
    lines += _blocked([e for e in events if e["event"] == "agent.denied"])
    return "\n".join(lines)


def pr_body(store: Store, state: RunState, test_cmd: str = "", model: str = "") -> str:
    """What a pull request opened by Weld says: what was asked, what was built, how it was checked, then the detail.

    The first screen is for a person deciding whether to merge: the task in their own words, one row per feature
    with how the judge found it, and what stands behind a pass. The acceptance criteria with the judge's evidence,
    and the plan the builders worked from, are folded away underneath."""
    done = [f for f in state.features if f.status == "passed"]
    lines = ["## What was asked", "", "> " + " ".join(state.brief.split())[:1000], "", "## What was built", "",
             "| | Feature | Result | Attempts | The judge found |", "|---|---|---|---:|---|"]
    flags: list[str] = []
    for f in state.features:
        v = f.verdicts[-1] if f.verdicts else {}
        rows = [c for c in v.get("criteria") or [] if isinstance(c, dict)] if isinstance(v.get("criteria"), list) else []
        found = f"{sum(1 for c in rows if c.get('met'))} of {len(rows)} criteria met" if rows else (f"score {v.get('score')}/10" if v.get("score") is not None else "")
        mark = {"passed": "✅", "failed": "❌"}.get(f.status, "⏸")
        lines.append(f"| {mark} | **{f.id}** {_cell(f.title)} | {f.status} | {f.attempts} | {found} |")
        if v.get("unverified"):
            flags.append(f"{f.id}: the judge passed it on reading the change and on Weld's own test run, without running the tests itself.")
    lines += ["", "## How it was checked", ""]
    if test_cmd:
        lines.append(f"- **Your tests.** Weld ran `{test_cmd}` itself after every feature; a build whose tests fail never reaches the judge.")
    lines.append("- **A separate judge.** Each feature was graded by a fresh session that saw the change and the acceptance criteria, and never the builder's conversation.")
    lines.append("- **Nothing was merged.** Your branch is untouched; this pull request is the delivery.")
    for flag in flags:
        lines.append(f"- ⚠️ {flag}")
    left = [f for f in state.features if f.status != "passed"]
    if left:
        lines.append(f"- ⚠️ {len(left)} of {len(state.features)} features did not pass and are not in this pull request: " + ", ".join(f"{f.id} ({f.status})" for f in left) + ".")
    lines += ["", "<details><summary>Acceptance criteria and the judge's evidence</summary>", ""]
    for f in state.features:
        lines += [f"### {f.id}: {f.title}", ""]
        v = f.verdicts[-1] if f.verdicts else {}
        table = _criteria_table(v)
        if table:
            lines += table
        else:
            lines += [f"- {a}" for a in f.acceptance]
        if v.get("summary"):
            lines += ["", f"_{' '.join(str(v['summary']).split())[:900]}_"]
        for issue in v.get("issues") or []:
            lines.append(f"- {issue}")
        lines.append("")
    lines += ["</details>", ""]
    if state.spec:
        lines += ["<details><summary>The plan the builders worked from</summary>", "", state.spec.strip()[:30000], "", "</details>", ""]
    tail = [f"run `{state.id}`", f"{len(done)} of {len(state.features)} features", f"{state.turns} agent turns"]
    if model:
        tail.append(f"model {model}")
    tail.append(f"about ${state.cost_usd:.2f} at API rates (an estimate; a plan is not billed per run)")
    lines += ["---", "Opened by [Weld](https://github.com/GregBorrelly/weld): " + " · ".join(tail) + "."]
    return "\n".join(lines)


def _blocked(denied: list[dict]) -> list[str]:
    """The tool calls Claude Code blocked, grouped by role in the order the roles first hit one."""
    lines = ["## Blocked tool calls", ""]
    if not denied:
        return lines + ["None: no tool call was blocked.", ""]
    by_role: dict[str, list[str]] = {}
    for e in denied:
        by_role.setdefault(str(e.get("role") or "?"), []).append(f"- {e.get('tool') or '?'}: {e.get('target', '')}")
    for role, items in by_role.items():
        lines += [f"### {role}", ""] + items + [""]
    return lines
