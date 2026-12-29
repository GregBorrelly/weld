"""Durable state for a run: an append-only event log and a checkpoint that can be resumed.

Everything the factory does is written down before and after it happens, so a run can be stopped
at any point (a budget limit, a crash, a gate waiting for a person) and picked up again, and so
every decision can be audited afterwards. State lives under `<project>/.weld/runs/<run-id>/`.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

WELD_DIR = ".weld"
DELIVERED = ("merged", "pr-opened")   # a run whose work reached its destination: main, or a pull request
LEGACY_DIR = ".factory"         # what the state folder was called before the product was named Weld


def state_dir(root) -> Path:
    """Where a project's state lives: `.weld`, or the `.factory` a project from before the rename already has.

    A project keeps the folder it has: its run history, its worktrees (which git knows by path) and a loop that may
    be running all stay where they are. Only a project with neither gets the new name."""
    root = Path(root)
    legacy = root / LEGACY_DIR
    return legacy if legacy.is_dir() and not (root / WELD_DIR).is_dir() else root / WELD_DIR


def safe_feature_id(raw: str) -> str:
    """A feature id fit for a file or branch name: [A-Za-z0-9_.-] only, no leading . or -, never empty, . or .."""
    s = re.sub(r"[^A-Za-z0-9_.-]", "-", str(raw)).lstrip(".-")
    return s if s.strip(".") else "feature"   # empty, "." and ".." (and "...") become "feature"


def format_duration(seconds: float) -> str:
    """A length of time short enough to sit in a status column: 59s, 1m05s, 1h02m."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


@dataclass
class Feature:
    id: str
    title: str
    acceptance: list[str]
    status: str = "pending"        # pending | building | evaluating | passed | failed | skipped
    attempts: int = 0
    verdicts: list[dict] = field(default_factory=list)
    base: str = ""                 # the commit the attempt in progress started from; "" between attempts
    visual: bool = False           # changes what a person sees: the evaluator scores the design rubric, the factory enforces it
    after: list[str] | None = None # ids this feature builds on; None means every earlier feature (built in order, never in parallel)
    worktree: str = ""             # its own worktree while it is built in parallel with others; "" otherwise
    spec: str = ""                 # the part of the spec this feature needs, written by the planner; "" means the whole spec is given


@dataclass
class RunState:
    id: str
    project: str
    brief: str
    created: float
    phase: str = "planning"        # planning | awaiting-spec | building | awaiting-merge | merged | stopped | failed
    branch: str = ""
    worktree: str = ""
    spec: str = ""
    features: list[Feature] = field(default_factory=list)
    scenarios_digest: str = ""
    cost_usd: float = 0.0
    turns: int = 0
    note: str = ""
    resolving: str = ""            # the run branch's head before a conflict resolver started; "" when no resolution waits to be judged
    spec_summary: str = ""         # one paragraph on the whole spec, given with a feature's own part of it; "" when the plan has none
    reductions: dict = field(default_factory=dict)   # {map, slices, trust}: fixed when the run starts; empty for older runs

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)

    @classmethod
    def from_json(cls, text: str) -> "RunState":
        d = json.loads(text)
        d["features"] = [Feature(**f) for f in d.get("features", [])]
        return cls(**d)

    def next_feature(self) -> Feature | None:
        for f in self.features:
            if f.status in ("pending", "building", "evaluating"):
                return f
        return None

    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for f in self.features:
            out[f.status] = out.get(f.status, 0) + 1
        return out


class Store:
    """Where a project's runs are kept."""

    def __init__(self, project_root: Path, create: bool = True, runs_dir: Path | None = None):
        self._lock = threading.RLock()            # parallel builders write the same checkpoint and log
        self.root = state_dir(project_root)
        self.runs = runs_dir or self.root / "runs"   # an exam keeps its case runs apart, under .weld/exams/<id>/runs
        if not create:                            # read-only callers (a dashboard) must not touch the disk
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self.runs.mkdir(parents=True, exist_ok=True)
        ignore = self.root / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n")              # the factory's own files are never part of the project's history

    def new_run(self, project: str, brief: str) -> RunState:
        rid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
        state = RunState(id=rid, project=project, brief=brief, created=time.time())
        (self.runs / rid).mkdir()
        self.save(state)
        self.log(state, "run.created", brief=brief)
        return state

    def dir(self, run_id: str) -> Path:
        return self.runs / run_id

    def save(self, state: RunState) -> None:
        path = self.dir(state.id) / "state.json"
        with self._lock:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(state.to_json())
            tmp.replace(path)                  # atomic: a crash never leaves a half-written checkpoint

    def load(self, run_id: str) -> RunState:
        return RunState.from_json((self.dir(run_id) / "state.json").read_text())

    def log(self, state: RunState, event: str, **data: Any) -> None:
        line = json.dumps({"t": time.time(), "run": state.id, "event": event, **data})
        with self._lock, (self.dir(state.id) / "events.jsonl").open("a") as f:
            f.write(line + "\n")

    def events(self, run_id: str) -> list[dict]:
        return self._events_at(self.dir(run_id) / "events.jsonl")

    @staticmethod
    def _events_at(path: Path) -> list[dict]:
        """The events in one log file; a missing file is an empty log and unreadable lines are skipped."""
        if not path.exists():
            return []
        out = []
        for line in path.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:                    # a half-written last line or a corrupt one
                continue
            if isinstance(e, dict):
                out.append(e)
        return out

    def duration(self, state: RunState) -> float:
        """Seconds from the run's creation to its last recorded activity; includes any time spent paused or waiting."""
        events = self.events(state.id)
        if not events:
            return 0.0
        return max(0.0, events[-1]["t"] - state.created)

    def evaluator_rounds(self, run_id: str) -> int:
        """How many times the evaluator was actually consulted; attempts the factory rejected itself never got that far.

        A try that failed for a transient reason and was run again is not a round.
        """
        return sum(1 for e in self.events(run_id)
                   if e.get("event") == "agent.done" and e.get("role") == "evaluator" and not e.get("transient"))

    def list_runs(self) -> list[RunState]:
        out = []
        for d in sorted(self.runs.iterdir()):
            if (d / "state.json").exists():
                out.append(self.load(d.name))
        return out

    def latest(self) -> RunState | None:
        runs = self.list_runs()
        return runs[-1] if runs else None

    def artifact(self, state: RunState, name: str, text: str) -> Path:
        """A file the agents hand to each other: the spec, a critique, a report."""
        path = self.dir(state.id) / name
        path.write_text(text)
        return path

    def spent_today(self) -> float:
        """Dollars spent since midnight, from the event logs of all runs, of every exam's case runs and of every job
        (`.weld/jobs/*`: design and jury sessions; an exam job logs no session costs, so nothing counts twice).

        Both places are read whatever `runs_dir` is, so an exam's spend counts against the day's budget.
        """
        day = time.strftime("%Y-%m-%d")
        total = 0.0
        for d in sorted(self.root.glob("runs/*")) + sorted(self.root.glob("exams/*/runs/*")) + sorted(self.root.glob("jobs/*")):
            if not d.is_dir():
                continue
            for e in self._events_at(d / "events.jsonl"):
                if e.get("event") == "agent.done" and time.strftime("%Y-%m-%d", time.localtime(e["t"])) == day:
                    total += float(e.get("cost_usd") or 0)
        return total
