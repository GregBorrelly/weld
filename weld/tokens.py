"""Token accounting from the event log: what each role used, summed from `agent.done` events.

Old logs have no token fields, so a missing count is 0 rather than an error."""
from __future__ import annotations


def _n(e: dict, key: str) -> int:
    try:
        return int(e.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _blank() -> dict:
    return {"sessions": 0, "input": 0, "cached": 0, "output": 0, "cost_usd": 0.0}


def _add(row: dict, e: dict) -> None:
    row["sessions"] += 1
    row["input"] += _n(e, "input_tokens")
    row["cached"] += _n(e, "cached_tokens")
    row["output"] += _n(e, "output_tokens")
    try:
        row["cost_usd"] += float(e.get("cost_usd") or 0)
    except (TypeError, ValueError):
        pass


def by_role(events) -> dict[str, dict]:
    """Sessions, input, cached, output tokens and dollars per role, summed over the `agent.done` events."""
    out: dict[str, dict] = {}
    for e in events:
        if e.get("event") == "agent.done":
            _add(out.setdefault(e.get("role") or "unknown", _blank()), e)
    return out


def total(events) -> dict:
    """The same figures summed over every role."""
    row = _blank()
    for e in events:
        if e.get("event") == "agent.done":
            _add(row, e)
    return row


def compact(n: int) -> str:
    """A token count a person can read at a glance: 940, 85k, 1.2M."""
    n = int(n)
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{round(n / 1000)}k"
    return f"{n / 1_000_000:.1f}M"


def _row(label: str, r: dict) -> str:
    return f"| {label} | {r['sessions']} | {r['input']} | {r['cached']} | {r['output']} | ${r['cost_usd']:.2f} |"


def report_lines(events) -> list[str]:
    """The `## Tokens` section of `weld report`: a table per role and a Total row, or a note for old runs."""
    roles, tot = by_role(events), total(events)
    lines = ["## Tokens", ""]
    if not (tot["input"] or tot["cached"] or tot["output"]):
        return lines + ["No token counts recorded (this run predates token recording).", ""]
    lines += ["| Role | Sessions | Input | Cached | Output | Cost |", "|---|---|---|---|---|---|"]
    return lines + [_row(role, r) for role, r in roles.items()] + [_row("Total", tot), ""]


def _pct(a: int, b: int) -> str:
    if a == 0:
        return "n/a" if b else "0%"
    return f"{(b - a) / a * 100:+.0f}%"


def _settings(events) -> str:
    ev = [e for e in events if e.get("event") == "run.reductions"]
    if not ev:
        return "not recorded"
    return ", ".join(f"{k} {'on' if ev[-1].get(k) else 'off'}" for k in ("map", "slices", "trust"))


def _slicing(events) -> str:
    ev = [e for e in events if e.get("event") == "spec.sliced"]
    if not ev:
        return "no spec.sliced events"
    text = f"spec sliced for {sum(1 for e in ev if e.get('sliced'))} of {len(ev)} sessions"
    fell: list[str] = []
    for e in ev:
        if not e.get("sliced"):
            item = f"{e.get('feature', '?')} ({e['why']})" if e.get("why") else str(e.get("feature", "?"))
            if item not in fell:
                fell.append(item)
    return text + (f"; fell back: {', '.join(fell)}" if fell else "")


def compare_text(store, a: str, b: str | None = None) -> str:
    """Per-role token rows for run A, or A and B side by side with the change in percent, then each run's settings."""
    ids = [a] + ([b] if b else [])
    evs = {i: store.events(i) for i in ids}
    if b is None:
        out = [f"Tokens for run {a}", "", "| Role | Sessions | Input | Cached | Output | Cost |", "|---|---|---|---|---|---|"]
        out += [_row(role, r) for role, r in by_role(evs[a]).items()] + [_row("Total", total(evs[a]))]
    else:
        ra, rb = by_role(evs[a]), by_role(evs[b])
        out = [f"Tokens for run {a} (A) and run {b} (B)", "",
               "| Role | A input | B input | change | A cached | B cached | change | A output | B output | change | A total | B total | change |",
               "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        z = _blank()
        rows = [(role, ra.get(role, z), rb.get(role, z)) for role in list(ra) + [r for r in rb if r not in ra]]
        rows.append(("Total", total(evs[a]), total(evs[b])))
        for role, x, y in rows:
            cells = [role]
            for k in ("input", "cached", "output"):
                cells += [str(x[k]), str(y[k]), _pct(x[k], y[k])]
            tx, ty = x["input"] + x["cached"] + x["output"], y["input"] + y["cached"] + y["output"]
            cells += [str(tx), str(ty), _pct(tx, ty)]
            out.append("| " + " | ".join(cells) + " |")
    out.append("")
    for i in ids:
        out += [f"Run {i}:", f"  reductions: {_settings(evs[i])}", f"  {_slicing(evs[i])}"]
    return "\n".join(out)
