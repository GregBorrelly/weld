"""The plan's usage window: how much of it the factory has used, how big it is, and how the factory narrows itself.

The factory budgets the plan's 5-hour usage window, not dollars. It sees only its own tokens (from the `agent.done`
events), so every figure here is an estimate: the person's own use of the plan fills the same window and is not measured.
Everything is pure except `UsageLog`, which reads the event logs and caches what it parsed.
"""
from __future__ import annotations

import dataclasses
import json
import threading
from pathlib import Path
from typing import NamedTuple

WINDOW_SECONDS = 5 * 3600
DEFAULT_WINDOW_TOKENS = 10_000_000    # the starting guess for a window's size, until a usage limit is hit
FLOOR_FRACTION = 0.25                 # a measured window is never taken as smaller than this share of the default
HISTORY_SECONDS = 7 * 86400           # older sessions are neither read nor learned from


class Record(NamedTuple):
    t: float
    weight: int
    hit: bool


def _n(e: dict, key: str) -> int:
    try:
        return int(e.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def weight(e: dict) -> int:
    """The weight of one `agent.done` event: input plus output tokens plus a tenth of the cached tokens."""
    return _n(e, "input_tokens") + _n(e, "output_tokens") + _n(e, "cached_tokens") // 10


def windows(records) -> list[tuple[float, float, list[Record]]]:
    """(start, end, records) for each usage window. One opens at the first record outside the earlier window."""
    out: list[tuple[float, float, list[Record]]] = []
    for r in sorted(records, key=lambda r: r.t):
        if out and r.t < out[-1][1]:
            out[-1][2].append(r)
        else:
            out.append((r.t, r.t + WINDOW_SECONDS, [r]))
    return out


def level(fraction: float) -> int:
    """How far the factory narrows itself at this fraction of its share: 0 nothing, 4 stop."""
    if fraction >= 1.0:
        return 4
    if fraction >= 0.9:
        return 3
    if fraction >= 0.8:
        return 2
    if fraction >= 0.7:
        return 1
    return 0


def status(records, now: float, share: float) -> dict:
    """The state of the window at `now`: used, capacity, the factory's allowed part, what is left and when it resets."""
    wins = windows(records)
    cur = wins[-1] if wins and now < wins[-1][1] else None
    used = sum(r.weight for r in cur[2]) if cur else 0
    hit_at = None
    capacity = None
    for _start, _end, recs in reversed(wins):         # the most recent hit decides
        hits = [i for i, r in enumerate(recs) if r.hit]
        if hits:
            i = hits[-1]
            hit_at = recs[i].t
            capacity = max(sum(r.weight for r in recs[:i + 1]), int(FLOOR_FRACTION * DEFAULT_WINDOW_TOKENS))
            break
    measured = capacity is not None
    if capacity is None:                              # the current window never counts towards capacity
        done = [sum(r.weight for r in recs) for _s, end, recs in wins if end <= now]
        capacity = max([DEFAULT_WINDOW_TOKENS] + done)
    allowed = int(capacity * share)
    fraction = used / allowed if allowed else 0
    return {
        "used": used, "capacity": capacity, "allowed": allowed, "fraction": fraction,
        "left": max(0, allowed - used),
        "resets_at": cur[1] if cur else None, "window_start": cur[0] if cur else None,
        "measured": measured, "hit_at": hit_at, "share": share, "level": level(fraction),
    }


# (level, setting, target as a function of the configured settings): the one place the order of narrowing lives.
STEPS = [
    (1, "planners", lambda b: 1),
    (2, "area_planners", lambda b: 0),
    (2, "plan_ahead", lambda b: False),
    (3, "parallel_builders", lambda b: max(1, min(2, b.parallel_builders))),
]


def _changes(base, lvl: int) -> list[tuple[str, object]]:
    """(setting, target) for each step up to `lvl` that lowers the setting; a setting already low enough is left alone."""
    return [(s, fn(base)) for lv, s, fn in STEPS if lv <= lvl and getattr(base, s) > fn(base)]


def narrowed(base, lvl: int):
    """A copy of the settings with every step up to `lvl` applied. The base is not changed."""
    return dataclasses.replace(base, **dict(_changes(base, lvl)))


def holding_back(base, lvl: int) -> list[str]:
    """Phrases for the settings that narrowing actually changed, in step order."""
    words = {
        "planners": lambda t: f"one plan at a time instead of {base.planners}",
        "area_planners": lambda t: "area planning off",
        "plan_ahead": lambda t: "plan-ahead off",
        "parallel_builders": lambda t: f"{t} lanes instead of {base.parallel_builders}",
    }
    return [words[s](t) for s, t in _changes(base, lvl)]


class UsageLog:
    """The usage records in a factory's event logs, read with a bound: old files are skipped, unchanged ones not re-parsed."""

    def __init__(self, factory_root: Path):
        self.root = Path(factory_root)
        self._cache: dict[Path, tuple[tuple[int, int], list[Record]]] = {}
        self._lock = threading.Lock()

    def _files(self) -> list[Path]:
        return (sorted(self.root.glob("runs/*/events.jsonl")) + sorted(self.root.glob("exams/*/runs/*/events.jsonl"))
                + sorted(self.root.glob("jobs/*/events.jsonl")))

    @staticmethod
    def _parse(path: Path) -> list[Record]:
        out: list[Record] = []
        try:
            lines = path.read_text().splitlines()
        except (OSError, UnicodeDecodeError):
            return out
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("event") == "agent.done":
                try:
                    t = float(e["t"])
                except (KeyError, TypeError, ValueError):
                    continue
                out.append(Record(t, weight(e), e.get("transient") == "usage limit"))
        return out

    def records(self, now: float) -> list[Record]:
        """The `agent.done` records from the last HISTORY_SECONDS, oldest first."""
        cutoff = now - HISTORY_SECONDS
        out: list[Record] = []
        with self._lock:
            for path in self._files():
                try:
                    st = path.stat()
                except OSError:
                    continue
                if st.st_mtime < cutoff:
                    continue
                key = (st.st_mtime_ns, st.st_size)
                hit = self._cache.get(path)
                if hit is None or hit[0] != key:
                    hit = (key, self._parse(path))
                    self._cache[path] = hit
                out += [r for r in hit[1] if r.t >= cutoff]
        return sorted(out, key=lambda r: r.t)
