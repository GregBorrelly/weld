"""The factory line as data: stations, tokens, lanes, counts and table rows for one run.

The dashboard draws a diagram and a table from the same model, so both say the same thing. The model is
pure: it reads a run entry (as `weld.watch._run_entry` builds it), that run's event log and the jobs, and
touches nothing else. It imports only the standard library and never `weld.watch`, so the stall
threshold comes in as a parameter and unit tests can build any situation from plain dicts.
"""
from __future__ import annotations

import re
import time

STATES = ("active", "slow", "passed", "failed", "idle")
STATE_WORDS = {"active": "being worked on", "slow": "slow or waiting", "passed": "passed", "failed": "failed",
               "idle": "not started"}
FULL_LANES = 6               # more lanes than this are drawn compressed: one build and one judge station
KINDS = ("research", "design", "pm", "backlog", "plan", "review", "split", "build", "judge", "combine", "merge", "main")
LABELS = {"backlog": "Backlog", "plan": "Plan", "review": "Review", "split": "Split", "build": "Build",
          "judge": "Judge", "combine": "Combine", "merge": "Merge", "main": "Main",
          "research": "Researcher", "design": "Designer", "pm": "Product manager"}
# The product team: three agents drawn above the start of the line, feeding the roadmap. Each kind's agent role.
TEAM = (("research", "researcher"), ("design", "design_reviewer"), ("pm", "product_manager"))
RUNNING_PHASES = ("planning", "building")
WAITING_PHASES = ("awaiting-spec", "awaiting-merge")
OFF_LINE_PHASES = ("merged", "pr-opened", "failed", "stopped")
FINISHED = ("passed", "skipped")
ROLE_WHO = {"builder": "the builder", "evaluator": "the evaluator"}
# Runs that only choose work: they sit at the first station, never on the lanes.
PROBES = {"(proposal)": "choosing", "(product review)": "product"}
PRODUCT_DOING = {"researcher": "the researcher is searching the web for users and competitors",
                 "design_reviewer": "the design reviewer is looking at full-page pictures of the product",
                 "product_manager": "the product manager is writing the roadmap"}

# Where each fixed station sits along the line; the lanes' build and judge share position 4.
_ORDER = {"backlog": 0, "plan": 1, "review": 2, "split": 3, "build": 4, "judge": 4, "combine": 5, "merge": 6,
          "main": 7}


def _num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _str(value, default: str = "") -> str:
    return default if value is None or value == "" else str(value)


def _is_paused(run: dict) -> bool:
    return run.get("phase") not in OFF_LINE_PHASES and _str(run.get("note")).startswith("paused")


def _reason(note) -> str:
    """A pause note as a plain reason: no `paused:` prefix, cut to its first clause (as the status line does)."""
    text = _str(note).strip()
    if text.lower().startswith("paused"):
        text = text[len("paused"):].lstrip(" :")
    text = re.split(r";|\s\(|\.\s|, resume", text, maxsplit=1)[0].strip().rstrip(".")
    return text or "no reason given"


def _features(run: dict | None) -> list[dict]:
    feats = (run or {}).get("features") or []
    return [f for f in feats if isinstance(f, dict) and f.get("id") is not None]


def _after(f: dict) -> list[str] | None:
    after = f.get("after")
    if after is None:
        return None
    return [str(a) for a in after] if isinstance(after, (list, tuple)) else []


def _levels(feats: list[dict]) -> list[int]:
    """Each feature's dependency level: 0 with no `after`, one past its deepest `after`, its plan index when
    `after` is None (it waits for every earlier feature)."""
    index = {str(f["id"]): i for i, f in enumerate(feats)}
    levels: list[int | None] = [None] * len(feats)

    def level(i: int, seen: frozenset) -> int:
        if levels[i] is not None:
            return levels[i]
        after = _after(feats[i])
        if after is None:
            out = i
        else:
            deps = [index[a] for a in after if a in index and index[a] not in seen and index[a] != i]
            out = 1 + max(level(d, seen | {i}) for d in deps) if deps else 0
        levels[i] = out
        return out

    return [level(i, frozenset()) for i in range(len(feats))]


def _open_batch(events: list[dict]) -> list[str]:
    """Feature ids of the latest `batch.start` with no `batch.done` after it, in batch order; [] otherwise."""
    batch: list[str] = []
    for e in events:
        if not isinstance(e, dict):
            continue
        if e.get("event") == "batch.start":
            ids = e.get("features")
            batch = [str(x) for x in ids] if isinstance(ids, list) else []
        elif e.get("event") == "batch.done":
            batch = []
    return batch


def _lanes(feats: list[dict], events: list[dict], ceiling: int) -> tuple[int, dict[str, int]]:
    """How many lanes the run uses and which lane each feature is in.

    A feature in the open batch takes its batch index, which is the lane it is really being built in; any other
    feature is dealt round-robin among the features of its own level, so lane i holds features i, i+L, i+2L."""
    levels = _levels(feats)
    width = max((levels.count(v) for v in set(levels)), default=0)
    count = max(1, min(ceiling, width))
    batch = _open_batch(events)
    seen: dict[int, int] = {}
    lane: dict[str, int] = {}
    for f, lv in zip(feats, levels):
        fid = str(f["id"])
        pos = seen.get(lv, 0)
        seen[lv] = pos + 1
        lane[fid] = (batch.index(fid) if fid in batch else pos) % count
    return count, lane


def _last_t(events: list[dict]) -> float | None:
    ts = [t for t in (_num(e.get("t")) for e in events if isinstance(e, dict)) if t is not None]
    return max(ts) if ts else None


def _feature_event(events: list[dict], fid: str) -> tuple[str | None, float | None]:
    """Name and time of the last event about this feature, or (None, None) when it has none."""
    for e in reversed(events):
        if isinstance(e, dict) and e.get("feature") == fid:
            return _str(e.get("event"), "event"), _num(e.get("t"))
    return None, None


def _doing_text(run: dict) -> str:
    """The run's activity line without its `role:` prefix and without an ellipsis, since the page uses none."""
    line = _str(run.get("activity")).strip()
    text = line.split(":", 1)[1].strip() if ":" in line else line
    return text.replace("…", "").rstrip()


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _probe_role(events: list[dict]) -> str:
    """The role of the newest agent session started in a probe run's log, or ""."""
    for e in reversed(events):
        if e.get("event") == "agent.start":
            return _str(e.get("role"))
    return ""


def _caption(mode: str, run: dict | None, job: dict | None, feats: list[dict], events: list[dict] | None = None,
             source: str = "Backlog") -> str:
    if mode == "product":
        doing = PRODUCT_DOING.get(_probe_role(events or []), "starting")
        return f"Product team, writing the roadmap: {doing}"
    if mode == "choosing":
        where = "the roadmap" if source == "Roadmap" else "the backlog and the runs so far"
        return f"Choosing the next item from {where}"
    if mode == "idle":
        return "Nothing is on the line right now."
    if mode == "job":
        return _job_line(job)
    if mode == "paused":
        return f"Paused: {_reason(run.get('note'))}"
    if mode == "waiting":
        what = "the plan" if run.get("phase") == "awaiting-spec" else "the merge"
        return f"Waiting for you: {what} needs a yes"
    title = _str(run.get("title"), "Untitled run")
    phase = run.get("phase")
    if phase == "planning":
        if run.get("station") == "review":
            return f'Reviewing the plan of "{title}"'
        return f'Planning "{title}"'
    if phase == "building":
        if feats:
            return f'Building {_plural(len(feats), "feature")} of "{title}"'
        return f'Building "{title}"'
    return f'"{title}" is {_str(phase, "on the line")}'


def _job_line(job: dict | None) -> str:
    job = job or {}
    line = _str(job.get("line")).strip()
    return line or (_str(job.get("kind"), "job").strip() + ": starting")


def _token(run: dict, f: dict, lane: int, compressed: bool, events: list[dict], feats: list[dict], slow: bool) -> dict:
    fid, status, phase = str(f["id"]), _str(f.get("status"), "pending"), run.get("phase")
    event, since = _feature_event(events, fid)
    build = "build" if compressed else f"build-{lane}"
    judge = "judge" if compressed else f"judge-{lane}"
    waits: list[str] = []
    doing, who, on_lane = "", "", True
    if status == "pending":
        at, on_lane = "split", False
        after = _after(f)
        pos = next(i for i, g in enumerate(feats) if g is f)
        need = [str(g["id"]) for g in feats[:pos]] if after is None else after
        by_id = {str(g["id"]): g for g in feats}
        waits = [a for a in need if a in by_id and by_id[a].get("status") not in FINISHED]
        sent_back = int(f.get("verdicts_count") or 0) > 0
        state = "slow" if sent_back else "idle"
        step = "waiting for " + ", ".join(waits) if waits else "not started"
        if sent_back:
            doing = "sent back to be built again"
    elif status in ("building", "evaluating"):
        at = build if status == "building" else judge
        state = "slow" if slow else "active"
        step = "building" if status == "building" else "judging"
        who = "the builder" if status == "building" else "the evaluator"
        active = run.get("active") if isinstance(run.get("active"), dict) else {}
        busy = [g for g in feats if g.get("status") in ("building", "evaluating")]
        if active.get("feature") == fid or len(busy) == 1:
            doing = _doing_text(run)
    elif status == "passed":
        on_lane, state = False, "passed"
        if phase == "merged":
            at, step = "main", "merged"
        elif phase == "awaiting-merge":
            at, step = "merge", "waiting to merge"
        else:
            at, step, who = "combine", "combining", "the factory"
    elif status == "failed":
        at, state, step = judge, "failed", "failed"
    else:  # skipped, or a status this page does not know
        at, state, step, on_lane = "combine", "idle", "skipped", False
    attempts = f.get("attempts")
    return {"item": f"{_str(run.get('id'))}:{fid}", "feature": fid, "title": _str(f.get("title")),
            "state": state, "at": at, "lane": lane if on_lane else None, "step": step, "who": who,
            "doing": doing, "attempt": attempts if isinstance(attempts, int) and not isinstance(attempts, bool) else 0,
            "since": since, "event": event, "waits_for": waits}


def _position(run: dict | None) -> int | None:
    """How far along the line the run is, as an `_ORDER` value; None when no fixed station is current."""
    if run is None:
        return None
    phase = run.get("phase")
    if phase == "planning":
        return _ORDER["review"] if run.get("station") == "review" else _ORDER["plan"]
    if phase == "awaiting-spec":
        return _ORDER["review"]
    if phase == "building":
        return _ORDER["build"]
    if phase == "awaiting-merge":
        return _ORDER["merge"]
    if phase == "merged":
        return _ORDER["main"] + 1             # past every station
    return None


def _lane_state(kind: str, feats: list[dict], slow: bool, past: bool) -> str:
    busy = "building" if kind == "build" else "evaluating"
    beyond = ("evaluating", "passed", "failed") if kind == "build" else ("passed", "failed")
    statuses = [f.get("status") for f in feats]
    if busy in statuses:
        return "slow" if slow else "active"
    if any(s in beyond for s in statuses) or past:
        return "done"
    return "idle"


def _stations(run: dict | None, lanes: list[dict], compressed: bool, feats: list[dict], tokens: list[dict],
              slow: bool, source: str = "Backlog", probe: bool = False) -> list[dict]:
    by_id = {str(f["id"]): f for f in feats}
    pos = _ORDER["backlog"] if probe else _position(run)
    started = run is not None and run.get("phase") not in ("failed", "stopped")
    past_lanes = pos is not None and pos > _ORDER["build"]

    def fixed(kind: str) -> str:
        if run is None:
            return "idle"
        if pos is None:                          # failed or stopped: only what the features show
            return "done" if kind in ("backlog", "plan", "review", "split") and feats else "idle"
        order = _ORDER[kind]
        if order < pos:
            return "done"
        if order == pos and kind not in ("build", "judge"):
            return "slow" if slow else "active"
        if kind == "combine" and any(f.get("status") == "passed" for f in feats):
            return "done"
        return "idle"

    out = []

    def add(sid: str, kind: str, lane: int | None, label: str, state: str) -> None:
        out.append({"id": sid, "kind": kind, "lane": lane, "label": label, "state": state,
                    "count": sum(1 for t in tokens if t["at"] == sid)})

    for kind in ("backlog", "plan", "review", "split"):
        add(kind, kind, None, source if kind == "backlog" else LABELS[kind], fixed(kind))
    if compressed:
        for kind in ("build", "judge"):
            add(kind, kind, None, LABELS[kind], _lane_state(kind, feats, slow, past_lanes) if started else "idle")
    else:
        for ln in lanes:
            mine = [by_id[x] for x in ln["features"] if x in by_id]
            for kind in ("build", "judge"):
                state = _lane_state(kind, mine, slow, past_lanes) if started else "idle"
                add(f"{kind}-{ln['index']}", kind, ln["index"], f"{LABELS[kind]} · lane {ln['index'] + 1}", state)
    for kind in ("combine", "merge", "main"):
        add(kind, kind, None, LABELS[kind], fixed(kind))
    return out


def _team_stations(mode: str, events: list[dict], team: dict) -> list[dict]:
    """The product team's three stations: the agent at work is active and the ones before it done; between reviews
    they are done once a roadmap exists, else not started."""
    roles = [r for _, r in TEAM]
    working = _probe_role(events) if mode == "product" else ""
    at = roles.index(working) if working in roles else -1
    out = []
    for i, (kind, role) in enumerate(TEAM):
        if at >= 0:
            state = "active" if i == at else "done" if i < at else "idle"
        else:
            state = "done" if team.get("last") else "idle"
        out.append({"id": kind, "kind": kind, "lane": None, "label": LABELS[kind], "state": state, "count": 0})
    return out


def _run_row(run: dict, now: float, stall_s: float, group: str) -> dict:
    """One row for a whole run (another run on the line, or one waiting for a person)."""
    phase = run.get("phase")
    since = _num(run.get("activity_t"))
    if since is None:
        since = _num(run.get("last_event_t"))
    active = run.get("active") if isinstance(run.get("active"), dict) else {}
    if phase in WAITING_PHASES:
        step, who, state = "waiting for you", "", "slow"
        doing = "the plan needs a yes" if phase == "awaiting-spec" else "the merge needs a yes"
    elif _is_paused(run):
        step, who, state, doing = "paused", "", "slow", _reason(run.get("note"))
    else:
        station = _str(run.get("station"))
        step = {"plan": "planning", "review": "reviewing the plan", "build": "building",
                "judge": "judging"}.get(station, _str(phase, "on the line"))
        who = ROLE_WHO.get(_str(active.get("role")), "the factory" if active else "")
        doing = _doing_text(run)
        stalled = phase in RUNNING_PHASES and since is not None and now - since >= stall_s
        state = "slow" if stalled else "active"
    return {"group": group, "item": _str(run.get("id")), "work": _str(run.get("title"), "Untitled run"),
            "step": step, "who": who, "doing": doing, "attempt": None, "since": since, "state": state}


def _counts_text(counts: dict) -> str:
    return " · ".join(f"{counts[s]} {STATE_WORDS[s]}" for s in STATES if counts[s])


def line_model(run: dict | None, events: list[dict], now: float, ceiling: int, stall_s: float,
               jobs: list[dict], also: list[dict], source: str = "Backlog", team: dict | None = None) -> dict:
    """The line for the focus `run` (or None) as plain data. `events` is that run's log and may be empty;
    `also` is every other run on the line or waiting for a person; `jobs` is `snapshot()["jobs"]`. Never raises
    on missing fields, since a run is read while it is being written."""
    run = run if isinstance(run, dict) else None
    events = [e for e in events or [] if isinstance(e, dict)]
    jobs = [j for j in jobs or [] if isinstance(j, dict)]
    also = [r for r in also or [] if isinstance(r, dict)]
    ceiling = max(1, int(ceiling)) if isinstance(ceiling, int) and not isinstance(ceiling, bool) else 1
    running_jobs = [j for j in jobs if j.get("status") == "running"]
    feats = _features(run)

    if run is None:
        mode = "job" if running_jobs else "idle"
    elif _is_paused(run):
        mode = "paused"
    elif run.get("phase") in WAITING_PHASES:
        mode = "waiting"
    elif _str(run.get("brief")) in PROBES:
        mode = PROBES[_str(run.get("brief"))]
    else:
        mode = "run"
    probe = mode in ("product", "choosing")

    last = _last_t(events)
    stalled = (run is not None and run.get("phase") in RUNNING_PHASES and last is not None
               and now - last >= stall_s)
    slow = mode in ("paused", "waiting") or stalled

    count, lane_of = _lanes(feats, events, ceiling)
    compressed = count > FULL_LANES
    tokens = [_token(run, f, lane_of[str(f["id"])], compressed, events, feats, slow) for f in feats]
    lanes = []
    for i in range(count):
        mine = [str(f["id"]) for f in feats if lane_of[str(f["id"])] == i]
        busy = any(f.get("status") in ("building", "evaluating") for f in feats if str(f["id"]) in mine)
        lanes.append({"index": i, "busy": busy, "features": mine})
    stations = _stations(run, lanes, compressed, feats, tokens, slow, source, probe)
    if isinstance(team, dict):
        stations = _team_stations(mode, events, team) + stations

    counts = {s: sum(1 for t in tokens if t["state"] == s) for s in STATES}
    rows = []
    for t in tokens:
        rows.append({"group": "run", "item": t["item"], "work": f"{t['feature']} · {t['title']}", "step": t["step"],
                     "who": t["who"], "doing": t["doing"], "attempt": t["attempt"], "since": t["since"],
                     "state": t["state"]})
    for r in also:
        if r.get("phase") not in WAITING_PHASES:
            rows.append(_run_row(r, now, stall_s, "also"))
    for j in running_jobs:
        rows.append({"group": "jobs", "item": _str(j.get("id")),
                     "work": _str(j.get("title")).strip() or _str(j.get("kind"), "job"), "step": "running",
                     "who": "the factory", "doing": _job_line(j), "attempt": None, "since": _num(j.get("started")),
                     "state": "active"})
    for r in ([run] if run is not None else []) + also:
        if r.get("phase") in WAITING_PHASES:
            rows.append(_run_row(r, now, stall_s, "you"))

    return {
        "mode": mode,
        "run": None if run is None else {"id": _str(run.get("id")), "title": _str(run.get("title"), "Untitled run"),
                                         "phase": _str(run.get("phase"))},
        "caption": _caption(mode, run, running_jobs[0] if running_jobs else None, feats, events, source),
        "source": source,
        "team": team if isinstance(team, dict) else None,
        "ceiling": ceiling,
        "lanes": lanes,
        "lanes_text": f"{_plural(count, 'lane')} in use · up to {ceiling} at once",
        "compressed": compressed,
        "stations": stations,
        "tokens": tokens,
        "counts": counts,
        "counts_text": _counts_text(counts),
        "table_rows": rows,
    }


# ---- layout ------------------------------------------------------------------------------------------------
#
# Everything the diagram draws is placed here, in plain Python, so unit tests can check that it reads well:
# no two labels overlap, no label sits on a station or a token, nothing falls off the picture. The page only
# copies these numbers into SVG. A label's (x, y) is its anchor point and text baseline, as in SVG `<text>`;
# its box runs from `size` above the baseline to a quarter of `size` below it (room for descenders).

WIDTH = 1200
MARGIN = 24                  # empty paper kept round the drawing
STATION_R = 14
TOKEN_R = 6
THIN_TOKEN_R = 4             # a dot on a thin lane when the lanes are compressed
PITCH = 16                   # token grid pitch
NAME_SIZE = 28               # station names, serif
NOTE_SIZE = 14               # notes; never below 13
MIN_SIZE = 11.5
LANE_GAP = 150               # distance between full lanes: a 28px name above each station and two lines of detail below
DETAIL_SIZE = 14             # the feature on a lane station and what it is doing
DETAIL_CHARS = 34            # a detail line longer than this is cut, with an ellipsis
THIN_GAP = 10                # distance between compressed lanes (each drawn as a 6-8px track)
LABEL_GAP = 6                # space between a station and its label
STEP = 6                     # how far a label that fits nowhere is moved down each try
RETURN_NOTE = "does not combine → built again on top"
_X = {"backlog": 70, "plan": 195, "review": 320, "split": 440, "build": 600, "judge": 840, "combine": 1010,
      "merge": 1100, "main": 1155, "research": 95, "design": 250, "pm": 445}
TEAM_RISE = 260              # the product team's row sits this far above the main line, clear of the top lane
FEED_RISE = 80               # its feed into the roadmap runs this far above the main line, over the plan and review names


def text_width(text: str, size: float) -> float:
    """A label's estimated width. The stdlib has no font metrics, so this is a generous average."""
    return len(text) * size * 0.56


def label_box(label: dict) -> tuple[float, float, float, float]:
    """The (left, top, right, bottom) box of a placed label."""
    shift = {"start": 0.0, "middle": label["w"] / 2, "end": label["w"]}[label["anchor"]]
    left, top = label["x"] - shift, label["y"] - label["size"]
    return (left, top, left + label["w"], top + label["h"])


def note_box(note: dict) -> tuple[float, float, float, float]:
    """Notes are centred on their x, like a middle-anchored label."""
    w = text_width(note["text"], note["size"])
    return (note["x"] - w / 2, note["y"] - note["size"], note["x"] + w / 2, note["y"] + note["size"] * 0.25)


def circle_box(item: dict) -> tuple[float, float, float, float]:
    """The box round a station or token: its circle, or its column when it has `w` and `h`."""
    hw = item.get("w", 2 * item["r"]) / 2
    hh = item.get("h", 2 * item["r"]) / 2
    return (item["x"] - hw, item["y"] - hh, item["x"] + hw, item["y"] + hh)


def overlaps(a, b) -> bool:
    """Whether two (left, top, right, bottom) boxes share any area. Boxes that only touch do not overlap."""
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _make_label(for_: str, text: str, size: float, x: float, y: float, anchor: str) -> dict:
    return {"for": for_, "text": text, "x": round(x, 1), "y": round(y, 1), "size": size, "anchor": anchor,
            "w": round(text_width(text, size), 1), "h": round(size * 1.25, 1)}


def place_label(for_: str, text: str, size: float, box: tuple[float, float, float, float],
                taken: list[tuple[float, float, float, float]], width: float = WIDTH) -> dict:
    """Put a label next to `box` (a station and the tokens piled on it) where it hits nothing in `taken`.

    It tries above, below, right and left, in that order. When every spot collides it starts from the first
    spot that fits across the picture and moves the label down in STEP px steps until it is clear. It never
    shrinks the label: a smaller label is harder to read, which is the very thing this guards against."""
    left, top, right, bottom = box
    cx, cy = (left + right) / 2, (top + bottom) / 2
    h = size * 1.25
    spots = [(cx, top - LABEL_GAP - size * 0.25, "middle"),                       # above
             (cx, bottom + LABEL_GAP + size, "middle"),                           # below
             (right + LABEL_GAP + 2, cy - h / 2 + size, "start"),                 # right
             (left - LABEL_GAP - 2, cy - h / 2 + size, "end")]                    # left
    labels = [_make_label(for_, text, size, x, y, a) for x, y, a in spots]

    def across(lb: dict) -> bool:
        b = label_box(lb)
        return b[0] >= 0 and b[2] <= width

    def clear(lb: dict) -> bool:
        b = label_box(lb)
        return not any(overlaps(b, t) for t in taken)

    for lb in labels:
        if across(lb) and clear(lb):
            return lb
    lb = next((lb for lb in labels if across(lb)), labels[1])
    while not clear(lb):                         # ends: below everything taken there is always room
        lb = _make_label(for_, text, size, lb["x"], lb["y"] + STEP, lb["anchor"])
    return lb


def _grid(n: int, cx: float, cy: float) -> list[tuple[float, float]]:
    """n points in a near-square grid at PITCH, centred on (cx, cy), filled row by row."""
    if n <= 0:
        return []
    cols = 1
    while cols * cols < n:
        cols += 1
    rows = -(-n // cols)
    out = []
    for i in range(n):
        r, c = divmod(i, cols)
        in_row = cols if r < rows - 1 else n - cols * (rows - 1)
        out.append((cx + (c - (in_row - 1) / 2) * PITCH, cy + (r - (rows - 1) / 2) * PITCH))
    return out


def _lane_path(y: float, mid: float, x0: float, x1: float) -> str:
    """Out of the split, across to the lane's height, along it, and back into combine."""
    sx, cx = _X["split"], _X["combine"]
    a, b = (sx + x0) / 2, (x1 + cx) / 2
    return (f"M{sx},{mid:g} C{a:g},{mid:g} {a:g},{y:g} {x0:g},{y:g} L{x1:g},{y:g} "
            f"C{b:g},{y:g} {b:g},{mid:g} {cx},{mid:g}")


def _short(text: str, n: int = DETAIL_CHARS) -> str:
    """One detail line: whitespace collapsed, cut at n characters with an ellipsis."""
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _union(a, b):
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _layout(model: dict, mid: float) -> dict:
    """The drawing with the main line at height `mid`. Collisions do not depend on `mid`, only on distances."""
    lanes = model.get("lanes") or [{"index": 0, "busy": False, "features": []}]
    compressed = bool(model.get("compressed"))
    gap = THIN_GAP if compressed else LANE_GAP
    lane_y = {ln["index"]: round(mid + (i - (len(lanes) - 1) / 2) * gap, 1) for i, ln in enumerate(lanes)}
    at: dict[str, list[dict]] = {}
    for t in model.get("tokens") or []:
        at.setdefault(t["at"], []).append(t)

    # Compressed build and judge are columns across every thin lane, wide enough for the most dots on one lane.
    most = max((sum(1 for t in at.get(k, []) if t.get("lane") == ln["index"])
                for k in ("build", "judge") for ln in lanes), default=0)
    col_w, col_h = max(120, PITCH * most + 24), (len(lanes) - 1) * gap + 24

    stations, tokens, reach = [], [], {}
    for s in model.get("stations") or []:
        x, column = _X[s["kind"]], compressed and s["kind"] in ("build", "judge")
        y = lane_y.get(s["lane"], mid) if s["kind"] in ("build", "judge") and not compressed else mid
        if s["kind"] in ("research", "design", "pm"):
            y = mid - TEAM_RISE
        st = {"id": s["id"], "x": x, "y": round(y, 1), "r": STATION_R}
        if column:
            st["w"], st["h"] = col_w, col_h
        stations.append(st)
        here, mine = at.get(s["id"], []), []
        if column:
            for ln in lanes:
                on = [t for t in here if t.get("lane") == ln["index"]]
                for k, t in enumerate(on):
                    mine.append({"item": t["item"], "x": round(x + (k - (len(on) - 1) / 2) * PITCH, 1),
                                 "y": lane_y[ln["index"]], "r": THIN_TOKEN_R})
        else:
            for t, (tx, ty) in zip(here, _grid(len(here), x, y)):
                mine.append({"item": t["item"], "x": round(tx, 1), "y": round(ty, 1), "r": TOKEN_R})
        tokens.extend(mine)
        box = circle_box(st)
        for t in mine:
            box = _union(box, circle_box(t))
        reach[s["id"]] = box

    # Tracks: in to the split, one per lane, out of combine to main; the way back is added below.
    if compressed:
        x0, x1 = _X["build"] - col_w / 2 - 16, _X["judge"] + col_w / 2 + 16
    else:
        x0, x1 = _X["build"] - 50, _X["judge"] + 50
    tracks = [{"id": "in", "kind": "main", "d": f"M{_X['backlog']},{mid:g} L{_X['split']},{mid:g}"}]
    for ln in lanes:
        tracks.append({"id": f"lane-{ln['index']}", "kind": "lane",
                       "d": _lane_path(lane_y[ln["index"]], mid, x0, x1)})
    tracks.append({"id": "out", "kind": "main", "d": f"M{_X['combine']},{mid:g} L{_X['main']},{mid:g}"})
    if any(s["kind"] == "pm" for s in model.get("stations") or []):
        ty, fy = mid - TEAM_RISE, mid - FEED_RISE
        tracks.append({"id": "team", "kind": "team",
                       "d": (f"M{_X['research']},{ty:g} L{_X['pm']},{ty:g} L{_X['pm']},{fy:g} "
                             f"L{_X['backlog']},{fy:g} L{_X['backlog']},{mid - STATION_R - 9:g}")})

    # Station names, each beside its station and whatever tokens are piled on it.
    taken = [circle_box(s) for s in stations] + [circle_box(t) for t in tokens]
    labels = []
    for s in model.get("stations") or []:
        text = _str(s.get("label"), LABELS.get(s["kind"], s["id"]))
        lb = place_label(s["id"], text, NAME_SIZE, reach[s["id"]], taken)
        labels.append(lb)
        taken.append(label_box(lb))

    # Under the product manager: when the roadmap was last written and when the team works next.
    team = model.get("team") if isinstance(model.get("team"), dict) else None
    if team and team.get("note") and "pm" in reach:
        pm_x, pm_y = _X["pm"], reach["pm"][3]
        feed = (pm_x - 3, pm_y, pm_x + 3, mid - FEED_RISE)      # the feed's drop under the PM: the note keeps off it
        lb = place_label("pm", _short(str(team["note"]), 48), DETAIL_SIZE, reach["pm"], taken + [feed])
        lb["kind"] = "doing"
        labels.append(lb)
        taken.append(label_box(lb))

    # On each full lane, under its build or judge station: which feature is there, and what it is doing right now.
    if not compressed:
        for s in model.get("stations") or []:
            if s["kind"] not in ("build", "judge"):
                continue
            here = [t for t in at.get(s["id"], []) if t.get("state") in ("active", "slow", "failed")]
            if not here:
                continue
            t = here[0]
            lines = [_short(f"{t['feature']} · {t['title']}")]
            if t.get("doing"):
                lines.append(_short(t["doing"]))
            elif t.get("step"):
                lines.append(_short(t["step"]))
            box = reach[s["id"]]
            for i, text in enumerate(lines):
                lb = place_label(s["id"], text, DETAIL_SIZE, box, taken)
                lb["kind"] = "detail" if i == 0 else "doing"
                labels.append(lb)
                taken.append(label_box(lb))
                box = _union(box, label_box(lb))

    # The way back runs under everything drawn so far, and its note sits upright under it.
    low = max(b[3] for b in taken)
    sx, cx = _X["split"], _X["combine"]
    dip, start, k = round(low + 16, 1), mid + STATION_R, 24     # k: radius of the rounded corners
    tracks.append({"id": "return", "kind": "return", "from": "combine", "to": "split",
                   "d": (f"M{cx},{start:g} L{cx},{dip - k:g} Q{cx},{dip:g} {cx - k},{dip:g} "
                         f"L{sx + k},{dip:g} Q{sx},{dip:g} {sx},{dip - k:g} L{sx},{start:g}")})
    notes = [{"text": RETURN_NOTE, "x": (sx + cx) / 2, "y": round(dip + 12 + NOTE_SIZE, 1), "size": NOTE_SIZE}]

    boxes = taken + [note_box(n) for n in notes]
    return {"top": min(b[1] for b in boxes), "bottom": max(b[3] for b in boxes), "stations": stations,
            "tracks": tracks, "labels": labels, "tokens": tokens, "notes": notes, "reach": reach}


def layout(model: dict) -> dict:
    """Where everything in `model` (from `line_model`) is drawn: stations, tracks, labels, tokens and notes.

    The line runs left to right at one height; the split fans out to the lanes, each with its own build and
    judge, and they rejoin at combine, then merge and main. More than FULL_LANES lanes are drawn as thin tracks
    through one build column and one judge column, with no lane labels. The drawing is laid out once with the
    line at height 0, then again moved down so its top sits MARGIN from the top; the height is what it needs.

    When the model carries `memory` (from `memory_shelf`), the memory shelf goes under everything else as
    `shelf`, and the height grows to hold it. Nothing above the shelf moves for it."""
    first = _layout(model, 0.0)
    geo = _layout(model, round(MARGIN - first["top"], 1))
    out = {"width": WIDTH, "height": int(geo["bottom"] + MARGIN + 0.999), "stations": geo["stations"],
           "tracks": geo["tracks"], "labels": geo["labels"], "tokens": geo["tokens"], "notes": geo["notes"]}
    if isinstance(model.get("memory"), dict):
        out["shelf"] = shelf_layout(model["memory"], geo)
        out["height"] = int(out["shelf"]["box"]["y"] + out["shelf"]["box"]["h"] + MARGIN + 0.999)
    return out


# The memory shelf. Every run that ends leaves an entry in `.weld/memory/`; the shelf under the line counts
# them, names the newest, and says what was last read from it. Its arrows move only while memory is being written
# (merge down to the shelf) or read (the shelf up to plan and to build).

MEMORY_LIVE_S = 30           # an arrow moves for this long after a memory event
SHELF_GAP = 44               # room above the shelf for its arrows and their captions
SHELF_PAD = 18               # space inside the shelf box round its text
SHELF_TITLE_CHARS = 60       # the newest entry's title is cut at this many characters
ARROW_HEAD = 7               # half-width of an arrowhead
WRITE_NOTE = "summary written"
READ_NOTE = "read by the planner and the builders"
READ_ROLES = {"planner": "plan", "builder": "build"}


def _events_of(logs) -> list[dict]:
    """Every event in `logs`: a dict of run id to events, or a list of event lists."""
    groups = logs.values() if isinstance(logs, dict) else (logs or [])
    return [e for events in groups for e in (events or []) if isinstance(e, dict)]


def _summariser_busy(events: list[dict]) -> bool:
    """Whether one run's log has a summariser session started with no `agent.done` after it."""
    busy = False
    for e in events:
        if e.get("role") != "summariser":
            continue
        if e.get("event") == "agent.start":
            busy = True
        elif e.get("event") == "agent.done":
            busy = False
    return busy


def memory_shelf(entries: list[dict], logs, now: float) -> dict:
    """What the memory shelf shows: how many entries there are, the newest one, what was read from it last, and
    which of its arrows are live.

    `entries` are memory index lines (`memory.index`); `logs` are the runs' event logs, as a dict of run id to
    events or a list of event lists. `active.write` is true while a summary is being written: a `memory.written`
    in the last MEMORY_LIVE_S seconds, or a summariser that started and has not finished. `active.plan` and
    `active.build` are true for a `memory.read` by the planner or a builder in the last MEMORY_LIVE_S seconds."""
    entries = [e for e in entries or [] if isinstance(e, dict)]
    newest = max(entries, key=lambda e: _num(e.get("ended")) or 0.0, default=None)
    groups = list(logs.values()) if isinstance(logs, dict) else list(logs or [])
    events = _events_of(groups)
    recent = [e for e in events if (_num(e.get("t")) is not None and now - _num(e["t"]) <= MEMORY_LIVE_S)]
    reads = [e for e in events if e.get("event") == "memory.read" and _num(e.get("t")) is not None]
    last = max(reads, key=lambda e: _num(e["t"]), default=None)
    last_read = ""
    if last is not None:
        n = len(last.get("ids") or [])
        last_read = _str(last.get("role"), "a session") + " read " + ("1 summary" if n == 1 else f"{n} summaries")
    active = {"write": any(e.get("event") == "memory.written" for e in recent)
                       or any(_summariser_busy(list(g or [])) for g in groups),
              "plan": False, "build": False}
    for e in recent:
        if e.get("event") == "memory.read" and e.get("role") in READ_ROLES:
            active[READ_ROLES[e["role"]]] = True
    return {"count": len(entries),
            "newest": None if newest is None else {"title": _str(newest.get("title")),
                                                     "ended": _num(newest.get("ended"))},
            "last_read": last_read, "active": active}


def _count_text(n: int) -> str:
    return "no items remembered yet" if n == 0 else ("1 item remembered" if n == 1 else f"{n} items remembered")


def _when(t: float | None) -> str:
    """An entry's end time on the shelf, like `14:02 on 16 Dec`, in the dashboard's local time."""
    if t is None:
        return ""
    return time.strftime("%H:%M on %d %b", time.localtime(t)).replace(" on 0", " on ")


def _bottom_of(sid: str, stations: dict, reach: dict, labels: list[dict]) -> float:
    """The lowest point of a station, the tokens on it and its labels that hang below it."""
    st = stations[sid]
    low = reach.get(sid, circle_box(st))[3]
    for lb in labels:
        b = label_box(lb)
        if lb["for"] == sid and b[1] >= st["y"]:
            low = max(low, b[3])
    return low


def _arrow(kind: str, x: float, y0: float, y1: float) -> dict:
    """A straight arrow from (x, y0) to (x, y1), with an arrowhead at y1."""
    up = -1 if y1 < y0 else 1
    head = (f"M{x - ARROW_HEAD:g},{y1 - up * ARROW_HEAD * 1.3:g} L{x:g},{y1:g} "
            f"L{x + ARROW_HEAD:g},{y1 - up * ARROW_HEAD * 1.3:g}")
    return {"kind": kind, "x": round(x, 1), "d": f"M{x:g},{y0:g} L{x:g},{y1:g}", "head": head,
            "from": "merge" if kind == "write" else "shelf", "to": "shelf" if kind == "write" else kind}


def shelf_layout(mem: dict, geo: dict) -> dict:
    """The shelf under the line drawn by `_layout` (`geo`): a box across the line under everything, its labels,
    and three arrows: merge down to the shelf, the shelf up to plan, the shelf up to build.

    The build arrow goes up to the lowest build station, ending under that station's labels so it never runs
    through them, and it keeps clear of the return note."""
    taken = ([circle_box(s) for s in geo["stations"]] + [circle_box(t) for t in geo["tokens"]]
             + [label_box(lb) for lb in geo["labels"]] + [note_box(n) for n in geo["notes"]])
    low = max(b[3] for b in taken)
    top = round(low + SHELF_GAP, 1)
    x0, x1 = MARGIN, WIDTH - MARGIN
    h = round(SHELF_PAD * 2 + NAME_SIZE * 1.25 + 8 + NOTE_SIZE * 1.25, 1)
    box = {"x": x0, "y": top, "w": x1 - x0, "h": h, "rx": 12}

    # The text: the name and the count on the left, the newest entry in the middle, the last read on the right.
    row1, row2 = top + SHELF_PAD + NAME_SIZE, top + SHELF_PAD + NAME_SIZE * 1.25 + 8 + NOTE_SIZE
    count = int(mem.get("count") or 0)
    newest = mem.get("newest") if isinstance(mem.get("newest"), dict) else None
    left, mid, right = x0 + SHELF_PAD + 40, x0 + 300, x1 - SHELF_PAD
    labels = [_make_label("shelf", "Memory", NAME_SIZE, left, row1, "start"),
              _make_label("shelf", _count_text(count), NOTE_SIZE, left, row2, "start")]
    labels[0]["kind"], labels[1]["kind"] = "name", "count"
    if newest is not None:
        lines = [("newest", _short("Newest: " + _str(newest.get("title")), SHELF_TITLE_CHARS)),
                 ("when", "ended " + _when(_num(newest.get("ended"))))]
    else:
        lines = [("newest", "Nothing remembered yet."), ("when", "An entry is written when a run ends.")]
    for (kind, text), y in zip(lines, (row1, row2)):
        lb = _make_label("shelf", text, NOTE_SIZE, mid, y, "start")
        lb["kind"] = kind
        labels.append(lb)
    lb = _make_label("shelf", _str(mem.get("last_read")) or "not read yet", NOTE_SIZE, right, row1, "end")
    lb["kind"] = "read"
    labels.append(lb)

    # The arrows, between the line and the shelf.
    stations = {s["id"]: s for s in geo["stations"]}
    reach = geo.get("reach") or {}               # each station with the tokens piled on it
    arrows = []
    if "merge" in stations:
        arrows.append(_arrow("write", stations["merge"]["x"],
                             round(_bottom_of("merge", stations, reach, geo["labels"]) + 4, 1), top))
    if "plan" in stations:
        arrows.append(_arrow("plan", stations["plan"]["x"], top,
                             round(_bottom_of("plan", stations, reach, geo["labels"]) + 4, 1)))
    builds = [s for s in geo["stations"] if s["id"].startswith("build")]
    if builds:
        b = max(builds, key=lambda s: s["y"])
        x = b["x"]
        for n in geo["notes"]:                      # step left of the return note rather than through it
            nb = note_box(n)
            if nb[0] - 10 <= x <= nb[2] + 10:
                x = nb[0] - 12
        arrows.append(_arrow("build", x, top, round(_bottom_of(b["id"], stations, reach, geo["labels"]) + 4, 1)))

    # Captions for the arrows, in the gap above the shelf.
    cap_y = top - 12
    by = {a["kind"]: a for a in arrows}
    if "write" in by:
        lb = _make_label("shelf", WRITE_NOTE, NOTE_SIZE, by["write"]["x"] - 10, cap_y, "end")
        lb["kind"] = "caption"
        labels.append(lb)
    if "plan" in by:
        lb = _make_label("shelf", READ_NOTE, NOTE_SIZE, by["plan"]["x"] + 10, cap_y, "start")
        lb["kind"] = "caption"
        labels.append(lb)
    return {"box": box, "labels": labels, "arrows": arrows, "count": count}
