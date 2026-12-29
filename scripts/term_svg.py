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


def svg(lines: list[str], title: str) -> str:
    cols = max(term.vis_len(l) for l in lines)
    w, h = cols * CW + 2 * PAD, len(lines) * LH + 2 * PAD + 26
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w:.0f} {h:.0f}" width="{w:.0f}" height="{h:.0f}" role="img" aria-label="{html.escape(title)}">',
             f'<rect width="100%" height="100%" rx="10" fill="{BG}"/>',
             '<circle cx="20" cy="17" r="5.5" fill="#5a5448"/><circle cx="38" cy="17" r="5.5" fill="#5a5448"/><circle cx="56" cy="17" r="5.5" fill="#5a5448"/>',
             f'<text x="{w / 2:.0f}" y="21" fill="{DIM}" font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="12" text-anchor="middle">{html.escape(title)}</text>',
             f'<g font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,monospace" font-size="{SIZE}" xml:space="preserve">']
    for row, line in enumerate(lines):
        y, col = PAD + 26 + row * LH + 14, 0
        for text, fg, bold, rev in runs(line):
            n = len(text)
            if rev:
                parts.append(f'<rect x="{PAD + col * CW:.1f}" y="{y - 14:.1f}" width="{n * CW:.1f}" height="{LH}" rx="3" fill="{fg}"/>')
            for word in re.finditer(r"\S+", text):      # a word at a time: spaces are positions, never characters to stretch
                x, k = PAD + (col + word.start()) * CW, len(word.group())
                parts.append(f'<text x="{x:.1f}" y="{y:.1f}" fill="{BG if rev else fg}"' + (' font-weight="700"' if bold else "")
                             + f' textLength="{k * CW:.1f}" lengthAdjust="spacingAndGlyphs">{html.escape(word.group())}</text>')
            col += n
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
    print("wrote " + ", ".join(str(out / n) for n in ("weld-home.svg", "weld-repo.svg", "weld-give-work.svg")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
