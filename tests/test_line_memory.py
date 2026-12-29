"""f8: the memory shelf under the line diagram, live from the event log.

`line.memory_shelf` is the shelf's model (count, newest entry, last read, which arrows flow); `line.layout` puts the
shelf under everything else as `geometry.shelf`; `snapshot()` sets `line.memory` in any factory project, with a
count of 0 before anything is remembered. On the page the shelf is `g#shelf` in `svg#line`: a button that opens the
Memory view, with green arrows that flow only while memory is being written or read. The page checks run the whole
script against the fake DOM from tests/test_watch_page.py, and are skipped when node is not installed."""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from weld import line as L
from weld import memory
from weld.line import circle_box, label_box, layout, line_model, memory_shelf, note_box, overlaps
from weld.state import Store
from weld.watch import PAGE, snapshot

HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")
NOW = 1_800_000_000.0
GEO_KEYS = {"width", "height", "stations", "tracks", "labels", "tokens", "notes"}


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The page helpers and the fake DOM live in the f4 page tests; loaded as a module object so their test classes are
# not collected a second time here.
wp = _load("watch_page_helpers_memory_shelf", HERE / "test_watch_page.py")


def entry(rid: str, ended: float, title: str = "A remembered run", outcome: str = "merged") -> dict:
    return {"id": rid, "title": title, "outcome": outcome, "ended": ended, "duration_s": 60.0, "cost_usd": 0.5,
            "summary": "It changed one thing.", "files": ["a.py"]}


def ev(t: float, name: str, **data) -> dict:
    return {"t": t, "event": name, **data}


class ShelfModelTests(unittest.TestCase):
    def test_count_newest_and_last_read(self):
        entries = [entry("20261216-100000-aaaa", NOW - 500, "Older"), entry("20261216-110000-bbbb", NOW - 100, "Newest"),
                   entry("20261216-090000-cccc", NOW - 900, "Oldest")]
        logs = {"r1": [ev(NOW - 400, "memory.read", role="builder", ids=["x"], feature="f1")],
                "r2": [ev(NOW - 300, "memory.read", role="planner", ids=["a", "b", "c"])]}
        m = memory_shelf(entries, logs, NOW)
        self.assertEqual(set(m), {"count", "newest", "last_read", "active"})
        self.assertEqual(m["count"], 3)
        self.assertEqual(m["newest"], {"title": "Newest", "ended": NOW - 100})
        self.assertEqual(m["last_read"], "planner read 3 summaries")
        self.assertEqual(m["active"], {"write": False, "plan": False, "build": False})   # all older than 30 s

    def test_one_summary_reads_in_the_singular(self):
        m = memory_shelf([], {"r": [ev(NOW - 5, "memory.read", role="builder", ids=["a"], feature="f2")]}, NOW)
        self.assertEqual(m["last_read"], "builder read 1 summary")

    def test_nothing_remembered(self):
        m = memory_shelf([], {}, NOW)
        self.assertEqual(m, {"count": 0, "newest": None, "last_read": "",
                             "active": {"write": False, "plan": False, "build": False}})

    def test_write_is_live_for_30_seconds_after_memory_written(self):
        for age, live in ((0, True), (29, True), (30, True), (31, False), (600, False)):
            with self.subTest(age=age):
                logs = {"r": [ev(NOW - age, "memory.written", id="r", outcome="merged", replaced=False)]}
                self.assertEqual(memory_shelf([], logs, NOW)["active"],
                                 {"write": live, "plan": False, "build": False})

    def test_write_is_live_while_a_summariser_has_not_finished(self):
        started = [ev(NOW - 900, "agent.start", role="summariser")]
        self.assertTrue(memory_shelf([], {"r": started}, NOW)["active"]["write"])
        done = started + [ev(NOW - 880, "agent.done", role="summariser", cost_usd=0.01)]
        self.assertFalse(memory_shelf([], {"r": done}, NOW)["active"]["write"])
        # a builder finishing says nothing about the summariser
        other = started + [ev(NOW - 880, "agent.done", role="builder", cost_usd=0.01)]
        self.assertTrue(memory_shelf([], {"r": other}, NOW)["active"]["write"])
        # a second summariser started after the first finished is live again
        again = done + [ev(NOW - 10, "agent.start", role="summariser")]
        self.assertTrue(memory_shelf([], {"r": again}, NOW)["active"]["write"])

    def test_plan_and_build_are_live_for_a_recent_read_of_that_role(self):
        plan = {"r": [ev(NOW - 10, "memory.read", role="planner", ids=["a"])]}
        self.assertEqual(memory_shelf([], plan, NOW)["active"], {"write": False, "plan": True, "build": False})
        build = {"r": [ev(NOW - 10, "memory.read", role="builder", ids=["a"], feature="f1")]}
        self.assertEqual(memory_shelf([], build, NOW)["active"], {"write": False, "plan": False, "build": True})
        old = {"r": [ev(NOW - 31, "memory.read", role="planner", ids=["a"]),
                     ev(NOW - 45, "memory.read", role="builder", ids=["a"], feature="f1"),
                     ev(NOW - 60, "memory.written", id="r", outcome="failed", replaced=False)]}
        self.assertEqual(memory_shelf([], old, NOW)["active"], {"write": False, "plan": False, "build": False})

    def test_logs_may_be_a_list_of_event_lists(self):
        logs = [[ev(NOW - 3, "memory.read", role="planner", ids=["a", "b"])], []]
        m = memory_shelf([entry("20261216-110000-bbbb", NOW - 100)], logs, NOW)
        self.assertEqual(m["last_read"], "planner read 2 summaries")
        self.assertTrue(m["active"]["plan"])


def everything_above(g: dict) -> list[tuple]:
    return ([circle_box(s) for s in g["stations"]] + [circle_box(t) for t in g["tokens"]]
            + [label_box(lb) for lb in g["labels"]] + [note_box(n) for n in g["notes"]])


def points(d: str) -> list[tuple[float, float]]:
    return [(float(x), float(y)) for x, y in re.findall(r"(-?[\d.]+),(-?[\d.]+)", d)]


class FixtureShelfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name) / "fixture"
        wp.load_screenshot().make_fixture(root)
        cls.root = root
        cls.snap = snapshot(root)
        cls.index = memory.index(root)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_line_memory_counts_the_fixtures_entries(self):
        mem = self.snap["line"]["memory"]
        self.assertGreaterEqual(len(self.index), 3)
        self.assertEqual(mem["count"], len(self.index))
        newest = max(self.index, key=lambda e: e["ended"])
        self.assertEqual(mem["newest"], {"title": newest["title"], "ended": newest["ended"]})
        self.assertEqual(mem["last_read"], "planner read 2 summaries")     # the building run's planner

    def test_the_shelf_is_under_everything_and_inside_the_picture(self):
        g = self.snap["line"]["geometry"]
        box = g["shelf"]["box"]
        for b in everything_above(g):
            self.assertLessEqual(b[3], box["y"], b)
        self.assertGreaterEqual(box["x"], 0)
        self.assertLessEqual(box["x"] + box["w"], g["width"])
        self.assertLessEqual(box["y"] + box["h"], g["height"])
        # across the line: from the backlog to main
        xs = [s["x"] for s in g["stations"]]
        self.assertLessEqual(box["x"], min(xs) - L.STATION_R)
        self.assertGreaterEqual(box["x"] + box["w"], max(xs) + L.STATION_R)
        for lb in g["shelf"]["labels"]:
            b = label_box(lb)
            self.assertTrue(0 <= b[0] and b[2] <= g["width"] and 0 <= b[1] and b[3] <= g["height"], lb)

    def test_three_arrows_write_from_merge_and_read_to_plan_and_build(self):
        g = self.snap["line"]["geometry"]
        st = {s["id"]: s for s in g["stations"]}
        top = g["shelf"]["box"]["y"]
        arrows = {a["kind"]: a for a in g["shelf"]["arrows"]}
        self.assertEqual(len(g["shelf"]["arrows"]), 3)
        self.assertEqual(set(arrows), {"write", "plan", "build"})
        w, p, b = (points(arrows[k]["d"]) for k in ("write", "plan", "build"))
        # write: from just under merge, down to the shelf's top
        self.assertEqual(w[0][0], st["merge"]["x"])
        self.assertGreater(w[0][1], st["merge"]["y"])
        self.assertEqual(w[-1][1], top)
        # read: from the shelf's top up to just under plan, and up to the lowest build station
        self.assertEqual(p[0][1], top)
        self.assertEqual(p[-1][0], st["plan"]["x"])
        self.assertLess(p[-1][1], top)
        self.assertGreater(p[-1][1], st["plan"]["y"])
        lowest = max((s for s in g["stations"] if s["id"].startswith("build")), key=lambda s: s["y"])
        self.assertEqual(b[0][1], top)
        self.assertGreater(b[-1][1], lowest["y"])
        self.assertLess(abs(b[-1][0] - lowest["x"]), 60)
        for a in g["shelf"]["arrows"]:
            for x, y in points(a["d"]) + points(a["head"]):
                self.assertTrue(0 <= x <= g["width"] and 0 <= y <= g["height"], (a["kind"], x, y))

    def test_labels_overlap_nothing(self):
        g = self.snap["line"]["geometry"]
        shelf = [label_box(lb) for lb in g["shelf"]["labels"]]
        for i, a in enumerate(shelf):
            for b in everything_above(g):
                self.assertFalse(overlaps(a, b), (g["shelf"]["labels"][i]["text"], b))
            for j, b in enumerate(shelf):
                if i != j:
                    self.assertFalse(overlaps(a, b), (g["shelf"]["labels"][i]["text"], g["shelf"]["labels"][j]["text"]))

    def test_labels_are_large_and_say_what_the_design_asks(self):
        labels = self.snap["line"]["geometry"]["shelf"]["labels"]
        for lb in labels:
            self.assertGreaterEqual(lb["size"], L.NOTE_SIZE)
            self.assertGreaterEqual(lb["size"], 13)
        texts = [lb["text"] for lb in labels]
        self.assertIn("%d items remembered" % len(self.index), texts)
        newest = max(self.index, key=lambda e: e["ended"])
        self.assertTrue(any(newest["title"][:30] in t for t in texts), texts)
        self.assertTrue(any(t.startswith("ended ") and re.search(r"\d\d:\d\d on \d{1,2} \w{3}", t) for t in texts), texts)
        self.assertIn("planner read 2 summaries", texts)
        self.assertIn("Memory", texts)

    def test_the_rest_of_the_line_is_unchanged(self):
        line = self.snap["line"]
        bare = {k: v for k, v in line.items() if k not in ("geometry", "memory")}
        g, before = line["geometry"], layout(bare)
        self.assertEqual(set(before), GEO_KEYS)
        self.assertEqual(set(g), GEO_KEYS | {"shelf"})
        for k in GEO_KEYS - {"height"}:
            self.assertEqual(g[k], before[k], k)
        self.assertGreater(g["height"], before["height"])
        self.assertEqual(g, layout({k: v for k, v in line.items() if k != "geometry"}))


class NoMemoryTests(unittest.TestCase):
    def test_a_project_with_no_memory_has_an_empty_shelf_and_the_same_line(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            Store(root)                                   # a factory project with no runs and no memory
            self.assertFalse((root / ".weld" / "memory").exists())
            snap = snapshot(root, now=NOW)
            self.assertFalse((root / ".weld" / "memory").exists())          # reading creates nothing
        line = snap["line"]
        self.assertEqual(line["memory"], {"count": 0, "newest": None, "last_read": "",
                                          "active": {"write": False, "plan": False, "build": False}})
        shelf = line["geometry"]["shelf"]
        texts = [lb["text"] for lb in shelf["labels"]]
        self.assertIn("no items remembered yet", texts)
        self.assertEqual(len(shelf["arrows"]), 3)
        # everything else is what the line was before the shelf
        bare = {k: v for k, v in line.items() if k not in ("geometry", "memory")}
        self.assertEqual(bare, line_model(None, [], NOW, 1, snap["stall_after_s"], [], []))
        before = layout(bare)
        for k in GEO_KEYS - {"height"}:
            self.assertEqual(line["geometry"][k], before[k], k)

    def test_a_folder_that_is_not_a_project_has_no_shelf(self):
        with tempfile.TemporaryDirectory() as d:
            snap = snapshot(Path(d), now=NOW)
        self.assertNotIn("memory", snap["line"])
        self.assertEqual(set(snap["line"]["geometry"]), GEO_KEYS)


class PageStringTests(unittest.TestCase):
    def test_shelf_is_a_button_inside_the_line(self):
        svg = PAGE[PAGE.index('<svg id="line"'):PAGE.index("</svg>", PAGE.index('<svg id="line"'))]
        m = re.search(r"<g id=\"shelf\"[^>]*>", svg)
        self.assertIsNotNone(m)
        for attr in ('role="button"', 'tabindex="0"', "aria-label="):
            self.assertIn(attr, m.group(0))
        self.assertNotIn('role="img"', svg[:svg.index(">")])          # a button inside an image would be hidden

    def test_arrows_are_green_and_flow_only_when_active(self):
        rules = dict(wp.rules(wp.css()))
        self.assertIn("stroke:var(--pass)", rules[".mem-line"])
        self.assertNotIn("animation", rules[".mem-line"])
        self.assertIn("animation:memflow", wp.first(".mem-line.active"))
        self.assertIn(".mem-line.active{animation:none}", wp.media("(prefers-reduced-motion: reduce)"))
        self.assertIn("'mem-line' + (live[p.getAttribute('data-arrow')] ? ' active' : '')", wp.js())

    def test_text_only(self):
        start = wp.js().index("function drawShelf(")
        code = wp.js()[start:wp.js().index("function newToken(", start)]
        self.assertIn("t.textContent = l.text;", code)
        self.assertNotIn("innerHTML", code)

    def test_shelf_fonts_read(self):
        rules = dict(wp.rules(wp.css()))
        self.assertIn("28px var(--serif)", rules[".mem-name"])
        self.assertIn("14px", rules[".mem-text"])
        self.assertIn("fill:var(--ink)", rules[".mem-text"])


RUN = r"""
P.addEventListener = function (type, fn) { (this._on = this._on || {})[type] = (this._on[type] || []).concat([fn]); };
fetch = function (url) {
  var body = url === '/api/memory' ? {entries: []} : DATA;
  return Promise.resolve({ok: true, status: 200, json: function () { return Promise.resolve(body); }});
};
"""

AFTER = r"""
function shelf() {
  var s = $('shelf'), texts = [];
  s.walk(function (e) { if (e.tagName === 'TEXT') texts.push(e.textContent); });
  return {display: s.getAttribute('display'), role: s.getAttribute('role'), tabindex: s.getAttribute('tabindex'),
          label: s.getAttribute('aria-label'), texts: texts,
          arrows: s.querySelectorAll('path.mem-line').map(function (p) { return [p.getAttribute('data-arrow'), p.getAttribute('class')]; }),
          parent: s.parentNode.getAttribute('id')};
}
function tab() { return $('view-memory').getAttribute('aria-selected') === 'true' && !$('memory-view').hidden; }
function fire(type, ev) { ($('shelf')._on[type] || []).forEach(function (fn) { fn(ev); }); }
setTimeout(function () {
  var out = {};
  try { draw(JSON.parse(JSON.stringify(DATA))); STEPS(out); } catch (e) { console.error(e.stack); process.exit(3); }
  console.log(JSON.stringify(out));
}, 50);
"""


@unittest.skipUnless(NODE, "node is not installed; the string checks above still cover the shelf code")
class ShelfScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap = wp.fixture_snapshot()

    def run_js(self, steps: str, data: dict | None = None) -> dict:
        tree = wp._Tree()
        tree.feed(wp.markup())
        data = self.snap if data is None else data
        src = ("var TREE = %s, DATA = %s, SEARCH = %s;\n" % (json.dumps(tree.root), json.dumps(data), json.dumps(""))
               + wp.FAKE_PAGE + RUN + wp.js() + "\nfunction STEPS(out) {\n" + steps + "\n}\n" + AFTER)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.js"
            path.write_text(src)
            r = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_the_fixture_draws_the_shelf(self):
        out = self.run_js("out.s = shelf();")["s"]
        mem = self.snap["line"]["memory"]
        self.assertEqual(out["parent"], "line")
        self.assertIsNone(out["display"])
        self.assertEqual((out["role"], out["tabindex"]), ("button", "0"))
        self.assertIn("%d items remembered" % mem["count"], out["label"])
        self.assertIn(mem["newest"]["title"], out["label"])
        self.assertIn("Memory view", out["label"])
        for lb in self.snap["line"]["geometry"]["shelf"]["labels"]:
            self.assertIn(lb["text"], out["texts"])
        self.assertEqual(sorted(a for a, _ in out["arrows"]), ["build", "plan", "write"])
        for kind, cls in out["arrows"]:
            self.assertEqual("active" in cls.split(), bool(mem["active"][kind]), kind)
            self.assertIn("mem-line", cls.split())

    def test_active_only_where_the_flag_is_true(self):
        for flags in ({"write": True, "plan": False, "build": False}, {"write": False, "plan": True, "build": True},
                      {"write": False, "plan": False, "build": False}):
            with self.subTest(flags=flags):
                data = copy.deepcopy(self.snap)
                data["line"]["memory"]["active"] = flags
                out = self.run_js("out.s = shelf();", data)["s"]
                self.assertEqual({k: "active" in c.split() for k, c in out["arrows"]}, flags)

    def test_click_enter_and_space_open_the_memory_tab(self):
        steps = r"""
          chooseView('diagram'); out.before = tab();
          fire('click', {}); out.click = tab();
          chooseView('diagram'); var stopped = false;
          fire('keydown', {key: 'Enter', preventDefault: function () { stopped = true; }}); out.enter = [tab(), stopped];
          chooseView('diagram');
          fire('keydown', {key: ' ', preventDefault: function () {}}); out.space = tab();
          chooseView('diagram');
          fire('keydown', {key: 'a', preventDefault: function () {}}); out.other = tab();
        """
        out = self.run_js(steps)
        self.assertFalse(out["before"])
        self.assertTrue(out["click"])
        self.assertEqual(out["enter"], [True, True])
        self.assertTrue(out["space"])
        self.assertFalse(out["other"])

    def test_no_shelf_in_the_line_hides_it(self):
        data = copy.deepcopy(self.snap)
        del data["line"]["memory"]
        del data["line"]["geometry"]["shelf"]
        out = self.run_js("out.s = shelf();", data)["s"]
        self.assertEqual(out["display"], "none")
        self.assertEqual(out["texts"], [])


if __name__ == "__main__":
    unittest.main()
