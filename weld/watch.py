"""A live, read-only view of a project's runs: the snapshot and the HTTP server around it.

`snapshot` builds one dict from `state.json` and `events.jsonl` and touches nothing on disk, so a
dashboard can poll it while a run is writing. It deliberately imports nothing from the modules that
run agents or shell out to git.
"""
from __future__ import annotations

import datetime
import hashlib
import html
import json
import re
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import examscore
from . import jobs
from . import loop as loopmod
from . import memory
from . import pause as pausemod
from . import pool
from . import tokens as tokenmod
from .line import layout, line_model, memory_shelf
from .project import Project, first_open_item, open_items
from .report import report
from .state import state_dir, Store, format_duration

STALL_SECONDS = 300          # no event for this long in a running phase looks stalled
RUNNING_PHASES = ("planning", "building")
OFF_LINE_PHASES = ("merged", "pr-opened", "failed", "stopped")
STATIONS = ("plan", "review", "build", "judge", "merge")
FEED_SIZE = 15


def _running_role(events: list[dict]) -> str | None:
    """Role of the last `agent.start` with no `agent.done` after it, or None when no agent is running."""
    start = None
    for e in events:
        if e.get("event") == "agent.start":
            start = e
        elif e.get("event") == "agent.done":
            start = None
    return None if start is None else str(start.get("role") or "")


def station(state_phase: str, note: str, events: list[dict]) -> str | None:
    """Where a run stands on the factory line: plan, review, build, judge, merge, or None when off the line.

    A paused run keeps the station of its phase; `note` is accepted so callers pass the whole run state,
    but only the phase and the event log decide the answer.
    """
    if state_phase == "planning":
        return "review" if _running_role(events) == "reviewer" else "plan"
    if state_phase == "awaiting-spec":
        return "review"
    if state_phase == "building":
        role = _running_role(events)
        if role == "evaluator":
            return "judge"
        if role == "builder":
            return "build"
        if role is None:
            done = next((e for e in reversed(events) if e.get("event") == "agent.done"), None)
            if done is not None and done.get("role") == "builder":
                return "judge"              # the factory is running the tests before the evaluator
        return "build"
    if state_phase in ("awaiting-merge", "merged", "pr-opened"):
        return "merge"
    return None


def _word(value, default: str = "") -> str:
    """A field as a short string, with a fallback for a missing or empty value."""
    if value is None or value == "":
        return default
    return str(value)


def event_text(e: dict) -> str:
    """One event in plain words for the feed, e.g. `builder started` or `f2 passed (8/10)`. Never raises."""
    if not isinstance(e, dict):
        return "event"
    name = _word(e.get("event"), "event")
    feature = _word(e.get("feature"), "a feature")
    role = _word(e.get("role"), "agent")
    if name == "agent.start":
        return f"{role} started"
    if name == "agent.done":
        if e.get("ok") is False:
            return f"{role} finished with an error"
        return f"{role} finished"
    if name == "agent.retry":
        return f"{role} retrying"
    if name == "feature.passed":
        score = e.get("score")
        return f"{feature} passed ({score}/10)" if score is not None else f"{feature} passed"
    if name == "feature.failed":
        why = _word(e.get("why"))
        return f"{feature} failed: {why}" if why else f"{feature} failed"
    if name == "feature.tampered":
        return f"{feature} touched protected files"
    if name == "feature.continued":
        return f"{feature} continued"
    if name in ("run.paused", "run.stopped"):
        why = _word(e.get("why"))
        word = name.split(".", 1)[1]
        return f"{word}: {why}" if why else word
    if name == "run.resumed":
        return "resumed"
    if name == "run.merged":
        return "merged"
    if name == "run.pr_opened":
        return "pull request opened"
    if name == "run.created":
        return "run created"
    if name == "plan.ready":
        n = e.get("features")
        return f"plan ready ({n} features)" if n is not None else "plan ready"
    if name == "spec.reviewed":
        if e.get("approve"):
            return "spec approved"
        n = e.get("issues")
        return f"spec sent back ({n} issues)" if n is not None else "spec sent back"
    if name in ("gate.spec", "gate.merge"):
        gate = name.split(".", 1)[1]
        return f"{gate} gate: {_word(e.get('answer'), 'no answer')}"
    return name.replace(".", " ")


def _feed(runs: list[tuple[str, list[dict]]]) -> list[dict]:
    """The last `FEED_SIZE` events across runs, newest first, each keyed `<run-id>:<index>` so polls can diff."""
    items = []
    for rid, events in runs:
        for i, e in enumerate(events):
            t = e.get("t")
            t = float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else 0.0
            feature = e.get("feature")
            items.append({"key": f"{rid}:{i}", "run": rid, "t": t, "event": _word(e.get("event"), "event"),
                          "feature": feature if isinstance(feature, str) else None, "text": event_text(e), "_i": i})
    items.sort(key=lambda x: (x["t"], x["run"], x["_i"]), reverse=True)
    out = items[:FEED_SIZE]
    for x in out:
        del x["_i"]
    return out


def _active(state, events: list[dict]) -> dict | None:
    """The agent that appears to be running: the last start with no done after it, in a running phase."""
    if state.phase not in RUNNING_PHASES:
        return None
    start = None
    for e in events:
        if e.get("event") == "agent.start":
            start = e
        elif e.get("event") == "agent.done":
            start = None
    if start is None:
        return None
    role = start.get("role")
    feature = attempt = None
    if role in ("builder", "evaluator"):
        f = next((f for f in state.features if f.status in ("building", "evaluating")), None)
        if f is not None:
            feature, attempt = f.id, f.attempts
    return {"role": role, "since": start.get("t"), "feature": feature, "attempt": attempt, "try": start.get("try")}


def badge(phase: str, note: str) -> str:
    """Colour class for a run. A pause keeps the phase and only sets a `paused:` note, so check the note first."""
    if phase not in ("merged", "pr-opened", "failed", "stopped") and (note or "").startswith("paused"):
        return "paused"
    if phase in ("planning", "building"):
        return "building"
    if phase in ("awaiting-spec", "awaiting-merge"):
        return "paused"
    return phase if phase in ("merged", "pr-opened", "failed", "stopped") else "stopped"


def spend_label(spent: float, budget: float | None) -> str:
    """Spend as text; over budget it states the overshoot rather than a bare `$38 of $20`."""
    if not budget or budget <= 0:
        return f"${spent:.2f}"
    if spent > budget:
        return f"${spent:.2f}, over by ${spent - budget:.2f} (limit ${budget:.2f})"
    return f"${spent:.2f} of ${budget:.2f}"


def _summary(runs: list[dict], now: float, spent: float, budget: float | None) -> dict:
    """Today's figures (local calendar day, as `Store.spent_today`) for the stat tiles."""
    day = time.localtime(now)[:3]
    today = [r for r in runs if time.localtime(r["created"])[:3] == day]
    feats = [f for r in today for f in r["features"]]
    built = [f for f in feats if f["attempts"] > 0 or f["status"] in ("passed", "failed")]
    return {
        "runs_today": len(today),
        "merged_today": sum(r["phase"] == "merged" for r in today),
        "failed_today": sum(r["phase"] == "failed" for r in today),
        "features_built": len(built),
        "features_passed": sum(f["status"] == "passed" for f in feats),
        "spent_today": spent, "daily_budget_usd": budget,
        "over_budget_usd": max(0.0, spent - budget) if budget and budget > 0 else 0.0,
        "spend_label": spend_label(spent, budget),
    }


def _ellipsize(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


ACTIVITY_EVENTS = ("agent.activity", "step.start", "agent.start")
_TOOL_VERBS = {"Read": "reading", "Edit": "editing", "MultiEdit": "editing", "NotebookEdit": "editing",
               "Write": "writing", "Bash": "running", "Grep": "searching", "Glob": "searching",
               "WebSearch": "searching", "WebFetch": "fetching"}
_STEP_LABELS = {"test command": "running tests", "check command": "running checks",
                "commit": "committing", "merge": "merging", "screenshot command": "taking screenshots"}


def _time(e) -> float | None:
    """An event's `t` as a float, or None for a non-dict event or a missing or non-numeric `t`."""
    if not isinstance(e, dict):
        return None
    t = e.get("t")
    if isinstance(t, bool) or not isinstance(t, (int, float)):
        return None
    return float(t)


def _step_label(e: dict) -> str:
    name = _word(e.get("name"), "step")
    if name == "scenario check":
        scenario = _word(e.get("scenario"))
        return f"checking scenario {scenario}" if scenario else "checking a scenario"
    if name == "retry wait":
        return f"waiting to retry {_word(e.get('role'), 'agent')}"
    return _STEP_LABELS.get(name, name)


def activity(phase: str, note: str, events: list[dict], now: float) -> tuple[str, float | None]:
    """What a run is doing right now as one line, plus the time it is based on (the stall clock).

    `activity_t` is the `t` of the latest agent.activity/step.start/agent.start whatever the phase, so a
    long quiet test run is not taken for a stall. The line is empty off the running phases, when paused, or
    when the last such event was closed by a done event. Bad events are skipped; never raises.
    """
    activity_t = None
    open_event = None
    for e in events or []:
        t = _time(e)
        if t is None:
            continue
        name = e.get("event")
        if name in ACTIVITY_EVENTS:
            activity_t = t
            open_event = e
        elif name in ("agent.done", "step.done"):
            open_event = None
    if phase not in RUNNING_PHASES or (note or "").startswith("paused") or open_event is None:
        return "", activity_t
    name = open_event.get("event")
    role = _word(open_event.get("role"), _word(open_event.get("agent"), "agent"))
    if name == "agent.activity":
        what = _word(open_event.get("what"))
        parts = what.split(None, 1)
        verb = _TOOL_VERBS.get(parts[0]) if parts else None
        text = (verb + (" " + parts[1] if len(parts) > 1 else "")) if verb else what
        line = f"{role}: {text}"
    elif name == "step.start":
        line = f"factory: {_step_label(open_event)}, {format_duration(now - _time(open_event))}"
    else:
        line = f"{role}: starting"
    return _ellipsize(line, 120), activity_t


def plain_title(text, limit: int = 80) -> str:
    """A short human title for a brief or backlog item: first non-empty line, cut at the first colon, then at
    the last word boundary within `limit`. Never adds an ellipsis, so the page can wrap rather than clip."""
    text = text if isinstance(text, str) else ""
    line = next((l.strip() for l in text.splitlines() if l.strip()), "")
    if not line:
        return "Untitled run"
    head = line.split(":", 1)[0].strip() or line
    limit = max(1, int(limit))
    if len(head) <= limit:
        return head
    cut = head[: limit + 1]
    space = cut.rfind(" ")
    out = (cut[:space] if space > 0 else head[:limit]).rstrip(" ,;:-–—")
    return out or head[:limit]


def run_title(brief: str) -> str:
    """A run's title: `plain_title` of its brief."""
    return plain_title(brief)


def short_title(title: str, limit: int = 40) -> str:
    """A feature chip's short name: `plain_title` with a smaller limit; empty for an empty title."""
    return plain_title(title, limit) if (title or "").strip() else ""


ROLE_WORDS = {"planner": "the planner", "reviewer": "the reviewer", "builder": "the builder",
              "proposer": "the proposer", "researcher": "the researcher", "design_reviewer": "the design reviewer",
              "product_manager": "the product manager",
              "evaluator": "the judge", "judge": "the judge", "factory": "the factory"}


def _role_words(role) -> str:
    """A role in plain words (`the judge` for the evaluator); unknown roles are `the factory`."""
    return ROLE_WORDS.get(_word(role), "the factory")


def _is_paused(run: dict) -> bool:
    return run.get("phase") not in OFF_LINE_PHASES and _word(run.get("note")).startswith("paused")


def _reason(note, default: str = "no reason given") -> str:
    """A run note as a plain reason: without a `paused:` prefix, cut to its first clause."""
    text = _word(note).strip()
    if text.lower().startswith("paused"):
        text = text[len("paused"):].lstrip(" :")
    text = re.split(r";|\s\(|\.\s|, resume", text, maxsplit=1)[0].strip().rstrip(".")
    return text or default


def _clock(t: float) -> str:
    """A local time as `7:30 pm`."""
    lt = time.localtime(t)
    return f"{lt.tm_hour % 12 or 12}:{lt.tm_min:02d} {'am' if lt.tm_hour < 12 else 'pm'}"


def _minutes(seconds: float) -> str:
    m = max(0, int(seconds // 60))
    return f"{m} minute" if m == 1 else f"{m} minutes"


def _num(value, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def _by_age(runs: list[dict]) -> list[dict]:
    """Runs oldest first; runs without a usable `created` sort first."""
    return sorted((r for r in runs or [] if isinstance(r, dict)), key=lambda r: _num(r.get("created")))


def _running(runs: list[dict]) -> list[dict]:
    """Runs in a running phase and not paused, newest first."""
    return [r for r in reversed(_by_age(runs)) if r.get("phase") in RUNNING_PHASES and not _is_paused(r)]


def _over(spent, budget) -> bool:
    return bool(budget) and _num(budget) > 0 and _num(spent) > _num(budget)


def _middle(run: dict) -> str:
    """The middle of a running status line: planning, reviewing the plan, or building feature K of M."""
    if run.get("phase") == "planning":
        return "reviewing the plan" if run.get("station") == "review" else "planning"
    feats = [f for f in run.get("features") or [] if isinstance(f, dict)]
    busy = [i for i, f in enumerate(feats, 1) if f.get("status") in ("building", "evaluating")]
    if len(busy) > 1:                                  # several lanes at once: say so, and which
        nums = ", ".join(str(i) for i in busy[:-1]) + f" and {busy[-1]}"
        return f"building features {nums} of {len(feats)} at once"
    k = busy[0] if busy else next((i for i, f in enumerate(feats, 1) if f.get("status") == "pending"), None)
    return f"building feature {k} of {len(feats)}" if k else "building"


def _cap(text: str) -> str:
    """The text with only its first character upper-cased."""
    return text[:1].upper() + text[1:]


def _pausing_text(run: dict) -> str:
    """What a pending pause waits for in a run, capitalised: `Pausing: waiting for the builder on f2 to finish`."""
    items = [(str(i[0]), str(i[1])) for i in run.get("in_flight") or []
             if isinstance(i, (list, tuple)) and len(i) == 2]
    return _cap(pausemod.pausing_text(items))


def _paused_text(run: dict) -> str:
    note = _word(run.get("note")).strip()
    if pausemod.is_person_note(note):
        return _cap(note)
    until = run.get("paused_until")
    reason = _reason(run.get("note"))
    if isinstance(until, (int, float)) and not isinstance(until, bool):
        return f"Paused until {_clock(until)}: {reason}"
    return f"Paused: {reason}"


def _waiting_text(run: dict) -> str:
    title = _word(run.get("title"), "Untitled run")
    if run.get("phase") == "awaiting-spec":
        return f'the plan of "{title}" needs a yes'
    return f'the merge of "{title}" needs a yes'


def status_line(runs: list[dict], now: float, spent: float, budget: float | None, loop: dict | None = None,
                jobs: list[dict] | None = None, pause: str | None = None) -> dict:
    """One sentence on whether the factory is running and healthy, with a state for the dot colour.

    Running beats a waiting loop, a spend-limit pause, a paused run, a waiting gate, a stopped loop, a stopped
    run, then idle. A waiting loop outranks the run it waits on: it says when work resumes by itself. With no run
    running, a running job (`jobs`: `job_view` dicts) is what the factory is doing, so it is never called idle.
    `pause` is the note of a pending pause request, or None. With it and a run running, the line says what the
    pause waits for (`Pausing: waiting for the builder on f2 to finish`).
    """
    loop = loop if isinstance(loop, dict) else {}
    job = next((j for j in jobs or [] if isinstance(j, dict) and j.get("status") == "running"), None)
    if job is not None and not _running(runs):
        line = _word(job.get("line")).strip() or _word(job.get("kind")).strip() + ": starting"
        return {"state": "running", "text": "Running: " + line}
    ordered = _by_age(runs)
    running = _running(ordered)
    if running and pause:
        return {"state": "paused", "text": _pausing_text(running[0])}
    if running:
        run = running[0]
        mins = _minutes(_num(now) - _num(run.get("created"), _num(now)))
        done, most = loop.get("rounds"), loop.get("max_rounds")
        if loop.get("running") and isinstance(done, int) and not isinstance(done, bool):
            # the loop's own count: rounds finished plus this one, of the rounds it was asked for
            where = f"round {done + 1}" + (f" of {most}" if isinstance(most, int) and not isinstance(most, bool) else "")
        else:
            n = next(i for i, r in enumerate(ordered, 1) if r is run)
            where = f"round {n}"
        return {"state": "running", "text": f"Running: {where}, {_middle(run)}, {mins} in"}
    until = loop.get("waiting_until")
    if loop.get("running") and isinstance(until, (int, float)) and not isinstance(until, bool):
        kind = _word(loop.get("waiting_kind")).strip() or "usage"
        return {"state": "paused", "text": f"Waiting out a {kind} pause: the loop resumes at {_clock(until)}"}
    if _over(spent, budget):
        return {"state": "paused",
                "text": f"Paused: spend limit reached (${_num(spent):.2f} of ${_num(budget):.2f})"}
    newest_first = list(reversed(ordered))
    paused = next((r for r in newest_first if _is_paused(r)), None)
    if paused is not None:
        return {"state": "paused", "text": _paused_text(paused)}
    waiting = next((r for r in newest_first if r.get("phase") in ("awaiting-spec", "awaiting-merge")), None)
    if waiting is not None:
        return {"state": "paused", "text": f"Waiting for you: {_waiting_text(waiting)}"}
    stopped = loop.get("stopped")
    if not loop.get("running") and isinstance(stopped, dict):
        return {"state": "stopped", "text": f"Loop stopped: {_word(stopped.get('reason')).strip() or 'no reason given'}"}
    if newest_first and newest_first[0].get("phase") in ("failed", "stopped"):
        return {"state": "stopped", "text": f"Stopped: {_reason(newest_first[0].get('note'), newest_first[0].get('phase'))}"}
    return {"state": "idle", "text": "Idle"}


def _sentence(role: str, line: str) -> str:
    """Re-voice an `activity()` line (`builder: editing x`) as `The builder is editing x`."""
    text = line.split(":", 1)[1].strip() if ":" in line else line.strip()
    if text.endswith("…"):
        text = text[:-1].rstrip()
        space = text.rfind(" ")
        text = text[:space] if space > 0 else text
    text = re.sub(r",\s*(\d+h)?\s*(\d+m)?\s*\d+s$", "", text)   # the caption's clock ticks instead
    who = role[0].upper() + role[1:]
    if not text:
        return f"{who} is at work"
    first = text.split(None, 1)[0]
    if first.endswith("ing") and first.islower():
        return f"{who} is {text}"
    return f"{who} is at work: {text[0].lower() + text[1:]}"


def now_playing(run: dict | None, now: float, pause: str | None = None) -> dict | None:
    """The line's caption for a run: title, id, role in plain words, an activity sentence and `since` for the
    ticking clock. None when the run is not in a running phase, is paused, or nothing is at work in it.
    With `pause` (the note of a pending pause request) the sentence says what the pause waits for instead,
    even when nothing is at work."""
    if not isinstance(run, dict) or run.get("phase") not in RUNNING_PHASES or _is_paused(run):
        return None
    active = run.get("active") if isinstance(run.get("active"), dict) else None
    line = _word(run.get("activity"))
    if active is None and not line and not pause:
        return None
    who = line.split(":", 1)[0].strip() if ":" in line else ""
    if who == "factory" or active is None:
        role = _role_words(who or "factory")
    else:
        role = _role_words(active.get("role"))
    since = None
    for t in ((active or {}).get("since"), run.get("activity_t"), run.get("created"), now):
        if isinstance(t, (int, float)) and not isinstance(t, bool):
            since = float(t)
            break
    if who == "factory":
        since = _num(run.get("activity_t"), since)
    sentence = _pausing_text(run) if pause else _sentence(role, line)
    return {"id": _word(run.get("id")), "title": _word(run.get("title"), "Untitled run"), "role": role,
            "sentence": sentence, "since": since}


ATTENTION_ORDER = ("waiting", "failed", "incident", "tests", "stalled", "paused", "spend", "assumption")
ATTENTION_CAP = 5
RECENT_RUNS = 10


def attention(runs: list[dict], now: float, spent: float, budget: float | None) -> list[dict]:
    """What needs a person, most urgent first, at most `ATTENTION_CAP` entries (the last says `and N more`).

    Failed runs count only among the `RECENT_RUNS` newest and only when no newer run with the same title
    merged, so old failures stop nagging. Returns [] when nothing needs anyone.
    """
    newest_first = list(reversed(_by_age(runs)))
    recent = newest_first[:RECENT_RUNS]
    items: list[dict] = []
    for i, r in enumerate(recent):
        rid, title, phase = _word(r.get("id")), _word(r.get("title"), "Untitled run"), r.get("phase")
        if phase == "failed":
            same = lambda t: " ".join(str(t or "").lower().split()).rstrip("?.! ")
            # A later run of the same task tells its own story: merged, at work, or failed in its turn. One line per task.
            fixed = any(same(n.get("title")) == same(r.get("title")) for n in recent[:i])
            if not fixed:
                items.append({"kind": "failed", "text": f'"{title}" failed: {_reason(r.get("note"))}', "run": rid})
        elif phase in ("awaiting-spec", "awaiting-merge"):
            text = _waiting_text(r)
            items.append({"kind": "waiting", "text": text[0].upper() + text[1:], "run": rid})
        elif phase == "pr-opened":
            items.append({"kind": "waiting", "text": f'"{title}" is a pull request waiting for you: {_word(r.get("note"))}', "run": rid})
        elif _is_paused(r):
            text = _paused_text(r)
            items.append({"kind": "paused", "text": f'"{title}" {text[0].lower()}{text[1:]}', "run": rid})
        elif phase in RUNNING_PHASES:
            last = next((t for t in (r.get("activity_t"), r.get("last_event_t"), r.get("created"))
                         if isinstance(t, (int, float)) and not isinstance(t, bool)), None)
            if last is not None and _num(now) - last > STALL_SECONDS:
                items.append({"kind": "stalled", "run": rid,
                              "text": f'"{title}" has shown no sign of work for {_minutes(_num(now) - last)}'})
        for s in r.get("signals") or []:
            if not isinstance(s, dict):
                continue
            kind, what = s.get("kind"), _word(s.get("text"))
            if kind == "incident":
                items.append({"kind": "incident", "run": rid,
                              "text": f'Incident in "{title}": {what}' if what else f'Incident in "{title}"'})
            elif kind == "assumption":
                items.append({"kind": "assumption", "run": rid,
                              "text": f'"{title}" made a low-confidence assumption: {what}' if what
                              else f'"{title}" made a low-confidence assumption'})
    tests = [s for r in newest_first for s in (r.get("signals") or [])
             if isinstance(s, dict) and s.get("kind") == "tests"]
    if tests:
        last = max(tests, key=lambda s: _num(s.get("t")))
        if last.get("ok") is False:
            items.append({"kind": "tests", "text": "The tests fail on main" + (f": {last['text']}" if last.get("text") else "")})
    if _over(spent, budget):
        items.append({"kind": "spend",
                      "text": f"Spend is over the limit: ${_num(spent):.2f} of ${_num(budget):.2f} today"})
    items.sort(key=lambda x: ATTENTION_ORDER.index(x["kind"]))
    if len(items) > ATTENTION_CAP:
        rest = len(items) - (ATTENTION_CAP - 1)
        items = items[: ATTENTION_CAP - 1] + [{"kind": "more", "text": f"and {rest} more"}]
    return items


def spend(spent: float, budget: float | None) -> dict:
    """Today's spend against the limit for the quiet bar; the label always carries `$`."""
    spent = _num(spent)
    limit = _num(budget) if budget and _num(budget) > 0 else None
    label = spend_label(spent, limit) if limit else f"${spent:.2f} today, no limit set"
    return {"spent": spent, "limit": limit, "fraction": spent / limit if limit else 0.0, "label": label}


WINDOW_NOTE = ("Counts the factory's own tokens only; your own use of the plan fills the same window, "
               "so the limit can come sooner.")


def window_panel(st: dict, base: Project | None, now: float) -> dict:
    """The usage window for the dashboard's spend tile, as plain sentences. Pure; no figure carries a dollar sign."""
    fraction = st["fraction"]
    over = fraction >= 1
    share = st.get("share", 0.6)
    resets_at = st.get("resets_at")
    if resets_at is None:
        resets = "no window open: one starts with the next session"
    else:
        at = datetime.datetime.fromtimestamp(resets_at).strftime("%H:%M")
        resets = f"resets at {at}, in {format_duration(resets_at - now)}"
    holding = pool.holding_back(base, st["level"]) if base is not None else []
    if st.get("measured") and st.get("hit_at") is not None:
        when = datetime.datetime.fromtimestamp(st["hit_at"]).strftime("%-d %b %H:%M")
        basis = f"window size measured at the limit hit on {when}"
    else:
        basis = "window size is a starting guess until a limit is hit"
    return {
        "fraction": fraction,
        "over": over,
        "label": f"{round(fraction * 100)}% of the factory's share used",
        "used": tokenmod.compact(st["used"]),
        "allowed": tokenmod.compact(st["allowed"]),
        "left": ("the factory's share is used up: it waits for the reset" if over
                 else f"about {tokenmod.compact(st['left'])} left before the factory pauses"),
        "kept": f"{100 - round(share * 100)}% of each window is left for you (an estimate)",
        "resets": resets,
        "holding": holding,
        "holding_text": ("holding back: " + "; ".join(holding)) if holding else "holding back nothing",
        "basis": basis,
        "note": WINDOW_NOTE,
    }


def _signals(events: list[dict]) -> list[dict]:
    """Incidents, low-confidence assumptions and test results on main from a run's events, if any are logged."""
    out = []
    for e in events or []:
        if not isinstance(e, dict):
            continue
        name = e.get("event")
        what = next((_word(e.get(k)) for k in ("text", "what", "why", "summary") if _word(e.get(k))), "")
        if name == "incident":
            out.append({"kind": "incident", "text": what, "t": _time(e)})
        elif name == "assumption" and _word(e.get("confidence")).lower() == "low":
            out.append({"kind": "assumption", "text": what, "t": _time(e)})
        elif name in ("tests.failed", "main.tests"):
            ok = False if name == "tests.failed" else e.get("ok") is not False
            out.append({"kind": "tests", "ok": ok, "text": what, "t": _time(e)})
    return out


def _paused_until(note: str, events: list[dict]) -> float | None:
    """The `until` of the last `run.paused` event while the run is paused, else None."""
    if not (note or "").startswith("paused"):
        return None
    last = next((e for e in reversed(events or []) if isinstance(e, dict) and e.get("event") == "run.paused"), None)
    until = last.get("until") if last else None
    return float(until) if isinstance(until, (int, float)) and not isinstance(until, bool) else None


def _merged_t(phase: str, events: list[dict]) -> float | None:
    """When a merged run merged: the `t` of its last `run.merged` event, else of its last event; None otherwise."""
    if phase != "merged":
        return None
    merged = [t for e in events or [] if isinstance(e, dict) and e.get("event") == "run.merged"
              and (t := _time(e)) is not None]
    if merged:
        return merged[-1]
    times = [t for t in (_time(e) for e in events or []) if t is not None]
    return times[-1] if times else None


_SMALL = ("no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")


def _count(n: int, word: str) -> str:
    """`1 feature`, `3 attempts`."""
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def shipped_sentence(features: list[dict]) -> str:
    """One sentence on what a merged run built, e.g. `Built 2 features in 3 attempts; the judge passed them
    all, lowest score 8/10.` It says `attempts`, the word a person uses, never evaluator rounds."""
    feats = [f for f in features or [] if isinstance(f, dict)]
    if not feats:
        return "Merged with no features recorded."
    n = len(feats)
    tries = sum(max(0, int(_num(f.get("attempts")))) for f in feats)
    passed = [f for f in feats if f.get("status") == "passed"]
    scores = [_num(f.get("score")) for f in passed if not isinstance(f.get("score"), bool)
              and isinstance(f.get("score"), (int, float))]
    low = f"{min(scores):g}/10" if scores else ""
    head = f"Built {_count(n, 'feature')} in {_count(tries, 'attempt')}"
    if len(passed) == n:
        verdict = "the judge passed it" if n == 1 else "the judge passed them all"
        if low:
            verdict += f", score {low}" if n == 1 else f", lowest score {low}"
        return f"{head}; {verdict}."
    failed = sum(f.get("status") == "failed" for f in feats)
    other = n - len(passed) - failed
    parts = [f"the judge passed {len(passed)} of {n}"]
    for k, what in ((failed, "failed"), (other, "not finished")):
        if k:
            words = _SMALL[k] if k < len(_SMALL) else str(k)
            parts.append(f"{words} {'feature' if k == 1 else 'features'} {what}")
    return f"{head}; " + ", ".join(parts) + "."


SHIPPED_SIZE = 5


def _shipped_all(runs: list[dict]) -> list[dict]:
    """Every merged run as a shipped row, newest merge first."""
    merged = [r for r in runs or [] if isinstance(r, dict) and r.get("phase") == "merged"]
    merged.sort(key=lambda r: (_num(r.get("merged_t"), _num(r.get("created"))), _word(r.get("id"))), reverse=True)
    out = []
    for r in merged:
        feats = [f for f in r.get("features") or [] if isinstance(f, dict)]
        out.append({
            "id": _word(r.get("id")), "title": _word(r.get("title"), "Untitled run"),
            "merged_t": r.get("merged_t") if r.get("merged_t") is not None else r.get("created"),
            "sentence": shipped_sentence(feats), "report_url": _word(r.get("report_url")),
            "features": [{k: f.get(k) for k in ("id", "title", "short_title", "status", "attempts", "score",
                                                 "passed", "summary", "issues", "criteria", "evaluator_score",
                                                 "unusable")} for f in feats],
        })
    return out


def shipped(runs: list[dict], limit: int = SHIPPED_SIZE) -> list[dict]:
    """The newest `limit` merged runs, each with a title, id, `merged_t`, one `sentence` and its features."""
    return _shipped_all(runs)[:max(0, limit)]


def shipped_more(runs: list[dict], skip: int = SHIPPED_SIZE) -> list[dict]:
    """The older merged runs past the first `skip`, compact (title, id, time, sentence) for `show all`."""
    return [{k: r[k] for k in ("title", "id", "merged_t", "sentence")} for r in _shipped_all(runs)[max(0, skip):]]


NEXT_SIZE = 5


def next_up(items: list[str], limit: int = NEXT_SIZE) -> dict:
    """The first `limit` open backlog items as plain titles, and how many are open in all (`remaining`)."""
    items = [i for i in items or [] if isinstance(i, str) and i.strip()]
    return {"items": [plain_title(i) for i in items[:max(0, limit)]], "remaining": len(items)}


WEEK = 7 * 86400


def _median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    if not xs:
        return None
    mid = len(xs) // 2
    return xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2


def _duration_text(seconds: float) -> str:
    """A time to merge in minutes under an hour, else hours: `42 min`, `1.5 h`."""
    if seconds < 3600:
        return f"{max(0, round(seconds / 60))} min"
    return f"{seconds / 3600:.1f} h"


def _week_figures(runs: list[dict]) -> dict:
    """Raw figures for one week's runs: merged count, first-attempt pass rate, median merge time, mean cost."""
    merged = [r for r in runs if r.get("phase") == "merged"]
    judged = [f for r in runs for f in r.get("features") or []
              if isinstance(f, dict) and f.get("status") in ("passed", "failed") and _num(f.get("attempts")) >= 1]
    first = [f for f in judged if f.get("status") == "passed" and _num(f.get("attempts")) == 1]
    waits = [_num(r.get("merged_t")) - _num(r.get("created")) for r in merged if r.get("merged_t") is not None]
    costs = [_num(r.get("cost_usd")) for r in merged]
    return {"merged": len(merged),
            "first_pass": 100 * len(first) / len(judged) if judged else None,
            "merge_time": _median(waits),
            "cost": sum(costs) / len(costs) if costs else None}


_FIGURES = (
    ("merged", "Runs merged", lambda v: _count(int(v), "run")),
    ("first_pass", "Passed on the first attempt", lambda v: f"{round(v)}%"),
    ("merge_time", "Median time to merge", _duration_text),
    ("cost", "Average cost per merged run", lambda v: f"${v:.2f}"),
)


def overall(runs: list[dict], now: float) -> list[dict]:
    """How the factory is doing: the last 7 days against the 7 before, as figures with a unit and a trend.

    A run belongs to the week it merged in, or the week it was created in if it did not merge. Each figure
    has `label`, `value`, `previous`, `trend` (up, down or flat) and `comparison` in words.
    """
    now = _num(now)
    this, before = [], []
    for r in runs or []:
        if not isinstance(r, dict):
            continue
        t = _num(r.get("merged_t"), _num(r.get("created"))) if r.get("merged_t") is not None else _num(r.get("created"))
        if now - WEEK < t <= now:
            this.append(r)
        elif now - 2 * WEEK < t <= now - WEEK:
            before.append(r)
    cur, prev = _week_figures(this), _week_figures(before)
    out = []
    for key, label, fmt in _FIGURES:
        a, b = cur[key], prev[key]
        value = fmt(a) if a is not None else "none this week"
        previous = fmt(b) if b is not None and before else None
        if not before:
            trend, comparison = "flat", "no earlier week to compare"
        elif b is None:
            trend, comparison = "flat", "nothing to compare the week before"
        elif a is None:
            trend, comparison = "flat", f"{previous} the week before"
        elif abs(a - b) < 1e-9:
            trend, comparison = "flat", f"the same as the week before ({previous})"
        else:
            trend = "up" if a > b else "down"
            comparison = f"{trend} from {previous} the week before"
        out.append({"key": key, "label": label, "value": value, "previous": previous, "trend": trend,
                    "comparison": comparison})
    return out


FEED_ITEMS = 10
FEED_SKIP = ("agent.activity", "agent.retry", "step.start", "step.done", "builder.autocommit", "scenario.check")
_ANSWERS = {"y": "yes", "yes": "yes", "n": "no", "no": "no"}


def feed_sentence(event: dict, run_title: str, feature_title: str | None = None) -> str | None:
    """One event as a sentence about the work, naming the feature by its title, e.g. `The judge passed
    "Filter box" (8/10)`. None for events the feed leaves out (activity, steps, retries). Never raises.

    An evaluator's `agent.done` may carry a `verdict` (added by the snapshot from state): a failing one
    reads `The judge sent "X" back: <first issue>`, a passing one is left to the `feature.passed` event.
    """
    if not isinstance(event, dict):
        return None
    name = _word(event.get("event"))
    if not name or name in FEED_SKIP or name.startswith("step."):
        return None
    run = f'"{_word(run_title, "Untitled run")}"'
    feat = f'"{feature_title}"' if feature_title else "a feature"
    role = _word(event.get("role"))
    who = _role_words(role)
    who = who[0].upper() + who[1:]
    why = _word(event.get("why")).strip()
    if name == "agent.start":
        if role == "planner":
            return f"The planner is planning {run}"
        if role == "reviewer":
            return f"The reviewer is reading the plan of {run}"
        if role == "builder":
            return f"The builder started on {feat}"
        if role == "evaluator":
            return f"The judge is checking {feat}"
        return f"{who} started on {run}"
    if name == "agent.done":
        if event.get("ok") is False:
            return f"{who} stopped with an error on {feat if role in ('builder', 'evaluator') else run}"
        if role == "planner":
            return f"The planner finished the plan of {run}"
        if role == "reviewer":
            return f"The reviewer finished reading the plan of {run}"
        if role == "builder":
            return f"The builder finished {feat}; the judge is checking it"
        if role == "evaluator":
            v = event.get("verdict")
            if isinstance(v, dict) and v.get("pass"):
                return None
            if isinstance(v, dict):
                issues = v.get("issues") if isinstance(v.get("issues"), list) else []
                reason = _word(issues[0] if issues else None) or _word(v.get("summary"))
                return f"The judge sent {feat} back: {reason}" if reason else f"The judge sent {feat} back"
            return f"The judge finished checking {feat}"
        return f"{who} finished work on {run}"
    if name == "feature.passed":
        score = event.get("score")
        ok = isinstance(score, (int, float)) and not isinstance(score, bool)
        return f"The judge passed {feat} ({score:g}/10)" if ok else f"The judge passed {feat}"
    if name == "feature.failed":
        if why == "attempts exhausted":
            return f"{feat[0].upper() + feat[1:]} failed: it ran out of attempts"
        return f"{feat[0].upper() + feat[1:]} failed: {why}" if why else f"{feat[0].upper() + feat[1:]} failed"
    if name == "feature.tampered":
        return f"The builder touched protected files in {feat}; that attempt was thrown away"
    if name == "feature.continued":
        return f"Work on {feat} carried on after an interruption"
    if name in ("run.paused", "run.stopped"):
        word = name.split(".", 1)[1]
        return f"{run} {word}: {_reason(why)}" if why else f"{run} {word}"
    if name == "run.resumed":
        return f"{run} resumed"
    if name == "run.merged":
        return f"{run} merged into main"
    if name == "run.pr_opened":
        return f"{run}: pull request opened"
    if name == "baseline.failed":
        return f"{run} was not started: the tests do not pass yet"
    if name == "run.created":
        return f"New run: {run}"
    if name == "plan.ready":
        n = event.get("features")
        if isinstance(n, int) and not isinstance(n, bool):
            return f"The planner wrote a plan of {_count(n, 'feature')} for {run}"
        return f"The planner wrote a plan for {run}"
    if name == "spec.reviewed":
        if event.get("approve"):
            return f"The reviewer approved the plan of {run}"
        n = event.get("issues")
        if isinstance(n, int) and not isinstance(n, bool) and n:
            return f"The reviewer sent the plan of {run} back ({_count(n, 'issue')})"
        return f"The reviewer sent the plan of {run} back"
    if name in ("gate.spec", "gate.merge"):
        answer = _ANSWERS.get(_word(event.get("answer")).strip().lower())
        what = "plan" if name == "gate.spec" else "merge"
        if event.get("asked") is False:      # no person was asked: saying "you said yes" would be untrue
            return None
        return f"You said {answer} to the {what} of {run}" if answer else f"The {what} of {run} is waiting for you"
    if name == "worktree.created":
        return f"The factory set up a workspace for {run}"
    return f"{run}: {name.replace('.', ' ')}"


def _run_feed(rid: str, events: list[dict], title: str, features: dict[str, tuple[str, list[dict]]]) -> list[dict]:
    """One run's feed items, oldest first, with consecutive identical sentences grouped under the first one's key.

    `features` maps a feature id to (title, verdicts). The feature at work is the last one an event named,
    since agent events do not carry it; each evaluator `agent.done` takes that feature's next verdict.
    """
    items: list[dict] = []
    current: str | None = None
    judged: dict[str, int] = {}
    for i, e in enumerate(events or []):
        if not isinstance(e, dict):
            continue
        fid = e.get("feature") if isinstance(e.get("feature"), str) else None
        if fid:
            current = fid
        fid = fid or current
        ftitle = plain_title(features[fid][0], 60) if fid in features and _word(features[fid][0]).strip() else fid
        name = e.get("event")
        if name == "feature.tampered" and fid:
            judged[fid] = judged.get(fid, 0) + 1
        if name == "agent.done" and e.get("role") == "evaluator" and e.get("ok") is not False and fid:
            n = judged.get(fid, 0)
            judged[fid] = n + 1
            verdicts = features.get(fid, ("", []))[1]
            if n < len(verdicts) and isinstance(verdicts[n], dict):
                e = {**e, "verdict": verdicts[n]}
        text = feed_sentence(e, title, ftitle)
        if text is None:
            continue
        t = _time(e) or 0.0
        last = items[-1] if items else None
        if last is not None and last["_text"] == text:
            last["count"] += 1
            last["t"] = t
            continue
        items.append({"key": f"{rid}:{i}", "run": rid, "t": t, "_text": text, "count": 1, "_i": i})
    for x in items:
        x["text"] = x["_text"] if x["count"] == 1 else f"{x['_text']} ({x['count']} times)"
    return items


def feed_sentences(logs: list[tuple[str, list[dict], str, dict]], limit: int = FEED_ITEMS) -> list[dict]:
    """The feed as sentences across runs, newest first, at most `limit` grouped items, each with a stable `key`.

    `logs` holds (run id, events, run title, {feature id: (title, verdicts)}) per run.
    """
    items = [x for rid, events, title, feats in logs for x in _run_feed(rid, events, title, feats)]
    items.sort(key=lambda x: (x["t"], x["run"], x["_i"]), reverse=True)
    out = items[:max(0, limit)]
    return [{"key": x["key"], "run": x["run"], "t": x["t"], "text": x["text"], "count": x["count"]} for x in out]


def _day_label(created: float, now: float) -> str:
    day = datetime.date(*time.localtime(created)[:3])
    today = datetime.date(*time.localtime(now)[:3])
    if day == today:
        return "Today"
    if (today - day).days == 1:
        return "Yesterday"
    return time.strftime("%a %d %b %Y", time.localtime(created))


def _criteria_rows(verdict: dict | None) -> list[dict]:
    """The verdict's per-criterion entries as `{n, criterion, met, evidence}` dicts, in stored order.

    Entries that are not dicts are skipped; `n` is kept only when it is an int (not a bool), `met` is a bool and
    `criterion` and `evidence` are strings. A missing verdict, or one with no `criteria` list, gives an empty list.
    """
    rows = verdict.get("criteria") if isinstance(verdict, dict) else None
    out = []
    for c in rows if isinstance(rows, list) else []:
        if not isinstance(c, dict):
            continue
        n = c.get("n")
        out.append({"n": n if isinstance(n, int) and not isinstance(n, bool) else None,
                    "criterion": _word(c.get("criterion")), "met": c.get("met") is True,
                    "evidence": _word(c.get("evidence"))})
    return out


def _evaluator_score(verdict: dict | None):
    """The evaluator's own score kept beside the computed one, or None when the verdict has no numeric one."""
    s = verdict.get("evaluator_score") if isinstance(verdict, dict) else None
    return s if isinstance(s, (int, float)) and not isinstance(s, bool) else None


def _run_entry(store: Store, state, now: float, events: list[dict] | None = None) -> dict:
    events = store.events(state.id) if events is None else events
    last = events[-1] if events else None
    line, activity_t = activity(state.phase, state.note, events, now)
    feats = []
    for f in state.features:
        v = f.verdicts[-1] if f.verdicts else None
        feats.append({"id": f.id, "title": f.title, "status": f.status, "attempts": f.attempts,
                      "score": v.get("score") if v else None, "passed": v.get("pass") if v else None,
                      "short_title": short_title(f.title),
                      "summary": str(v.get("summary") or "") if v else "",
                      "issues": [str(i) for i in (v.get("issues") or [])] if v else [],
                      "criteria": _criteria_rows(v),
                      "evaluator_score": _evaluator_score(v),
                      "unusable": bool(v.get("unusable")) if v else False,
                      "after": list(f.after) if f.after is not None else None,
                      "verdicts_count": len(f.verdicts)})
    return {
        "id": state.id, "brief": state.brief, "phase": state.phase, "note": state.note,
        "badge": badge(state.phase, state.note),
        "branch": state.branch, "created": state.created, "cost_usd": state.cost_usd, "turns": state.turns,
        "duration_s": store.duration(state), "evaluator_rounds": store.evaluator_rounds(state.id),
        "last_event_t": last.get("t") if last else None, "last_event": last.get("event") if last else None,
        "report_url": f"/runs/{state.id}/report",
        "in_progress": state.phase in RUNNING_PHASES,
        "features": feats, "active": _active(state, events),
        "title": run_title(state.brief),
        "day": time.strftime("%Y-%m-%d", time.localtime(state.created)),
        "day_label": _day_label(state.created, now),
        "alert": state.note if badge(state.phase, state.note) in ("failed", "paused") and state.note else "",
        "station": station(state.phase, state.note, events),
        "on_line": state.phase not in OFF_LINE_PHASES,
        "activity": line, "activity_t": activity_t,
        "paused_until": _paused_until(state.note, events), "signals": _signals(events),
        "merged_t": _merged_t(state.phase, events),
        "in_flight": [list(i) for i in pausemod.in_flight(events, state.features)],
        "tokens": tokenmod.by_role(events),
    }


run_view = _run_entry   # the name the token figures are specified under: one run as the dashboard shows it


def tokens_today(store: Store) -> dict:
    """Today's tokens, summed over the same logs and by the same local-day rule as `Store.spent_today`:
    `{"total": {...}, "by_role": [{"role", "input", "cached", "output", "sessions", "cost_usd"}, ...]}`."""
    day = time.strftime("%Y-%m-%d")
    events = []
    for d in (sorted(store.root.glob("runs/*")) + sorted(store.root.glob("exams/*/runs/*"))
              + sorted(store.root.glob("jobs/*"))):
        if d.is_dir():
            events += [e for e in store._events_at(d / "events.jsonl")
                       if e.get("event") == "agent.done"
                       and time.strftime("%Y-%m-%d", time.localtime(e.get("t") or 0)) == day]
    roles = tokenmod.by_role(events)
    rows = sorted(({"role": r, **v} for r, v in roles.items()),
                  key=lambda x: x["input"] + x["output"], reverse=True)
    return {"total": tokenmod.total(events), "by_role": rows}


def memory_entries(root: Path) -> list[dict]:
    """The memory index with each run's token counts added, computed from its event log at request time (the
    stored index is not changed)."""
    out = []
    for line in memory.index(root):
        events = []
        if RUN_ID.match(str(line["id"])) and (state_dir(root) / "runs").is_dir():
            events = Store(root, create=False).events(line["id"])
        t = tokenmod.total(events)
        out.append(dict(line, tokens={k: t[k] for k in ("input", "cached", "output")}))
    return out


def loop_state(root: Path) -> dict | None:
    """What the dashboard needs from loop.json, or None without one. `running` is checked live, since a killed
    loop leaves its pid behind."""
    data = loopmod.read_loop(root)
    if data is None:
        return None
    stopped = data.get("stopped")
    return {"running": loopmod.pid_alive(data.get("pid")), "pid": data.get("pid"), "rounds": data.get("rounds"),
            "max_rounds": data.get("max_rounds"),
            "current_run": data.get("current_run"), "waiting_until": data.get("waiting_until"),
            "waiting_kind": data.get("waiting_kind"), "stopped": stopped if isinstance(stopped, dict) else None}


DESIGN_DIR = Path("docs") / "design"
CONCEPT_NAME = re.compile(r"^[a-z0-9-]+$")


def _midnight(now: float) -> float:
    return time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))


def job_links(view: dict) -> list[dict]:
    """Links for what a finished job produced, served read-only by this server: a design job's concept pages
    (`/design/<name>/`) and the jury's decision (`/design/decision`). Names outside [a-z0-9-] get no link."""
    if view.get("kind") != "design" or view.get("status") != "done":
        return []
    result = view.get("result") if isinstance(view.get("result"), dict) else {}
    winner = result.get("winner")
    links = []
    for c in result.get("concepts") or []:
        name = str((c or {}).get("name") or "") if isinstance(c, dict) else ""
        if CONCEPT_NAME.match(name) and c.get("ok", True):
            links.append({"text": name + (" (the jury's pick)" if name == winner else ""), "href": f"/design/{name}/"})
    if result.get("decision"):
        links.append({"text": "the decision", "href": "/design/decision"})
    return links


def job_entry(view: dict, now: float) -> dict:
    """A `job_view` with what the page needs besides: `today` (started or ended since local midnight), `links` and
    `spent` (the job's estimated spend, the same figure as `cost_usd`)."""
    midnight = _midnight(now)
    when = max(_num(view.get("started")), _num(view.get("ended")))
    return {**view, "today": view.get("status") == "running" or when >= midnight, "links": job_links(view),
            "spent": _num(view.get("cost_usd"))}


def snapshot(root: Path, now: float | None = None) -> dict:
    """Everything the dashboard shows, read-only. A missing `.weld/runs` gives an empty snapshot."""
    root = Path(root)
    snap: dict = {"generated": time.time() if now is None else now, "stall_after_s": STALL_SECONDS,
                  "spent_today": 0.0, "daily_budget_usd": None, "next_backlog_item": None, "runs": [],
                  "feed": [], "feed_sentences": [], "jobs": []}
    backlog: list[str] = []
    share, base = 0.6, None               # the pool share and settings; defaults when the project cannot be read
    ceiling = 1                          # parallel builders; 1 when the project cannot be read
    try:
        project = Project.load(root)
        ceiling = max(1, int(project.parallel_builders))
        snap["daily_budget_usd"] = project.daily_budget_usd
        snap["deliver"] = project.deliver
        snap["model"], snap["provider"] = project.model or "", project.provider
        share, base = project.pool_share, project
        snap["next_backlog_item"] = first_open_item(project.backlog)
        backlog = open_items(project.backlog)
    except (OSError, ValueError):
        pass
    snap["loop"] = loop_state(root)
    snap["pause_requested"] = pausemod.requested(root)
    # design, jury and exam work started outside a run, newest first (the last 7 days plus any running); its spend
    # counts in today's total even when there are no runs at all
    snap["jobs"] = [job_entry(v, snap["generated"]) for v in jobs.recent_jobs(root, snap["generated"])]
    if snap["jobs"]:
        snap["spent_today"] = Store(root, create=False).spent_today()
    snap["summary"] = _summary([], snap["generated"], snap["spent_today"], snap["daily_budget_usd"])
    snap["next_up"] = next_up(backlog)
    records = pool.UsageLog(state_dir(root)).records(snap["generated"])
    snap["window"] = window_panel(pool.status(records, snap["generated"], share), base, snap["generated"])
    _questions(snap)
    _exam(snap, root)
    if not (state_dir(root) / "runs").is_dir():
        _line(snap, ceiling, {}, root)        # (the labels follow snap["deliver"])
        return snap
    store = Store(root, create=False)
    runs, logs, stories = [], [], []
    for d in store.runs.iterdir():
        if not d.is_dir() or not (d / "state.json").exists():
            continue
        try:
            state = store.load(d.name)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        events = store.events(state.id)
        runs.append(_run_entry(store, state, snap["generated"], events))
        logs.append((state.id, events))
        stories.append((state.id, events, runs[-1]["title"], {f.id: (f.title, f.verdicts) for f in state.features}))
    runs.sort(key=lambda r: r["created"], reverse=True)
    snap["runs"] = runs
    snap["feed"] = _feed(logs)            # raw events, read by the current page until its rewrite
    snap["feed_sentences"] = feed_sentences(stories)
    snap["spent_today"] = store.spent_today()
    snap["tokens_today"] = tokens_today(store)
    snap["summary"] = _summary(runs, snap["generated"], snap["spent_today"], snap["daily_budget_usd"])
    _questions(snap)
    _exam(snap, root)
    _line(snap, ceiling, dict(logs), root)
    return snap


def _exam(snap: dict, root: Path) -> None:
    """`snap["exam"]`: the latest judge exam score (None when there is none); a drop of more than ten points
    adds an `exam` entry to `snap["attention"]`."""
    try:
        snap["exam"] = examscore.latest(root)
    except (OSError, ValueError, TypeError, KeyError):
        snap["exam"] = None
    text = examscore.attention_text(snap["exam"])
    if text:
        snap["attention"].append({"kind": "exam", "text": text})


def team_info(root: Path | None, now: float) -> dict | None:
    """The product team on the line: None when the project has no product review; else when the roadmap was last
    written, how many runs until the next review, and a short note saying both."""
    if root is None:
        return None
    try:
        p = Project.load(Path(root))
    except Exception:
        return None
    if p.product_review_every <= 0:
        return None
    from . import product
    store = Store(Path(root), create=False)
    meta = product.read_meta(store.root)
    last = meta.get("at") if isinstance(meta.get("at"), (int, float)) else None
    try:
        since = len(product.real_runs(store)) - int(meta.get("runs", 0)) if last else None
    except Exception:
        since = None
    if last is None:
        return {"last": None, "next_in": 0, "note": "no roadmap yet: the team works before the next pick"}
    left = max(0, p.product_review_every - (since or 0))
    when = time.strftime("%H:%M", time.localtime(last))
    nxt = "next review before the next pick" if left == 0 else f"next review in {left} run{'s' if left != 1 else ''}"
    return {"last": last, "next_in": left, "note": f"roadmap written {when} · {nxt}"}


def work_source(root: Path | None, run: dict | None, events: list[dict] | None = None) -> str:
    """The first station's name: where the focus run's item came from.

    The loop logs `run.source` (backlog, roadmap or proposed) when it starts a run; that wins. A run without it
    (started by hand, or by an older loop) is "Roadmap" when the product team has written one and the brief is not a
    backlog line, else "Backlog"."""
    for e in reversed(events or []):
        if e.get("event") == "run.source" and e.get("source") in ("backlog", "roadmap", "proposed"):
            return str(e["source"]).capitalize()
    if root is None:
        return "Backlog"
    root = Path(root)
    brief = str((run or {}).get("brief") or "").strip()
    try:
        p = Project.load(root)
        backlog = p.backlog.read_text() if p.backlog and p.backlog.exists() else ""
    except Exception:
        backlog = ""
    if brief and brief not in backlog and (state_dir(root) / "product" / "roadmap.md").exists():
        return "Roadmap"
    return "Backlog"


def focus_run(runs: list[dict]) -> dict | None:
    """The run the line diagram follows: the newest unpaused building run, else the newest unpaused running run,
    else the newest paused building or planning run, else the newest run waiting for a person, else None.
    Building beats planning so the diagram shows lanes at work rather than a run still being planned."""
    newest = list(reversed(_by_age(runs)))
    tests = (lambda r: r.get("phase") == "building" and not _is_paused(r),
             lambda r: r.get("phase") in RUNNING_PHASES and not _is_paused(r),
             lambda r: r.get("phase") in RUNNING_PHASES and _is_paused(r),
             lambda r: r.get("phase") in ("awaiting-spec", "awaiting-merge"))
    for test in tests:
        run = next((r for r in newest if test(r)), None)
        if run is not None:
            return run
    return None


def _line(snap: dict, ceiling: int, logs: dict[str, list[dict]], root: Path | None = None) -> None:
    """`snap["line"]`: the line model of the focus run, with the other runs on the line beside it.

    In a factory project (one with a `.weld` directory) the line also carries `memory`, the memory shelf
    under the diagram, read from `.weld/memory/index.jsonl` and every run's log. It is there with a count of
    0 even before anything is remembered. A folder that is not a factory project gets no shelf."""
    runs = snap["runs"]
    run = focus_run(runs)
    also = [r for r in runs if r is not run and r.get("on_line")]
    events = logs.get(run["id"], []) if run is not None else []
    snap["line"] = line_model(run, events, snap["generated"], ceiling, STALL_SECONDS, snap["jobs"], also,
                              source=work_source(root, run, events), team=team_info(root, snap["generated"]))
    if root is not None and (state_dir(Path(root))).is_dir():
        try:
            entries = memory.index(Path(root))
        except (OSError, ValueError):
            entries = []
        snap["line"]["memory"] = memory_shelf(entries, logs, snap["generated"])
    if snap.get("deliver") == "pr":      # the end of the line is a pushed branch and a pull request, not a merge into main
        for st in snap["line"].get("stations") or []:
            if st.get("kind") == "merge":
                st["label"] = "Push"
            elif st.get("kind") == "main":
                st["label"] = "Pull request"
    snap["line"]["geometry"] = layout(snap["line"])


def _questions(snap: dict) -> None:
    """Fill the answers: status line, what is on the line now, what needs you and spend (the first screen),
    then what shipped and how the factory is doing overall (below it)."""
    runs, now = snap["runs"], snap["generated"]
    spent, budget = snap["spent_today"], snap["daily_budget_usd"]
    pause = snap.get("pause_requested")
    snap["status"] = status_line(runs, now, spent, budget, loop=snap.get("loop"), jobs=snap.get("jobs"), pause=pause)
    snap["now"] = next((p for p in (now_playing(r, now, pause=pause) for r in _running(runs)) if p is not None),
                       None)
    snap["attention"] = attention(runs, now, spent, budget)
    snap["spend"] = spend(spent, budget)
    snap["spend"]["tokens"] = snap.get("tokens_today") or {"total": tokenmod.total([]), "by_role": []}
    snap["shipped"] = shipped(runs)
    snap["shipped_more"] = shipped_more(runs)
    snap["overall"] = overall(runs, now)


PAGE = r"""<!doctype html>
<html lang="en" class="pre"><head><meta charset="utf-8"><title>weld watch</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
/* Paper and ink, built to the chosen concept (docs/design/decision.md: living-diagram, readable.html). One live
   orange for work happening now, four state colours, hairlines instead of boxes. Local fonts only: the page is
   served on loopback and must work offline, so the stacks fall back to what the machine has. */
:root{color-scheme:light;
--paper:#efe9dc;--card:#f6f2e9;--ink:#17150f;--ink-2:#4a463c;--rule:#cfc6b2;--grid:#ddd5c3;
--live:#ff4a1c;--accent:#ff4a1c;
--pass:#167a52;--wait:#b77a00;--fail:#c8243a;--idle:#8b8574;
--serif:"Instrument Serif", "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif;
--sans:"Geist", ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
--mono:"Geist Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
--ease:cubic-bezier(.2,.8,.2,1)}
/* Night paper: the same structure and the same live orange, the state colours lifted to read on dark. */
@media (prefers-color-scheme: dark){
:root{color-scheme:dark;
--paper:#16140f;--card:#1e1b15;--ink:#efe8d8;--ink-2:#b9b09d;--rule:#3b362c;--grid:#26231c;
--pass:#3fb47f;--wait:#e0a12a;--fail:#f0596c;--idle:#9a937f}}
*{box-sizing:border-box}
html{background:var(--paper)}
body{margin:0;min-height:100vh;color:var(--ink);background:var(--paper);font:400 15px/1.45 var(--sans);
-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;overflow-wrap:break-word}
::selection{background:var(--live);color:var(--paper)}
.wrap{max-width:1440px;margin:0 auto;padding:0 24px 8px}
a{color:var(--ink);text-decoration:underline;text-decoration-color:var(--rule);text-underline-offset:.2em;text-decoration-thickness:1px;transition:text-decoration-color .2s,color .2s}
a:hover,a:focus-visible{text-decoration-color:currentColor}
:focus-visible{outline:2px solid var(--live);outline-offset:3px;border-radius:4px}
.vh{position:absolute;width:1px;height:1px;margin:-1px;padding:0;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap;border:0}
/* Motion: the page waits for its first successful draw (showing itself anyway after 1.5 s), then rises in once,
   in reading order. CSS animates only transform and opacity. */
.pre [data-stage]{opacity:0;animation:fade-in .4s 1.5s forwards}
.boot [data-stage]{animation:rise .8s var(--ease) both}
.boot [data-stage="1"]{animation-delay:.08s}
.boot [data-stage="2"]{animation-delay:.16s}
.boot [data-stage="3"]{animation-delay:.24s}
.boot [data-stage="4"]{animation-delay:.32s}
.boot [data-stage="5"]{animation-delay:.4s}
/* Still mode (?still, used by scripts/screenshot.py): no entrance and no animation at all, so headless Chrome's
   virtual clock cannot catch the page half faded in. */
.still *,.still *::before,.still *::after{animation:none!important;transition:none!important}
/* Header: the mark and the clock line in the first row, then the status headline on its own full-width row. */
header.top{display:grid;grid-template-columns:minmax(0,1fr) auto;grid-template-areas:"mark clock" "head head";
column-gap:28px;row-gap:12px;align-items:end;padding:22px 0 14px;border-bottom:1px solid var(--ink)}
.mark{grid-area:mark;display:flex;gap:10px;align-items:center;min-width:0}
.mark svg{display:block;flex:none}
.mark-ring{fill:none;stroke:var(--ink);stroke-width:1.4}
.mark-dot{fill:var(--live)}
h1{margin:0;font:500 12px/1 var(--mono);letter-spacing:.08em;text-transform:uppercase}
.kicker{font:400 12px/1 var(--mono);color:var(--ink-2)}
.clockline{grid-area:clock;display:flex;gap:14px;margin:0;font:400 12px/1.4 var(--mono);color:var(--ink-2);
font-variant-numeric:tabular-nums;white-space:nowrap}
#conn{color:var(--pass)}
#conn::before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:currentColor;margin-right:6px;vertical-align:1px}
#conn.lost{color:var(--fail);font-weight:600}
.headline{grid-area:head;min-width:0}
#status{position:relative;margin:0;font:400 38px/1.1 var(--serif);letter-spacing:-.01em;overflow-wrap:anywhere}
#status em{font-style:italic}
#status::before{content:"";display:inline-block;width:12px;height:12px;margin-right:14px;border-radius:50%;background:var(--idle);vertical-align:.12em}
#status.st-running::before{background:var(--live);animation:beat 1.8s infinite}
#status.st-running em{color:var(--live)}
#status.st-paused::before{background:var(--wait)}
#status.st-stopped::before{background:var(--fail)}
#status.st-stopped em{color:var(--fail)}
/* A changed status: one light sweep behind the sentence, once. */
#status::after{content:"";position:absolute;inset:0;z-index:-1;pointer-events:none;background:var(--ink);opacity:0;transform-origin:left center}
#status.flash::after{animation:sweep .9s var(--ease)}
/* On a laptop screen and wider the headline is one line: the status sentences are short enough at 38px. */
@media (min-width:1024px){#status{white-space:nowrap}}
/* What this is: the Live badge and one sentence, with the legend for the dots beside them. */
.orient{display:flex;justify-content:space-between;align-items:center;gap:12px 28px;flex-wrap:wrap;padding:14px 0 0}
.orient-what{margin:0;max-width:820px;font:400 15px/1.45 var(--sans);color:var(--ink-2)}
.orient-what b{font-weight:600;color:var(--ink)}
.live-badge{display:inline-flex;align-items:center;gap:6px;margin-right:10px;padding:2px 9px 2px 8px;border:1px solid var(--live);border-radius:30px;
font:600 12px/1.5 var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--live);vertical-align:1px}
.live-badge i{width:7px;height:7px;border-radius:50%;background:var(--live);animation:beat 1.8s infinite}
.live-badge.lost{border-color:var(--idle);color:var(--ink-2)}
.live-badge.lost i{background:var(--idle);animation:none}
.legend{display:flex;gap:6px 16px;flex-wrap:wrap;margin:0;padding:0;list-style:none;font:400 13px/1.4 var(--sans);color:var(--ink-2)}
.legend li{display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.legend i{width:11px;height:11px;border-radius:50%;border:1px solid var(--ink)}
/* The diagram sits on drafting paper: a 40px grid behind it only, fading to plain paper at its foot. */
#now .diagram{position:relative;margin:14px -24px 0;padding:10px 24px 18px;
background:linear-gradient(to bottom,transparent 0,transparent 55%,var(--paper) 100%),
linear-gradient(var(--grid) 1px,transparent 1px) 0 0/40px 40px,
linear-gradient(90deg,var(--grid) 1px,transparent 1px) 0 0/40px 40px,var(--paper)}
/* The living diagram, drawn from snap.line.geometry: tracks in ink, stations as rings with italic serif names, a
   dot per feature. The live orange marks only what is being worked on now; slow is amber, passed green, failed red. */
.line-meta{display:flex;justify-content:space-between;gap:4px 24px;flex-wrap:wrap;margin:0 0 4px;
font:500 12px/1.5 var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--ink-2)}
.line-meta span:empty{display:none}
#line{display:block;width:100%;height:auto;overflow:visible}
.trk{fill:none;stroke:var(--ink);stroke-width:1.5;stroke-linejoin:round}
.trk-bed{fill:none;stroke:var(--paper);stroke-width:16;stroke-linecap:round;stroke-linejoin:round}
.compressed .trk-lane{stroke-width:7;stroke:var(--rule)}
.trk-return{stroke:var(--ink-2);stroke-width:1.2;stroke-dasharray:3 5}
.trk-team{stroke:var(--ink-2);stroke-width:1.4;stroke-dasharray:6 5}
.trk-arrow{fill:none;stroke:var(--ink-2);stroke-width:1.4;stroke-linecap:round;stroke-linejoin:round}
.station .body{fill:var(--card);stroke:var(--ink);stroke-width:1.5;transition:stroke .3s,fill .3s}
.station .ring{fill:none;stroke:none;stroke-width:2;stroke-dasharray:4 7;transform-box:fill-box;transform-origin:center}
.station .glow{fill:none;opacity:0;transform-box:fill-box;transform-origin:center}
.station.done .body{fill:var(--ink)}
.station.on .body{stroke:var(--live);stroke-width:3}
.station.on .ring{stroke:var(--live);animation:turn 9s linear infinite}
.station.on .glow{fill:var(--live);opacity:.12;animation:breathe 2.4s ease-in-out infinite}
.station.slow .body{stroke:var(--wait);stroke-width:3}
.station.slow .ring{stroke:var(--wait);stroke-dasharray:2 9;animation:turn 40s linear infinite}
.st-name{fill:var(--ink);font:italic 400 28px var(--serif)}
.st-detail{fill:var(--ink);font:500 14px var(--sans)}
.st-detail.doing{fill:var(--ink-2, #4a463c);font-weight:400}
.st-note{fill:var(--ink-2);font:400 14px var(--sans)}
/* The memory shelf under the line (layout()'s geometry.shelf): a green box with the count, the newest entry and
   the last read, and green dotted arrows from merge down to it and from it up to plan and build. An arrow flows
   only while memory is being written or read (class active). Selecting the shelf opens the Memory view. */
#shelf{cursor:pointer}
#shelf:focus{outline:none}
#shelf:focus-visible .mem-box{stroke:var(--ink);stroke-width:3}
.mem-box{fill:var(--card);stroke:var(--pass);stroke-width:1.6}
.mem-rec{fill:var(--paper);stroke:var(--ink);stroke-width:1}
.mem-top{fill:var(--pass)}
.mem-name{fill:var(--ink);font:italic 400 28px var(--serif)}
.mem-text{fill:var(--ink);font:400 14px var(--sans)}
.mem-line{fill:none;stroke:var(--pass);stroke-width:2;stroke-dasharray:2 7;stroke-linecap:round}
.mem-line.active{animation:memflow 1.4s linear infinite}
.mem-head{fill:none;stroke:var(--pass);stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
@keyframes memflow{to{stroke-dashoffset:-18}}
.tok{transition:opacity .5s var(--ease)}
.tok .body{fill:var(--idle);stroke:var(--ink);stroke-width:1.4;transform-box:fill-box;transform-origin:center;transition:transform .25s var(--ease),fill .3s}
.tok .halo,.tok .flare{fill:none;stroke-width:2;opacity:0;transform-box:fill-box;transform-origin:center}
.tok:hover .body,.tok.hl .body{transform:scale(1.5);stroke-width:2}
.tok-active .body{fill:var(--live)}
.tok-active .halo{stroke:var(--live);animation:pulse 1.8s var(--ease) infinite}
.tok-slow .body{fill:var(--wait)}
.tok-passed .body{fill:var(--pass)}
.tok-failed .body{fill:var(--fail)}
.tok-idle .body{fill:var(--paper);stroke:var(--idle)}
.tok .flare{stroke:var(--ink)}
.tok.flash .flare{animation:flash .9s var(--ease)}
.tok.leaving{opacity:0}
.exam-pct{margin:0;font:600 28px var(--sans)}
.exam-sub{margin:4px 0 0;font:400 14px var(--sans);color:var(--ink-2)}
.exam-kinds{list-style:none;margin:8px 0 0;padding:0;font:400 13px var(--mono)}
.exam-trend{margin:8px 0 0;font:400 12px var(--mono);color:var(--ink-2)}
.empty-line{margin:12px 0 0;font:400 14px/1.5 var(--sans);color:var(--ink-2)}
/* The just-now line under the diagram: what the run is, who is at work and on what, and a clock that ticks. */
.caption{display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:24px;align-items:start;padding:10px 0;
border-top:1px solid var(--rule);border-bottom:1px solid var(--rule)}
.caption[hidden],.empty-line[hidden]{display:none}
.now-head{margin:0;max-width:72ch}
.now-title{font:400 22px/1.2 var(--serif)}
.now-id{margin-left:8px;font:400 12px/1.3 var(--mono);color:var(--ink-2);white-space:nowrap}
.now-what{margin:4px 0 0;max-width:90ch;font-size:14px;overflow-wrap:anywhere}
.now-when{text-align:right;font-family:var(--mono)}
.now-role{display:block;font:500 12px/1.3 var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--ink-2)}
.now-clock{display:block;font-size:18px;font-variant-numeric:tabular-nums;line-height:1.3}
/* Diagram or table: a two-button switch right above the diagram. The table says every row of snap.line.table_rows
   in words, grouped, with the same state dots and legend words as the diagram. It scrolls inside its own box, so a
   long row never widens the page. */
.views{display:inline-flex;margin:14px 0 0;border:1px solid var(--ink);border-radius:30px;overflow:hidden}
.views button{appearance:none;border:0;background:transparent;padding:5px 16px;font:500 13px/1.4 var(--sans);color:var(--ink);cursor:pointer;transition:background .2s,color .2s}
.views button:hover{background:var(--rule)}
.views button[aria-selected="true"]{background:var(--ink);color:var(--paper)}
.views button:focus-visible{outline-offset:-3px}
/* Memory: the third tab. One button per entry the factory wrote when a run ended, newest first: the title, then a
   mono line (outcome, when, how long, what it cost), then the summary as a sentence in full ink. The search box
   narrows the list as you type. */
.memory-view{margin:14px 0 18px;padding:12px 18px 8px;background:var(--card);border:1px solid var(--rule);border-radius:10px}
.memory-view[hidden],.mem-item[hidden]{display:none}
.mem-intro{margin:0 0 10px;max-width:72ch;font:400 14px/1.5 var(--sans);color:var(--ink)}
.mem-find{display:block;font:500 12px/1.3 var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--ink-2)}
.mem-search{box-sizing:border-box;width:100%;max-width:36rem;margin:6px 0 8px;padding:7px 10px;font:400 14px/1.4 var(--sans);color:var(--ink);background:var(--paper);border:1px solid var(--ink);border-radius:6px}
.mem-list{display:flex;flex-direction:column}
.mem-item{display:block;width:100%;appearance:none;margin:0;padding:12px 0;text-align:left;background:transparent;border:0;border-top:1px solid var(--rule);color:var(--ink);font:inherit;cursor:pointer}
.mem-item:first-child{border-top:0}
.mem-item:hover{background:var(--paper)}
.mem-item:focus-visible{outline-offset:2px}
.mem-title{display:block;font:500 15px/1.35 var(--sans);color:var(--ink);overflow-wrap:anywhere}
.mem-meta{display:block;margin-top:2px;font:400 12px/1.5 var(--mono);color:var(--ink-2)}
.mem-sum{display:block;margin-top:4px;max-width:90ch;font:400 14px/1.5 var(--sans);color:var(--ink);overflow-wrap:anywhere}
.mem-item[aria-expanded="true"]{background:var(--paper)}
.mem-detail{margin:0 0 12px;padding:4px 14px 12px;border-left:3px solid var(--rule);max-width:100ch}
.mem-detail[hidden]{display:none}
.mem-detail h4{margin:12px 0 4px;font:500 12px/1.3 var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--ink-2)}
.mem-detail p,.mem-detail li{margin:2px 0;font:400 14px/1.5 var(--sans);color:var(--ink);overflow-wrap:anywhere}
.mem-detail ul,.mem-detail ol{margin:2px 0 6px;padding-left:1.4em}
.mem-detail .mem-feat{font-weight:500}
.mem-detail .mem-file{font:400 13px/1.5 var(--mono);color:var(--ink)}
.mem-time{font:400 13px/1.5 var(--mono);color:var(--ink-2);margin-right:.6em}
.mem-actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.mem-act{appearance:none;padding:6px 12px;font:500 13px/1.3 var(--sans);color:var(--ink);background:var(--paper);border:1px solid var(--ink);border-radius:6px;cursor:pointer}
.mem-diff{margin:8px 0 0;padding:10px 12px;max-height:32rem;overflow:auto;font:400 12.5px/1.45 var(--mono);color:var(--ink);background:var(--paper);border:1px solid var(--rule);border-radius:6px;white-space:pre}
.diagram[hidden],.now-table[hidden]{display:none}
.now-table{max-width:100%;overflow-x:auto;margin:14px 0 18px;padding:4px 18px 8px;background:var(--card);border:1px solid var(--rule);border-radius:10px}
.now-table table{width:100%;border-collapse:collapse;font:400 14px/1.4 var(--sans)}
.now-table caption{caption-side:top;text-align:left;padding:10px 0 8px;font-size:13.5px;color:var(--ink-2)}
.now-table th{text-align:left;padding:8px 12px 8px 0;border-bottom:1px solid var(--ink);font:500 12px/1.3 var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--ink-2);white-space:nowrap}
.now-table td{padding:10px 12px 10px 0;border-bottom:1px solid var(--rule);vertical-align:top}
.now-table tr:last-child td{border-bottom:0}
.now-table .n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.now-table td.step,.now-table td.who,.now-table td.state{white-space:nowrap}
.now-table td.work{min-width:16ch;font-weight:500;overflow-wrap:anywhere}
.now-table td.work b{margin-right:8px;font:600 12px var(--mono);color:var(--ink-2)}
.now-table td.doing{color:var(--ink-2);overflow-wrap:anywhere}
.now-table .grp td{padding-top:16px;border-bottom:1px solid var(--rule);font:500 12px/1.3 var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--ink-2)}
.now-table tbody tr:not(.grp):hover td{background:var(--paper)}
.now-table i.dot{display:inline-block;width:10px;height:10px;margin-right:7px;border-radius:50%;border:1px solid var(--ink);vertical-align:-1px;background:var(--idle)}
.now-table i.tok-active{background:var(--live)}
.now-table i.tok-slow{background:var(--wait)}
.now-table i.tok-passed{background:var(--pass)}
.now-table i.tok-failed{background:var(--fail)}
.now-table i.tok-idle{background:var(--paper);border-color:var(--idle)}
.now-table .row-failed td.state{color:var(--fail);font-weight:600}
/* Jobs: design, jury and exam work started outside a run, in Now under the line. A mark says the state in colour
   and the words say it too: the live colour and a slow pulse only while running, green when done, a hollow red
   ring when stopped (never animated). */
.jobs-now{margin-top:14px}
.jobs-now[hidden],.job-list[hidden]{display:none}
.sub-h{margin:0 0 4px;font:500 12px/1.4 var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--ink-2)}
.job-list{list-style:none;margin:0;padding:0;max-width:110ch}
.job{position:relative;display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:16px;row-gap:4px;
padding:8px 0 8px 18px;border-top:1px solid var(--rule)}
.job:last-child{border-bottom:1px solid var(--rule)}
.job::before{content:"";position:absolute;left:0;top:calc(8px + .5em);width:9px;height:9px;border-radius:50%;background:var(--idle)}
.job-running::before{background:var(--accent);animation:job-pulse 1.8s var(--ease) infinite}
.job-done::before{background:var(--pass)}
.job-stopped::before{background:transparent;border:2px solid var(--fail)}
.job-head{grid-column:1;min-width:0}
.job-kind{margin-right:8px;font:500 12px/1.4 var(--mono);letter-spacing:.1em;text-transform:uppercase;color:var(--ink-2)}
.job-title{font-weight:600;overflow-wrap:anywhere}
.job-what{grid-column:1/-1;font-size:14px;line-height:1.45;overflow-wrap:anywhere}
.job-stopped .job-what{color:var(--fail)}
.job-side{grid-column:2;grid-row:1;font:400 12px/1.6 var(--mono);color:var(--ink-2);white-space:nowrap;text-align:right}
.job-links{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:0 16px;font:400 13px/1.6 var(--mono)}
.job-links a{overflow-wrap:anywhere}
/* Spend: the figure in the serif at 40px, a thin gauge filled to today's share of the limit, red past it. */
.spend-col{min-width:0}
.spend-label{margin:0;font:400 40px/1.05 var(--serif);letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.spend-bar{position:relative;height:10px;margin:12px 0 8px;border:1px solid var(--ink);border-radius:10px;overflow:hidden}
.spend-fill{display:block;height:100%;background:var(--ink);transform-origin:left center;transform:scaleX(0);transition:transform .7s var(--ease)}
.spend-left{margin:0;font-size:13px;line-height:1.4;color:var(--ink-2)}
.spend-left:empty{display:none}
.spend-left,.spend-note{overflow-wrap:anywhere}
#window-resets,#window-holding,#window-basis,#window-kept,#window-note{overflow-wrap:anywhere}
#window-resets,#window-holding{margin-top:2px}
.spend-note:empty{display:none}
.spend-tokens{margin:4px 0 0;font:400 13px/1.4 var(--mono);color:var(--ink-2);overflow-wrap:anywhere}
.spend-roles{display:flex;flex-wrap:wrap;gap:2px 12px;margin:0 0 6px;font:400 12px/1.4 var(--mono);color:var(--ink-2)}
.spend-role{overflow-wrap:anywhere}
.spend-tokens[hidden],.spend-roles[hidden]{display:none}
/* ?still&focus=spend|memory (scripts/screenshot.py): only the Spend tile, or only the Memory tab, so a picture
   at phone width or in dark shows it without scrolling. */
.focus-spend header,.focus-spend #now,.focus-spend #attention,.focus-spend .lower,.focus-spend .overall{display:none}
.focus-spend .spend-col{padding-left:0;border-left:0}
.focus-memory header,.focus-memory .orient,.focus-memory .strip,.focus-memory .lower,.focus-memory .overall,.focus-memory .jobs-now,.focus-memory .caption{display:none}
.spend-note{margin:6px 0 0;font:400 12px/1.4 var(--mono);color:var(--ink-2)}
#spend.over .spend-fill{background:var(--fail)}
.spend-col.over .spend-label{color:var(--fail)}
/* Tooltips float above the cards, so they are the one dark fill below the diagram. */
.chip[data-tip]:hover::after,.chip[data-tip]:focus-visible::after{content:attr(data-tip);position:absolute;left:0;bottom:calc(100% + 8px);z-index:3;
width:max-content;max-width:min(36ch,70vw);padding:4px 8px;border-radius:4px;background:var(--ink);color:var(--paper);
font:500 12px/1.4 var(--sans);white-space:normal;pointer-events:none}
/* Lower sections: quieter than the diagram. Serif headings about 27px, hairline cards with no fill, one strong
   colour at a time. Every border here is 1px and no card has a background. */
h2{margin:0 0 12px;font:400 27px/1.1 var(--serif);letter-spacing:-.01em}
.strip{display:grid;grid-template-columns:minmax(0,1fr);gap:22px;margin-top:22px;padding:22px 0;border-top:1px solid var(--rule)}
.att-list{list-style:none;margin:0;padding:0;display:grid;gap:8px}
.att-item{position:relative;display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:16px;align-items:baseline;
padding:9px 12px 9px 34px;border:1px solid var(--rule);border-radius:8px;background:transparent;transition:border-color .2s}
.att-item:hover{border-color:var(--ink)}
.att-text{grid-column:1;max-width:90ch;min-width:0;font-size:14px;line-height:1.4}
.att-item::before{content:"";position:absolute;left:12px;top:14px;width:11px;height:11px;border-radius:50%;background:var(--wait)}
.att-exam::before,.att-failed::before,.att-incident::before,.att-tests::before,.att-stalled::before,.att-spend::before{background:var(--fail)}
.att-more::before{background:var(--idle)}
.att-item a{grid-column:2;justify-self:end;white-space:nowrap;font:400 12px var(--mono);color:var(--ink-2)}
.lower{display:grid;grid-template-columns:minmax(0,1fr);gap:36px;padding:28px 0 0;border-top:1px solid var(--rule)}
.lower-main,.lower-side{min-width:0}
#shipped{max-width:120ch}
.ship{position:relative;border-top:1px solid var(--rule);background:transparent;scroll-margin-top:24px}
.ship:last-child{border-bottom:1px solid var(--rule)}
.ship.enter{animation:slide-in .5s var(--ease)}
.ship>summary{display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:16px;row-gap:4px;
padding:14px 0 14px 24px;cursor:pointer;list-style:none}
.ship>summary::-webkit-details-marker{display:none}
.ship>summary::before{content:"+";position:absolute;left:0;top:14px;width:1em;font:400 15px/1.6 var(--mono);color:var(--live);transition:transform .25s var(--ease)}
.ship[open]>summary::before{transform:rotate(45deg)}
.ship>summary:hover .ship-title,.ship>summary:focus-visible .ship-title{text-decoration:underline;text-decoration-thickness:1px;text-underline-offset:.2em}
.ship-head{display:block;grid-column:1;min-width:0}
.ship-title{font:500 15px/1.3 var(--sans);min-width:0}
.ship-id{margin-left:8px;font:400 12px/1.3 var(--mono);color:var(--ink-2);white-space:nowrap}
.ship-when{grid-column:2;grid-row:1;font:400 12px/1.6 var(--mono);color:var(--ink-2);white-space:nowrap;text-align:right}
.ship-sentence{display:block;grid-column:1/-1;font-size:14px;line-height:1.45;color:var(--ink-2);max-width:90ch}
.ship-body{padding:0 0 14px 24px}
.ship-all{margin-top:12px;padding:6px 14px;border:1px solid var(--ink);border-radius:30px;background:transparent;color:var(--ink);cursor:pointer;
font:400 12px/1.4 var(--mono);transition:border-color .2s}
.ship-all::before{content:"+";display:inline-block;width:1em;transition:transform .25s var(--ease)}
.ship-all[aria-expanded="true"]::before{transform:rotate(45deg)}
.ship-all:hover,.ship-all:focus-visible{border-color:var(--live)}
.ship-more{list-style:none;margin:10px 0 0;padding:0;font-size:14px}
.ship-more li{display:grid;grid-template-columns:minmax(0,1fr) auto;column-gap:16px;padding:8px 0 8px 24px;border-top:1px solid var(--rule);background:transparent}
.ship-more li:last-child{border-bottom:1px solid var(--rule)}
.more-title{font-weight:500}
.more-sentence{grid-column:1/-1;color:var(--ink-2)}
.ship-more[hidden],.ov-list[hidden]{display:none}
.features{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}
.features>*{min-width:0}
/* Chips: a coloured ring and dot say the status, the words stay in ink. The full title is the tooltip. */
.chip{position:relative;display:inline-flex;align-items:center;gap:6px;padding:4px 12px 4px 8px;border:1px solid var(--rule);border-radius:30px;background:transparent;
color:var(--ink);font:400 13px/1.4 var(--sans);cursor:pointer;max-width:100%;overflow-wrap:anywhere;text-align:left;font-variant-numeric:tabular-nums;transition:border-color .2s,transform .2s var(--ease)}
.chip::before{content:"";flex:none;width:9px;height:9px;border-radius:50%;background:var(--idle)}
.chip:hover{border-color:var(--ink);transform:translateY(-1px)}
.chip:active{transform:scale(.97)}
.chip-passed{border-color:var(--pass)}
.chip-passed::before{background:var(--pass)}
.chip-failed{border-color:var(--fail)}
.chip-failed::before{background:var(--fail)}
.chip-building::before,.chip-evaluating::before{background:var(--live)}
.chip.open{border-color:var(--ink);font-weight:600}
.verdict{margin:8px 0 12px;padding:8px 0 8px 16px;border-left:1px solid var(--ink);background:transparent;font-size:14px;max-width:90ch}
.verdict-head{font-weight:600;margin-bottom:4px}
.verdict-summary{overflow-wrap:anywhere}
.verdict-issues{margin:4px 0 0;padding-left:24px;overflow-wrap:anywhere}
.verdict-unusable{font-weight:600;margin-bottom:4px}
/* The per-criterion table: met or not is a word and a symbol in its own column, not colour alone. */
table.criteria{width:100%;max-width:100%;table-layout:fixed;border-collapse:collapse;margin:8px 0 4px;font-size:13px;color:var(--ink)}
.criteria th,.criteria td{text-align:left;vertical-align:top;padding:4px 8px;border-bottom:1px solid var(--rule);overflow-wrap:anywhere;word-break:break-word}
.criteria th{font:500 12px var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--ink-2)}
.criteria th:nth-child(1),.criteria td.crit-n{width:3ch;font-family:var(--mono)}
.criteria th:nth-child(3),.criteria td.crit-met-cell{width:10ch;white-space:nowrap}
.criteria .crit-unmet .crit-met-cell{font-weight:700}
.criteria td.crit-evidence{font-family:var(--mono);font-size:12px}
.muted{color:var(--ink-2)}
.next-list{list-style:none;margin:0;padding:0;counter-reset:q;display:grid;gap:6px}
.next-list li{counter-increment:q;position:relative;padding:10px 14px 10px 50px;border:1px solid var(--rule);background:transparent;font-size:14px}
.next-list li::before{content:counter(q, decimal-leading-zero);position:absolute;left:14px;top:12px;font:400 12px var(--mono);color:var(--ink-2)}
.next-list li:first-child{box-shadow:inset 3px 0 0 var(--live)}
.next-more{margin:12px 0 0;font:400 12px/1.5 var(--mono);color:var(--ink-2)}
.feed-col{margin-top:32px}
#feed{list-style:none;margin:0;padding:0;font-size:14px;line-height:1.45}
.feed-item{position:relative;padding:8px 0;border-top:1px solid var(--rule);background:transparent}
.feed-item:last-child{border-bottom:1px solid var(--rule)}
.feed-item:hover .feed-time,.feed-item:focus-within .feed-time{color:var(--ink)}
.feed-text{display:block;overflow-wrap:anywhere}
.feed-meta{display:flex;flex-wrap:wrap;gap:0 12px;margin-top:2px;font:400 12px/1.5 var(--mono)}
.feed-time{color:var(--ink-2);font-variant-numeric:tabular-nums}
.feed-run{color:var(--ink-2);overflow-wrap:anywhere}
.feed-run:hover,.feed-run:focus-visible{color:var(--ink)}
.feed-item.enter{animation:slide-in .5s var(--ease)}
.overall{margin-top:36px;padding-top:22px;border-top:1px solid var(--ink)}
.ov-list{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fit,minmax(12rem,1fr));border-bottom:1px solid var(--ink)}
.ov-item{min-width:0;padding:16px 20px;border-left:1px solid var(--rule);background:transparent}
.ov-item:first-child{border-left:0;padding-left:0}
.ov-label{display:block;font:400 13px/1.4 var(--sans);color:var(--ink-2)}
.ov-value{display:block;font:400 34px/1.1 var(--serif);font-variant-numeric:tabular-nums}
.ov-cmp{display:block;margin-top:2px;font:400 12px/1.4 var(--mono);color:var(--ink-2)}
.ov-trend{display:inline-block;width:1.1em;color:var(--ink)}
.ov-up .ov-trend{color:var(--pass)}
.foot{margin-top:28px;padding:14px 0 30px;border-top:1px solid var(--rule);font:400 12px/1.5 var(--mono);color:var(--ink-2)}
/* End of the lower sections. */
@media (min-width:900px){
.strip{grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:0}
#attention{padding-right:24px}
.spend-col{padding-left:24px;border-left:1px solid var(--rule)}}
@media (min-width:1000px){.lower{grid-template-columns:minmax(0,1.35fr) minmax(0,1fr);gap:0 48px}}
@keyframes beat{0%{box-shadow:0 0 0 0 rgba(255,74,28,.55)}70%{box-shadow:0 0 0 12px rgba(255,74,28,0)}100%{box-shadow:0 0 0 0 rgba(255,74,28,0)}}
@keyframes job-pulse{0%,100%{opacity:1}50%{opacity:.35}}
@keyframes pulse{0%{opacity:.85;transform:scale(.6)}100%{opacity:0;transform:scale(2.4)}}
@keyframes fade-in{from{opacity:0}to{opacity:1}}
@keyframes slide-in{from{opacity:0;transform:translateY(-.75rem)}to{opacity:1;transform:none}}
@keyframes rise{from{opacity:0;transform:translateY(1.25rem)}to{opacity:1;transform:none}}
@keyframes sweep{0%{opacity:0;transform:scaleX(.15)}30%{opacity:.12;transform:scaleX(1)}100%{opacity:0;transform:scaleX(1)}}
@keyframes flash-fade{0%{opacity:0}40%{opacity:.08}100%{opacity:0}}
/* The diagram's motion: a working station breathes and its ring turns; a token whose state changed flashes once. */
@keyframes breathe{0%,100%{opacity:.12;transform:scale(1)}50%{opacity:.24;transform:scale(1.14)}}
@keyframes turn{from{transform:rotate(0deg)}to{transform:rotate(360deg)}}
@keyframes flash{0%{opacity:.9;transform:scale(1)}100%{opacity:0;transform:scale(3)}}
/* Reduced motion: nothing travels and nothing beats. Pulses hold still; slides, flashes and the first load become
   short fades. */
@media (prefers-reduced-motion: reduce){
.station.on .glow,.station.on .ring,.station.slow .ring,.tok.flash .flare,.tok-active .halo{animation:none}
.job-running::before{animation:none}
.mem-line.active{animation:none}
.live-badge i,#status.st-running::before{animation:none}
.tok-active .halo{opacity:.6;transform:scale(1.6)}
.feed-item.enter,.ship.enter{animation:fade-in .2s linear}
.boot [data-stage]{animation:fade-in .3s linear both}
#status.flash::after{animation:flash-fade .3s linear}
.tok,.tok .body,.chip,.ship>summary::before,.ship-all::before,.spend-fill{transition:none}
.chip:hover,.chip:active{transform:none}}
/* Phones: the header stacks, the headline wraps and every lower section is one column, so nothing is wider than
   the screen (scripts/screenshot.py checks it at 390px). */
@media (max-width:640px){
.wrap{padding:0 16px 8px}
#now .diagram{margin:14px -16px 0;padding:10px 16px 18px}
header.top{grid-template-columns:minmax(0,1fr);grid-template-areas:"mark" "clock" "head"}
.clockline{flex-wrap:wrap;white-space:normal}
#status{font-size:26px}
.orient{gap:12px}
#line{max-width:26rem}
/* On a phone the table is the view, whatever was chosen on a wider screen: the diagram and the switch go, and each
   row becomes a short stack: the work, what it is doing, then one mono line `step · who · try 1 · 8 minutes ago`
   with the state at its right. The caption is a plain block so it spans the card instead of shrinking. */
#line-wrap,#views{display:none!important}
#memory-view{display:none!important}
#now-table{display:block!important;margin:14px 0 18px;padding:2px 14px 6px}
.now-table caption{display:block;width:100%;padding:10px 0 6px;font-size:13px;line-height:1.45}
.now-table thead{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
.now-table table,.now-table tbody{display:block;width:100%}
.now-table tr{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 0;padding:10px 0;border-bottom:1px solid var(--rule)}
.now-table tr:last-child{border-bottom:0}
.now-table td{display:block;padding:0;border:0;white-space:normal;min-width:0}
.now-table td.work{order:0;flex-basis:100%;font-size:15px}
.now-table td.doing{order:1;flex-basis:100%;font-size:14px}
.now-table td.step,.now-table td.who,.now-table td.n{order:2;font:400 12px/1.5 var(--mono);color:var(--ink-2);text-align:left;white-space:nowrap}
.now-table td.state{order:3;margin-left:auto;padding-left:12px;white-space:nowrap;font-size:13px}
.now-table td.n:empty,.now-table td.who:empty,.now-table td.doing:empty,.now-table td.step:empty{display:none}
.now-table td.who::before,.now-table td.when time:not(:empty)::before{content:"\00a0·\00a0"}
.now-table td.try::before{content:"\00a0·\00a0try\00a0"}
.now-table td.step:empty+td.who::before{content:none}
.now-table .grp{padding:14px 0 6px;border-bottom:1px solid var(--ink)}
.now-table .grp td{padding:0;border:0}
.att-item{grid-template-columns:minmax(0,1fr)}
.att-item a{grid-column:1;justify-self:start}
.caption{grid-template-columns:minmax(0,1fr)}
.now-when{text-align:left;margin-top:8px}
.ship>summary,.ship-more li{grid-template-columns:minmax(0,1fr)}
.ship-when{grid-column:1;grid-row:auto;text-align:left;white-space:normal}
.ship-id{white-space:normal;overflow-wrap:anywhere}
.ov-item{padding-left:0;border-left:0;border-top:1px solid var(--rule)}
.job{grid-template-columns:minmax(0,1fr)}
.job-side{grid-column:1;grid-row:auto;text-align:left;white-space:normal}}
</style></head><body><main class="wrap">
<header class="top" data-stage="0">
<div class="mark"><svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true"><circle class="mark-ring" cx="5" cy="13" r="3.5"/><circle class="mark-dot" cx="21" cy="13" r="3.5"/><path class="mark-ring" d="M8.5 13h9"/></svg>
<h1>software-factory</h1><span class="kicker">weld watch</span></div>
<p class="clockline"><span id="updated">not updated yet</span><span id="conn" aria-live="polite">connecting</span></p>
<div class="headline"><p id="status" class="st-idle" aria-live="polite">Reading the factory</p></div>
</header>
<section id="now" aria-labelledby="now-h" data-stage="2"><h2 id="now-h" class="vh">Now</h2>
<div class="orient">
<p class="orient-what"><span id="live-badge" class="live-badge"><i aria-hidden="true"></i>Live</span><span id="orient"><b>The factory line, as it is right now.</b> Work moves left to right: an item comes from the backlog, or from the roadmap that a researcher, a design reviewer and a product manager rewrite every few runs; it is planned and reviewed; its features are built and judged in lanes, combined, then merged into main. Each dot is one feature.</span></p>
<ul id="legend" class="legend" aria-label="What the dots mean">
<li><i style="background:var(--live)"></i>being worked on</li>
<li><i style="background:var(--wait)"></i>slow or waiting</li>
<li><i style="background:var(--pass)"></i>passed</li>
<li><i style="background:var(--fail)"></i>failed</li>
<li><i style="background:var(--idle)"></i>not started</li>
</ul></div>
<div id="views" class="views" role="tablist" aria-label="How to look at what is going on">
<button id="view-diagram" type="button" role="tab" aria-selected="true" aria-controls="line-wrap">Diagram</button><button id="view-table" type="button" role="tab" aria-selected="false" aria-controls="now-table" tabindex="-1">Table</button><button id="view-memory" type="button" role="tab" aria-selected="false" aria-controls="memory-view" tabindex="-1">Memory</button></div>
<div id="line-wrap" class="diagram" role="tabpanel" aria-labelledby="view-diagram">
<p class="line-meta"><span id="lanes-note"></span><span id="line-counts" aria-live="polite"></span></p>
<svg id="line" role="group" aria-label="The factory line from the backlog to main. The table view gives each feature's step." viewBox="0 0 1200 360" preserveAspectRatio="xMidYMin meet">
<g id="shelf" role="button" tabindex="0" aria-label="The factory's memory. Opens the Memory view." display="none"></g>
<g id="track"></g>
<g id="line-stations"></g>
<g id="line-labels"></g>
<g id="items"></g>
</svg></div>
<div id="now-table" class="now-table" role="tabpanel" aria-labelledby="view-table" hidden>
<table><caption>Everything the factory is doing right now: each feature of the run being built, anything else running, and what is waiting for you.</caption>
<thead><tr><th scope="col">Work</th><th scope="col">Step</th><th scope="col">Who</th><th scope="col">Doing now</th><th scope="col" class="n">Try</th><th scope="col" class="n">In this step</th><th scope="col">State</th></tr></thead>
<tbody id="line-list" aria-label="Runs on the line"></tbody></table></div>
<div id="memory-view" class="memory-view" role="tabpanel" aria-labelledby="view-memory" hidden>
<p class="mem-intro">What earlier runs did, newest first. The factory writes an entry here when a run ends.</p>
<label class="mem-find" for="memory-search">Search the memory</label>
<input id="memory-search" class="mem-search" type="search" autocomplete="off" spellcheck="false">
<div id="memory-list" class="mem-list" aria-label="Memory entries"></div>
<p id="memory-empty" class="empty-line" hidden></p></div>
<p id="now-empty" class="empty-line" hidden>Nothing on the line.</p>
<div id="caption" class="caption" hidden>
<div class="now-main"><p class="now-head"><span id="now-title" class="now-title"></span><span id="now-id" class="now-id"></span></p>
<p id="now-sentence" class="now-what"></p></div>
<div class="now-when"><span id="now-role" class="now-role"></span><time id="now-clock" class="now-clock"></time></div></div>
<div id="jobs-now" class="jobs-now" hidden><h3 id="jobs-now-h" class="sub-h">Jobs running</h3>
<ul id="job-run" class="job-list" aria-labelledby="jobs-now-h"></ul></div>
<div id="jobs" class="jobs-now" hidden><h3 id="jobs-h" class="sub-h">Jobs finished today</h3>
<ul id="job-done" class="job-list" aria-labelledby="jobs-h"></ul></div></section>
<div class="strip" data-stage="3">
<section id="attention" aria-labelledby="att-h"><h2 id="att-h">Needs you</h2>
<ul id="att-list" class="att-list"></ul>
<p id="att-empty" class="empty-line" hidden>Nothing needs you</p></section>
<aside class="spend-col" id="spend-col" aria-labelledby="spend-h"><h2 id="spend-h">Usage window</h2>
<p id="spend-label" class="spend-label">0% of the factory's share used</p>
<p id="spend-tokens" class="spend-tokens" hidden></p>
<p id="spend-roles" class="spend-roles" hidden></p>
<div id="spend" class="spend-bar" role="meter" aria-valuemin="0" aria-labelledby="spend-h"><span id="spend-fill" class="spend-fill"></span></div>
<p id="spend-left" class="spend-left"></p>
<p id="window-resets" class="spend-left"></p>
<p id="window-holding" class="spend-left"></p>
<p id="window-basis" class="spend-note"></p>
<p id="window-kept" class="spend-note"></p>
<p id="window-note" class="spend-note"></p></aside>
</div>
<div class="lower" data-stage="4">
<div class="lower-main">
<section id="shipped" aria-labelledby="ship-h"><h2 id="ship-h">Shipped</h2>
<div id="ship-list" class="ship-list"></div>
<p id="ship-empty" class="empty-line" hidden>Nothing shipped yet.</p>
<button id="ship-all" class="ship-all" type="button" aria-expanded="false" aria-controls="ship-more" hidden>Show all</button>
<ol id="ship-more" class="ship-more" aria-label="Older merged runs" hidden></ol></section>
</div>
<div class="lower-side">
<section id="next" aria-labelledby="next-h"><h2 id="next-h">Next up</h2>
<ol id="next-list" class="next-list"></ol>
<p id="next-more" class="next-more" hidden></p>
<p id="next-empty" class="empty-line" hidden>The backlog is clear.</p></section>
<section id="exam" aria-labelledby="exam-h"><h2 id="exam-h">Exam</h2>
<p id="exam-pct" class="exam-pct" hidden></p>
<p id="exam-caught" class="exam-sub" hidden></p>
<ul id="exam-kinds" class="exam-kinds"></ul>
<p id="exam-trend" class="exam-trend" hidden></p>
<p id="exam-empty" class="empty-line">No exam yet</p></section>
<section class="feed-col" aria-labelledby="feed-h"><h2 id="feed-h">Feed</h2>
<ol id="feed" aria-live="polite" aria-labelledby="feed-h"></ol>
<p id="feed-empty" class="empty-line" hidden>Nothing has happened yet.</p></section>
</div>
</div>
<section id="overall" class="overall" aria-labelledby="ov-h" data-stage="4"><h2 id="ov-h">Overall, this week</h2>
<ul id="ov-list" class="ov-list"></ul>
<p id="ov-empty" class="empty-line" hidden>No figures yet.</p></section>
<footer id="foot" class="foot">weld watch &middot; read-only, served on this machine only &middot; updates every 2 seconds</footer>
</main>
<script>
var snap = null, fetchedAt = 0, busy = false;
var $ = function (id) { return document.getElementById(id); };

function mk(tag, cls, text) {
  var e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}
/* Same rounding as tokens.compact: 940, 85k, 1.2M. */
function compactTokens(n) {
  n = Math.floor(Number(n) || 0);
  if (n < 1000) return String(n);
  if (n < 1000000) return Math.round(n / 1000) + 'k';
  return (n / 1000000).toFixed(1) + 'M';
}
/* "Tokens" are the fresh ones, input plus output; cached input is shown apart. */
function tokenSum(t) { return (t.input || 0) + (t.output || 0); }
function money(x) { return '$' + Number(x || 0).toFixed(2); }
function clock(d) {
  var p = function (n) { return (n < 10 ? '0' : '') + n; };
  return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}
/* Still mode's clock: hours and minutes. scripts/screenshot.py loads the page afresh for every capture and keeps a
   picture once two captures match; a clock with seconds made every capture differ, so each picture took nine
   Chrome calls instead of two, and one of them could hang past the script's 60 s limit. */
function stillClock(d) { return clock(d).slice(0, 5); }
/* Seconds since a server timestamp t, never comparing the two clocks directly. */
function since(t) { return (snap.generated - t) + (Date.now() - fetchedAt) / 1000; }

/* A run's report page: the run id links there wherever it is shown (shipped rows, the feed, needs you). */
function reportUrl(id) { return '/runs/' + id + '/report'; }

/* Times are relative in words (`12 minutes ago`, `in 3 hours`) in a <time> whose datetime is the instant and whose
   title is the exact local time. Redrawn with each snapshot, so the words follow the clock. */
function relText(s) {
  var future = s < 0, a = Math.abs(s), n, unit;
  if (a < 45) return future ? 'in a few seconds' : 'just now';
  if (a < 3570) { n = Math.max(1, Math.round(a / 60)); unit = 'minute'; }
  else if (a < 86400 - 1800) { n = Math.round(a / 3600); unit = 'hour'; }
  else { n = Math.round(a / 86400); unit = 'day'; }
  var words = n + ' ' + unit + (n === 1 ? '' : 's');
  return future ? 'in ' + words : words + ' ago';
}
function setTime(el, t) {
  if (t === null || t === undefined) { el.textContent = ''; el.removeAttribute('datetime'); el.title = ''; return; }
  var at = new Date(t * 1000);
  el.setAttribute('datetime', at.toISOString());
  el.title = at.toLocaleString();
  el.textContent = relText(since(t));
}

/* Shipped: one <details> per merged run, keyed by data-run. The summary holds the title, the run id (a link to
   its report), a relative time and one sentence; opening it shows the feature chips and verdicts. */
var openFeat = {}, showAll = false;

function findShipRow(id) {
  return $('ship-list').querySelector('[data-run="' + id + '"]');
}
function findShip(id) {
  if (!snap) return null;
  var all = snap.shipped || [];
  for (var k = 0; k < all.length; k++) if (all[k].id === id) return all[k];
  return null;
}
function newShip(s) {
  var row = mk('details', 'ship');
  row.setAttribute('data-run', s.id);
  row.id = 'ship-' + s.id;
  var sum = mk('summary');
  var head = mk('span', 'ship-head');
  head.appendChild(mk('span', 'ship-title'));
  var a = mk('a', 'ship-id', s.id);
  a.setAttribute('href', s.report_url || reportUrl(s.id));
  head.appendChild(a);
  sum.appendChild(head);
  sum.appendChild(mk('time', 'ship-when'));
  sum.appendChild(mk('span', 'ship-sentence'));
  row.appendChild(sum);
  var body = mk('div', 'ship-body');
  body.appendChild(mk('div', 'features'));
  var vd = mk('div', 'verdict');
  vd.hidden = true;
  body.appendChild(vd);
  row.appendChild(body);
  return row;
}
function drawShip(row, s) {
  var t = row.querySelector('.ship-title');
  if (t.textContent !== s.title) t.textContent = s.title;
  setTime(row.querySelector('.ship-when'), s.merged_t);
  row.querySelector('.ship-sentence').textContent = s.sentence;
  drawFeatures(row, s);
}
function drawShipped(data) {
  var list = $('ship-list'), items = data.shipped || [], want = {};
  items.forEach(function (s, i) {
    want[s.id] = true;
    var row = findShipRow(s.id);
    if (!row) {
      row = newShip(s);
      if (booted) row.classList.add('enter');   // a run that merged since the last poll slides in
    }
    drawShip(row, s);
    if (list.children[i] !== row) list.insertBefore(row, list.children[i] || null);
  });
  for (var k = list.children.length - 1; k >= 0; k--) {
    if (!want[list.children[k].getAttribute('data-run')]) list.removeChild(list.children[k]);
  }
  list.hidden = !items.length;
  $('ship-empty').hidden = items.length > 0;
  drawShipMore(data.shipped_more || []);
}
/* `show all`: the older merged runs as compact rows, collapsed by default. The rows are rebuilt only when the
   list changes, so a link inside keeps keyboard focus across polls; their times follow each snapshot. */
function drawShipMore(more) {
  var btn = $('ship-all'), box = $('ship-more');
  btn.hidden = !more.length;
  if (!more.length) showAll = false;
  btn.setAttribute('aria-expanded', showAll ? 'true' : 'false');
  btn.textContent = showAll ? 'Hide the older runs' : 'Show all: ' + more.length + ' older run' + (more.length === 1 ? '' : 's');
  box.hidden = !showAll;
  var key = more.map(function (s) { return s.id + '|' + s.title + '|' + s.sentence; }).join('\n');
  if (box._key !== key) {
    box._key = key;
    while (box.firstChild) box.removeChild(box.firstChild);
    more.forEach(function (s) {
      var li = mk('li');
      li.setAttribute('data-run', s.id);
      var head = mk('span', 'ship-head');
      head.appendChild(mk('span', 'more-title', s.title));
      var a = mk('a', 'ship-id', s.id);
      a.setAttribute('href', reportUrl(s.id));
      head.appendChild(a);
      li.appendChild(head);
      li.appendChild(mk('time', 'ship-when'));
      li.appendChild(mk('span', 'more-sentence', s.sentence));
      box.appendChild(li);
    });
  }
  more.forEach(function (s, i) { setTime(box.children[i].querySelector('time'), s.merged_t); });
}
$('ship-all').addEventListener('click', function () {
  showAll = !showAll;
  if (snap) drawShipMore(snap.shipped_more || []);
});

/* Next: up to five backlog titles as a numbered list and how many more wait, or that the backlog is clear. */
function drawNext(nx) {
  nx = nx || {items: [], remaining: 0};
  var list = $('next-list'), items = nx.items || [], rest = Math.max(0, (nx.remaining || 0) - items.length);
  while (list.firstChild) list.removeChild(list.firstChild);
  items.forEach(function (t) { list.appendChild(mk('li', '', t)); });
  list.hidden = !items.length;
  $('next-more').textContent = rest + ' more in the backlog';
  $('next-more').hidden = !rest;
  $('next-empty').hidden = items.length > 0;
}

/* Overall: each figure with its unit, a trend arrow (for the eye only) and the comparison in words. Figures are
   keyed, so a changed value counts to its new number like the spend label. */
var ARROWS = {up: '↑', down: '↓', flat: '→'};
function drawOverall(figs) {
  var list = $('ov-list'), want = {};
  figs = figs || [];
  figs.forEach(function (f, i) {
    var key = f.key || f.label, trend = ARROWS[f.trend] ? f.trend : 'flat';
    want[key] = true;
    var li = list.querySelector('[data-key="' + key + '"]');
    if (!li) {
      li = mk('li', 'ov-item');
      li.setAttribute('data-key', key);
      li.appendChild(mk('span', 'ov-label'));
      li.appendChild(mk('span', 'ov-value'));
      var cmp = mk('span', 'ov-cmp'), arrow = mk('span', 'ov-trend');
      arrow.setAttribute('aria-hidden', 'true');
      cmp.appendChild(arrow);
      cmp.appendChild(mk('span', 'ov-words'));
      li.appendChild(cmp);
    }
    li.className = 'ov-item ov-' + trend;
    li.querySelector('.ov-label').textContent = f.label;
    countTo(li.querySelector('.ov-value'), f.value);
    li.querySelector('.ov-trend').textContent = ARROWS[trend];
    li.querySelector('.ov-words').textContent = f.comparison;
    if (list.children[i] !== li) list.insertBefore(li, list.children[i] || null);
  });
  for (var k = list.children.length - 1; k >= 0; k--) {
    if (!want[list.children[k].getAttribute('data-key')]) list.removeChild(list.children[k]);
  }
  list.hidden = !figs.length;
  $('ov-empty').hidden = figs.length > 0;
}
function drawVerdict(row, r) {
  var box = row.querySelector('.verdict');
  var fid = openFeat[r.id], f = null;
  r.features.forEach(function (x) { if (x.id === fid) f = x; });
  while (box.firstChild) box.removeChild(box.firstChild);
  if (!f) { delete openFeat[r.id]; box.hidden = true; return; }
  box.appendChild(mk('div', 'verdict-head', f.id + ' ' + f.title));
  if (!f.summary && !f.issues.length) {
    box.appendChild(mk('div', 'muted', 'no verdict yet'));
  } else {
    if (f.unusable) box.appendChild(mk('div', 'verdict-unusable', 'unusable verdict: an acceptance criterion had no entry with evidence'));
    if (f.summary) box.appendChild(mk('div', 'verdict-summary', f.summary));
    if (typeof f.evaluator_score === 'number') box.appendChild(mk('div', 'muted', "evaluator's own score " + f.evaluator_score + '/10'));
    var crit = f.criteria || [];
    if (crit.length) {
      var table = mk('table', 'criteria');
      var hr = mk('tr');
      ['#', 'Criterion', 'Met', 'Evidence'].forEach(function (h) { var th = mk('th', '', h); th.setAttribute('scope', 'col'); hr.appendChild(th); });
      table.appendChild(mk('thead')).appendChild(hr);
      var tb = table.appendChild(mk('tbody'));
      crit.forEach(function (c) {
        var tr = mk('tr', c.met ? 'crit-met' : 'crit-unmet');
        tr.appendChild(mk('td', 'crit-n', c.n == null ? '' : String(c.n)));
        tr.appendChild(mk('td', 'crit-text', c.criterion || ''));
        tr.appendChild(mk('td', 'crit-met-cell', c.met ? '✓ met' : '✗ not met'));
        tr.appendChild(mk('td', 'crit-evidence', c.evidence || ''));
        tb.appendChild(tr);
      });
      box.appendChild(table);
    }
    if (f.issues.length) {
      var ul = mk('ul', 'verdict-issues');
      f.issues.forEach(function (i) { ul.appendChild(mk('li', '', i)); });
      box.appendChild(ul);
    }
  }
  box.hidden = false;
}
function drawFeatures(row, r) {
  var box = row.querySelector('.features');
  var want = {};
  r.features.forEach(function (f, n) {
    want[f.id] = true;
    var el = null;
    for (var k = 0; k < box.children.length; k++) if (box.children[k].getAttribute('data-feature') === f.id) el = box.children[k];
    if (!el) {
      el = mk('button', 'chip');
      el.setAttribute('type', 'button');
      el.setAttribute('data-feature', f.id);
      el.addEventListener('click', function () {
        var id = row.getAttribute('data-run');
        if (openFeat[id] === f.id) delete openFeat[id]; else openFeat[id] = f.id;
        var cur = findShip(id);
        if (!cur) return;
        var first = flipFirst();
        drawFeatures(row, cur);
        flipPlay(first);
      });
    }
    if (box.children[n] !== el) box.insertBefore(el, box.children[n] || null);
    /* The chip shows the short name; the full title is its title, its accessible label and the hover/focus tip. */
    var txt = f.id + ' ' + (f.short_title || f.title), said = f.id + ' ' + f.title + ', ' + f.status;
    if (f.score !== null && f.score !== undefined) { txt += ' ' + f.score + '/10'; said += ', score ' + f.score + '/10'; }
    if (f.attempts > 1) { txt += ' ×' + f.attempts; said += ', ' + f.attempts + ' attempts'; }
    var isOpen = openFeat[r.id] === f.id;
    el.className = 'chip chip-' + f.status + (isOpen ? ' open' : '');
    el.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    el.textContent = txt;
    el.title = f.title;
    el.setAttribute('aria-label', said);
    el.setAttribute('data-tip', f.title);
  });
  for (var k = box.children.length - 1; k >= 0; k--) if (!want[box.children[k].getAttribute('data-feature')]) box.removeChild(box.children[k]);
  drawVerdict(row, r);
}

/* The 1 s tick: the caption's clock and the table's times move on from the last snapshot, with no fetch. */
function tick() {
  if (!snap) return;
  nowTick();
  tableTick();
}

/* The living diagram. Everything it draws is placed by weld/line.py (snap.line.geometry); this script only copies
   those numbers into SVG. Each feature is a token keyed by data-item; it glides when its place changes. */
var SVGNS = $('line').namespaceURI;
var GLIDE_MS = 900;
var motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)');
/* ?still: a picture, not a session. Everything lands at once and the stage-in is skipped (see boot()). */
var still = /(^|[?&])still(=|&|$)/.test(location.search.slice(1));
if (still) document.documentElement.classList.add('still');
/* ?still&focus=spend or focus=memory: see the .focus-* rules; memory also opens the Memory tab (below). */
var stillFocus = still && /(^|[?&])focus=(spend|memory)(&|$)/.exec(location.search.slice(1));
if (stillFocus) document.documentElement.classList.add('focus-' + stillFocus[2]);
/* ?still&w=390: lay the page out 390px wide even if headless Chrome kept a wider window than it was asked for. */
var stillWidth = still && /(^|[?&])w=(\d{3,4})(&|$)/.exec(location.search.slice(1));
if (stillWidth) document.documentElement.style.maxWidth = stillWidth[2] + 'px';
var reduceMotion = still || motionQuery.matches;
var moving = [], jobs = [], rafId = 0, onLineCount = 0;

function onMedia(q, fn) {
  if (q.addEventListener) q.addEventListener('change', fn); else if (q.addListener) q.addListener(fn);
}
function svg(tag, attrs) {
  var e = document.createElementNS(SVGNS, tag);
  for (var k in attrs) if (attrs.hasOwnProperty(k)) e.setAttribute(k, attrs[k]);
  return e;
}
function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); }
function findItem(id) {
  return $('items').querySelector('[data-item="' + id + '"]');
}
function findEntry(id) {
  return $('line-list').querySelector('[data-entry="' + id + '"]');
}
function place(el, x, y) {
  el._at = [x, y];
  el.setAttribute('transform', 'translate(' + x.toFixed(1) + ' ' + y.toFixed(1) + ')');
}
/* Aim an item at (x, y): new items and reduced motion land at once, the rest are eased by frame(). */
function glide(el, x, y, jump) {
  if (el._to && el._to[0] === x && el._to[1] === y && !jump) return;
  el._to = [x, y];
  if (!el._at || jump || reduceMotion) {
    place(el, x, y);
    var m = moving.indexOf(el);
    if (m >= 0) moving.splice(m, 1);
    return;
  }
  el._from = el._at.slice();
  el._t0 = 0;
  if (moving.indexOf(el) < 0) moving.push(el);
}
/* The one animation loop: line glides plus any per-frame jobs (count-ups, timed removals). A job returns true
   while it wants more frames. The loop stops itself when nothing is left, so an idle page costs nothing. */
function frame(now) {
  rafId = 0;
  moving = moving.filter(function (el) {
    if (!el._t0) el._t0 = now;
    var k = Math.min(1, (now - el._t0) / GLIDE_MS), e = 1 - Math.pow(1 - k, 3);
    place(el, el._from[0] + (el._to[0] - el._from[0]) * e, el._from[1] + (el._to[1] - el._from[1]) * e);
    return k < 1;
  });
  var run = jobs;
  jobs = [];
  jobs = run.filter(function (job) { return job(now); }).concat(jobs);
  if (moving.length || jobs.length) rafId = requestAnimationFrame(frame);
}
/* Run fn once, ms from now, counted in animation frames rather than with a timer. */
function later(ms, fn) {
  var t0 = 0;
  jobs.push(function (now) {
    if (!t0) t0 = now;
    if (now - t0 < ms) return true;
    fn();
    return false;
  });
  if (!rafId) rafId = requestAnimationFrame(frame);
}
/* Tracks, station marks, names and the return note change only when the plan or the lanes change, so each layer is
   rebuilt only when its key differs from the last draw. Station classes follow every poll. */
function drawTracks(g) {
  var box = $('track'), tracks = g.tracks || [];
  var key = tracks.map(function (t) { return t.kind + ' ' + t.d; }).join('|');
  if (box._key === key) return;
  box._key = key;
  clear(box);
  tracks.forEach(function (t) {
    if (t.kind !== 'return') box.appendChild(svg('path', {'class': 'trk-bed', d: t.d}));
  });
  tracks.forEach(function (t) {
    box.appendChild(svg('path', {'class': 'trk trk-' + t.kind, d: t.d, 'data-track': t.id}));
    /* The way back ends going up into the split: an arrowhead there says which way it runs. */
    var end = t.kind === 'return' && /(-?[\d.]+),(-?[\d.]+)\s*$/.exec(t.d);
    if (end) {
      var x = +end[1], y = +end[2];
      box.appendChild(svg('path', {'class': 'trk-arrow', d: 'M' + (x - 6) + ',' + (y + 9) + ' L' + x + ',' + y + ' L' + (x + 6) + ',' + (y + 9)}));
    }
  });
}
function stationWords(s) {
  var n = s.count || 0;
  return s.label + ': ' + (n === 1 ? '1 feature here' : n + ' features here');
}
function drawStations(line, g) {
  var box = $('line-stations'), model = {}, key = (g.stations || []).map(function (s) {
    return s.id + ' ' + s.x + ' ' + s.y + ' ' + (s.w || '') + ' ' + (s.h || '');
  }).join('|');
  (line.stations || []).forEach(function (s) { model[s.id] = s; });
  if (box._key !== key) {
    box._key = key;
    clear(box);
    (g.stations || []).forEach(function (s) {
      var el = svg('g', {'class': 'station', 'data-station': s.id, transform: 'translate(' + s.x + ' ' + s.y + ')'});
      if (s.w && s.h) {                 // compressed lanes: one tall build or judge column across every thin lane
        var box2 = {x: -s.w / 2, y: -s.h / 2, width: s.w, height: s.h, rx: 12};
        el.appendChild(svg('rect', {'class': 'glow', x: box2.x - 6, y: box2.y - 6, width: box2.width + 12, height: box2.height + 12, rx: 16}));
        el.appendChild(svg('rect', {'class': 'body', x: box2.x, y: box2.y, width: box2.width, height: box2.height, rx: box2.rx, 'fill-opacity': '.35'}));
      } else {
        el.appendChild(svg('circle', {'class': 'glow', r: s.r * 2.2}));
        el.appendChild(svg('circle', {'class': 'ring', r: s.r + 7}));
        el.appendChild(svg('circle', {'class': 'body', r: s.r}));
      }
      el.appendChild(svg('title', {}));
      box.appendChild(el);
    });
  }
  for (var k = 0; k < box.children.length; k++) {
    var el = box.children[k], s = model[el.getAttribute('data-station')];
    if (!s) continue;
    el.setAttribute('class', 'station' + (s.state === 'active' ? ' on' : s.state === 'slow' ? ' slow' : s.state === 'done' ? ' done' : ''));
    el.querySelector('title').textContent = stationWords(s);
  }
}
/* Station names in the italic serif and the return note, where layout() put them. With compressed lanes there is
   one Build and one Judge and no per-lane text at all. */
function drawLabels(line, g) {
  var box = $('line-labels'), labels = (g.labels || []).filter(function (l) {
    return !(line.compressed && / · lane \d/.test(l.text));
  });
  var key = JSON.stringify([labels, g.notes || []]);
  if (box._key === key) return;
  box._key = key;
  clear(box);
  labels.forEach(function (l) {
    var cls = l.kind === 'detail' ? 'st-detail' : l.kind === 'doing' ? 'st-detail doing' : 'st-name';
    var t = svg('text', {'class': cls, x: l.x, y: l.y, 'text-anchor': l.anchor, 'data-for': l['for']});
    t.style.fontSize = l.size + 'px';
    t.textContent = l.text;
    box.appendChild(t);
  });
  (g.notes || []).forEach(function (n) {
    var t = svg('text', {'class': 'st-note', x: n.x, y: n.y, 'text-anchor': 'middle'});
    t.style.fontSize = Math.max(13, n.size) + 'px';
    t.textContent = n.text;
    box.appendChild(t);
  });
}
/* The memory shelf under the line, where layout() put it (g.shelf), from the shelf model (line.memory). The box,
   its text and the arrows are rebuilt only when the geometry changes; which arrows flow follows every poll. A
   line with no shelf (a folder that is not a factory project) hides it. */
function shelfWords(m) {
  var n = m.count || 0;
  var words = 'The factory\'s memory: ' + (n === 0 ? 'no items remembered yet' : n === 1 ? '1 item remembered' : n + ' items remembered') + '.';
  if (m.newest) words += ' Newest: ' + m.newest.title + '.';
  if (m.last_read) words += ' Last read: ' + m.last_read + '.';
  return words + ' Opens the Memory view.';
}
function drawShelf(line, g) {
  var box = $('shelf'), s = g.shelf, m = line.memory;
  if (!s || !m) {
    box.setAttribute('display', 'none');
    box._key = '';
    clear(box);
    return;
  }
  box.removeAttribute('display');
  box.setAttribute('aria-label', shelfWords(m));
  var key = JSON.stringify(s);
  if (box._key !== key) {
    box._key = key;
    clear(box);
    (s.arrows || []).forEach(function (a) {
      box.appendChild(svg('path', {'class': 'mem-line', d: a.d, 'data-arrow': a.kind}));
      box.appendChild(svg('path', {'class': 'mem-head', d: a.head}));
    });
    var b = s.box;
    box.appendChild(svg('rect', {'class': 'mem-box', x: b.x, y: b.y, width: b.w, height: b.h, rx: b.rx}));
    /* three records on a pile, the top one green, as in the design's memory box */
    var pile = svg('g', {transform: 'translate(' + (b.x + 18) + ' ' + (b.y + 20) + ')'});
    pile.appendChild(svg('rect', {'class': 'mem-rec', x: 0, y: 22, width: 26, height: 8, rx: 2}));
    pile.appendChild(svg('rect', {'class': 'mem-rec', x: 3, y: 12, width: 26, height: 8, rx: 2}));
    pile.appendChild(svg('rect', {'class': 'mem-rec mem-top', x: 0, y: 2, width: 26, height: 8, rx: 2}));
    box.appendChild(pile);
    (s.labels || []).forEach(function (l) {
      var t = svg('text', {'class': l.kind === 'name' ? 'mem-name' : 'mem-text', x: l.x, y: l.y,
                           'text-anchor': l.anchor, 'data-part': l.kind});
      t.style.fontSize = Math.max(13, l.size) + 'px';
      t.textContent = l.text;
      box.appendChild(t);
    });
  }
  var live = m.active || {};
  box.querySelectorAll('path.mem-line').forEach(function (p) {
    p.setAttribute('class', 'mem-line' + (live[p.getAttribute('data-arrow')] ? ' active' : ''));
  });
}
$('shelf').addEventListener('click', function () { chooseView('memory'); });
$('shelf').addEventListener('keydown', function (ev) {
  if (ev.key !== 'Enter' && ev.key !== ' ' && ev.key !== 'Spacebar') return;
  ev.preventDefault();
  chooseView('memory');
});
function newToken(item, r) {
  var el = svg('g', {'class': 'tok', 'data-item': item});
  el.appendChild(svg('circle', {'class': 'halo', r: r + 6}));
  el.appendChild(svg('circle', {'class': 'flare', r: r + 2}));
  el.appendChild(svg('circle', {'class': 'body', r: r}));
  el.appendChild(svg('title', {}));
  el.addEventListener('animationend', function () { el.classList.remove('flash'); });
  return el;
}
function tokenWords(t) {
  var words = t.feature + ' ' + t.title + ': ' + t.step;
  if (t.attempt > 1) words += ', attempt ' + t.attempt;
  if (t.doing) words += '. ' + t.doing;
  return words;
}
/* Tokens are keyed by data-item and kept between draws, so one can glide to its new station. A token whose state
   changed since the last draw flashes once; one that left the model fades out, then goes. */
function drawTokens(line, g) {
  var box = $('items'), want = {}, at = {};
  (g.tokens || []).forEach(function (p) { at[p.item] = p; });
  (line.tokens || []).forEach(function (t) {
    var p = at[t.item];
    if (!p) return;
    want[t.item] = true;
    var el = findItem(t.item), fresh = !el;
    if (fresh) { el = newToken(t.item, p.r); box.appendChild(el); }
    var changed = !fresh && el._state !== undefined && el._state !== t.state;
    el._state = t.state;
    el.setAttribute('class', 'tok tok-' + t.state + (changed ? ' flash' : '') + (el._hl ? ' hl' : ''));
    el.querySelector('.body').setAttribute('r', p.r);
    el.querySelector('title').textContent = tokenWords(t);
    glide(el, p.x, p.y, fresh);
  });
  for (var k = box.children.length - 1; k >= 0; k--) {
    var it = box.children[k];
    if (want[it.getAttribute('data-item')]) continue;
    if (it.classList.contains('leaving')) continue;
    it.classList.add('leaving');
    later(reduceMotion ? 200 : 600, function (gone) {
      return function () { if (gone.classList.contains('leaving') && gone.parentNode) gone.parentNode.removeChild(gone); };
    }(it));
  }
  if (moving.length && !rafId) rafId = requestAnimationFrame(frame);
}
/* The table view: every row of snap.line.table_rows, grouped under a heading row (the focus run's features, the
   other runs on the line, running jobs, what waits for you). Rows are keyed by data-entry and kept between polls,
   so the table never jumps; a row's cells are rewritten only when what they say changed. */
var GROUPS = {run: 'This run', also: 'Also on the line', jobs: 'Running outside a run', you: 'Waiting for you'};
var STATE_WORDS = {active: 'being worked on', slow: 'slow or waiting', passed: 'passed', failed: 'failed', idle: 'not started'};
function groupRow(group) {
  var tr = mk('tr', 'grp'), td = mk('td', '', GROUPS[group] || group);
  tr.setAttribute('data-entry', 'grp:' + group);
  td.setAttribute('colspan', '7');
  tr.appendChild(td);
  return tr;
}
/* Work in full: a feature row's `f2 · Highlight the match` shows the id in small mono and the title as it is. */
function workCell(r) {
  var td = mk('td', 'work'), cut = r.group === 'run' ? String(r.work).indexOf(' · ') : -1;
  if (cut > 0) {
    td.appendChild(mk('b', '', r.work.slice(0, cut)));
    td.appendChild(document.createTextNode(r.work.slice(cut + 3)));
  } else {
    td.textContent = r.work;
  }
  return td;
}
function fillRow(tr, r) {
  var state = STATE_WORDS[r.state] ? r.state : 'idle';
  var key = JSON.stringify([r.work, r.step, r.who, r.doing, r.attempt, r.since, state]);
  if (tr._key === key) return;
  tr._key = key;
  tr.className = 'row-' + state;
  clear(tr);
  tr.appendChild(workCell(r));
  tr.appendChild(mk('td', 'step', r.step || ''));
  tr.appendChild(mk('td', 'who', r.who || ''));
  tr.appendChild(mk('td', 'doing', r.doing || ''));
  tr.appendChild(mk('td', 'n try', r.attempt === null || r.attempt === undefined ? '' : String(r.attempt)));
  var when = mk('td', 'n when'), t = mk('time');
  if (r.since !== null && r.since !== undefined) t.setAttribute('data-t', String(r.since));
  setTime(t, r.since);
  when.appendChild(t);
  tr.appendChild(when);
  var st = mk('td', 'state'), dot = mk('i', 'dot tok-' + state);
  dot.setAttribute('aria-hidden', 'true');
  st.appendChild(dot);
  st.appendChild(document.createTextNode(STATE_WORDS[state]));
  tr.appendChild(st);
}
function drawTable(line) {
  var list = $('line-list'), rows = line.table_rows || [], want = {}, order = [], last = null;
  rows.forEach(function (r) {
    if (r.group !== last) {
      last = r.group;
      var gid = 'grp:' + r.group, g = findEntry(gid) || groupRow(r.group);
      want[gid] = true;
      order.push(g);
    }
    var id = r.group + ':' + r.item, tr = findEntry(id);
    if (!tr) { tr = mk('tr'); tr.setAttribute('data-entry', id); }
    want[id] = true;
    fillRow(tr, r);
    order.push(tr);
  });
  order.forEach(function (tr, n) { if (list.children[n] !== tr) list.insertBefore(tr, list.children[n] || null); });
  for (var j = list.children.length - 1; j >= 0; j--) {
    if (!want[list.children[j].getAttribute('data-entry')]) list.removeChild(list.children[j]);
  }
  onLineCount = rows.length;
}
/* Called by the 1 s tick: each row's time in this step moves on from the last snapshot, with no fetch. */
function tableTick() {
  var times = $('line-list').querySelectorAll('time');
  for (var k = 0; k < times.length; k++) {
    var t = times[k].getAttribute('data-t');
    if (t !== null) times[k].textContent = relText(since(+t));
  }
}

/* Diagram or table. setView only shows one panel and marks its tab: nothing is redrawn or reordered, so switching
   leaves the headline, the legend and everything below exactly as they were. The choice is kept in localStorage,
   which may be blocked; then the switch still works for this visit. There are three tabs (diagram, table, memory);
   `table` is set afresh before each tab's lines and says whether the view chosen is not that tab's own (diagram)
   or is that tab's own (table, memory), so every line stays a plain toggle. */
var VIEWS = ['diagram', 'table', 'memory'];
function setView(which) {
  var table = which !== 'diagram';
  $('line-wrap').hidden = table;
  $('view-diagram').setAttribute('aria-selected', table ? 'false' : 'true');
  $('view-diagram').setAttribute('tabindex', table ? '-1' : '0');
  var table = which === 'table';
  $('now-table').hidden = !table;
  $('view-table').setAttribute('aria-selected', table ? 'true' : 'false');
  $('view-table').setAttribute('tabindex', table ? '0' : '-1');
  var table = which === 'memory';
  $('memory-view').hidden = !table;
  $('view-memory').setAttribute('aria-selected', table ? 'true' : 'false');
  $('view-memory').setAttribute('tabindex', table ? '0' : '-1');
}
function chooseView(which) {
  setView(which);
  try { localStorage.setItem('factory-view', which); } catch (e) {}
  if (which === 'memory') loadMemory();
}
function savedView() {
  try { return localStorage.getItem('factory-view') === 'table' ? 'table' : localStorage.getItem('factory-view') === 'memory' ? 'memory' : 'diagram'; } catch (e) { return 'diagram'; }
}
$('view-diagram').addEventListener('click', function () { chooseView('diagram'); });
$('view-table').addEventListener('click', function () { chooseView('table'); });
$('view-memory').addEventListener('click', function () { chooseView('memory'); });
/* Tabs by keyboard: the arrow keys move to the next or previous tab and wrap round, Home goes to the first and End
   to the last; the tab chosen takes the focus. */
function viewKey(ev) {
  var now = VIEWS.indexOf($('view-table').getAttribute('aria-selected') === 'true' ? 'table' :
                          $('view-memory').getAttribute('aria-selected') === 'true' ? 'memory' : 'diagram');
  var at = {ArrowRight: now + 1, ArrowLeft: now - 1 + VIEWS.length, Home: 0, End: VIEWS.length - 1}[ev.key];
  if (at === undefined) return;
  var to = VIEWS[at % VIEWS.length];
  chooseView(to);
  $('view-' + to).focus();
  ev.preventDefault();
}
$('views').addEventListener('keydown', viewKey);
/* The diagram is the default. A picture (?still) never depends on a saved choice: the diagram, or the table when
   ?w= asks for a phone width (the phone CSS also shows it, but only if Chrome's window really is that narrow). */
setView(still ? (stillWidth && +stillWidth[2] <= 640 ? 'table' : 'diagram') : savedView());
function drawDiagram(line) {
  if (!line || !line.geometry) return;
  var g = line.geometry, root = $('line');
  root.setAttribute('viewBox', '0 0 ' + g.width + ' ' + g.height);
  root.setAttribute('class', line.compressed ? 'compressed' : '');
  root.setAttribute('aria-label', 'The factory line from the backlog to main. ' + (line.lanes_text || '') +
                    (line.counts_text ? '. ' + line.counts_text : '') + '. The table view gives each feature\'s step.');
  $('lanes-note').textContent = line.lanes_text || '';
  $('line-counts').textContent = line.counts_text || '';
  drawShelf(line, g);
  drawTracks(g);
  drawStations(line, g);
  drawLabels(line, g);
  drawTokens(line, g);
  drawTable(line);
}

/* The first screen, filled from the snapshot's answers: snap.status, snap.now, snap.attention, snap.spend. */
var STATES = ['running', 'paused', 'stopped', 'idle'];
function drawStatus(st) {
  st = st || {state: 'idle', text: 'Idle'};
  var el = $('status'), state = STATES.indexOf(st.state) >= 0 ? st.state : 'idle';
  el.className = 'st-' + state;
  /* One sweep when the state differs from the previous poll; the class goes again on animationend. */
  if (el._state !== undefined && el._state !== state) flash(el);
  el._state = state;
  /* Only a changed sentence is written, so the polite region speaks when the answer changes, not every poll. */
  if (el._text === st.text) return;
  el._text = st.text;
  while (el.firstChild) el.removeChild(el.firstChild);
  statusParts(st.text).forEach(function (part, i) {
    el.appendChild(i === 1 ? mk('em', '', part) : document.createTextNode(part));
  });
}
/* The headline's middle clause is set in italic, as in the mock-up: `Running: round 7, <building 3 of 5>, 12
   minutes in`. A sentence with fewer than three clauses stays plain. */
function statusParts(text) {
  var parts = String(text).split(', ');
  if (parts.length < 3) return [String(text)];
  return [parts[0] + ', ', parts.slice(1, -1).join(', '), ', ' + parts[parts.length - 1]];
}
/* The caption's clock reads like `4m 12s`: hours and minutes past an hour, seconds below it. */
function clockText(s) {
  s = Math.max(0, Math.floor(s));
  var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  if (h) return h + 'h ' + m + 'm';
  /* ?still: whole minutes only, so two loads of the page a few seconds apart give the same picture. */
  if (still) return m ? m + 'm' : 'under a minute';
  if (m) return m + 'm ' + r + 's';
  return r + 's';
}
function drawNow(data) {
  var now = data.now, cap = $('caption'), empty = $('now-empty');
  cap.hidden = !now;
  empty.hidden = !!now;
  $('line-list').hidden = !onLineCount;
  if (!now) {
    /* One plain sentence from the line model for idle, paused, waiting and job-only states; the old words stay as
       the fallback for a snapshot without a line. */
    var busyJobs = runningJobs(data).length > 0, caption = data.line && data.line.caption;
    empty.textContent = caption ? caption
      : busyJobs ? 'No run on the line; the jobs below are running.' : 'Nothing on the line.';
    return;
  }
  $('now-title').textContent = now.title;
  $('now-id').textContent = now.id;
  $('now-role').textContent = now.role;
  $('now-sentence').textContent = now.sentence;
  var c = $('now-clock'), at = new Date(now.since * 1000);
  c.setAttribute('datetime', at.toISOString());
  c.title = 'since ' + at.toLocaleString();
  nowTick();
}
/* Called by the 1 s tick: the clock counts up from the last snapshot, with no fetch. */
function nowTick() {
  if (snap && snap.now && snap.now.since !== null) $('now-clock').textContent = clockText(since(snap.now.since));
}
function drawAttention(items) {
  var list = $('att-list');
  items = items || [];
  while (list.firstChild) list.removeChild(list.firstChild);
  items.forEach(function (x) {
    var li = mk('li', 'att-item att-' + x.kind);
    li.appendChild(mk('span', 'att-text', x.text));
    if (x.run) {
      var a = mk('a', '', 'see the run');
      a.setAttribute('href', reportUrl(x.run));
      a.setAttribute('data-for', x.run);
      li.appendChild(a);
    }
    list.appendChild(li);
  });
  list.hidden = !items.length;
  $('att-empty').hidden = items.length > 0;
}
/* Exam panel, from snap.exam: percent, caught of planted, a row per kind and the trend as small numbers. */
function drawExam(x) {
  var kinds = $('exam-kinds');
  while (kinds.firstChild) kinds.removeChild(kinds.firstChild);
  $('exam-empty').hidden = !!x;
  ['exam-pct', 'exam-caught', 'exam-trend'].forEach(function (id) { $(id).hidden = !x; });
  if (!x) return;
  $('exam-pct').textContent = x.percent + '%';
  $('exam-caught').textContent = 'caught ' + x.caught + ' of ' + x.planted;
  Object.keys(x.by_kind || {}).forEach(function (k) {
    kinds.appendChild(mk('li', '', k + ': ' + x.by_kind[k][0] + ' of ' + x.by_kind[k][1]));
  });
  $('exam-trend').textContent = 'trend ' + (x.trend || []).join(' ');
}
/* Jobs: design, jury and exam work started outside a run (snap.jobs, newest first). Running jobs are listed in Now
   under the line with their kind and progress in words; today's finished ones (done or stopped) follow them there,
   with their result, links and spend. A stopped job reads `stopped: <reason>` and never gets the running mark.
   Every piece of job text goes in through mk() (textContent); hrefs come from the server and must point under
   /design/. A list is rebuilt only when what it shows changes, so a focused link keeps its focus between polls. */
var JOB_HREF = /^\/design\/(decision|[a-z0-9-]+\/)$/;
function runningJobs(data) {
  return (data.jobs || []).filter(function (j) { return j.status === 'running'; });
}
function jobState(j) { return j.status === 'running' || j.status === 'done' ? j.status : 'stopped'; }
function jobWhat(j) {
  var state = jobState(j);
  if (state === 'running') return j.line || (j.kind + ': starting');
  if (state === 'stopped') return 'stopped: ' + (j.why || 'no reason given');
  return j.result_text || 'finished';
}
function jobRow(j) {
  var state = jobState(j), li = mk('li', 'job job-' + state);
  li.setAttribute('data-job', String(j.id));
  var head = mk('span', 'job-head');
  head.appendChild(mk('span', 'job-kind', String(j.kind)));
  head.appendChild(mk('span', 'job-title', String(j.title || j.id)));
  li.appendChild(head);
  li.appendChild(mk('span', 'job-side', money(j.spent) + (state === 'running' ? ' so far' : ' estimated')));
  li.appendChild(mk('span', 'job-what', jobWhat(j)));
  var links = (j.links || []).filter(function (l) { return l && JOB_HREF.test(String(l.href)); });
  if (links.length) {
    var box = mk('span', 'job-links');
    links.forEach(function (l) {
      var a = mk('a', '', String(l.text));
      a.setAttribute('href', String(l.href));
      box.appendChild(a);
    });
    li.appendChild(box);
  }
  return li;
}
function fillJobs(list, items) {
  var key = JSON.stringify(items.map(function (j) { return [j.id, j.status, j.kind, j.title, jobWhat(j), j.spent, j.links]; }));
  if (list._key !== key) {
    list._key = key;
    while (list.firstChild) list.removeChild(list.firstChild);
    items.forEach(function (j) { list.appendChild(jobRow(j)); });
  }
  list.hidden = !items.length;
}
function drawJobs(data) {
  var all = data.jobs || [], running = runningJobs(data);
  var finished = all.filter(function (j) { return j.status !== 'running' && j.today; });
  fillJobs($('job-run'), running);
  $('jobs-now').hidden = !running.length;
  fillJobs($('job-done'), finished);
  $('jobs').hidden = !finished.length;
}
/* The tokens beside the dollar figure: `1.2M tokens · 9.8M cached · 85k out`, then each role's total.
   Nothing shows until a token has been counted today. */
function drawSpendTokens(tk) {
  var line = $('spend-tokens'), roles = $('spend-roles'), t = tk && tk.total;
  var any = !!t && (tokenSum(t) > 0 || t.cached > 0);
  line.hidden = roles.hidden = !any;
  line.textContent = '';
  roles.textContent = '';
  if (!any) return;
  line.textContent = compactTokens(tokenSum(t)) + ' tokens · ' + compactTokens(t.cached) + ' cached · ' +
                     compactTokens(t.output) + ' out';
  (tk.by_role || []).forEach(function (r) {
    if (tokenSum(r) <= 0) return;                  // a role with no tokens today is noise, not signal
    var s = mk('span', 'spend-role');
    s.textContent = r.role + ' ' + compactTokens(tokenSum(r));
    roles.appendChild(s);
  });
}
/* The usage window: how much of the factory's share is used, when it resets and what is held back. */
function drawWindow(w) {
  w = w || {fraction: 0, over: false, label: '0% of the factory\'s share used'};
  var bar = $('spend'), pct = Math.round((w.fraction || 0) * 100);
  $('spend-fill').style.transform = 'scaleX(' + Math.min(1, Math.max(0, w.fraction || 0)) + ')';
  bar.classList.toggle('over', !!w.over);
  $('spend-col').classList.toggle('over', !!w.over);
  countTo($('spend-label'), w.label);
  $('spend-left').textContent = w.left || '';
  $('window-resets').textContent = w.resets || '';
  $('window-holding').textContent = w.holding_text || '';
  $('window-basis').textContent = w.basis || '';
  $('window-kept').textContent = w.kept || '';
  $('window-note').textContent = w.note || '';
  bar.setAttribute('aria-valuemin', 0);
  bar.setAttribute('aria-valuemax', 100);
  bar.setAttribute('aria-valuenow', pct);
  bar.setAttribute('aria-valuetext', w.label);
}
function drawSpend(sp, w) {
  sp = sp || {};
  drawWindow(w);
  drawSpendTokens(sp.tokens);
}

/* The feed: the snapshot's grouped sentences, newest first, keyed by their stable key; items that were not there
   on the previous poll slide in. A grouped item's text changes when its count grows (`(3 times)`). The relative
   time is aria-hidden so the polite region speaks new sentences, not a clock moving on. */
function drawFeed(feed) {
  var box = $('feed'), want = {};
  feed.forEach(function (e, i) {
    want[e.key] = true;
    var li = box.querySelector('[data-key="' + e.key + '"]');
    if (!li) {
      li = mk('li', 'feed-item enter');
      li.setAttribute('data-key', e.key);
      li.appendChild(mk('span', 'feed-text'));
      var meta = mk('span', 'feed-meta'), when = mk('time', 'feed-time');
      when.setAttribute('aria-hidden', 'true');
      meta.appendChild(when);
      var to = mk('a', 'feed-run', e.run);
      to.setAttribute('href', reportUrl(e.run));
      to.setAttribute('data-for', e.run);
      meta.appendChild(to);
      li.appendChild(meta);
      li.addEventListener('animationend', function () { li.classList.remove('enter'); });
    }
    var text = li.querySelector('.feed-text');
    if (text.textContent !== e.text) text.textContent = e.text;
    setTime(li.querySelector('.feed-time'), e.t);
    if (box.children[i] !== li) box.insertBefore(li, box.children[i] || null);
  });
  for (var k = box.children.length - 1; k >= 0; k--) {
    if (!want[box.children[k].getAttribute('data-key')]) box.removeChild(box.children[k]);
  }
  $('feed-empty').hidden = feed.length > 0;
}

/* Headline figures count to their new value. Every number in the text eases from what is shown now (zero on the
   first draw) and keeps its decimals, so "$1.20 of $5.00" counts as smoothly as "7". Reduced motion: instant. */
var COUNT_MS = 700;
function numbers(text) {
  var nums = [], dec = [];
  var shape = String(text).replace(/\d+(?:\.\d+)?/g, function (n) {
    nums.push(parseFloat(n));
    dec.push(n.indexOf('.') < 0 ? 0 : n.length - n.indexOf('.') - 1);
    return '\x01';
  });
  return {shape: shape, nums: nums, dec: dec};
}
function countTo(el, text) {
  text = String(text);
  if (el._goal === text) return;
  var to = numbers(text), from = el._goal === undefined ? null : numbers(el.textContent);
  if (!from) from = {shape: to.shape, nums: to.nums.map(function () { return 0; })};
  el._goal = text;
  if (reduceMotion || from.shape !== to.shape) { el.textContent = text; return; }
  var t0 = 0;
  jobs.push(function (now) {
    if (el._goal !== text) return false;
    if (!t0) t0 = now;
    var k = reduceMotion ? 1 : Math.min(1, (now - t0) / COUNT_MS), e = 1 - Math.pow(1 - k, 3), i = 0;
    el.textContent = k < 1 ? to.shape.replace(/\x01/g, function () {
      var v = from.nums[i] + (to.nums[i] - from.nums[i]) * e;
      return v.toFixed(to.dec[i++]);
    }) : text;
    return k < 1;
  });
  if (!rafId) rafId = requestAnimationFrame(frame);
}

/* FLIP for shipped rows, feature chips and feed entries: First (measure), Last (measure after the redraw),
   Invert (transform back to where it was), Play (transition the transform to none). Chips are measured
   inside their row, so a chip that only travels with its row does not move twice. */
function flipSpot(el) {
  var b = el.getBoundingClientRect();
  if (!el.classList.contains('chip')) return [b.left, b.top];
  var up = el.parentNode.getBoundingClientRect();
  return [b.left - up.left, b.top - up.top];
}
function flipFirst() {
  var els = document.querySelectorAll('.ship, .chip, .feed-item'), first = [];
  for (var k = 0; k < els.length; k++) first.push([els[k], flipSpot(els[k])]);
  first.forEach(function (f) { f[0].style.transition = 'none'; f[0].style.transform = ''; });
  return first;
}
function flipPlay(first) {
  var go = [];
  first.forEach(function (f) {
    var el = f[0];
    if (reduceMotion || !document.body.contains(el)) { el.style.transition = ''; return; }
    var now = flipSpot(el), dx = f[1][0] - now[0], dy = f[1][1] - now[1];
    if (Math.abs(dx) < 1 && Math.abs(dy) < 1) { el.style.transition = ''; return; }
    go.push([el, dx, dy]);
  });
  go.forEach(function (g) { g[0].style.transform = 'translate(' + g[1] + 'px,' + g[2] + 'px)'; });
  if (!go.length) return;
  requestAnimationFrame(function () {
    go.forEach(function (g) {
      g[0].style.transition = 'transform .6s cubic-bezier(.2,.7,.1,1)';
      g[0].style.transform = 'none';
    });
  });
}
document.addEventListener('transitionend', function (ev) {
  var el = ev.target;
  if (ev.propertyName !== 'transform' || !el.classList || !el.style.transform) return;
  if (el.style.transform === 'none') { el.style.transition = ''; el.style.transform = ''; }
});

/* A single flash for a changed status: restart the class, the stylesheet plays it once (or fades, reduced). */
function flash(el) {
  el.classList.remove('flash');
  void el.offsetWidth;
  el.classList.add('flash');
}
$('status').addEventListener('animationend', function () { $('status').classList.remove('flash'); });
$('ship-list').addEventListener('animationend', function (ev) {
  var el = ev.target;
  if (el.classList.contains('ship')) el.classList.remove('enter');
});

/* Hovering or focusing an attention link, a feed entry or a shipped row lifts that run's tokens on the line (their
   data-item is `RUNID:FID`). */
function lift(ev, on) {
  var t = ev.target.closest ? ev.target.closest('[data-run],[data-for]') : null;
  if (!t) return;
  var run = (t.getAttribute('data-run') || t.getAttribute('data-for')) + ':', toks = $('items').children;
  for (var k = 0; k < toks.length; k++) {
    var el = toks[k];
    if ((el.getAttribute('data-item') || '').indexOf(run) !== 0) continue;
    el._hl = on;
    if (on) el.classList.add('hl'); else el.classList.remove('hl');
  }
}
document.addEventListener('mouseover', function (ev) { lift(ev, true); });
document.addEventListener('mouseout', function (ev) { lift(ev, false); });
document.addEventListener('focusin', function (ev) { lift(ev, true); });
document.addEventListener('focusout', function (ev) { lift(ev, false); });

/* Keyboard: Escape inside a shipped row closes its open verdict and puts focus back on the chip that opened it. */
function closeVerdict(ev) {
  if (ev.key !== 'Escape' && ev.key !== 'Esc') return;
  var row = ev.target.closest ? ev.target.closest('.ship') : null;
  if (!row) return;
  var id = row.getAttribute('data-run');
  if (!openFeat[id]) return;
  var chip = row.querySelector('.chip.open');
  delete openFeat[id];
  var cur = findShip(id);
  if (cur) drawFeatures(row, cur);
  if (chip) chip.focus();
}
document.addEventListener('keydown', closeVerdict);

/* Reduced motion, read once and followed live: glides land, count-ups finish, FLIP and slides are skipped. */
function settle() {
  moving.forEach(function (el) { place(el, el._to[0], el._to[1]); });
  moving = [];
}

onMedia(motionQuery, function () { reduceMotion = motionQuery.matches; if (still) reduceMotion = true; if (reduceMotion) settle(); });

var booted = false;

/* The first successful draw stages the page in, once, in reading order: header, status line, now, needs-you
   with spend, then shipped/next/overall and the feed. */
function boot() {
  var root = document.documentElement;
  booted = true;
  root.classList.remove('pre');
  if (still) return;
  root.classList.add('boot');
  later(1600, function () { root.classList.remove('boot'); });
}

function draw(data) {
  var first = booted ? flipFirst() : [];
  snap = data;
  fetchedAt = Date.now();
  drawStatus(data.status);
  drawWindow(data.window);
  drawSpendTokens(data.spend.tokens);
  drawDiagram(data.line);
  drawNow(data);
  drawJobs(data);
  drawAttention(data.attention);
  drawExam(data.exam);
  drawShipped(data);
  drawNext(data.next_up);
  drawOverall(data.overall);
  drawFeed(data.feed_sentences || []);
  tick();
  flipPlay(first);
  if (!booted) boot();
  /* ?still drops the seconds (see stillClock), so scripts/screenshot.py's settle loop finds two equal pictures. */
  $('updated').textContent = 'updated ' + (still ? stillClock(new Date()) : clock(new Date()));
  $('conn').textContent = 'live';
  $('conn').classList.remove('lost');
  $('live-badge').classList.remove('lost');
  if (still) measureWidth();
}

/* Still mode only: write the page's width and how far anything sticks out past it on <html>, so a DOM dump
   (scripts/screenshot.py at 390px) can fail when the phone layout scrolls sideways. body is measured as well
   as the root because ?w= narrows the page inside a wider window. */
function measureWidth() {
  var root = document.documentElement, body = document.body;
  var over = Math.max(0, root.scrollWidth - root.clientWidth, body.scrollWidth - body.clientWidth);
  root.setAttribute('data-vw', String(body.clientWidth));
  root.setAttribute('data-overflow', String(over));
}

/* The Memory tab's list: fetched from /api/memory when the tab is shown and again on each poll while it is.
   One button per entry, keyed by data-run and filled in place, so a poll neither reorders what has not moved nor
   takes the focus from a button. Every word typed in the search box must appear in the title or the summary. */
var memEntries = [], memLoading = false, memOpen = '';
function getJSON(url) {
  return fetch(url, {cache: 'no-store'}).then(function (res) {
    if (!res.ok) { var err = new Error('http ' + res.status); err.status = res.status; throw err; }
    return res.json();
  });
}
function loadMemory() {
  if (memLoading) return;
  memLoading = true;
  getJSON('/api/memory').then(function (d) {
    drawMemory(d && Array.isArray(d.entries) ? d.entries : []);
  }, function () {}).then(function () { memLoading = false; });
}
if (stillFocus && stillFocus[2] === 'memory') { setView('memory'); loadMemory(); }
function memDuration(s) {
  s = Math.max(0, Math.floor(Number(s) || 0));
  var two = function (n) { return (n < 10 ? '0' : '') + n; };
  if (s < 60) return s + 's';
  if (s < 3600) return Math.floor(s / 60) + 'm' + two(s % 60) + 's';
  return Math.floor(s / 3600) + 'h' + two(Math.floor(s % 3600 / 60)) + 'm';
}
function memAgo(t) { return relText(snap ? since(t) : Date.now() / 1000 - t); }
function newMemItem(id) {
  var b = mk('button', 'mem-item');
  b.setAttribute('type', 'button');
  b.setAttribute('data-run', id);
  b.setAttribute('aria-expanded', 'false');
  b.appendChild(mk('span', 'mem-title'));
  b.appendChild(mk('span', 'mem-meta'));
  b.appendChild(mk('span', 'mem-sum'));
  b.addEventListener('click', function () { toggleMemory(b); });
  return b;
}
function fillMemItem(b, e) {
  b.querySelector('.mem-title').textContent = e.title || e.id;
  b.querySelector('.mem-meta').textContent = [e.outcome || '', memAgo(Number(e.ended) || 0),
                                              memDuration(e.duration_s), money(e.cost_usd)]
    .concat(e.tokens && tokenSum(e.tokens) > 0 ? [compactTokens(tokenSum(e.tokens)) + ' tokens'] : []).join(' · ');
  b.querySelector('.mem-sum').textContent = e.summary || '';
}
function drawMemory(entries) {
  memEntries = entries;
  var list = $('memory-list'), keep = {}, pos = 0;
  entries.forEach(function (e) {
    var b = list.querySelector('[data-run="' + e.id + '"]') || newMemItem(e.id);
    fillMemItem(b, e);
    if (list.children[pos] !== b) list.insertBefore(b, list.children[pos] || null);
    pos++;
    var d = memDetailOf(e.id);                     // an open entry's detail stays directly under its item
    if (d) {
      if (list.children[pos] !== d) list.insertBefore(d, list.children[pos] || null);
      pos++;
    }
    keep[e.id] = true;
  });
  var kids = list.children;
  for (var k = kids.length - 1; k >= 0; k--) {
    var id = kids[k].getAttribute('data-run') || kids[k].getAttribute('data-for');
    if (!keep[id]) {
      if (id === memOpen) memOpen = '';
      list.removeChild(kids[k]);
    }
  }
  filterMemory();
}
function filterMemory() {
  var words = String($('memory-search').value || '').toLowerCase().split(/\s+/).filter(Boolean);
  var byId = {}, shown = 0, kids = $('memory-list').children;
  memEntries.forEach(function (e) { byId[e.id] = ((e.title || '') + ' ' + (e.summary || '')).toLowerCase(); });
  for (var k = 0; k < kids.length; k++) {
    var own = kids[k].getAttribute('data-run');   // an open detail is shown or hidden with its item
    var text = byId[own || kids[k].getAttribute('data-for')] || '';
    var match = words.every(function (w) { return text.indexOf(w) >= 0; });
    kids[k].hidden = !match;
    if (match && own) shown++;
  }
  var empty = $('memory-empty');
  if (!memEntries.length) {
    empty.textContent = 'No memory yet. The factory writes an entry here when a run ends. ' +
                        'For runs that ended before, run: weld memory --rebuild';
  } else if (!shown) {
    empty.textContent = 'Nothing in the memory matches “' + $('memory-search').value.trim() +
                        '”. Every word must appear in a title or a summary.';
  }
  empty.hidden = shown > 0;
}
$('memory-search').addEventListener('input', filterMemory);

/* Opening an entry: selecting an item expands a .mem-detail directly under it (one open at a time; selecting it
   again closes it). The detail is read from /api/memory/<id>: the decisions, each feature with every verdict and
   the evidence for each criterion, what was sent back and the files changed. Two buttons follow: "Full timeline"
   lists the run's log from /api/runs/<id>/events and "The change" shows the merge commit's diff from
   /api/runs/<id>/diff in a <pre>. So the exact change is three clicks from the Memory tab: tab, item, The change.
   Every piece of text is set through textContent. */
function memDetailOf(id) { return $('memory-list').querySelector('[data-for="' + id + '"]'); }
function closeMemory() {
  var list = $('memory-list'), d = memOpen ? memDetailOf(memOpen) : null;
  if (d) list.removeChild(d);
  list.querySelectorAll('[aria-expanded="true"]').forEach(function (b) { b.setAttribute('aria-expanded', 'false'); });
  memOpen = '';
}
function toggleMemory(b) {
  var id = b.getAttribute('data-run'), was = memOpen === id, list = $('memory-list');
  closeMemory();
  if (was) return;
  var d = mk('div', 'mem-detail'), kids = list.children, next = null;
  d.setAttribute('data-for', id);
  d.setAttribute('id', 'mem-detail-' + id);
  d.setAttribute('role', 'region');
  d.setAttribute('aria-label', 'What the run did');
  d.appendChild(mk('p', '', 'Reading the entry.'));
  for (var k = 0; k < kids.length - 1; k++) if (kids[k] === b) next = kids[k + 1];
  list.insertBefore(d, next);
  b.setAttribute('aria-expanded', 'true');
  b.setAttribute('aria-controls', d.getAttribute('id'));
  memOpen = id;
  getJSON('/api/memory/' + id).then(function (e) {
    if (memDetailOf(id) === d) fillMemDetail(d, e || {});
  }, function () {
    if (memDetailOf(id) === d) memSay(d, 'This entry could not be read just now.');
  });
}
function memList(d, heading, items, none, cls) {
  d.appendChild(mk('h4', '', heading));
  if (!items.length) { d.appendChild(mk('p', '', none)); return; }
  var ul = mk('ul');
  items.forEach(function (text) { ul.appendChild(mk('li', cls || '', text)); });
  d.appendChild(ul);
}
function memIssues(issues) {
  return issues && issues.length ? ' Issues: ' + issues.join('; ') + '.' : '';
}
function fillMemDetail(d, e) {
  d.textContent = '';
  var id = e.id || d.getAttribute('data-for');
  memList(d, 'Decisions', e.decisions || [], 'The plan stated no decisions.');
  d.appendChild(mk('h4', '', 'Features and verdicts'));
  var feats = e.features || [];
  if (!feats.length) d.appendChild(mk('p', '', 'The run had no features yet.'));
  feats.forEach(function (f) {
    var n = Number(f.attempts) || 0;
    d.appendChild(mk('p', 'mem-feat', f.id + ' ' + (f.title || '') + ': ' + (f.status || 'pending') + ', ' +
                                      n + (n === 1 ? ' attempt' : ' attempts')));
    (f.verdicts || []).forEach(function (v, i) {
      var head = 'Attempt ' + (i + 1) + ': ' + (v.pass ? 'passed' : 'sent back') + ', score ' + v.score + '/10.';
      d.appendChild(mk('p', '', head + (v.summary ? ' ' + v.summary : '') + memIssues(v.issues)));
      if (!(v.criteria || []).length) return;
      var ul = mk('ul');
      v.criteria.forEach(function (c) {
        ul.appendChild(mk('li', '', (c.met ? 'Met: ' : 'Not met: ') + c.criterion + '. Evidence: ' +
                                    (c.evidence || 'none given')));
      });
      d.appendChild(ul);
    });
  });
  memList(d, 'Sent back', (e.sent_back || []).map(function (s) {
    return s.feature + ', attempt ' + s.attempt + ': ' + (s.summary || 'sent back') + memIssues(s.issues);
  }), 'Nothing was sent back.');
  memList(d, 'Files changed', e.files || [], 'No files changed.', 'mem-file');
  var acts = mk('div', 'mem-actions'), more = mk('div', 'mem-more');
  var tl = mk('button', 'mem-act', 'Full timeline'), ch = mk('button', 'mem-act', 'The change');
  tl.setAttribute('type', 'button');
  ch.setAttribute('type', 'button');
  tl.addEventListener('click', function () { memTimeline(id, more); });
  ch.addEventListener('click', function () { memChange(id, more); });
  acts.appendChild(tl);
  acts.appendChild(ch);
  d.appendChild(acts);
  d.appendChild(more);
}
function memSay(more, text) { more.textContent = ''; more.appendChild(mk('p', '', text)); }
function memTimeline(id, more) {
  memSay(more, 'Reading the timeline.');
  getJSON('/api/runs/' + id + '/events').then(function (r) {
    var events = r && Array.isArray(r.events) ? r.events : [];
    more.textContent = '';
    more.appendChild(mk('h4', '', 'Full timeline'));
    if (!events.length) return memSay(more, 'The run logged nothing.');
    var ol = mk('ol', 'mem-events');
    events.forEach(function (ev) {
      var li = mk('li');
      li.appendChild(mk('span', 'mem-time', clock(new Date((Number(ev.t) || 0) * 1000))));
      li.appendChild(document.createTextNode(ev.text || ev.event || ''));
      ol.appendChild(li);
    });
    more.appendChild(ol);
  }, function () { memSay(more, 'The timeline could not be read: this run has no log in this project.'); });
}
function memChange(id, more) {
  memSay(more, 'Reading the change.');
  getJSON('/api/runs/' + id + '/diff').then(function (r) {
    more.textContent = '';
    more.appendChild(mk('h4', '', 'The change'));
    var text = (r.stat || '') + '\n\n' + (r.patch || '');
    if (r.cut) text += '\n\nThe change is longer than this; the rest is cut here. git show ' + r.sha + ' has all of it.';
    more.appendChild(mk('pre', 'mem-diff', text));
  }, function (err) {
    memSay(more, err && err.status === 404
      ? 'The change is not in this repository\'s history: the run was not merged here, or its commit is gone.'
      : 'The change could not be read just now.');
  });
}

var poll;
var version = null, reloading = false;
setInterval(poll = function () {
  if (busy) return;
  busy = true;
  if (!$('memory-view').hidden) loadMemory();
  fetch('/api/runs', {cache: 'no-store'}).then(function (res) {
    if (!res.ok) throw new Error('http ' + res.status);
    var v = res.headers && res.headers.get ? res.headers.get('X-Factory-Version') : null;
    if (v && version === null) version = v;
    if (v && v !== version && !reloading) { reloading = true; location.reload(); }
    return res.json();
  }).then(function (data) {
    draw(data);
  }).catch(function () {
    $('conn').textContent = 'connection lost';
    $('conn').classList.add('lost');
    $('live-badge').classList.add('lost');
  }).then(function () { busy = false; });
}, 2000);
poll();
setInterval(function () { tick(); }, 1000);
</script></body></html>
"""


def _code_version() -> str:
    """A short fingerprint of the factory's own source, so a page can tell when the code behind it changed."""
    digest = hashlib.sha1()
    for path in sorted(Path(__file__).parent.glob("*.py"), key=lambda p: p.name):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


VERSION = _code_version()
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
HTML = "text/html; charset=utf-8"
TEXT = "text/plain; charset=utf-8"
SHOTS_DIR = re.compile(r"^([A-Za-z0-9_-]+)-attempt([0-9]+)-shots$")
SHOT_FILE = re.compile(r"^[A-Za-z0-9_-]+\.png$")
SHA = re.compile(r"^[0-9a-f]{7,64}$")          # a commit id as git writes it; nothing else reaches git
DIFF_LIMIT = 200000                            # characters of a run's patch the dashboard is given at most


def _natural(text: str) -> list:
    """f2 before f10: compare digit runs as numbers."""
    return [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.split(r"([0-9]+)", text)]


def screenshots_html(run_dir: Path, run_id: str) -> str:
    """The run page's Screenshots section, or "" when no attempt took any; it only reads."""
    groups = []
    for d in (run_dir.iterdir() if run_dir.is_dir() else ()):
        m = SHOTS_DIR.match(d.name)
        if not m or not d.is_dir():
            continue
        pngs = sorted(p.name for p in d.iterdir() if SHOT_FILE.match(p.name) and p.is_file())
        if pngs:
            groups.append(((_natural(m.group(1)), int(m.group(2))), m.group(1), int(m.group(2)), d.name, pngs))
    if not groups:
        return ""
    out = ["<section><h2>Screenshots</h2>"]
    for _, fid, n, dname, pngs in sorted(groups, key=lambda g: g[0]):
        out.append(f"<h3>{html.escape(fid)}, attempt {n}</h3>")
        for name in pngs:
            src = f"/runs/{run_id}/shots/{dname}/{name}"
            out.append('<figure><img src="' + html.escape(src) + '" alt="'
                       + html.escape(f"{fid} attempt {n}: {name[:-4]}") + '" loading="lazy" style="max-width:100%">'
                       + "<figcaption>" + html.escape(name) + "</figcaption></figure>")
    out.append("</section>")
    return "".join(out)


def run_diff(root: Path, run_id: str) -> dict | None:
    """`{sha, stat, patch, cut}` for the merge commit a run's memory entry records, from `git diff <sha>^1 <sha>`
    in the project; None when there is no entry, no merge sha or git cannot say. The patch is cut at
    DIFF_LIMIT characters, with `cut` true when it was. Git is only asked to read."""
    entry = memory.load(root, run_id)
    sha = str((entry or {}).get("merge_sha") or "")
    if not SHA.match(sha):
        return None
    try:
        out = []
        for extra in (["--stat"], []):
            proc = subprocess.run(["git", "diff", *extra, f"{sha}^1", sha], cwd=root, capture_output=True,
                                  text=True, errors="replace", timeout=30)
            if proc.returncode != 0:
                return None
            out.append(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        return None
    stat, patch = out
    return {"sha": sha, "stat": stat.rstrip("\n"), "patch": patch[:DIFF_LIMIT], "cut": len(patch) > DIFF_LIMIT}


class Handler(BaseHTTPRequestHandler):
    """GET and HEAD only: nothing a request does can write to the project."""
    root: Path = Path(".")

    def log_message(self, format, *args):  # noqa: A002 - keep the server quiet
        pass

    def _send(self, status: int, body: str | bytes, ctype: str, head: bool, extra: dict | None = None) -> None:
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def _serve(self, head: bool) -> None:
        path = self.path.split("?", 1)[0]
        try:
            if path == "/":
                return self._send(200, PAGE, HTML, head)
            if path == "/api/runs":
                body = json.dumps(snapshot(self.root))
                return self._send(200, body, "application/json; charset=utf-8", head,
                                  {"Cache-Control": "no-store", "X-Factory-Version": VERSION})
            found_json = self._memory_json(path)
            if found_json is not None:
                return self._send(200, json.dumps(found_json), "application/json; charset=utf-8", head,
                                  {"Cache-Control": "no-store"})
            m = re.fullmatch(r"/runs/([^/]*)/report", path)
            if m and RUN_ID.match(m.group(1)):
                run_id = m.group(1)
                if (state_dir(self.root) / "runs" / run_id / "state.json").is_file():
                    store = Store(self.root, create=False)
                    state = store.load(run_id)
                    body = ('<!doctype html><meta charset="utf-8"><title>' + html.escape(run_id)
                            + '</title><a href="/">all runs</a><pre>' + html.escape(report(store, state)) + "</pre>"
                            + screenshots_html(store.dir(run_id), run_id))
                    return self._send(200, body, HTML, head)
            m = re.fullmatch(r"/runs/([^/]*)/shots/([^/]*)/([^/]*)", path)
            if m and RUN_ID.match(m.group(1)) and SHOTS_DIR.match(m.group(2)) and SHOT_FILE.match(m.group(3)):
                png = state_dir(self.root) / "runs" / m.group(1) / m.group(2) / m.group(3)
                if png.is_file():
                    return self._send(200, png.read_bytes(), "image/png", head)
            found = self._design_file(path)
            if found is not None:
                return self._send(200, found[0].read_bytes(), found[1], head)
            self._send(404, "not found\n", TEXT, head)
        except Exception:  # noqa: BLE001 - one bad request must not take the server down
            self._send(500, "internal error\n", TEXT, head)

    def _memory_json(self, path: str) -> dict | None:
        """The memory's read-only JSON endpoints, or None (a 404) for any other path, a malformed id or nothing
        to show: `/api/memory` (the index, newest first), `/api/memory/<id>` (one entry), `/api/runs/<id>/events`
        (a run's log in plain words) and `/api/runs/<id>/diff` (the change its merge commit made)."""
        if path == "/api/memory":
            return {"entries": memory_entries(self.root)}
        m = re.fullmatch(r"/api/memory/([^/]*)", path)
        if m:
            return memory.load(self.root, m.group(1)) if RUN_ID.match(m.group(1)) else None
        m = re.fullmatch(r"/api/runs/([^/]*)/(events|diff)", path)
        if not (m and RUN_ID.match(m.group(1))):
            return None
        run_id, what = m.groups()
        if what == "diff":
            return run_diff(self.root, run_id)
        if not (state_dir(self.root) / "runs" / run_id / "events.jsonl").is_file():
            return None
        events = Store(self.root, create=False).events(run_id)
        return {"events": [{"t": e.get("t"), "event": e.get("event"), "text": event_text(e)}
                           for e in events if isinstance(e, dict)]}

    def _design_file(self, path: str) -> tuple[Path, str] | None:
        """`weld design`'s output, read-only: `/design/<name>/` is the concept's index.html, `/design/<name>/shots/
        <file>.png` one of its pictures and `/design/decision` the jury's decision.md. `<name>` is [a-z0-9-] only (no
        dots, no slashes) and the file must really be inside docs/design/concepts (symlinks resolved); anything else
        is None, a 404."""
        design = self.root / DESIGN_DIR
        concepts = base = design / "concepts"
        m = re.fullmatch(r"/design/([^/]+)/", path)
        if path == "/design/decision":
            target, ctype, base = design / "decision.md", TEXT, design
        elif m and CONCEPT_NAME.match(m.group(1)):
            target, ctype = concepts / m.group(1) / "index.html", HTML
        else:
            m = re.fullmatch(r"/design/([^/]+)/shots/([^/]+)", path)
            if not (m and CONCEPT_NAME.match(m.group(1)) and SHOT_FILE.match(m.group(2))):
                return None
            target, ctype = concepts / m.group(1) / "shots" / m.group(2), "image/png"
        try:
            inside = target.resolve().is_relative_to(base.resolve())
        except OSError:
            return None
        return (target, ctype) if inside and target.is_file() else None

    def do_GET(self) -> None:
        self._serve(False)

    def do_HEAD(self) -> None:
        self._serve(True)

    def _refuse(self) -> None:
        self._send(405, "method not allowed\n", TEXT, False, {"Allow": "GET, HEAD"})

    do_POST = do_PUT = do_DELETE = do_PATCH = _refuse


def make_server(root: Path, port: int) -> ThreadingHTTPServer:
    """Bind to loopback only; there is deliberately no host parameter."""
    handler = type("BoundHandler", (Handler,), {"root": Path(root)})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)
