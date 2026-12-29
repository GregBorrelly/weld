"""The latest judge exam score, by defect kind, its trend and the drop since the exam before it."""
from __future__ import annotations

from pathlib import Path

from . import exam as exammod

TREND = 5          # how many scored exams the trend shows
DROP_LIMIT = 10    # a fall of more than this many points needs the person


def scored(root: Path) -> list[dict]:
    """Exams that count toward the score, oldest first: done, not a branch's `gate-after`, with defects planted."""
    return [e for e in exammod.load_exams(root)
            if e.get("status") == "done" and e.get("trigger") != "gate-after"
            and exammod.caught(e.get("cases") or [])[1] > 0]


def _percent(exam: dict) -> int:
    c, n = exammod.caught(exam.get("cases") or [])
    return round(100 * c / n)


def latest(root: Path) -> dict | None:
    """The newest scored exam as `id, created, trigger, caught, planted, percent, by_kind, trend, drop`, or None."""
    exams = scored(root)
    if not exams:
        return None
    last = exams[-1]
    cases = last.get("cases") or []
    c, n = exammod.caught(cases)
    by_kind = {}
    for kind in dict.fromkeys(x.get("kind") for x in cases if x.get("kind") != "clean"):
        kc, kn = exammod.caught(cases, kind)
        if kn > 0:
            by_kind[kind] = [kc, kn]
    percent = _percent(last)
    return {"id": last.get("id", ""), "created": last.get("created", 0), "trigger": last.get("trigger", "manual"),
            "caught": c, "planted": n, "percent": percent, "by_kind": by_kind,
            "trend": [_percent(e) for e in exams[-TREND:]],
            "drop": _percent(exams[-2]) - percent if len(exams) > 1 else 0}


def attention_text(score: dict | None) -> str | None:
    """What needs the person when the score fell by more than ten points, else None."""
    if not score or score.get("drop", 0) <= DROP_LIMIT:
        return None
    d, now = score["drop"], score["percent"]
    return (f"judge exam score fell {d} points: {now + d}% → {now}% (exam {score['id']}); "
            "run weld exam . to see which defects it now misses")


def status_lines(score: dict | None) -> list[str]:
    """The lines `weld status` prints for the judge exam."""
    if not score:
        return ["judge exam: none yet; run weld exam ."]
    lines = [f"judge exam {score['id']}: caught {score['caught']} of {score['planted']} ({score['percent']}%), "
             f"trend {' → '.join(str(p) for p in score['trend'])}"]
    for kind, (c, n) in score["by_kind"].items():
        lines.append(f"    {kind}: caught {c} of {n}")
    text = attention_text(score)
    if text:
        lines.append(f"NEEDS YOU: {text}")
    return lines
