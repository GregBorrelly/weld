"""The judge gate: which files are the judge's, an exam run in a subprocess, and the comparison of two exams.

A run whose diff touches the judge merges only if `weld exam` scores no lower after the change than before
it. This module holds the pieces; `Factory._merge_gate` in run.py puts them together. It must not import
`weld.exam`, because `exam` imports `run`, so it reads `exam.json` itself and counts the way exam.py does.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .project import matches_protected
from .state import state_dir

JUDGE_PATHS = ["weld/roles.py", "weld/prompts/evaluator.md"]


def touches_judge(files: list[str]) -> list[str]:
    """The files among `files` that are the judge's own."""
    return [f for f in files if matches_protected(f, JUDGE_PATHS)]


def new_exam_id() -> str:
    """An exam id in the run-id format: %Y%m%d-%H%M%S-xxxx."""
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def run_exam_process(root: Path, code_dir: Path, trigger: str, features: int, max_tokens: int,
                     exam_id: str | None = None, run=subprocess.run) -> dict | None:
    """Run `weld exam` on the project at `root` with the factory code found in `code_dir`.

    Returns the parsed `.weld/exams/<id>/exam.json`, or None when it is missing or unreadable. The exit code
    is ignored: no features (1) and a stopped exam (2) still leave an exam.json.
    """
    exam_id = exam_id or new_exam_id()
    env = dict(os.environ, PYTHONPATH=str(code_dir))
    cmd = [sys.executable, "-m", "weld", "exam", str(root), "--id", exam_id, "--trigger", trigger,
           "--features", str(features), "--max-tokens", str(max_tokens)]
    run(cmd, cwd=str(code_dir), env=env, capture_output=True, text=True)
    try:
        data = json.loads((state_dir(Path(root)) / "exams" / exam_id / "exam.json").read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _counts(cases: list[dict]) -> tuple[int, int, int, int]:
    """Defects caught, defects planted, clean cases wrongly failed, clean cases judged."""
    defects = [c for c in cases if c.get("kind") != "clean" and c.get("outcome") not in ("n/a", "not-run")]
    caught = sum(1 for c in defects if c.get("outcome") in ("caught", "caught-earlier"))
    clean = [c for c in cases if c.get("kind") == "clean" and c.get("outcome") not in ("n/a", "not-run")]
    return caught, len(defects), sum(1 for c in clean if c.get("outcome") == "wrongly-failed"), len(clean)


def score(exam: dict) -> list[int]:
    """`[caught, planted, wrongly_failed, clean]` of an exam."""
    return list(_counts(exam.get("cases") or []))


def compare(before: dict | None, after: dict | None) -> tuple[str, str]:
    """Compare two exams: `(outcome, line)` with outcome `ok`, `lower` or `incomplete`.

    Incomplete (and `line` says why) when an exam is missing, is not `done`, has a `not-run` case, or the two
    do not cover the same cases, the same `n/a` cases and the same number of planted defects. Lower when the
    judge catches fewer defects or wrongly fails more clean cases after the change.
    """
    if before is None or after is None:
        return "incomplete", f"the {'before' if before is None else 'after'} exam left no exam.json"
    for name, e in (("before", before), ("after", after)):
        if e.get("status") != "done":
            return "incomplete", f"the {name} exam {e.get('id', '?')} is {e.get('status')}, not done"
        if any(c.get("outcome") == "not-run" for c in e.get("cases") or []):
            return "incomplete", f"the {name} exam {e.get('id', '?')} has cases that were not run"
    bc, ac = before.get("cases") or [], after.get("cases") or []
    if [c.get("id") for c in bc] != [c.get("id") for c in ac]:
        return "incomplete", "the two exams did not cover the same cases"
    if {c.get("id") for c in bc if c.get("outcome") == "n/a"} != {c.get("id") for c in ac if c.get("outcome") == "n/a"}:
        return "incomplete", "the two exams differ in which defects could not be planted"
    b, a = _counts(bc), _counts(ac)
    if b[1] != a[1]:
        return "incomplete", f"the two exams planted a different number of defects ({b[1]} and {a[1]})"
    line = (f"judge exam: defects caught {b[0]} of {b[1]} → {a[0]} of {a[1]}; "
            f"clean wrongly failed {b[2]} of {b[3]} → {a[2]} of {a[3]}")
    if a[0] < b[0] or a[2] > b[2]:
        return "lower", line
    return "ok", line


def incomplete_note(before: dict | None, after: dict | None, why: str, run_id: str) -> str:
    """What to tell the person when the judge exams could not be compared."""
    if any((e or {}).get("stopped_by") == "token-cap" for e in (before, after)):
        return (f"judge exam incomplete: the token cap stopped it ({why}); raise [exam] max_tokens in "
                f"weld.toml (your edit), then weld resume {run_id}")
    return f"judge exam incomplete: {why}; fix that, then weld resume {run_id}"
