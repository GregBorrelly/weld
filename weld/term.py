"""Drawing in a terminal: styled text, a canvas, and the factory line as characters.

The pieces `weld.tui` builds the terminal dashboard from. Everything here is pure: it returns strings and
touches no terminal. `diagram` draws the line model that `weld.line` computes, the same model the web page
draws, so the two views show the same stations, lanes and features. Standard library only.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import time
from pathlib import Path

TABS = ("diagram", "table", "memory")
MIN_WIDTH = 60
POLL_S = 2.0          # a fresh snapshot this often, as the web page does
TICK_S = 0.5          # a redraw this often, for clocks and the beat
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# One live orange for work happening now and four state colours, as on the web page.
CODES = {"active": "38;5;208", "slow": "38;5;178", "passed": "38;5;71", "failed": "38;5;167", "idle": "2",
         "done": "", "dim": "2", "bold": "1", "tab": "7", "head": "1",
         "warn": "38;5;178", "brand": "1;38;5;208", "sel": "1;38;5;208", "warntag": "7;38;5;178"}
GLYPHS = {"done": "●", "active": "◉", "beat": "◎", "slow": "◐", "idle": "○", "failed": "✕", "passed": "●",
          "h": "─", "v": "│", "tl": "╭", "bl": "╰", "tr": "╮", "br": "╯", "lt": "├", "rt": "┤", "x": "┼",
          "dot": "·", "ell": "…", "ok": "✓", "no": "✕", "sq": "■", "bar": "━", "rail": "─", "cur": "▎",
          "up": "↑", "down": "↓", "spin": "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", "caret": "█", "crumb": "›", "hollow": "□"}
ASCII = {"done": "o", "active": "@", "beat": "O", "slow": "~", "idle": ".", "failed": "x", "passed": "o",
         "h": "-", "v": "|", "tl": "+", "bl": "+", "tr": "+", "br": "+", "lt": "+", "rt": "+", "x": "+",
         "dot": "-", "ell": "~", "ok": "+", "no": "x", "sq": "#", "bar": "=", "rail": "-", "cur": ">",
         "up": "^", "down": "v", "spin": "|/-\\", "caret": "_", "crumb": ">", "hollow": "o"}
BADGE_STATE = {"merged": "passed", "pr-opened": "passed", "failed": "failed", "paused": "slow", "building": "active", "planning": "active",
               "stopped": "idle"}


class Pen:
    """How to draw: with colour or without, with box-drawing characters or plain ASCII."""

    def __init__(self, color: bool = True, unicode: bool = True):
        self.color, self.g = color, (GLYPHS if unicode else ASCII)

    def c(self, text: str, style: str) -> str:
        code = CODES.get(style, style)
        return f"\x1b[{code}m{text}\x1b[0m" if self.color and code and text else text


def vis_len(text: str) -> int:
    return len(ANSI.sub("", text))


def clip(text: str, width: int, ell: str = "…") -> str:
    """Plain text cut to `width` characters, ending in an ellipsis when something was cut."""
    text = " ".join(str(text).split())
    if width <= 0:
        return ""
    return text if len(text) <= width else text[: max(0, width - 1)].rstrip() + ell


def ago(seconds: float | None) -> str:
    """A short duration: 58s, 4m, 1h02m, 3d."""
    if seconds is None:
        return ""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d"


def _num(value) -> float | None:
    try:
        return None if value is None or isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _clock(t, now: float | None = None) -> str:
    """HH:MM for a time today, the day and month for an older one; always six characters wide."""
    t = _num(t)
    if not t:
        return " " * 6
    lt, ln = time.localtime(t), time.localtime(time.time() if now is None else now)
    return (time.strftime("%H:%M", lt) if lt[:3] == ln[:3] else time.strftime("%d %b", lt)).ljust(6)


def _sides(left: str, right: str, width: int) -> str:
    """`left` and `right` on one line of `width`; the right part gives way first."""
    gap = width - vis_len(left) - vis_len(right)
    if gap < 2:
        return left
    return left + " " * gap + right


class Canvas:
    """A grid of styled characters for the diagram."""

    def __init__(self, width: int, height: int):
        self.w, self.h = width, height
        self.cells = [[(" ", "")] * width for _ in range(height)]

    def put(self, x: int, y: int, text: str, style: str = "") -> None:
        if not 0 <= y < self.h:
            return
        for i, ch in enumerate(text):
            if 0 <= x + i < self.w:
                self.cells[y][x + i] = (ch, style)

    def centre(self, x: int, y: int, text: str, style: str = "", lo: int = 0, hi: int | None = None) -> None:
        """`text` centred on column x, kept inside [lo, hi)."""
        hi = self.w if hi is None else hi
        text = clip(text, max(0, hi - lo))
        start = min(max(lo, x - len(text) // 2), max(lo, hi - len(text)))
        self.put(start, y, text, style)

    def lines(self, pen: Pen) -> list[str]:
        out = []
        for row in self.cells:
            parts, run, style = [], "", None
            for ch, st in row:
                if st != style and run:
                    parts.append(pen.c(run, style or ""))
                    run = ""
                style = st
                run += ch
            if run:
                parts.append(pen.c(run, style or ""))
            out.append("".join(parts).rstrip())
        return out


def _station_mark(pen: Pen, state: str, beat: bool) -> tuple[str, str]:
    if state == "active":
        return (pen.g["beat"] if beat else pen.g["active"]), "active"
    return pen.g.get(state, pen.g["idle"]), state if state in CODES else "idle"


def _tokens_at(line: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for t in line.get("tokens") or []:
        if isinstance(t, dict) and t.get("at"):
            out.setdefault(str(t["at"]), []).append(t)
    return out


def _token_text(tokens: list[dict], width: int, titled: bool) -> tuple[str, str]:
    """The features sitting at one station, and the style of the busiest of them."""
    if not tokens:
        return "", ""
    order = ("active", "slow", "failed", "passed", "idle")
    state = min((str(t.get("state") or "idle") for t in tokens), key=lambda s: order.index(s) if s in order else 9)
    if titled and len(tokens) == 1:
        t = tokens[0]
        return clip(f"{t.get('feature', '')} {t.get('title', '')}".strip(), width), state
    return clip(" ".join(str(t.get("feature", "")) for t in tokens), width), state


def diagram(line: dict, width: int, pen: Pen, beat: bool = False, max_lanes: int = 4) -> list[str]:
    """The factory line: stations left to right, lanes that split and rejoin, one name per feature where it is.

    Team stations (researcher, designer, product manager) are a row of their own above the line. More lanes
    than `max_lanes` are cut to the busy ones first, with a line saying how many are not shown."""
    stations = [s for s in line.get("stations") or [] if isinstance(s, dict)]
    if not stations:
        return [pen.c("  nothing on the line", "dim")]
    g, at = pen.g, _tokens_at(line)
    out: list[str] = []
    team = [s for s in stations if s.get("kind") in ("research", "design", "pm")]
    if team:
        parts = []
        for s in team:
            mark, style = _station_mark(pen, str(s.get("state")), beat)
            parts.append(pen.c(mark, style) + " " + pen.c(str(s.get("label", "")), "" if s.get("state") != "idle" else "dim"))
        out += ["  " + pen.c("Team  ", "dim") + "   ".join(parts), ""]
    stations = [s for s in stations if s not in team]
    lane_st = [s for s in stations if s.get("kind") in ("build", "judge")]
    main = [s for s in stations if s not in lane_st]
    lane_ids = sorted({int(s.get("lane") or 0) for s in lane_st})
    hidden = 0
    if len(lane_ids) > max_lanes:
        busy = [i for i in lane_ids if any(at.get(str(s.get("id"))) for s in lane_st if int(s.get("lane") or 0) == i)]
        keep = (busy + [i for i in lane_ids if i not in busy])[:max_lanes]
        hidden, lane_ids = len(lane_ids) - len(keep), sorted(keep)
    kinds = [s.get("kind") for s in main]
    margin = 5
    if not lane_ids or "split" not in kinds or "combine" not in kinds:
        cv = Canvas(width, 3)
        n = len(main)
        xs = [margin + (width - 2 * margin - 1) * i // max(1, n - 1) for i in range(n)] if n > 1 else [width // 2]
        cv.put(xs[0], 1, g["h"] * (xs[-1] - xs[0] + 1), "dim")
        slot = max(4, (width - 2 * margin) // max(1, n))
        for s, x in zip(main, xs):
            mark, style = _station_mark(pen, str(s.get("state")), beat)
            cv.put(x, 1, mark, style)
            cv.centre(x, 0, str(s.get("label", "")), "" if s.get("state") != "idle" else "dim", x - slot // 2, x + slot // 2 + 1)
            text, st = _token_text(at.get(str(s.get("id")), []), slot, False)
            cv.centre(x, 2, text, st, x - slot // 2, x + slot // 2 + 1)
        return out + cv.lines(pen)

    n = len(lane_ids)
    rows = 3 * n
    main_y = 3 * (n // 2) + 1 if n % 2 else 3 * (n // 2)
    cv = Canvas(width, rows + (1 if n % 2 == 0 else 0))
    pre, post = main[: kinds.index("split") + 1], main[kinds.index("combine"):]
    x_split, x_comb = int(width * 0.36), int(width * 0.72)
    pre_x = [margin + (x_split - margin) * i // max(1, len(pre) - 1) for i in range(len(pre))] if len(pre) > 1 else [x_split]
    post_x = [x_comb + (width - margin - 1 - x_comb) * i // max(1, len(post) - 1) for i in range(len(post))] if len(post) > 1 else [x_comb]
    xl, xr = x_split + 3, x_comb - 3                      # where the lanes leave and rejoin
    x_build, x_judge = xl + (xr - xl) * 27 // 100, xl + (xr - xl) * 73 // 100
    track_rows = [3 * i + 1 for i in range(n)]
    # The main line, then the lanes.
    cv.put(pre_x[0], main_y, g["h"] * (xl - pre_x[0]), "dim")
    cv.put(xr + 1, main_y, g["h"] * (post_x[-1] - xr), "dim")
    if n == 1:
        cv.put(xl, main_y, g["h"] * (xr - xl + 1), "dim")
    else:
        for y in range(track_rows[0], track_rows[-1] + 1):
            cv.put(xl, y, g["v"], "dim")
            cv.put(xr, y, g["v"], "dim")
        if main_y not in track_rows:
            cv.put(xl, main_y, g["rt"], "dim")
            cv.put(xr, main_y, g["lt"], "dim")
        for i, y in enumerate(track_rows):
            cv.put(xl + 1, y, g["h"] * (xr - xl - 1), "dim")
            first, last = i == 0, i == n - 1
            cv.put(xl, y, g["tl"] if first else g["bl"] if last else (g["x"] if y == main_y else g["lt"]), "dim")
            cv.put(xr, y, g["tr"] if first else g["br"] if last else (g["x"] if y == main_y else g["rt"]), "dim")
    half = max(6, (x_judge - x_build) // 2 - 1)
    for i, lane in enumerate(lane_ids):
        y = track_rows[i]
        for s in lane_st:
            if int(s.get("lane") or 0) != lane:
                continue
            x = x_build if s.get("kind") == "build" else x_judge
            lo, hi = max(xl + 1, x - half), min(xr, x + half + 1)
            mark, style = _station_mark(pen, str(s.get("state")), beat)
            cv.put(x, y, mark, style)
            label = str(s.get("label", "")).replace(" · lane ", " ").replace(" - lane ", " ")
            cv.centre(x, y - 1, label, "" if s.get("state") != "idle" else "dim", lo, hi)
            text, st = _token_text(at.get(str(s.get("id")), []), hi - lo, True)
            cv.centre(x, y + 1, text, st, lo, hi)
    for group, xs, lo_all, hi_all in ((pre, pre_x, 0, xl), (post, post_x, xr + 1, width)):
        slot = max(4, (hi_all - lo_all) // max(1, len(group)))
        for s, x in zip(group, xs):
            mark, style = _station_mark(pen, str(s.get("state")), beat)
            cv.put(x, main_y, mark, style)
            lo, hi = max(lo_all, x - slot // 2), min(hi_all, x + slot // 2 + 1)
            cv.centre(x, main_y - 1, str(s.get("label", "")), "" if s.get("state") != "idle" else "dim", lo, hi)
            text, st = _token_text(at.get(str(s.get("id")), []), hi - lo, False)
            cv.centre(x, main_y + 1, text, st, lo, hi)
    drawn = cv.lines(pen)
    while drawn and not drawn[-1].strip():
        drawn.pop()
    out += drawn
    if hidden:
        out.append(pen.c(f"  and {hidden} more lane{'s' if hidden != 1 else ''} not shown (the Work page has them all)", "dim"))
    return out


def _plain_ok() -> tuple[bool, bool]:
    """(colour, unicode) for stdout as it is."""
    tty = sys.stdout.isatty()
    color = tty and not os.environ.get("NO_COLOR") and os.environ.get("TERM", "") != "dumb"
    enc = (getattr(sys.stdout, "encoding", "") or "").lower().replace("-", "")
    return color, enc.startswith("utf")
