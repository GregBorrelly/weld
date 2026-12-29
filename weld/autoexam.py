"""Automatic exams: when one is due after a merge, and starting it in the background.

`weld exam` starts by itself after a merge that touched the judge and after every tenth merged run. The state
is kept in `.weld/autoexam.json`: `{"merged_seen": int, "last_run": str, "last_exam": str}`. `after_merge`
never fails a run. It must not import `weld.exam`, because `exam` imports `run`.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Callable

from . import jobs
from .judgegate import new_exam_id, touches_judge
from .project import Project
from .state import state_dir, Store

EVERY = 10   # merged runs between two automatic exams


def state_path(root: Path) -> Path:
    return state_dir(Path(root)) / "autoexam.json"


def load_state(root: Path) -> dict:
    """The saved state; a missing or unreadable file is the empty state."""
    try:
        data = json.loads(state_path(root).read_text())
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    seen = data.get("merged_seen")
    return {"merged_seen": seen if isinstance(seen, int) else 0, "last_run": str(data.get("last_run") or ""),
            "last_exam": str(data.get("last_exam") or "")}


def save_state(root: Path, data: dict) -> None:
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def merged_count(root: Path) -> int:
    return sum(1 for s in Store(root).list_runs() if s.phase == "merged")


def _merge_files(root: Path, sha: str) -> list[str]:
    """The files the merge commit changed against its first parent."""
    r = subprocess.run(["git", "diff", "--name-only", f"{sha}^1", sha], cwd=str(root), capture_output=True, text=True)
    return r.stdout.split() if r.returncode == 0 else []


def due(root: Path, run_id: str) -> str | None:
    """`"judge"`, `"tenth"` or None: why an automatic exam is due after run `run_id` merged."""
    root = Path(root)
    store = Store(root)
    try:
        state = store.load(run_id)
    except (OSError, ValueError):
        return None
    if state.phase != "merged":
        return None
    sha = next((str(e.get("sha") or "") for e in reversed(store.events(run_id)) if e.get("event") == "run.merged"), "")
    if not sha:
        return None
    saved = load_state(root)
    if saved["last_run"] == run_id:
        return None
    if touches_judge(_merge_files(root, sha)):
        return "judge"
    if merged_count(root) - saved["merged_seen"] >= EVERY:
        return "tenth"
    return None


def start(root: Path, reason: str, popen=subprocess.Popen) -> str | None:
    """Start `weld exam` in the background; returns its id, or None when an exam job is already running."""
    from .loop import pid_alive   # late: loop imports this module
    root = Path(root)
    if any(j.get("kind") == "exam" and j.get("status") == "running"
           for j in jobs.recent_jobs(root, alive=pid_alive)):
        return None
    p = Project.load(root)
    exam_id = new_exam_id()
    log = state_dir(root) / "exams" / "auto.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "weld", "exam", str(root), "--trigger", "auto", "--id", exam_id,
           "--features", str(p.exam_features), "--max-tokens", str(p.exam_max_tokens)]
    with log.open("a") as out:
        popen(cmd, cwd=str(root), stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    return exam_id


def after_merge(root: Path, run_id: str, say: Callable = print, popen=subprocess.Popen) -> None:
    """Start an automatic exam when one is due. Says what it did; never raises."""
    try:
        reason = due(root, run_id)
        if reason is None:
            return
        exam_id = start(root, reason, popen=popen)
        if exam_id is None:
            return
        save_state(root, {"merged_seen": merged_count(root), "last_run": run_id, "last_exam": exam_id})
        say(f"automatic exam {exam_id} started ({reason})")
    except Exception as e:   # an exam that cannot start must never fail a run
        try:
            say(f"automatic exam not started: {type(e).__name__}: {e}")
        except Exception:
            pass
