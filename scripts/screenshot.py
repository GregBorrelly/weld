#!/usr/bin/env python3
"""Pictures of the `weld watch` dashboard, for the judge to look at.

Usage: python3 scripts/screenshot.py OUT_DIR

Builds a throwaway project with a run in every phase, a fortnight of merged runs and a long backlog, serves
it with `weld watch` on a free port and captures the page with headless Chrome: desktop and phone widths
in light and dark, the 1280x800 first screen in light and dark, and the 1280x2000 full page in light (the
whole page should fit in it with history collapsed). The fixture is fixed so pictures of two versions of
the dashboard show the same data. The page is opened in still mode (`/?still`: no fade-in, no animation) and a
DOM dump is checked first, so a page that drew nothing fails loudly instead of giving blank pictures; a dump at
the phone width checks that nothing is wider than the screen (no sideways scroll at 390px). Without Chrome it skips and
exits 0, so a machine without a browser can still run the factory. Stdlib only. A Chrome that did its work and
then was killed by its own "Teardown watchdog expired" (exit 2, seen on macOS) is accepted; if it did nothing it
is tried once more.

Settling: each picture is taken once the page has settled, not after one fixed pause. A fixed pause photographed
a concept mid fade-in (washed out, and its dark shot not yet dark). So every picture is captured at increasing
amounts of page time (1s, 1.5s, 2s, ... as Chrome's --virtual-time-budget; each Chrome call loads the page afresh)
and the first two consecutive captures with identical PNG bytes are kept. Virtual time pauses while network loads
such as web fonts are pending, so a late font shows up as a difference too. A page that never stops moving (a
living diagram) is not a failure: after 5 seconds of page time (SETTLE_LIMIT_S) the last capture is kept and one
line naming the file is printed. The intermediate captures go to a temporary folder inside OUT_DIR
(.settle-*/N/NAME.png) that is removed afterwards.

Page mode: when WELD_SCREENSHOT_PAGE names an HTML file (a `weld design` mock-up), the script photographs
that file's file:// URL instead, at the same sizes and themes and under the same file names. It then builds no
fixture project, starts no `weld watch` server and skips the dashboard's render and width checks, which only
make sense for the dashboard. A path that does not exist exits 1; without Chrome it still skips and exits 0.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))          # so `import weld` works from any cwd

from weld import memory  # noqa: E402
from weld.state import Feature, RunState, Store  # noqa: E402
from weld.watch import STALL_SECONDS  # noqa: E402

SIZES = {"desktop": (1440, 1000), "phone": (390, 844), "first-screen": (1280, 800), "full-page": (1280, 2000)}
THEMES = {"light": ["--blink-settings=preferredColorScheme=1"],
          "dark": ["--force-dark-mode", "--blink-settings=preferredColorScheme=0"]}
ONLY_THEMES = {"full-page": ("light",)}     # one tall picture is enough to judge the whole page
CAPTURES = tuple((f"{size}-{theme}.png", SIZES[size], THEMES[theme])
                 for size in SIZES for theme in THEMES if theme in ONLY_THEMES.get(size, THEMES))
SHOTS = tuple(name for name, _, _ in CAPTURES)     # every file main writes, in capture order
# Dashboard-only close-ups (`?still&focus=...`, see watch.py): the Spend tile at phone and desktop width and the
# Memory tab at desktop width (the phone layout has no Memory tab), each in light and dark, so the token line and
# the shelf's `· N tokens` can be judged without scrolling. (file name, focus, window size, flags)
FOCUS_SIZES = (("spend-phone", "spend", (390, 420)), ("spend-desktop", "spend", (1280, 360)),
               ("memory-desktop", "memory", (1280, 800)))
FOCUS_CAPTURES = tuple((f"{base}-{theme}.png", focus, size, THEMES[theme])
                       for base, focus, size in FOCUS_SIZES for theme in THEMES)
DASHBOARD_SHOTS = SHOTS + tuple(name for name, _, _, _ in FOCUS_CAPTURES)   # what the dashboard run writes
USAGE = (f"usage: python3 scripts/screenshot.py OUT_DIR   (writes {', '.join(DASHBOARD_SHOTS)}; "
         f"page mode writes {', '.join(SHOTS)})")
SKIP = "skipped: no Chrome found (install Chrome or Chromium, or set WELD_CHROME to its path)"
CHROME_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome")
MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
SERVER_TIMEOUT_S = 15
CHROME_TIMEOUT_S = 60
TEARDOWN = "Teardown watchdog expired"   # Chrome's own kill after a shutdown that hung (see _chrome)
PAGE_ENV = "WELD_SCREENSHOT_PAGE"     # page mode: photograph this HTML file instead of the dashboard
CHECK_BUDGET_MS = 4000                   # page time for the dashboard's --dump-dom render and width checks
SETTLE_FIRST_S = 1.0                     # page time of the first capture of each picture
SETTLE_STEP_S = 0.5                      # how much more page time each further capture gets
SETTLE_LIMIT_S = 5                       # a page still changing after this much page time is kept as it is


def settle(take, limit_s: float = SETTLE_LIMIT_S, step_s: float = SETTLE_STEP_S,
           first_s: float = SETTLE_FIRST_S) -> tuple[bytes, bool]:
    """The picture of a page once it has stopped changing: (picture, True), or (last picture, False).

    `take(t)` returns the PNG bytes of the page after `t` seconds of page time. It is called with increasing `t`
    from `first_s` in steps of `step_s`, never above `limit_s`, and the first result equal to the one before it
    is kept: two captures a moment apart that match mean the fade-ins, theme switches and fonts are done. A page
    that animates forever never matches, so after `limit_s` its last capture is kept rather than failing. No real
    time passes here unless `take` lets it, so tests run instantly."""
    times, n = [], 0
    while True:
        t = round(first_s + n * step_s, 3)
        if t > limit_s:
            break
        times.append(t)
        n += 1
    if not times:
        times = [limit_s]
    previous = None
    for t in times:
        picture = take(t)
        if previous is not None and picture == previous:
            return picture, True
        previous = picture
    return previous, False


class Failed(Exception):
    """A failure with a message that says what to do; main prints it and exits 1."""


def find_chrome() -> str | None:
    """WELD_CHROME first (`none` forces the skip), then the usual names on PATH, then the macOS app."""
    env = os.environ.get("WELD_CHROME")
    if env:
        return None if env.strip().lower() == "none" else env
    for name in CHROME_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return MAC_CHROME if Path(MAC_CHROME).exists() else None


def _feature(fid: str, title: str, status: str, verdicts: list[dict] | None = None,
             after: list[str] | None = None) -> Feature:
    """`after` None keeps the old meaning (built after every earlier feature); a list lets features share a level."""
    verdicts = verdicts or []
    return Feature(id=fid, title=title, acceptance=[f"{title} works"], status=status,
                   attempts=len(verdicts) + (1 if status in ("building", "evaluating") else 0), verdicts=verdicts,
                   after=after)


def _verdict(score: int, issues: list[str] | None = None, summary: str = "",
             criteria: list[tuple[str, bool, str]] | None = None) -> dict:
    """`criteria` is (criterion, met, evidence) per acceptance criterion; left out, the verdict has none."""
    issues = issues or []
    v = {"pass": not issues and score >= 7, "score": score, "issues": issues, "scenarios": [],
         "summary": summary or ("meets the criteria" if not issues else "does not meet the criteria yet")}
    if criteria:
        v["criteria"] = [{"n": n, "criterion": c, "met": met, "evidence": ev} for n, (c, met, ev) in enumerate(criteria, 1)]
    return v


def _run(store: Store, rid: str, brief: str, created: float, phase: str, events: list[tuple[float, str, dict]],
         features: list[Feature] | None = None, note: str = "", cost: float = 0.0, turns: int = 0) -> None:
    """One run written straight to disk, with its events at chosen times (Store.log stamps the real clock)."""
    state = RunState(id=rid, project="fixture", brief=brief, created=created, phase=phase,
                     branch=f"weld/{rid}" if phase != "planning" else "", features=features or [],
                     cost_usd=cost, turns=turns, note=note)
    store.dir(rid).mkdir(parents=True, exist_ok=True)
    store.save(state)
    lines = [json.dumps({"t": t, "run": rid, "event": name, **data}) for t, name, data in events]
    (store.dir(rid) / "events.jsonl").write_text("".join(line + "\n" for line in lines))


BACKLOG_DONE = ("Export runs as CSV", "Weekly digest of merged runs", "Retry a failed feature from the report")
BACKLOG_OPEN = (
    "Search runs by brief: a filter box above the list",
    "Show the evaluator's scores as a sparkline",
    "Keyboard shortcuts for the dashboard",
    "Email a summary when a run is waiting for a yes",
    "Group the feed by run when it gets busy",
    "Let the judge attach a short screen recording",
    "Compare two attempts of the same feature side by side",
    "Warn before the daily budget runs out, not after",
    "Archive runs older than ninety days",
    "A printable report for each merged run",
)

# Merged runs before today: (days ago, brief, [(feature title, scores of each attempt)], cost, minutes to merge).
# Four fall in the last seven days and four in the seven before, so the weekly trends have both sides.
HISTORY = (
    (1, "Weekly digest of merged runs: one email on Monday", [("Digest builder", [8]), ("Monday schedule", [9])], 2.1, 38),
    (2, "Retry a failed feature from the report page", [("Retry button", [5, 8])], 1.4, 52),
    (3, "Pause the factory when the budget runs out", [("Budget check", [9]), ("Resume tomorrow", [7])], 1.7, 41),
    (5, "Run report: show each attempt's screenshots", [("Image route", [8]), ("Attempt gallery", [6, 9])], 2.6, 74),
    (8, "Live activity line under each running card", [("Activity text", [7]), ("Stall warning", [4, 6, 8])], 3.4, 96),
    (9, "Light edition of the dashboard", [("Light palette", [8])], 1.2, 33),
    (11, "Spend bar against the daily limit", [("Spend bar", [6, 7])], 1.9, 61),
    (13, "Merge gate asks before merging to main", [("Merge prompt", [9]), ("Gate in the CLI", [5, 8])], 2.8, 88),
)


def _history(store: Store, now: float) -> None:
    """The merged runs of the last fortnight, so `show all` and the weekly trends have something to show."""
    for n, (days, brief, feats, cost, minutes) in enumerate(HISTORY, 1):
        t = now - days * 86400
        rid = time.strftime("%Y%m%d", time.localtime(t)) + f"-{140000 + n:06d}-hist"
        features = [_feature(f"f{i}", title, "passed",
                             [_verdict(s, [] if s >= 7 else [f"{title.lower()} misses a criterion"]) for s in scores])
                    for i, (title, scores) in enumerate(feats, 1)]
        end = t + minutes * 60
        _run(store, rid, brief, t, "merged",
             [(t, "run.created", {}), (t + 5, "agent.start", {"role": "planner"}),
              (t + 60, "agent.done", {"role": "planner", "cost_usd": round(cost * 0.2, 2), "turns": 10,
                                                      "input_tokens": int(cost * 40_000), "cached_tokens": int(cost * 300_000),
                                                      "output_tokens": int(cost * 3_000)}),
              (t + 70, "agent.start", {"role": "builder"}),
              (end - 120, "agent.done", {"role": "builder", "cost_usd": round(cost * 0.8, 2), "turns": 30,
                                                       "input_tokens": int(cost * 170_000), "cached_tokens": int(cost * 1_600_000),
                                                       "output_tokens": int(cost * 13_000)}),
              (end, "run.merged", {})],
             features, cost=cost, turns=40)


def make_fixture(root: Path) -> None:
    """A project that fills every dashboard section: runs in every phase today (one live, one paused, one
    failed, one awaiting the spec), eight merged runs over the last fortnight, ten open backlog items and jobs
    (a running design job, a finished design job and exam, and a stopped jury: see _jobs), and memory entries for
    today's merged, failed and stopped runs (see _memory), which the building run's planner read."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "weld.toml").write_text(
        '[project]\nname = "fixture"\nscenarios = "scenarios"\nbacklog = "BACKLOG.md"\n'
        '[commands]\ntest = "true"\n[agents]\ndaily_budget_usd = 20.0\npool_share = 0.075\nplanners = 3\nparallel_builders = 30\n')
    (root / "BACKLOG.md").write_text("# Backlog\n" + "".join(f"- [x] {t}\n" for t in BACKLOG_DONE)
                                     + "".join(f"- [ ] {t}\n" for t in BACKLOG_OPEN))
    store = Store(root)
    now = time.time()
    _history(store, now)
    # Keep every run inside today even just after midnight, while still showing a spread of times.
    midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    span = max(60.0, min(now - midnight - 5, 6 * 3600))

    def ago(frac: float) -> float:
        return now - span * frac

    day = time.strftime("%Y%m%d", time.localtime(now))
    rid = lambda n, tag: f"{day}-{n:06d}-{tag}"  # noqa: E731 - distinct, sorted ids

    # Token counts scale with the cost so the Spend tile and the memory shelf show the token line.
    done = lambda role, cost: ("agent.done", {"role": role, "cost_usd": cost, "turns": 12,  # noqa: E731
                                              "input_tokens": int(cost * 210_000), "cached_tokens": int(cost * 1_900_000),
                                              "output_tokens": int(cost * 16_000)})

    t = ago(1.0)
    _run(store, rid(1, "mrgd"), "Export runs as CSV: one row per feature", t, "merged",
         [(t, "run.created", {}), (t + 5, "agent.start", {"role": "planner"}), (t + 60, *done("planner", 0.4)),
          (t + 70, "agent.start", {"role": "builder"}), (t + 400, *done("builder", 1.2)),
          (t + 410, "agent.start", {"role": "evaluator"}), (t + 500, *done("evaluator", 0.3)),
          (t + 520, "run.merged", {}),
          (t + 530, "memory.written", {"id": rid(1, "mrgd"), "outcome": "merged", "replaced": False})],
         [_feature("f1", "CSV export command", "passed", [_verdict(9, criteria=[
              ("factory export writes one row per feature", True, "tests/test_export.py::test_one_row_per_feature passes"),
              ("the header names every column", True, "factory/export.py:12 writes the header row first")])]),
          _feature("f2", "Column for the score", "passed", [
              _verdict(6, ["the score column is empty for skipped features"], criteria=[
                  ("every row has a score", False, "rows for skipped features have an empty score cell")]),
              _verdict(8, criteria=[("every row has a score", True, "skipped features now show 0; tests/test_export.py:40")])])],
         cost=1.9, turns=48)
    t = ago(0.85)
    _run(store, rid(2, "fail"), "Rewrite the worker in asyncio", t, "failed",
         [(t, "run.created", {}), (t + 5, "agent.start", {"role": "builder"}), (t + 300, *done("builder", 0.9)),
          (t + 310, "agent.start", {"role": "evaluator"}), (t + 400, *done("evaluator", 0.2)),
          (t + 410, "run.failed", {})],
         [_feature("f1", "Async worker loop", "failed", [
             _verdict(3, ["tests hang when a session times out", "the retry wait blocks the event loop"], criteria=[
                 ("a timed-out session ends cleanly", False, "tests/test_worker.py hangs for 10 minutes"),
                 ("retries do not block", False, "weld/worker.py:88 calls time.sleep inside the loop")]),
             _verdict(4, ["tests hang when a session times out"], criteria=[
                 ("a timed-out session ends cleanly", False, "tests/test_worker.py still hangs"),
                 ("retries do not block", True, "weld/worker.py:88 now awaits asyncio.sleep")])])],
         note="f1 failed after 2 attempts: fix the hanging tests and run `weld continue`", cost=1.1, turns=30)
    t = ago(0.7)
    _run(store, rid(3, "stop"), "Try a tabbed layout for the report", t, "stopped",
         [(t, "run.created", {}), (t + 5, "agent.start", {"role": "planner"}), (t + 50, *done("planner", 0.2)),
          (t + 55, "agent.start", {"role": "builder"}), (t + 200, *done("builder", 0.3)),
          (t + 205, "agent.start", {"role": "evaluator"}), (t + 240, *done("evaluator", 0.1)),
          (t + 250, "run.stopped", {"why": "stopped by a person after the first attempt was sent back"})],
         [_feature("f1", "Tabs on the report page", "failed", [
             _verdict(5, ["the tabs cannot be reached by keyboard"], criteria=[
                 ("the report has one tab per section", True, "weld/report.py:30 draws a tab per section"),
                 ("tabs work from the keyboard", False, "Tab skips the tab buttons; no tabindex is set")])])],
         note="stopped by a person after the first attempt was sent back", cost=0.6, turns=19)
    t = ago(0.55)
    _run(store, rid(4, "amrg"), "Show the branch on each card", t, "awaiting-merge",
         [(t, "run.created", {}), (t + 5, "agent.start", {"role": "builder"}), (t + 200, *done("builder", 0.6)),
          (t + 210, "agent.start", {"role": "evaluator"}), (t + 260, *done("evaluator", 0.2)),
          (t + 270, "gate.merge", {})],
         [_feature("f1", "Branch name on the card", "passed", [_verdict(8)])], cost=0.8, turns=22)
    t = ago(0.4)
    _run(store, rid(5, "spec"), "Keyboard shortcuts for the dashboard", t, "awaiting-spec",
         [(t, "run.created", {}), (t + 5, "agent.start", {"role": "planner"}), (t + 90, *done("planner", 0.5)),
          (t + 95, "agent.start", {"role": "reviewer"}), (t + 150, *done("reviewer", 0.2)),
          (t + 155, "gate.spec", {})],
         [_feature("f1", "j and k move between runs", "pending"), _feature("f2", "Enter opens the report", "pending")],
         cost=0.7, turns=15)
    t = now - STALL_SECONDS * 4
    _run(store, rid(6, "stal"), "Cache the snapshot between polls", t, "building",
         [(t, "run.created", {}), (t + 5, "agent.start", {"role": "builder"}),
          (t + 30, "agent.activity", {"role": "builder", "what": "Bash python3 -m unittest"})],
         [_feature("f1", "Snapshot cache", "building")], cost=0.3, turns=6)
    t = ago(0.25)
    _run(store, rid(7, "paus"), "Dark mode for the report page", t, "building",
         [(t, "run.created", {}), (t + 5, "agent.start", {"role": "builder"}), (t + 120, *done("builder", 0.6))],
         [_feature("f1", "Report page theme", "building")],
         note="paused: daily budget of $20.00 reached; it resumes with `weld continue` tomorrow", cost=0.6, turns=14)
    # Built in parallel lanes: f1 landed, then f2 and f3 started side by side (one being built, one being judged)
    # while f4 waits for both. No batch.done after the second batch.start, so that batch is still open.
    t = now - 900
    _run(store, rid(8, "bild"), "Search runs by brief: a filter box above the cards", t, "building",
         [(t, "run.created", {}), (t + 4, "memory.read", {"role": "planner", "ids": [rid(1, "mrgd"), rid(3, "stop")]}),
          (t + 5, "agent.start", {"role": "planner"}), (t + 80, *done("planner", 0.4)),
          (t + 85, "batch.start", {"features": ["f1"]}),
          (t + 90, "agent.start", {"role": "builder", "feature": "f1"}), (t + 300, *done("builder", 0.9)),
          (t + 310, "agent.start", {"role": "evaluator", "feature": "f1"}), (t + 400, *done("evaluator", 0.2)),
          (t + 405, "feature.passed", {"feature": "f1", "score": 8}),
          (t + 410, "batch.done", {"features": {"f1": "passed"}}),
          (t + 420, "feature.landed", {"feature": "f1"}),
          (now - 300, "batch.start", {"features": ["f2", "f3"]}),
          (now - 290, "agent.start", {"role": "builder", "feature": "f2"}),
          (now - 120, "agent.start", {"role": "evaluator", "feature": "f3"}),
          (now - 20, "agent.activity", {"role": "builder", "feature": "f2", "what": "Edit weld/watch.py"})],
         [_feature("f1", "Filter box", "passed", [_verdict(8, summary="filters as you type")], after=[]),
          _feature("f2", "Highlight the match", "building", [_verdict(5, ["the highlight is invisible in dark mode"])],
                   after=["f1"]),
          _feature("f3", "Remember the filter in the URL", "evaluating", after=["f1"]),
          _feature("f4", "Clear the filter with Escape", "pending", after=["f2", "f3"])],
         cost=1.6, turns=40)
    t = now - 60
    _run(store, rid(9, "plan"), "Show the evaluator's scores as a sparkline", t, "planning",
         [(t, "run.created", {}), (t + 2, "agent.start", {"role": "planner"}),
          (now - 5, "agent.activity", {"role": "planner", "what": "Read weld/watch.py"})])
    _jobs(root, now, ago, day)
    _memory(root, store, [rid(1, "mrgd"), rid(2, "fail"), rid(3, "stop")])


# What the summariser said about each of today's ended runs, in the order of _memory's ids, with the files each
# touched: the fixture is not a git repository, so these stand in for what git would give.
# (summary, decisions, files, diff stat)
MEMORY = (
    ("The factory gained a `factory export` command that writes one CSV row per feature of every run. "
     "The first attempt at the score column left it empty for skipped features, so the evaluator sent it back. "
     "The second attempt writes 0 for a skipped feature, and both features passed. "
     "The export reads the run states directly and needs no new dependency.",
     ["CSV, not JSON, because people open it in a spreadsheet", "A skipped feature scores 0"],
     ["factory/export.py", "weld/cli.py", "tests/test_export.py"],
     " weld/cli.py       | 12 +++++\n factory/export.py    | 48 ++++++++++++++++\n tests/test_export.py | 61 +++++++++++++++++++++\n"
     " 3 files changed, 121 insertions(+)"),
    ("The run tried to rewrite the worker loop with asyncio. "
     "Both attempts left the tests hanging when a session timed out, because the subprocess was never killed. "
     "The second attempt fixed the blocking retry wait but not the hang. "
     "The run failed after two attempts and the worker was left as it was.",
     ["Keep the worker's subprocess interface unchanged"],
     ["weld/worker.py", "tests/test_worker.py"],
     " weld/worker.py    | 140 +++++++++++++++++++++-------------\n tests/test_worker.py |  22 ++++++\n"
     " 2 files changed, 98 insertions(+), 64 deletions(-)"),
    ("The run tried a tabbed layout for the report page, one tab per section. "
     "The tabs were drawn, but the evaluator sent the attempt back because they could not be reached by keyboard. "
     "A person stopped the run there, so nothing was merged.",
     ["One tab per section of the report"],
     ["weld/report.py", "weld/watch.py"],
     " weld/report.py | 30 ++++++++++++\n weld/watch.py  |  9 +++--\n 2 files changed, 36 insertions(+), 3 deletions(-)"),
)


def _memory(root: Path, store: Store, run_ids: list[str]) -> None:
    """Memory entries for today's merged, failed and stopped runs, written through `memory.write` as the factory
    writes them (facts from the run's own records, then the summariser's words), so the Memory view and the
    shelf have something to show. No entry records the building run's read yet: that is noted when it ends."""
    for run_id, (summary, decisions, files, stat) in zip(run_ids, MEMORY):
        entry = memory.facts(root, store.load(run_id), store.events(run_id))
        entry.update(summary=summary, decisions=decisions, files=files, diff_stat=stat)
        memory.write(root, entry)


def _dead_pid() -> int:
    """A pid that is certainly not running: a child that has exited and been reaped."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _job(root: Path, job_id: str, events: list[tuple[float, str, dict]]) -> None:
    """One job's log written straight to disk (`weld/jobs.py` writes the same lines with the real clock)."""
    d = root / ".weld" / "jobs" / job_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "events.jsonl").write_text("".join(json.dumps({"t": t, "job": job_id, "event": name, **data}) + "\n"
                                            for t, name, data in events))


def _jobs(root: Path, now: float, ago, day: str) -> None:
    """Work started outside a run, so the dashboard's job lists have something to show: a design job running now
    (designer 2 of 3, 4 minutes in; its pid is this process, which outlives the server), and earlier today a
    finished design job with its concepts and the jury's pick, a finished exam with its score, and a jury whose
    process died without a closing event (shown as stopped)."""
    me, gone = os.getpid(), _dead_pid()
    done = lambda role, cost: ("agent.done", {"role": role, "ok": True, "cost_usd": cost, "turns": 9, "error": ""})  # noqa: E731
    t = now - 4 * 60 - 10
    _job(root, f"{day}-{10:06d}-dsgn", [
        (t, "job.start", {"kind": "design", "title": "the dashboard's first screen", "pid": me, "total": 3}),
        (t + 1, "job.progress", {"step": "designer", "n": 1, "of": 3, "label": "control-room"}),
        (t + 2, "agent.start", {"role": "designer"}), (t + 120, *done("designer", 0.42)),
        (t + 121, "job.progress", {"step": "designer", "n": 2, "of": 3, "label": "living-diagram"}),
        (t + 122, "agent.start", {"role": "designer"}),
        (now - 8, "agent.activity", {"role": "designer", "what": "Write docs/design/concepts/living-diagram/index.html"})])
    t = ago(0.6)
    names = ("control-room", "living-diagram", "editorial")
    _job(root, f"{day}-{11:06d}-dsgd", [
        (t, "job.start", {"kind": "design", "title": "the run report page", "pid": gone, "total": 3}),
        *[(t + 10 + i, *done("designer", 0.5)) for i in range(3)], *[(t + 20 + i, *done("judge", 0.08)) for i in range(9)],
        (t + 900, "job.done", {"result": {"concepts": [
            {"name": n, "ok": True, "page": f"docs/design/concepts/{n}/index.html",
             "shots": [f"docs/design/concepts/{n}/shots/desktop-light.png"]} for n in names],
            "winner": "editorial", "decision": "docs/design/decision.md"}})])
    t = ago(0.45)
    _job(root, f"{day}-{12:06d}-exam", [
        (t, "job.start", {"kind": "exam", "title": "exam of the last 5 merged feature(s)", "pid": gone, "total": 10}),
        *[(t + 60 * i, "job.progress", {"step": "case", "n": i, "of": 10}) for i in range(1, 11)],
        (t + 700, "job.done", {"result": {"status": "done", "caught": [4, 5], "wrongly_failed": [1, 5],
                                          "exam_id": f"{day}-{12:06d}-exam"}, "cost_usd": 3.1})])
    t = ago(0.3)
    _job(root, f"{day}-{13:06d}-jury", [
        (t, "job.start", {"kind": "jury", "title": "Which of these two pages answers 'what is running' faster?",
                          "pid": gone, "total": 3}),
        (t + 1, "job.progress", {"step": "judge", "n": 1, "of": 3}), (t + 2, "agent.start", {"role": "judge"}),
        (t + 40, *done("judge", 0.09)), (t + 41, "job.progress", {"step": "judge", "n": 2, "of": 3})])


def _start_server(fixture: Path) -> subprocess.Popen:
    """`weld watch` on a free port, run from the repo root so it serves this checkout's dashboard."""
    return subprocess.Popen([sys.executable, "-m", "weld", "watch", str(fixture), "--port", "0"], cwd=REPO,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _wait_for_server(proc: subprocess.Popen) -> str:
    """The server's base URL once /api/runs answers; gives up after SERVER_TIMEOUT_S."""
    deadline = time.monotonic() + SERVER_TIMEOUT_S
    line = proc.stdout.readline() if proc.stdout else ""
    m = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
    if not m:
        err = proc.stderr.read() if proc.poll() is not None and proc.stderr else ""
        raise Failed(f"`weld watch` did not start (it printed {line.strip()!r} {err.strip()!r}): "
                     "run `python3 -m weld watch . --port 0` from the repo root to see why")
    base = f"http://127.0.0.1:{m.group(1)}/"
    while True:
        try:
            with urllib.request.urlopen(base + "api/runs", timeout=2) as r:
                if r.status == 200:
                    return base
        except (urllib.error.URLError, OSError):
            pass
        if proc.poll() is not None or time.monotonic() > deadline:
            raise Failed(f"`weld watch` at {base} did not answer /api/runs within {SERVER_TIMEOUT_S}s: "
                         "run `python3 -m weld watch . --port 0` from the repo root and open /api/runs to see why")
        time.sleep(0.1)


def page_url(base: str) -> str:
    """The dashboard in still mode: no stage-in fade and no animation, so the virtual clock of headless Chrome
    cannot photograph the page while it is still at opacity 0 (which is how every earlier picture came out
    as a bare masthead)."""
    return base + "?still"


def _chrome(cmd: list[str], done=None) -> subprocess.CompletedProcess:
    """Run one Chrome command; a timeout, a missing binary or a non-zero exit become a Failed naming it.

    Headless Chrome on macOS sometimes does its work and then hangs while shutting down, until its own
    "Teardown watchdog expired" kills it with exit 2. That exit is accepted when `done(result)` says the work
    was really done (the DOM was dumped, the picture was written); otherwise the command is tried once more."""
    shown = " ".join(cmd)
    for _ in range(2):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=CHROME_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise Failed(f"Chrome took over {CHROME_TIMEOUT_S}s: `{shown}`; check that this Chrome runs headless "
                         "on this machine, or set WELD_CHROME to another one") from None
        except OSError as e:
            raise Failed(f"cannot run Chrome ({e}): `{shown}`; check that WELD_CHROME points to an executable "
                         "Chrome or Chromium, or set WELD_CHROME=none to skip") from None
        if r.returncode == 0:
            return r
        if TEARDOWN not in (r.stderr or "") + (r.stdout or ""):
            break
        if done is not None and done(r):
            return r
    tail = (r.stderr or r.stdout or "").strip()[-500:]
    raise Failed(f"Chrome exited {r.returncode}: `{shown}`\n{tail}\ncheck that this Chrome runs headless "
                 "on this machine (try the command above), or set WELD_CHROME to another one")


def _dumped(r: subprocess.CompletedProcess) -> bool:
    """A --dump-dom run that printed a page."""
    return "<html" in (r.stdout or "").lower()


def _base_cmd(chrome: str, size: tuple[int, int], budget_ms: int = CHECK_BUDGET_MS) -> list[str]:
    """Headless Chrome at `size`, given `budget_ms` of page time (virtual time) before it dumps or captures."""
    return [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--virtual-time-budget={budget_ms}",
            f"--window-size={size[0]},{size[1]}"]


def render_problems(dom: str) -> list[str]:
    """What is missing from a DOM dump of the fixture's dashboard; empty when the page really drew its data.

    The fixture always has merged and running runs, so a drawn page has shipped rows in #shipped, work items on
    the line and a live connection, and the html element has left the `pre` (hidden until the first draw) state."""
    problems = []
    dom = re.sub(r"<script\b.*?</script>", "", dom, flags=re.S)    # the page's own JS names these attributes too
    m = re.search(r"<html\b[^>]*>", dom)
    if not m:
        return ["the dump has no <html> element"]
    cls = re.search(r'\bclass="([^"]*)"', m.group(0))
    if cls and "pre" in cls.group(1).split():
        problems.append("the page never left its hidden `pre` state (the first /api/runs draw did not happen)")
    ship = dom.find('id="ship-list"')
    if ship < 0 or 'data-run="' not in dom[ship:]:
        problems.append("#shipped has no shipped rows")
    if 'id="foot"' not in dom:
        problems.append("the page has no #foot line, so full-page-light.png cannot show where the page ends")
    if 'data-item="' not in dom:
        problems.append("the factory line has no work items")
    if not re.search(r'id="conn"[^>]*>live<', dom):
        problems.append("the connection marker does not read `live`")
    return problems


def _html_number(dom: str, attr: str) -> int | None:
    """An integer attribute of the dump's <html> element, or None when the page did not write it."""
    m = re.search(r"<html\b[^>]*>", dom)
    found = m and re.search(r'\b%s="(-?\d+)"' % re.escape(attr), m.group(0))
    return int(found.group(1)) if found else None


def width_problems(dom: str, width: int) -> list[str]:
    """Sideways scroll in a still-mode DOM dump: the page writes `data-overflow` (how far its content sticks out
    past the page) and `data-vw` (the page width) on <html> after each draw. A dump without them says nothing."""
    over = _html_number(dom, "data-overflow")
    if over is None or over <= 0:
        return []
    vw = _html_number(dom, "data-vw")
    return [f"the page is {over}px wider than its {vw if vw is not None else width}px width (scrollWidth > "
            "clientWidth), so the phone layout scrolls sideways"]


def phone_url(chrome: str, base: str) -> str:
    """The URL for the phone pictures, after checking that nothing is wider than a 390px screen.

    Headless Chrome may keep a window wider than --window-size asks for; when the page reports another width
    the phone pictures use `?still&w=390`, which lays the page out at 390px inside the wider window."""
    width = SIZES["phone"][0]
    url = page_url(base)
    dom = _chrome([*_base_cmd(chrome, SIZES["phone"]), "--dump-dom", url], _dumped).stdout or ""
    vw = _html_number(dom, "data-vw")
    if vw is not None and vw != width:
        url = f"{url}&w={width}"
        dom = _chrome([*_base_cmd(chrome, SIZES["phone"]), "--dump-dom", url], _dumped).stdout or ""
    problems = width_problems(dom, width)
    if problems:
        raise Failed("; ".join(problems) + f": open {url} in a {width}px wide window and look for what sticks out")
    return url


def _check_rendered(chrome: str, url: str) -> None:
    """Dump the DOM once, the way the pictures will be taken, and stop if the page drew nothing."""
    r = _chrome([*_base_cmd(chrome, SIZES["desktop"]), "--dump-dom", url], _dumped)
    problems = render_problems(r.stdout or "")
    if problems:
        raise Failed("the dashboard did not render the fixture (" + "; ".join(problems) + "): open "
                     f"{url} in a browser and look at the console for an error")


def _capture(chrome: str, url: str, out: Path, phone: str | None = None) -> None:
    """The CAPTURES pictures (see _shoot); the phone ones use `phone` when given (see phone_url)."""
    _shoot(chrome, [(name, size, flags, phone if phone and size == SIZES["phone"] else url)
                    for name, size, flags in CAPTURES], out)


def _capture_focus(chrome: str, url: str, out: Path, phone: str | None = None) -> None:
    """The FOCUS_CAPTURES close-ups: the still-mode page with `&focus=spend` or `&focus=memory` added."""
    _shoot(chrome, [(name, size, flags, f"{phone if phone and size[0] == SIZES['phone'][0] else url}&focus={focus}")
                    for name, focus, size, flags in FOCUS_CAPTURES], out)


def _shoot(chrome: str, shots: list, out: Path) -> None:
    """One settled picture per (name, size, flags, url) in `shots` (see settle); the first failure stops with the
    command shown.

    Each capture goes to a fresh, empty folder of its own (OUT/.settle-*/N/NAME.png: the same file name as the
    picture, so a log of Chrome calls still says which picture each was for), so an old picture cannot pass for
    this one (see _chrome). The kept bytes are written to OUT/NAME.png and the temporary folder is removed,
    whatever happens, so no intermediate picture is left in OUT."""
    for name, size, flags, shot_url in shots:
        path = out / name
        path.unlink(missing_ok=True)          # an old picture must not pass for this one (see _chrome)
        scratch = Path(tempfile.mkdtemp(prefix=f".settle-{path.stem}-", dir=out))
        count = [0]

        def take(t: float, size=size, flags=flags, shot_url=shot_url, scratch=scratch, count=count) -> bytes:
            tmp = scratch / str(count[0]) / name
            count[0] += 1
            tmp.parent.mkdir()
            cmd = [*_base_cmd(chrome, size, int(round(t * 1000))), *flags, f"--screenshot={tmp}", shot_url]
            _chrome(cmd, lambda _r: tmp.is_file())
            if not tmp.is_file():
                raise Failed(f"Chrome exited 0 but wrote no {name}: `{' '.join(cmd)}`; check that this Chrome "
                             "supports --screenshot, or set WELD_CHROME to another one")
            return tmp.read_bytes()

        try:
            picture, settled = settle(take)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        path.write_bytes(picture)
        if not settled:
            print(f"{name} did not settle within {SETTLE_LIMIT_S}s; kept the last picture")


def page_file_url(page: Path) -> str:
    """The file:// URL of a standalone page, from its absolute path."""
    return page.resolve().as_uri()


def main_page(page: Path, out: Path) -> int:
    """Page mode: photograph one standalone HTML file at every size and theme in CAPTURES; no fixture, no server.

    The page carries its own made-up data, so the dashboard's render and width checks do not apply."""
    if not page.is_file():
        print(f"screenshot failed: {PAGE_ENV} names {page}, which is not a file: point it at an existing "
              "index.html (for example docs/design/concepts/NAME/index.html), or unset it to photograph the "
              "dashboard", file=sys.stderr)
        return 1
    out.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome()
    if chrome is None:
        print(SKIP)
        return 0
    try:
        _capture(chrome, page_file_url(page), out)
    except Failed as e:
        print(f"screenshot failed: {e}", file=sys.stderr)
        return 1
    print("wrote " + ", ".join(str(out / name) for name in SHOTS))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 2
    out = Path(args[0]).resolve()
    page = os.environ.get(PAGE_ENV, "").strip()
    if page:
        return main_page(Path(page), out)
    out.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome()
    if chrome is None:
        print(SKIP)
        return 0
    fixture = Path(tempfile.mkdtemp(prefix="factory-shots-"))
    proc = None
    try:
        make_fixture(fixture)
        proc = _start_server(fixture)
        base = _wait_for_server(proc)
        url = page_url(base)
        phone = phone_url(chrome, base)       # a phone layout wider than 390px stops here, before any picture
        _check_rendered(chrome, url)
        _capture(chrome, url, out, phone)
        _capture_focus(chrome, url, out, phone)
    except Failed as e:
        print(f"screenshot failed: {e}", file=sys.stderr)
        return 1
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()
        shutil.rmtree(fixture, ignore_errors=True)
    print("wrote " + ", ".join(str(out / name) for name in DASHBOARD_SHOTS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
