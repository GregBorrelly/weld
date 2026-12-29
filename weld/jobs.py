"""Jobs: work started outside a run (`weld design`, `weld jury`, `weld exam`, `weld memory --rebuild`),
with an event log like a run's.

Each job keeps an append-only log at `<project>/.weld/jobs/<job-id>/events.jsonl`, one JSON object per line
with `t`, `job`, `event` and the event's data. The events:

- `job.start` {kind, title, pid, total?}: the first line; `pid` lets a reader tell a live job from a dead one.
- `job.progress` {step, n, of, label?}: e.g. designer 2 of 3, living-diagram.
- `agent.start` {role}, `agent.activity` {role, what}, `agent.done` {role, ok, cost_usd, turns, error}: one worker
  session, with the same names and fields a run uses, so `Store.spent_today()` counts its cost.
- `job.done` {result, cost_usd?}: the closing event when the command finished (even with failures).
- `job.stopped` {why}: the closing event when the command was interrupted or raised.

A job with no closing event whose process is gone is shown as stopped, never as running.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .state import state_dir, Store, format_duration

KINDS = ("design", "jury", "exam", "memory")
CLOSING = ("job.done", "job.stopped")
DIED = "the process ended without finishing"
NO_DONE = "ended without a done event"


def jobs_dir(root: Path) -> Path:
    return state_dir(Path(root)) / "jobs"


class Job:
    """One job's log. Writing creates the job's folder; reading never needs this class."""

    def __init__(self, root: Path, job_id: str, kind: str):
        self.id = job_id
        self.kind = kind
        self.dir = jobs_dir(root) / job_id
        self.closed = False
        self._lock = threading.RLock()       # a job may log from more than one thread

    @property
    def path(self) -> Path:
        return self.dir / "events.jsonl"

    def log(self, event: str, **data: Any) -> None:
        line = json.dumps({"t": time.time(), "job": self.id, "event": event, **data})
        with self._lock, self.path.open("a") as f:
            f.write(line + "\n")

    def events(self) -> list[dict]:
        return Store._events_at(self.path)

    def progress(self, step: str, n: int, of: int, label: str = "") -> None:
        data: dict[str, Any] = {"step": step, "n": n, "of": of}
        if label:
            data["label"] = label
        self.log("job.progress", **data)

    def done(self, result: dict, cost_usd: float | None = None) -> None:
        """Close the job: it finished. `cost_usd` overrides the cost shown (an exam's sessions are logged elsewhere)."""
        data: dict[str, Any] = {"result": result}
        if cost_usd is not None:
            data["cost_usd"] = cost_usd
        self.log("job.done", **data)
        self.closed = True

    def stopped(self, why: str) -> None:
        self.log("job.stopped", why=why or "stopped")
        self.closed = True


def new_id() -> str:
    """The run id format: `%Y%m%d-%H%M%S-xxxx`."""
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def start_job(root: Path, kind: str, title: str, total: int | None = None) -> Job:
    """Create a job's folder and log its `job.start`."""
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}; use one of {', '.join(KINDS)}")
    base = state_dir(Path(root))
    base.mkdir(parents=True, exist_ok=True)
    ignore = base / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n")              # the factory's own files are never part of the project's history
    while True:
        job = Job(root, new_id(), kind)
        try:
            job.dir.mkdir(parents=True)
            break
        except FileExistsError:              # two jobs started in the same second with the same suffix
            continue
    data: dict[str, Any] = {"kind": kind, "title": title, "pid": os.getpid()}
    if total is not None:
        data["total"] = total
    job.log("job.start", **data)
    return job


@contextmanager
def job_context(root: Path, kind: str, title: str, total: int | None = None) -> Iterator[Job]:
    """A job that always gets a closing event: `job.stopped` with the reason if the body raises (the exception is
    re-raised), and `job.stopped` "ended without a done event" if the body returns without calling `done`."""
    job = start_job(root, kind, title, total)
    try:
        yield job
    except BaseException as e:               # KeyboardInterrupt, BudgetExceeded, Pause and any other failure
        if not job.closed:
            text = str(e).strip()
            job.stopped(f"{type(e).__name__}: {text}" if text else type(e).__name__)
        raise
    if not job.closed:
        job.stopped(NO_DONE)


def run_session(job: Job, worker, cwd: Path, prompt: str, *, role: str, **worker_kwargs):
    """One worker session logged to the job: agent.start, agent.activity for each step, agent.done with its cost."""
    job.log("agent.start", role=role, cwd=str(cwd))

    def on_activity(what: str) -> None:
        job.log("agent.activity", role=role, what=what)

    try:
        r = worker.run(cwd, prompt, on_activity=on_activity, **worker_kwargs)
    except BaseException as e:
        job.log("agent.done", role=role, ok=False, cost_usd=0.0, turns=0, error=(str(e) or type(e).__name__)[:500],
                input_tokens=0, cached_tokens=0, output_tokens=0)
        raise
    job.log("agent.done", role=role, ok=r.ok, cost_usd=r.cost_usd, turns=r.turns, error=(r.error or "")[:500],
            input_tokens=r.input_tokens, cached_tokens=r.cached_tokens, output_tokens=r.output_tokens)
    return r


# ---- reading (never writes) ----

def job_logs(root: Path) -> list[list[dict]]:
    """Every job's events, oldest job first. Read-only: a project without `.weld/jobs` has no jobs."""
    d = jobs_dir(root)
    if not d.is_dir():
        return []
    out = []
    for sub in sorted(d.iterdir()):
        if sub.is_dir():
            events = Store._events_at(sub / "events.jsonl")
            if events:
                out.append(events)
    return out


def list_jobs(root: Path, now: float | None = None, alive: Callable[[Any], bool] | None = None) -> list[dict]:
    """`job_view` of every job, newest first. Read-only: creates nothing under `.weld/`."""
    now = time.time() if now is None else now
    return [job_view(e, now, alive) for e in reversed(job_logs(root))]


RECENT_DAYS = 7


def recent_jobs(root: Path, now: float | None = None, alive: Callable[[Any], bool] | None = None,
                days: int = RECENT_DAYS) -> list[dict]:
    """The jobs worth showing, newest first: those started in the last `days` days plus any still running, so old
    history does not flood `weld status` or the dashboard. Read-only."""
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    return [v for v in list_jobs(root, now, alive) if v["status"] == "running" or float(v["started"] or 0) >= cutoff]


def status_line(view: dict, now: float | None = None) -> str:
    """`job <id>  <kind>  <status>  <duration>  $<cost>  -- <result or reason>` for `weld status`."""
    now = time.time() if now is None else now
    end = view.get("ended") or now
    line = (f"job {view['id']}  {view['kind']:6} {view['status']:8} "
            f"{format_duration(max(0.0, float(end) - float(view['started'] or end))):>7}  ${view['cost_usd']:6.2f}")
    if view.get("title"):
        line += f"  {str(view['title'])[:70]}"
    if view["status"] == "done" and view.get("result_text"):
        line += f"  -- {view['result_text']}"
    elif view["status"] == "stopped":
        line += f"  -- stopped: {view.get('why') or 'no reason given'}"
    return line


def job_cost(events: list[dict]) -> float:
    """The sum of the job's agent.done costs, or the cost its `job.done` states (an exam's)."""
    for e in events:
        if e.get("event") == "job.done" and e.get("cost_usd") is not None:
            return float(e.get("cost_usd") or 0)
    return sum(float(e.get("cost_usd") or 0) for e in events if e.get("event") == "agent.done")


def minutes_in(seconds: float) -> str:
    m = int(max(0.0, seconds) // 60)
    if m < 1:
        return "under a minute in"
    return "1 minute in" if m == 1 else f"{m} minutes in"


def progress_line(kind: str, events: list[dict], now: float, started: float) -> str:
    """`design: designer 2 of 3, living-diagram, 4 minutes in`, or `<kind>: starting, …` before any progress."""
    last = next((e for e in reversed(events) if e.get("event") == "job.progress"), None)
    parts = [f"{kind}: starting" if last is None else f"{kind}: {last.get('step', 'step')} {last.get('n')} of {last.get('of')}"]
    if last is not None and last.get("label"):
        parts.append(str(last["label"]))
    parts.append(minutes_in(now - started))
    return ", ".join(parts)


def result_text(kind: str, result: dict) -> str:
    """What a finished job produced, in plain words."""
    result = result or {}
    if kind == "design":
        concepts = result.get("concepts") or []
        made = sum(1 for c in concepts if c.get("ok", True))
        n = f"{made} concept{'' if made == 1 else 's'}"
        winner = result.get("winner")
        return f"{n}; jury picked {winner}" if winner else f"{n}; no decision"
    if kind == "jury":
        path = result.get("path")
        if not result.get("winner") or not path:
            return "undecided"
        votes = result.get("votes")
        sessions = result.get("sessions")
        tally = f" ({votes} of {sessions} judges)" if votes is not None and sessions else ""
        return f"picked {Path(str(path)).name}{tally}"
    if kind == "exam":
        x, y = (result.get("caught") or [0, 0])[:2]
        a, b = (result.get("wrongly_failed") or [0, 0])[:2]
        text = f"caught {x} of {y} defects; {a} of {b} good features wrongly failed"
        if result.get("status") and result.get("status") != "done":
            text += f" (exam {result['status']})"
        return text
    if kind == "memory":
        return f"{int(result.get('written') or 0)} written, {int(result.get('kept') or 0)} kept"
    return ""


def job_view(events: list[dict], now: float | None = None, alive: Callable[[Any], bool] | None = None) -> dict:
    """What a reader shows of one job: its status, progress line while running, result when done, and cost."""
    if alive is None:
        from .loop import pid_alive as alive          # late: loop imports the run machinery
    now = time.time() if now is None else now
    start = next((e for e in events if e.get("event") == "job.start"), events[0] if events else {})
    kind = start.get("kind", "job")
    started = float(start.get("t") or now)
    closing = next((e for e in reversed(events) if e.get("event") in CLOSING), None)
    view: dict[str, Any] = {"id": start.get("job") or next((e.get("job") for e in events if e.get("job")), ""),
                            "kind": kind, "title": start.get("title", ""), "status": "running",
                            "started": started, "ended": None, "line": "", "result": None, "result_text": "",
                            "cost_usd": job_cost(events), "why": ""}
    if closing is not None and closing["event"] == "job.done":
        view.update(status="done", ended=closing.get("t"), result=closing.get("result") or {})
        view["result_text"] = result_text(kind, view["result"])
    elif closing is not None:
        view.update(status="stopped", ended=closing.get("t"), why=closing.get("why") or "stopped")
    elif not alive(start.get("pid")):
        view.update(status="stopped", ended=events[-1].get("t") if events else None, why=DIED)
    else:
        view["line"] = progress_line(kind, events, now, started)
    return view
