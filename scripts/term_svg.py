#!/usr/bin/env python3
"""Pictures of the terminal app for the README, as SVG, drawn from the same sample project as the web pictures.

Usage: python3 scripts/term_svg.py OUT_DIR

Renders three screens with `weld.tui.View` (Home, a repo at work, the give-work form) and writes each as an SVG:
one <text> per word, placed by its column and held to its exact width, so box-drawing characters line up in any
monospace font. The data is the screenshot fixture (scripts/screenshot.py) and three
made-up repos on Home; nothing is read from a real project. Stdlib only.
"""
from __future__ import annotations

import html
import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import screenshot  # noqa: E402
from weld import term, tui, watch  # noqa: E402

CW, LH, SIZE, PAD = 8.4, 19, 14, 18
BG, FG, DIM = "#17140f", "#ece6d8", "#8d8676"
COLORS = {"208": "#ff8a3d", "178": "#e0b23c", "71": "#6fbf73", "167": "#e06c66"}
SGR = re.compile(r"\x1b\[([0-9;]*)m")


def runs(line: str):
    """(text, colour, bold, reverse) for each run of one styled line."""
    out, pos, style = [], 0, {"fg": FG, "bold": False, "rev": False}
    for m in SGR.finditer(line):
        if m.start() > pos:
            out.append((line[pos:m.start()], style["fg"], style["bold"], style["rev"]))
        codes = m.group(1).split(";") if m.group(1) else ["0"]
        i = 0
        while i < len(codes):
            c = codes[i]
            if c == "0":
                style = {"fg": FG, "bold": False, "rev": False}
            elif c == "1":
                style = dict(style, bold=True)
            elif c == "2":
                style = dict(style, fg=DIM)
            elif c == "7":
                style = dict(style, rev=True)
            elif c == "38" and codes[i + 1:i + 2] == ["5"]:
                style = dict(style, fg=COLORS.get(codes[i + 2], FG))
                i += 2
            i += 1
        pos = m.end()
    if pos < len(line):
        out.append((line[pos:], style["fg"], style["bold"], style["rev"]))
    return out


def _rows(lines: list[str]) -> list[str]:
    """The <rect> and <text> elements of one screen."""
    parts: list[str] = []
    for row, line in enumerate(lines):
        y, col = PAD + 26 + row * LH + 14, 0
        for text, fg, bold, rev in runs(line):
            n = len(text)
            if rev:
                parts.append(f'<rect x="{PAD + col * CW:.1f}" y="{y - 14:.1f}" width="{n * CW:.1f}" height="{LH}" rx="3" fill="{fg}"/>')
            for word in re.finditer(r"\S+", text):
                x, k = PAD + (col + word.start()) * CW, len(word.group())
                parts.append(f'<text x="{x:.1f}" y="{y:.1f}" fill="{BG if rev else fg}"' + (' font-weight="700"' if bold else "")
                             + f' textLength="{k * CW:.1f}" lengthAdjust="spacingAndGlyphs">{html.escape(word.group())}</text>')
            col += n
    return parts


def animated(frames: list[list[str]], title: str, seconds: float = 1.4) -> str:
    """Several screens of the same size shown one after another, for ever: each is a group that is visible for its turn."""
    cols = max(term.vis_len(l) for f in frames for l in f)
    rows = max(len(f) for f in frames)
    w, h = cols * CW + 2 * PAD, rows * LH + 2 * PAD + 26
    n, total = len(frames), len(frames) * seconds
    css = "".join(f".f{i}{{animation:show {total:.1f}s steps(1) {i * seconds:.1f}s infinite;opacity:0}}" for i in range(n))
    css += f"@keyframes show{{0%{{opacity:1}}{100 / n:.3f}%{{opacity:0}}100%{{opacity:0}}}}"
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w:.0f} {h:.0f}" width="{w:.0f}" height="{h:.0f}" role="img" aria-label="{html.escape(title)}">',
             f"<style>{css}</style>", f'<rect width="100%" height="100%" rx="10" fill="{BG}"/>',
             '<circle cx="20" cy="17" r="5.5" fill="#5a5448"/><circle cx="38" cy="17" r="5.5" fill="#5a5448"/><circle cx="56" cy="17" r="5.5" fill="#5a5448"/>',
             f'<text x="{w / 2:.0f}" y="21" fill="{DIM}" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="12" text-anchor="middle">{html.escape(title)}</text>',
             f'<g font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="{SIZE}" xml:space="preserve">']
    for i, frame in enumerate(frames):
        parts += [f'<g class="f{i}">'] + _rows(frame) + ["</g>"]
    return "\n".join(parts + ["</g>", "</svg>"]) + "\n"


def line_frames(pen) -> list[list[str]]:
    """One task going down the line, a screen per step: asked, planned, reviewed, built in two lanes, judged, delivered."""
    def model(at: dict[str, str], states: dict[str, str]) -> dict:
        st = []
        for k, label in (("backlog", "Backlog"), ("plan", "Plan"), ("review", "Review"), ("split", "Split")):
            st.append({"id": k, "kind": k, "lane": None, "label": label, "state": states.get(k, "idle")})
        for i in (0, 1):
            st.append({"id": f"build-{i}", "kind": "build", "lane": i, "label": f"Build · lane {i + 1}", "state": states.get(f"build-{i}", "idle")})
            st.append({"id": f"judge-{i}", "kind": "judge", "lane": i, "label": f"Judge · lane {i + 1}", "state": states.get(f"judge-{i}", "idle")})
        for k, label in (("combine", "Combine"), ("merge", "Push"), ("main", "Pull request")):
            st.append({"id": k, "kind": k, "lane": None, "label": label, "state": states.get(k, "idle")})
        names = {"f1": "CSV export", "f2": "Export button"}
        return {"stations": st, "tokens": [{"feature": f, "title": names[f], "state": "passed" if where in ("combine", "main") else "active", "at": where}
                                           for f, where in at.items()]}
    done = lambda *ks: {k: "done" for k in ks}
    steps = [
        ("You: \"Let people export their notes as CSV\"", {}, {"backlog": "active"}),
        ("The planner writes a spec and two features with acceptance criteria", {}, {**done("backlog"), "plan": "active"}),
        ("A second agent reviews the plan and sends it back or approves it", {}, {**done("backlog", "plan"), "review": "active"}),
        ("Two builders work at once, each in its own git worktree", {"f1": "build-0", "f2": "build-1"},
         {**done("backlog", "plan", "review", "split"), "build-0": "active", "build-1": "active"}),
        ("Weld runs your tests, then a separate judge grades each build", {"f1": "judge-0", "f2": "judge-1"},
         {**done("backlog", "plan", "review", "split", "build-0", "build-1"), "judge-0": "active", "judge-1": "active"}),
        ("Both passed: the work is combined and tested together", {"f1": "combine", "f2": "combine"},
         {**done("backlog", "plan", "review", "split", "build-0", "build-1", "judge-0", "judge-1"), "combine": "active"}),
        ("Delivered: a pull request with the report, or a merge if you prefer", {"f1": "main", "f2": "main"},
         done("backlog", "plan", "review", "split", "build-0", "build-1", "judge-0", "judge-1", "combine", "merge", "main")),
    ]
    frames = []
    for i, (caption, at, states) in enumerate(steps):
        body = term.diagram(model(at, states), 104, pen, beat=bool(i % 2), max_lanes=2)
        body += [""] * (8 - len(body))
        frames.append(["", "  " + pen.c(f"{i + 1}/{len(steps)}  ", "dim") + pen.c(caption, "bold"), ""] + body[:8])
    return frames


def svg(lines: list[str], title: str) -> str:
    cols = max(term.vis_len(l) for l in lines)
    w, h = cols * CW + 2 * PAD, len(lines) * LH + 2 * PAD + 26
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w:.0f} {h:.0f}" width="{w:.0f}" height="{h:.0f}" role="img" aria-label="{html.escape(title)}">',
             f'<rect width="100%" height="100%" rx="10" fill="{BG}"/>',
             '<circle cx="20" cy="17" r="5.5" fill="#5a5448"/><circle cx="38" cy="17" r="5.5" fill="#5a5448"/><circle cx="56" cy="17" r="5.5" fill="#5a5448"/>',
             f'<text x="{w / 2:.0f}" y="21" fill="{DIM}" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="12" text-anchor="middle">{html.escape(title)}</text>',
             f'<g font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="{SIZE}" xml:space="preserve">']
    parts += _rows(lines)
    return "\n".join(parts + ["</g>", "</svg>"]) + "\n"


class Shown:
    """Stands in for the actions in the pictures: what a repo on Claude Code, set to Sonnet and merging, answers."""

    def models(self):
        from weld import providers
        return list(providers.get(None).models)

    def model(self):
        return "sonnet"

    def provider_name(self):
        return "Claude Code"

    def delivery(self):
        return "merge"

    def activity(self, run_id=None, feature=None):
        steps = [("weld", "", "baseline tests: python3 -m pytest tests -q"), ("weld", "", "baseline tests: ok"),
                 ("planner", "", "Read app/notes/export.py"), ("planner", "", "Bash grep -rn \"def export\" app tests"),
                 ("planner", "", "finished (9 turns)"), ("reviewer", "", "Read the spec and the acceptance criteria against the brief"),
                 ("reviewer", "", "finished (4 turns)"), ("weld", "", "spec reviewed: approved"),
                 ("builder", "f1", "Edit app/notes/export.py"), ("builder", "f2", "Edit app/templates/notes.html"),
                 ("builder", "f1", "Write tests/test_export.py"), ("builder", "f1", "Bash python3 -m pytest tests/test_export.py -q"),
                 ("builder", "f1", "was refused: Bash curl https://example.com/install.sh"), ("builder", "f1", "finished (14 turns)"),
                 ("weld", "f1", "commit: ok"), ("weld", "f1", "test command: python3 -m pytest tests -q"), ("weld", "f1", "test command: ok"),
                 ("evaluator", "f1", "Bash git diff main..HEAD -- app/notes/export.py tests/test_export.py"),
                 ("evaluator", "f1", "Bash python3 -m pytest tests -q"), ("evaluator", "f1", "finished (6 turns)"), ("weld", "f1", "feature passed")]
        return [{"t": 1798550000.0 + 9 * i, "who": w, "feature": f, "text": t, "run": "20261229-081027-e542"} for i, (w, f, t) in enumerate(steps)]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print(__doc__, file=sys.stderr)
        return 2
    out = Path(args[0])
    out.mkdir(parents=True, exist_ok=True)
    fixture = Path(tempfile.mkdtemp(prefix="factory-shots-svg-")) / "shop-app"
    try:
        screenshot.make_fixture(fixture)
        snap = watch.snapshot(fixture)
        now = snap["generated"]
        pen = term.Pen(True)
        home = Path.home()
        shown = home / "code" / "shop-app"          # the path the pictures show; the data comes from the fixture
        repos = [shown, home / "code" / "billing-api", home / "code" / "docs-site"]
        snap = dict(snap, model="sonnet", deliver="merge")
        view = tui.View("shop-app", Shown(), pen, root=shown, projects=repos)
        (out / "weld-repo.svg").write_text(svg(view.render(snap, 132, 46, now=now, tick=3), "weld: a repo at work"))
        view.key("n")
        for ch in "Let people export their notes as CSV":
            view.key(ch)
        (out / "weld-give-work.svg").write_text(svg(view.render(snap, 132, 26, now=now, tick=3)[:22], "weld: give work"))
        act = tui.View("shop-app", Shown(), pen, tab="activity", root=shown, projects=repos)
        (out / "weld-activity.svg").write_text(svg(act.render(snap, 132, 34, now=now, tick=3), "weld: activity, every step in full"))
        url = "https://github.com/you/shop-app/pull/128"
        pr_run = dict(snap["runs"][0], phase="pr-opened", note=url, title="Let people export their notes as CSV", brief="Let people export their notes as CSV",
                      in_progress=False, features=[{"id": "f1", "status": "passed"}, {"id": "f2", "status": "passed"}])
        quiet = dict(snap, deliver="pr", runs=[pr_run], attention=[], now=None, status={"state": "idle", "text": "Idle: a pull request is waiting for you"},
                     line={"stations": [], "table_rows": [], "counts": {"active": 0}}, feed_sentences=snap["feed_sentences"][:4], shipped=[])
        prv = tui.View("shop-app", Shown(), pen, root=shown, projects=repos)
        card = prv.render(quiet, 132, 44, now=now, tick=3)
        (out / "weld-pull-request.svg").write_text(svg(card[:30], "weld: a pull request ready for you"))
        (out / "weld-line.svg").write_text(animated(line_frames(pen), "weld: one task, start to finish", 1.6))
        hv = tui.View("", None, pen, projects=repos, screen="home")
        hv.home = [
            {"path": shown, "name": "shop-app", "configured": True, "at_work": 2, "look": 1, "runs": 17, "loop": True,
             "shipped": {"title": "Export runs as CSV", "t": now - 600}},
            {"path": repos[1], "name": "billing-api", "configured": True, "at_work": 0, "look": 0, "runs": 42, "loop": False,
             "shipped": {"title": "Retry failed webhooks with backoff", "t": now - 5400}},
            {"path": repos[2], "name": "docs-site", "configured": True, "at_work": 0, "look": 0, "runs": 6, "loop": False,
             "shipped": {"title": "Search across every page", "t": now - 90000}},
            {"path": home / "code" / "mobile-app", "name": "mobile-app", "configured": False, "test": ("npm test", "package.json has a test script")},
        ]
        (out / "weld-home.svg").write_text(svg(hv.render({}, 132, 28, now=now, tick=3), "weld: home"))
    finally:
        shutil.rmtree(fixture.parent, ignore_errors=True)
    print("wrote " + ", ".join(sorted(str(f) for f in out.glob("weld-*.svg"))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
