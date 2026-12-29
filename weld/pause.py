"""A pause asked for by a person: stop the run at the next safe point inside the round.

A safe point is the end of the agent session or factory step in flight. Nothing is killed, and the run
keeps its phase and features, so `weld start` or `weld resume RUN-ID` carries on from there.
This differs from `weld stop`, which lets the round finish and then ends the loop.

The request is the file `.weld/PAUSE`. This module reads, writes and removes it, and turns the event
log into a sentence that says what the pause is waiting for. It imports nothing from the run engine,
the loop, the CLI or the dashboard, so each of them can import it.
"""
from __future__ import annotations

import time
from pathlib import Path

from weld.state import state_dir

NOTE_PREFIX = "paused by a person"


def pause_file(root: Path) -> Path:
    """The pause request file of a project."""
    return state_dir(Path(root)) / "PAUSE"


def note_at(now: float | None = None) -> str:
    """The run's note for a pause asked for at `now`, in local time."""
    return f"{NOTE_PREFIX} at {time.strftime('%H:%M', time.localtime(now))}"


def request(root: Path, now: float | None = None) -> str:
    """Write the pause request and return its note."""
    note = note_at(now)
    path = pause_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(note + "\n")
    return note


def requested(root: Path) -> str | None:
    """The note of a pending request, or None. An empty file still counts as a request."""
    try:
        text = pause_file(root).read_text()
    except FileNotFoundError:
        return None
    return text.strip() or NOTE_PREFIX


def clear(root: Path) -> bool:
    """Remove the pause request. True if there was one."""
    try:
        pause_file(root).unlink()
    except FileNotFoundError:
        return False
    return True


class PausedByPerson(Exception):
    """Raised at a safe point when a person asked for a pause.

    It is deliberately not a subclass of the engine's Pause or Stop, so the loop never waits it out
    and the handlers for those errors do not swallow it.
    """

    def __init__(self, note: str):
        super().__init__(note)
        self.note = note

    def __str__(self) -> str:
        return self.note


def is_person_note(note: str | None) -> bool:
    """True when a run's note says a person paused it."""
    return bool(note) and note.startswith(NOTE_PREFIX)


def _field(feature, name: str) -> str:
    """A field of a Feature object or of a dict."""
    if isinstance(feature, dict):
        return feature.get(name) or ""
    return getattr(feature, name, "") or ""


def in_flight(events: list[dict], features=()) -> list[tuple[str, str]]:
    """The (what, feature) pairs still at work, in the order they started.

    `what` is the role of an agent session or the name of a factory step. An entry without a feature
    takes the one feature that is building or evaluating, when there is exactly one.
    """
    open_items: list[tuple[str, str, str]] = []   # (kind, what, feature)
    for e in events:
        if not isinstance(e, dict) or "event" not in e:
            continue
        name = e["event"]
        if name in ("agent.start", "agent.done"):
            key = ("agent", str(e.get("role") or ""), str(e.get("feature") or ""))
        elif name in ("step.start", "step.done"):
            key = ("step", str(e.get("name") or ""), str(e.get("feature") or ""))
        else:
            continue
        if name.endswith(".start"):
            open_items.append(key)
        elif key in open_items:
            open_items.remove(key)          # list.remove drops the oldest match
    active = [_field(f, "id") for f in features if _field(f, "status") in ("building", "evaluating")]
    only = active[0] if len(active) == 1 else ""
    resolved = [(kind, what, feature or only) for kind, what, feature in open_items]
    agent_features = {feature for kind, _, feature in resolved if kind == "agent"}
    return [(what, feature) for kind, what, feature in resolved
            if not (kind == "step" and what == "retry wait" and feature in agent_features)]


def pausing_text(in_flight: list[tuple[str, str]]) -> str:
    """The sentence that says what a pending pause waits for, in lower case."""
    items = [f"the {what} on {feature}" if feature else f"the {what}" for what, feature in in_flight]
    if not items:
        return "pausing: waiting for the current step to finish"
    joined = items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
    return f"pausing: waiting for {joined} to finish"
