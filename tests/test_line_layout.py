"""f3: `weld/line.py` `layout(model)` places stations, tracks, labels and tokens in pure Python, so these
tests can check the diagram reads well: no label on another label, a station or a token, nothing off the
picture, station names at 28px, and labels that collide moved rather than shrunk."""
from __future__ import annotations

import math
import re
import tempfile
import unittest
from pathlib import Path

from weld.line import (NAME_SIZE, RETURN_NOTE, circle_box, label_box, layout, line_model, note_box, overlaps,
                          place_label)
from weld.watch import STALL_SECONDS, snapshot

NOW = 1_800_000_000.0
GEO_KEYS = {"width", "height", "stations", "tracks", "labels", "tokens", "notes"}
STATUSES = ("building", "evaluating", "passed", "failed", "pending", "skipped")


def feat(fid, status="pending", after=(), verdicts=0):
    return {"id": fid, "title": f"Feature {fid} with a long and plain title", "status": status, "attempts": 1,
            "after": list(after) if after is not None else None, "verdicts_count": verdicts}


def run(features, phase="building"):
    return {"id": "r1", "title": "Run r1", "phase": phase, "note": "", "features": list(features),
            "station": "build" if phase == "building" else None, "created": NOW - 1000, "on_line": True,
            "active": None, "activity": "", "activity_t": None, "last_event_t": None}


def model(r, ceiling=30):
    events = [{"t": NOW - 10, "event": "agent.activity", "role": "builder"}]
    return line_model(r, events if r else [], NOW, ceiling, STALL_SECONDS, [], [])


def mixed(n, lanes):
    """n features, `lanes` of them side by side on level 0 and the rest waiting on them, in every status."""
    first = [feat(f"f{i + 1}", STATUSES[i % len(STATUSES)]) for i in range(min(n, lanes))]
    rest = [feat(f"f{i + 1}", "pending", after=["f1"]) for i in range(len(first), n)]
    return first + rest


def cases():
    """(name, model) for 0, 1, 2, 6, 7 and 30 lanes, and for 1, 4 and 12 features."""
    out = [("no run", model(None))]
    for lanes in (1, 2, 6, 7, 30):
        for n in (1, 4, 12, 30):
            if n < lanes and not (lanes == 1 and n == 1):
                continue
            m = model(run(mixed(n, lanes)), ceiling=lanes)
            out.append((f"{lanes} lanes, {n} features", m))
    for n in (1, 4, 12):
        for status in STATUSES:                  # piles: every feature at the same station
            out.append((f"{n} features all {status}", model(run([feat(f"f{i}", status) for i in range(n)]),
                                                            ceiling=1)))
    out.append(("12 failed on 2 lanes", model(run([feat(f"f{i}", "failed") for i in range(12)]), ceiling=2)))
    out.append(("12 building on 7 lanes", model(run([feat(f"f{i}", "building") for i in range(12)]), ceiling=7)))
    out.append(("no features", model(run([]))))
    out.append(("merged", model(run([feat("f1", "passed"), feat("f2", "passed")], phase="merged"))))
    return out


def keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from keys(v)


def points(d):
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", d)]
    return list(zip(nums[::2], nums[1::2]))


def near(token, station):
    """Distance from a token's centre to the station's drawn shape (its circle, or its column)."""
    b = circle_box(station)
    dx = max(b[0] - token["x"], 0, token["x"] - b[2])
    dy = max(b[1] - token["y"], 0, token["y"] - b[3])
    return math.hypot(dx, dy)


class LayoutShapeTests(unittest.TestCase):
    def test_lane_counts_covered(self):
        counts = {len(m["lanes"]) if m["run"] else 0 for _, m in cases()}
        self.assertTrue({0, 1, 2, 6, 7, 30} <= counts, counts)

    def test_keys(self):
        for name, m in cases():
            with self.subTest(name):
                g = layout(m)
                self.assertEqual(set(g), GEO_KEYS)
                self.assertEqual(g["width"], 1200)
                self.assertIsInstance(g["height"], int)
                self.assertEqual([s["id"] for s in g["stations"]], [s["id"] for s in m["stations"]])
                for s in g["stations"]:
                    self.assertTrue({"id", "x", "y", "r"} <= set(s))
                for t in g["tracks"]:
                    self.assertTrue({"id", "kind", "d"} <= set(t))
                    self.assertIn(t["kind"], ("main", "lane", "return"))
                for lb in g["labels"]:
                    self.assertTrue({"for", "text", "x", "y", "size", "anchor", "w", "h"} <= set(lb))
                for t in g["tokens"]:
                    self.assertEqual(set(t), {"item", "x", "y", "r"})
                for n in g["notes"]:
                    self.assertEqual(set(n), {"text", "x", "y", "size"})

    def test_nothing_rotated(self):
        for name, m in cases():
            with self.subTest(name):
                found = set(keys(layout(m)))
                self.assertNotIn("rotate", found)
                self.assertNotIn("transform", found)


class ReadabilityTests(unittest.TestCase):
    def test_labels_never_overlap(self):
        for name, m in cases():
            with self.subTest(name):
                g = layout(m)
                boxes = [label_box(lb) for lb in g["labels"]] + [note_box(n) for n in g["notes"]]
                for i, a in enumerate(boxes):
                    for b in boxes[i + 1:]:
                        self.assertFalse(overlaps(a, b), (a, b))

    def test_labels_clear_of_stations_and_tokens(self):
        for name, m in cases():
            with self.subTest(name):
                g = layout(m)
                things = [circle_box(s) for s in g["stations"]] + [circle_box(t) for t in g["tokens"]]
                for lb in [label_box(x) for x in g["labels"]] + [note_box(n) for n in g["notes"]]:
                    for b in things:
                        self.assertFalse(overlaps(lb, b), (lb, b))

    def test_everything_inside_the_picture(self):
        for name, m in cases():
            with self.subTest(name):
                g = layout(m)
                w, h = g["width"], g["height"]
                boxes = ([circle_box(s) for s in g["stations"]] + [circle_box(t) for t in g["tokens"]]
                         + [label_box(lb) for lb in g["labels"]] + [note_box(n) for n in g["notes"]])
                for b in boxes:
                    self.assertTrue(0 <= b[0] and b[2] <= w and 0 <= b[1] and b[3] <= h, (b, w, h))
                for t in g["tracks"]:
                    for x, y in points(t["d"]):
                        self.assertTrue(0 <= x <= w and 0 <= y <= h, (t["id"], x, y))

    def test_sizes(self):
        for name, m in cases():
            with self.subTest(name):
                g = layout(m)
                names = {s["id"] for s in g["stations"]}
                for lb in g["labels"]:
                    self.assertGreaterEqual(lb["size"], 11.5)
                    if lb["for"] in names and not lb.get("kind"):    # a station name; a detail line is a note
                        self.assertEqual(lb["size"], 28)
                    else:
                        self.assertGreaterEqual(lb["size"], 13)
                    self.assertAlmostEqual(lb["w"], len(lb["text"]) * lb["size"] * 0.56, places=0)
                    self.assertAlmostEqual(lb["h"], lb["size"] * 1.25, places=0)
                for n in g["notes"]:
                    self.assertGreaterEqual(n["size"], 13)
                # every station is named, in full
                self.assertEqual(sorted(lb["for"] for lb in g["labels"] if lb["for"] in names and not lb.get("kind")), sorted(names))
                text = {s["id"]: s["label"] for s in m["stations"]}
                for lb in g["labels"]:
                    if lb["for"] in names and not lb.get("kind"):
                        self.assertEqual(lb["text"], text[lb["for"]])

    def test_colliding_labels_moved_not_shrunk(self):
        # One lane: Combine and Merge stand close, so both would like the spot above their station.
        g = layout(model(run([feat("f1", "building")]), ceiling=1))
        st = {s["id"]: s for s in g["stations"]}
        lb = {x["for"]: x for x in g["labels"]}
        def above(sid):
            return _spot(lb[sid]["text"], st[sid], "above")
        self.assertTrue(overlaps(above("combine"), above("merge")))
        for sid in ("combine", "merge"):
            self.assertEqual(lb[sid]["size"], NAME_SIZE)
        self.assertFalse(overlaps(label_box(lb["combine"]), label_box(lb["merge"])))
        self.assertNotEqual(label_box(lb["merge"]), above("merge"))

    def test_boxed_in_label_moves_down(self):
        station = (100, 100, 128, 128)
        taken = [station, (0, 0, 1200, 99), (0, 129, 1200, 200), (129, 0, 1200, 400), (0, 0, 99, 400)]
        lb = place_label("x", "Merge", 28, station, taken)
        self.assertEqual(lb["size"], 28)
        box = label_box(lb)
        for t in taken:
            self.assertFalse(overlaps(box, t))
        self.assertGreaterEqual(box[1], 200)

    def test_overlaps(self):
        self.assertTrue(overlaps((0, 0, 10, 10), (5, 5, 15, 15)))
        self.assertFalse(overlaps((0, 0, 10, 10), (10, 0, 20, 10)))      # touching is not overlapping
        self.assertFalse(overlaps((0, 0, 10, 10), (0, 11, 10, 20)))
        self.assertTrue(overlaps((0, 0, 100, 100), (40, 40, 50, 50)))     # one inside the other


def _spot(text, station, where):
    """The box a label would have in its preferred spot above a bare station."""
    w, h = len(text) * 28 * 0.56, 28 * 1.25
    top = station["y"] - station["r"] - 6 - h
    return (station["x"] - w / 2, top, station["x"] + w / 2, top + h)


class LaneTests(unittest.TestCase):
    def test_two_lanes(self):
        m = model(run([feat("f1", "building"), feat("f2", "evaluating")]), ceiling=4)
        self.assertEqual(len(m["lanes"]), 2)
        g = layout(m)
        ids = [s["id"] for s in g["stations"]]
        for i in range(2):
            self.assertEqual(ids.count(f"build-{i}"), 1)
            self.assertEqual(ids.count(f"judge-{i}"), 1)
        lb = {x["for"]: x for x in g["labels"] if not x.get("kind")}
        for sid in ("build-0", "judge-0", "build-1", "judge-1"):
            self.assertIn("lane", lb[sid]["text"])

    def test_a_busy_lane_says_which_feature_and_what_it_is_doing(self):
        f1 = feat("f1", "building"); f1["title"] = "Pause at a safe point"
        f2 = feat("f2", "evaluating"); f2["title"] = "A very long title that will not fit on one line under a station at all"
        m = model(run([f1, f2]), ceiling=4)
        g = layout(m)
        detail = {(x["for"], x["kind"]): x["text"] for x in g["labels"] if x.get("kind")}
        b = [k for k in detail if k[1] == "detail" and k[0].startswith("build-")][0]
        self.assertEqual(detail[b], "f1 · Pause at a safe point")
        j = [k for k in detail if k[1] == "detail" and k[0].startswith("judge-")][0]
        self.assertTrue(detail[j].startswith("f2 · A very long") and detail[j].endswith("…"))
        self.assertLessEqual(len(detail[j]), 34)
        self.assertTrue(any(k[1] == "doing" for k in detail), "a second line says what is happening")
        idle = model(run([feat("f1", "passed"), feat("f2", "pending")]), ceiling=4)
        self.assertFalse([x for x in layout(idle)["labels"] if x.get("kind")], "no detail on a lane with nothing at work")
        st = {s["id"]: s for s in g["stations"]}
        self.assertNotEqual(st["build-0"]["y"], st["build-1"]["y"])       # each lane on its own height
        self.assertEqual(st["build-0"]["y"], st["judge-0"]["y"])
        self.assertEqual(len([t for t in g["tracks"] if t["kind"] == "lane"]), 2)

    def check_thin_lanes(self, m):
        g = layout(m)
        self.assertTrue(m["compressed"])
        self.assertFalse([x for x in g["labels"] if "lane" in x["text"]])
        lanes = [t for t in g["tracks"] if t["kind"] == "lane"]
        self.assertEqual(len(lanes), len(m["lanes"]))
        pos = {t["item"]: t for t in g["tokens"]}
        for ln, track in zip(m["lanes"], lanes):
            pts = points(track["d"])
            ys = {y for _, y in pts[3:5]}                                     # the straight run of the lane
            self.assertEqual(len(ys), 1)
            y = ys.pop()
            xs = [x for x, _ in pts[3:5]]
            on = [t for t in g["tokens"] if t["y"] == y and min(xs) <= t["x"] <= max(xs)]
            mine = [t["item"] for t in m["tokens"] if t["lane"] == ln["index"]]
            self.assertEqual(sorted(t["item"] for t in on), sorted(mine))
            for item in mine:
                self.assertEqual(pos[item]["y"], y)
        return g

    def test_seven_lanes(self):
        m = model(run([feat(f"f{i}", "building" if i % 2 else "evaluating") for i in range(7)]), ceiling=7)
        self.assertEqual(len(m["lanes"]), 7)
        self.check_thin_lanes(m)
        # every feature of each lane is on it, one dot each
        g = layout(m)
        on_lanes = [t for t in g["tokens"] if t["r"] <= 4]
        self.assertEqual(len(on_lanes), 7)
        for ln in m["lanes"]:
            self.assertEqual(len(ln["features"]), 1)

    def test_thirty_lanes(self):
        feats = [feat(f"f{i}", ("building", "evaluating", "failed", "pending")[i % 4]) for i in range(30)]
        m = model(run(feats), ceiling=30)
        self.assertEqual(len(m["lanes"]), 30)
        self.check_thin_lanes(m)

    def test_full_lanes_at_six(self):
        m = model(run([feat(f"f{i}", "building") for i in range(6)]), ceiling=6)
        self.assertFalse(m["compressed"])
        g = layout(m)
        self.assertEqual(len([x for x in g["labels"] if "lane" in x["text"]]), 12)


class TrackTests(unittest.TestCase):
    def test_return_track_and_note(self):
        for name, m in cases():
            with self.subTest(name):
                g = layout(m)
                st = {s["id"]: s for s in g["stations"]}
                back = [t for t in g["tracks"] if t["kind"] == "return"]
                self.assertEqual(len(back), 1)
                pts = points(back[0]["d"])
                self.assertEqual(pts[0][0], st["combine"]["x"])            # starts at combine
                self.assertEqual(pts[-1][0], st["split"]["x"])             # ends at the split
                self.assertLessEqual(abs(pts[0][1] - st["combine"]["y"]), st["combine"]["r"])
                self.assertLessEqual(abs(pts[-1][1] - st["split"]["y"]), st["split"]["r"])
                self.assertEqual([n["text"] for n in g["notes"]], ["does not combine → built again on top"])
                self.assertEqual(RETURN_NOTE, "does not combine → built again on top")

    def test_line_runs_left_to_right(self):
        g = layout(model(run([feat("f1", "building")]), ceiling=1))
        xs = [s["x"] for s in g["stations"]]
        self.assertEqual(xs, sorted(xs))
        kinds = [t["kind"] for t in g["tracks"]]
        self.assertEqual(kinds, ["main", "lane", "main", "return"])


class PositionTests(unittest.TestCase):
    def test_tokens_at_their_station(self):
        for name, m in cases():
            with self.subTest(name):
                g = layout(m)
                st = {s["id"]: s for s in g["stations"]}
                self.assertEqual(sorted(t["item"] for t in g["tokens"]), sorted(t["item"] for t in m["tokens"]))
                at = {t["item"]: t["at"] for t in m["tokens"]}
                for t in g["tokens"]:
                    self.assertLessEqual(near(t, st[at[t["item"]]]), 40, (t, at[t["item"]]))

    def test_piled_tokens_in_a_grid(self):
        m = model(run([feat(f"f{i}", "pending") for i in range(12)]), ceiling=1)
        g = layout(m)
        split = next(s for s in g["stations"] if s["id"] == "split")
        toks = g["tokens"]
        self.assertEqual(len(toks), 12)
        self.assertEqual(len({(t["x"], t["y"]) for t in toks}), 12)
        for t in toks:
            self.assertLessEqual(math.hypot(t["x"] - split["x"], t["y"] - split["y"]), 40)
            for u in toks:
                if u is not t:
                    self.assertGreaterEqual(math.hypot(t["x"] - u["x"], t["y"] - u["y"]), 16)


class SnapshotTests(unittest.TestCase):
    def test_snapshot_has_geometry(self):
        with tempfile.TemporaryDirectory() as d:
            snap = snapshot(Path(d), now=NOW)
        g = snap["line"]["geometry"]
        self.assertEqual(set(g), GEO_KEYS)
        self.assertEqual(g, layout({k: v for k, v in snap["line"].items() if k != "geometry"}))


if __name__ == "__main__":
    unittest.main()
