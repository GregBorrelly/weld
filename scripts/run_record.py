#!/usr/bin/env python3
"""The factory's record on one or more projects, counted from their `.weld/runs/*/state.json`.

Usage: python3 scripts/run_record.py [PROJECT ...]     (default: this repository)

Prints a markdown table: runs and how they ended, features judged, passed, passed on the first attempt, and the
cost as the worker reported it (an estimate at API rates; on a subscription nothing is billed per run).
Reads files only. Stdlib only.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from weld.state import state_dir  # noqa: E402  (a project from before the rename keeps its .factory folder)


def count(root: Path) -> dict:
    runs = []
    for f in sorted((state_dir(root) / "runs").glob("*/state.json")):
        try:
            runs.append(json.loads(f.read_text()))
        except (OSError, ValueError):
            continue
    feats = [f for r in runs for f in r.get("features", [])]
    judged = [f for f in feats if f.get("status") in ("passed", "failed")]
    passed = [f for f in judged if f["status"] == "passed"]
    return {"project": root.resolve().name, "runs": len(runs),
            "merged": sum(r.get("phase") == "merged" for r in runs),
            "failed": sum(r.get("phase") == "failed" for r in runs),
            "stopped": sum(r.get("phase") not in ("merged", "failed") for r in runs),
            "judged": len(judged), "passed": len(passed),
            "first": sum(f.get("attempts") == 1 for f in passed),
            "cost": sum(float(r.get("cost_usd") or 0) for r in runs)}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in ("-h", "--help"):
        print(__doc__, file=sys.stderr)
        return 2
    rows = [count(Path(a)) for a in (args or [str(Path(__file__).resolve().parent.parent)])]
    print("| Project | Runs | Merged | Failed | Stopped or paused | Features judged | Passed | Passed first try | Cost (est.) |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in rows:
        pct = lambda a, b: f"{a} ({a * 100 // b}%)" if b else str(a)
        print(f"| {r['project']} | {r['runs']} | {r['merged']} | {r['failed']} | {r['stopped']} | {r['judged']} | "
              f"{pct(r['passed'], r['judged'])} | {pct(r['first'], r['judged'])} | ${r['cost']:.0f} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
