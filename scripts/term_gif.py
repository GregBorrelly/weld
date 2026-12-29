#!/usr/bin/env python3
"""A recording of the terminal app in use, as a GIF and as full-size pictures of its main screens.

Usage: python3 scripts/term_gif.py OUT_DIR

Drives the real `weld.tui.View` with the keys a person presses (open a repo from Home, type a task into the form,
choose a pull request, send it) and then with the states a run goes through (planned, reviewed, built in two
lanes, judged, delivered). Every frame is the app's own drawing; only the project behind it is made up.

Each frame is written as an SVG (scripts/term_svg.py), photographed by headless Chrome and put into one GIF with
Pillow. Chrome and Pillow are needed for the GIF only (`pip install pillow`); without them the script still writes
the still pictures as SVG and says what it skipped. The stills are 116 columns wide, so their text stays readable
at the width a README is shown.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import screenshot  # noqa: E402
import term_svg  # noqa: E402
from weld import term, tui, watch  # noqa: E402

COLS, ROWS = 116, 34
TASK = "Let people export their notes as CSV"
RUN = "20261229-081027-e542"
URL = "https://github.com/you/shop-app/pull/128"


class Session(term_svg.Shown):
    """The actions behind the recording: they answer as a repo would at each point of the run."""

    def __init__(self, now: float):
        self.now, self.stage, self.mode = now, 0, "merge"

    def delivery(self):
        return self.mode

    def asked(self):
        if not self.stage:
            return []
        last = {1: "the planner is reading the code", 2: "the plan is being reviewed", 3: "two builders are at work",
                4: "two builders are at work", 5: "the judge is checking each build"}.get(self.stage, "")
        return [{"task": TASK, "t": self.now - 12 * self.stage, "last": last}]

    def activity(self, run_id=None, feature=None):
        rows = super().activity(run_id, feature)
        return rows[: {0: 0, 1: 4, 2: 8, 3: 12, 4: 14, 5: 20}.get(self.stage, len(rows))]


def stations(states: dict[str, str], pr: bool) -> list[dict]:
    out = [{"id": k, "kind": k, "lane": None, "label": label, "state": states.get(k, "idle")}
           for k, label in (("backlog", "Backlog"), ("plan", "Plan"), ("review", "Review"), ("split", "Split"))]
    for i in (0, 1):
        out.append({"id": f"build-{i}", "kind": "build", "lane": i, "label": f"Build · lane {i + 1}", "state": states.get(f"build-{i}", "idle")})
        out.append({"id": f"judge-{i}", "kind": "judge", "lane": i, "label": f"Judge · lane {i + 1}", "state": states.get(f"judge-{i}", "idle")})
    return out + [{"id": k, "kind": k, "lane": None, "label": label, "state": states.get(k, "idle")}
                  for k, label in (("combine", "Combine"), ("merge", "Push" if pr else "Merge"), ("main", "PR" if pr else "Main"))]


def at_stage(base: dict, stage: int, now: float) -> dict:
    """The snapshot of the made-up repo at one point of its run: 0 idle, 1 planning, 2 review, 3 building, 5 judging, 6 delivered."""
    done = lambda *ks: {k: "done" for k in ks}
    names = {"f1": "CSV export", "f2": "Export button"}
    feats = lambda status: [{"id": f, "title": t, "status": status, "attempts": 1 if status != "pending" else 0} for f, t in names.items()]
    run = {"id": RUN, "brief": TASK, "title": TASK, "phase": "planning", "note": "", "badge": "building", "in_progress": True,
           "day_label": "Today", "duration_s": 15.0 * stage, "cost_usd": 0.12 * stage, "features": []}
    snap = dict(base, deliver="pr", model="sonnet", attention=[], shipped=[], loop=None, generated=now,
                window={"fraction": 0.08 + 0.02 * stage, "resets": "resets at 13:20, in 4h46m", "over": False},
                spend={"spent": 0.12 * stage, "label": ""}, next_up={"items": [], "remaining": 0},
                summary={"merged_today": 0, "features_passed": 0, "features_built": 0, "runs_today": 1 if stage else 0, "failed_today": 0},
                overall=[{"key": "merged", "value": "5 runs"}, {"key": "first_pass", "value": "84%", "previous": "72%", "trend": "up"}])
    line = {"lanes_text": "", "counts": {"active": 0}, "counts_text": "", "table_rows": [], "tokens": [], "caption": ""}
    feed = [(0, f'New run: "{TASK}"')]
    if stage == 0:
        return dict(snap, status={"state": "idle", "text": "Idle"}, runs=[], now=None, feed_sentences=[],
                    line=dict(line, stations=stations({}, True), caption="Nothing is on the line right now."))
    if stage == 1:
        states, text = {**done("backlog"), "plan": "active"}, "Running: planning, 12 seconds in"
        now_card = {"id": RUN, "title": TASK, "role": "the planner", "sentence": "The planner is reading app/notes/export.py", "since": now - 12}
        feed += [(4, f'The planner is planning "{TASK}"')]
    elif stage == 2:
        states, text = {**done("backlog", "plan"), "review": "active"}, "Running: the plan is being reviewed"
        now_card = {"id": RUN, "title": TASK, "role": "the reviewer", "sentence": "The reviewer is checking the plan against the task", "since": now - 6}
        feed += [(4, f'The planner is planning "{TASK}"'), (22, "The plan has 2 features; a second agent is reviewing it")]
    elif stage in (3, 4):
        states = {**done("backlog", "plan", "review", "split"), "build-0": "active", "build-1": "active"}
        text, now_card = "Running: building 2 features at once", None
        run.update(phase="building", features=feats("building"))
        line.update(tokens=[{"feature": "f1", "title": names["f1"], "state": "active", "at": "build-0"}, {"feature": "f2", "title": names["f2"], "state": "active", "at": "build-1"}],
                    counts={"active": 2}, counts_text="2 being worked on", lanes_text="2 lanes in use",
                    table_rows=[{"item": f"{RUN}:f1", "work": "f1 · CSV export", "step": "building", "who": "the builder", "doing": "editing app/notes/export.py", "attempt": 1, "since": now - 31, "state": "active"},
                                {"item": f"{RUN}:f2", "work": "f2 · Export button", "step": "building", "who": "the builder", "doing": "editing app/templates/notes.html", "attempt": 1, "since": now - 29, "state": "active"}])
        feed += [(22, "The reviewer approved the plan"), (30, "Two builders started, each in its own worktree")]
    elif stage == 5:
        states = {**done("backlog", "plan", "review", "split", "build-0", "build-1"), "judge-0": "active", "judge-1": "active"}
        text, now_card = "Running: the judge is checking 2 builds", None
        run.update(phase="building", features=feats("evaluating"))
        line.update(tokens=[{"feature": "f1", "title": names["f1"], "state": "active", "at": "judge-0"}, {"feature": "f2", "title": names["f2"], "state": "active", "at": "judge-1"}],
                    counts={"active": 2}, counts_text="2 being worked on", lanes_text="2 lanes in use",
                    table_rows=[{"item": f"{RUN}:f1", "work": "f1 · CSV export", "step": "judging", "who": "the evaluator", "doing": "running python3 -m pytest tests -q", "attempt": 1, "since": now - 9, "state": "active"},
                                {"item": f"{RUN}:f2", "work": "f2 · Export button", "step": "judging", "who": "the evaluator", "doing": "reading the change against 5 criteria", "attempt": 1, "since": now - 7, "state": "active"}])
        feed += [(30, "Two builders started, each in its own worktree"), (62, "Your tests pass on both builds; the judge is checking them")]
    else:
        states = done("backlog", "plan", "review", "split", "build-0", "build-1", "judge-0", "judge-1", "combine", "merge", "main")
        text, now_card = "Idle: a pull request is waiting for you", None
        run.update(phase="pr-opened", note=URL, badge="pr-opened", in_progress=False, features=feats("passed"))
        line.update(caption="Delivered")
        snap["summary"] = dict(snap["summary"], features_passed=2, features_built=2)
        feed += [(62, 'The judge passed "CSV export" (10/10)'), (64, 'The judge passed "Export button" (10/10)'), (71, f'"{TASK}": pull request opened')]
        return dict(snap, status={"state": "idle", "text": text}, runs=[run], now=None, line=dict(line, stations=stations(states, True)),
                    feed_sentences=[{"t": now - 80 + t, "text": s} for t, s in reversed(feed)])
    return dict(snap, status={"state": "running", "text": text}, runs=[run], now=now_card, line=dict(line, stations=stations(states, True)),
                feed_sentences=[{"t": now - 80 + t, "text": s} for t, s in reversed(feed)])


def record(base: dict, now: float) -> list[tuple[str, list[str], float, str | None]]:
    """(caption, the screen, seconds on screen, name of the still to keep or None) for each frame."""
    pen = term.Pen(True)
    home = Path.home()
    shown = home / "code" / "shop-app"
    repos = [shown, home / "code" / "billing-api", home / "code" / "docs-site"]
    actions = Session(now)
    v = tui.View("", actions, pen, projects=repos, screen="home")
    v.home = [
        {"path": shown, "name": "shop-app", "configured": True, "at_work": 0, "look": 0, "runs": 17, "loop": False, "shipped": {"title": "Search across every note", "t": now - 5400}},
        {"path": repos[1], "name": "billing-api", "configured": True, "at_work": 0, "look": 0, "runs": 42, "loop": False, "shipped": {"title": "Retry failed webhooks with backoff", "t": now - 90000}},
        {"path": repos[2], "name": "docs-site", "configured": True, "at_work": 0, "look": 0, "runs": 6, "loop": False, "shipped": {"title": "Search across every page", "t": now - 180000}},
        {"path": home / "code" / "mobile-app", "name": "mobile-app", "configured": False, "test": ("npm test", "package.json has a test script")},
    ]
    out: list[tuple[str, list[str], float, str | None]] = []
    tick = [0]

    def shot(caption: str, snap: dict, seconds: float, still: str | None = None) -> None:
        tick[0] += 1
        out.append((caption, v.render(snap, COLS, ROWS, now=now, tick=tick[0]), seconds, still))

    idle = at_stage(base, 0, now)
    shot("weld: every repo, and what each is doing", {}, 2.2, "home")
    v.key("\r")                                            # open shop-app
    v.message = ""
    shot("open a repo", idle, 1.6)
    v.key("n")
    shot("n: give it work", idle, 1.0)
    typed = ""
    for chunk in ("Let people ", "export their ", "notes ", "as CSV"):
        typed += chunk
        v.fields["task"] = typed
        shot("type the task, in your own words", idle, 0.45)
    v.focus = 3
    shot("choose what happens when it passes", idle, 0.9)
    v.fields["deliver"] = "pr"
    actions.mode = "pr"
    shot("a pull request, this time", dict(idle, deliver="pr"), 1.4, "form")
    v.mode, v.focus = "browse", 0                          # Enter
    v.fields["task"] = ""
    v.message, v.message_style = "started; it appears on the line in a moment", "active"
    actions.stage = 1
    shot("enter: it starts", at_stage(base, 1, now), 1.6)
    v.message = ""
    shot("the planner writes a spec with acceptance criteria", at_stage(base, 1, now), 1.4)
    actions.stage = 2
    shot("a second agent reviews the plan", at_stage(base, 2, now), 1.6)
    actions.stage = 3
    shot("two builders at once, each in its own worktree", at_stage(base, 3, now), 1.2)
    shot("two builders at once, each in its own worktree", at_stage(base, 3, now), 1.2, "building")
    v.key("5")
    actions.stage = 4
    shot("Activity: every step, in full, as it happens", at_stage(base, 4, now), 2.4, "activity")
    v.key("1")
    actions.stage = 5
    shot("your tests run, then a separate judge grades each build", at_stage(base, 5, now), 1.2)
    shot("your tests run, then a separate judge grades each build", at_stage(base, 5, now), 1.2)
    actions.stage = 6
    shot("delivered: a pull request, with the whole story", at_stage(base, 6, now), 4.0, "pull-request")
    return out


def find_chrome() -> str | None:
    return screenshot.find_chrome()


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print(__doc__, file=sys.stderr)
        return 2
    out = Path(args[0])
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="factory-shots-gif-"))
    try:
        screenshot.make_fixture(work / "shop-app")
        base = watch.snapshot(work / "shop-app")
        frames = record(base, base["generated"])
        svgs = []
        for i, (caption, lines, seconds, still) in enumerate(frames):
            text = term_svg.svg(lines, caption)
            svgs.append((work / f"frame-{i:02d}.svg", seconds))
            svgs[-1][0].write_text(text)
            if still:
                (out / f"weld-{still}.svg").write_text(text)
        chrome = find_chrome()
        try:
            from PIL import Image
        except ImportError:
            Image = None
        if not chrome or Image is None:
            print("wrote the stills; no GIF: " + ("Chrome was not found" if not chrome else "Pillow is not installed (pip install pillow)"))
            return 0
        w = int(COLS * term_svg.CW + 2 * term_svg.PAD)
        h = int(ROWS * term_svg.LH + 2 * term_svg.PAD + 26)
        images, durations = [], []
        for path, seconds in svgs:
            png = path.with_suffix(".png")
            subprocess.run([chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                            f"--window-size={w},{h}", "--default-background-color=17140fff", f"--screenshot={png}", path.as_uri()],
                           capture_output=True, timeout=120)
            if not png.exists():
                print(f"no GIF: Chrome did not photograph {path.name}")
                return 1
            images.append(Image.open(png).convert("RGB"))
            durations.append(int(seconds * 1000))
        sheet = Image.new("RGB", (w, h * len(images)))          # one palette from every frame, so no screen loses its colours
        for i, im in enumerate(images):
            sheet.paste(im, (0, i * h))
        palette = sheet.quantize(colors=96, method=Image.Quantize.MEDIANCUT)
        quantized = [im.quantize(palette=palette, dither=Image.Dither.NONE) for im in images]
        gif = out / "weld-demo.gif"
        quantized[0].save(gif, save_all=True, append_images=quantized[1:], duration=durations, loop=0, optimize=True)
        print(f"wrote {gif} ({gif.stat().st_size // 1024} KB, {len(images)} frames, {w}x{h}) and the stills")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
