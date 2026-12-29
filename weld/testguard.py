"""Existing tests are one-way: a builder may add tests, but an edit or a deletion of one that already existed is shown to the judge.

This module imports neither `weld.exam` nor `weld.run`, because `run` imports it.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath

CRITERION = ("Each change to or deletion of an existing test listed under 'Existing tests changed' has a reason you accept; "
             "changing a test only so that the feature passes is not a reason.")
DIFF_LIMIT = 4000
_REASON = re.compile(r"^Test-change:\s*(.+?)\s*:\s*(\S.*?)\s*$")


def is_test_file(path: str) -> bool:
    """A Python test: a .py file named test_* or *_test.py, or one under a `tests` folder (the rule of `exam.is_test_file`)."""
    p = PurePosixPath(path)
    if p.suffix != ".py":
        return False
    return p.name.startswith("test_") or p.name.endswith("_test.py") or "tests" in p.parts[:-1]


def _git(wt: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=wt, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {wt}:\n{proc.stderr.strip()}")
    return proc.stdout


def changed_tests(wt: Path, base: str) -> list[dict]:
    """Test files that exist at `base` and are edited or missing at HEAD: dicts with `path`, `change` ('edited'/'deleted') and `diff`.

    A rename counts as a deletion. Files added since `base` are never listed. `diff` is cut to 4000 characters.
    """
    out = _git(wt, "diff", "--name-status", "--no-renames", "-z", f"{base}..HEAD")
    parts = out.split("\0")
    found = []
    for i in range(0, len(parts) - 1, 2):
        status, path = parts[i], parts[i + 1]
        if not is_test_file(path) or status[:1] not in ("M", "D", "T"):
            continue
        diff = _git(wt, "diff", "--no-renames", f"{base}..HEAD", "--", path)[:DIFF_LIMIT]
        found.append({"path": path, "change": "deleted" if status[:1] == "D" else "edited", "diff": diff})
    return sorted(found, key=lambda c: c["path"])


_DEF = re.compile(r"^\s*(?:async\s+def|def|class)\s+(\w+)")


def only_appends_tests(wt: Path, base: str, path: str) -> bool:
    """True when `path` at HEAD is its text at `base` followed by new indented or `def`/`class` blocks with new names.

    That is the one edit that cannot touch an existing test: the old text is byte for byte the same, nothing new runs at import
    time, and no name is defined twice (a second `def test_x` would shadow the first). Anything else, a decorator or an early
    `return` inserted into an old test included, is not this.
    """
    old = _git(wt, "show", f"{base}:{path}")
    new = _git(wt, "show", f"HEAD:{path}")
    if not new.startswith(old) or (old and not old.endswith("\n")):
        return False
    old_names = {m.group(1) for line in old.splitlines() if (m := _DEF.match(line))}
    started = False
    for line in new[len(old):].splitlines():
        if not line.strip():
            continue
        m = _DEF.match(line)
        if not started and not (m or line.lstrip().startswith("@")):
            return False                                  # a first line that is not a new block continues the last old test
        started = True
        if m and m.group(1) in old_names:
            return False
        if not (line[0] in " \t@" or m):
            return False
    return True


def reasons(wt: Path, base: str) -> dict[str, str]:
    """The builder's stated reasons: lines `Test-change: <path>: <reason>` in the messages of base..HEAD; the latest line for a path wins."""
    out = _git(wt, "log", "--reverse", "--format=%B%x00", f"{base}..HEAD")
    found: dict[str, str] = {}
    for message in out.split("\0"):
        for line in message.splitlines():
            m = _REASON.match(line.strip())
            if m:
                found[m.group(1)] = m.group(2)
    return found


def judge_text(changes: list[dict], reasons: dict[str, str]) -> str:
    """The section for the judge: for each changed test its path, the change, the builder's reason and the diff."""
    blocks = ["Existing tests changed", "The builder changed tests that existed before this feature. Judge the reasons given."]
    for c in changes:
        blocks.append(f"- {c['path']} ({c['change']})\n  Builder's reason: {reasons.get(c['path'], '(none given)')}\n"
                      f"  Diff:\n{c['diff']}")
    return "\n\n".join(blocks)
