"""f5: the living diagram on `weld watch`, drawn from snap.line and snap.line.geometry.

String checks on PAGE for the drawing code, the motion (breathe, turn, flash: transform and opacity only, off under
reduced motion and in still mode) and the just-now line; and, where node is installed, the whole page script run
against the fake DOM from tests/test_watch_page.py, fed the screenshot fixture's snapshot and hand-built models."""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from weld.line import layout, line_model
from weld.watch import PAGE, STALL_SECONDS

HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# The page helpers and the fake DOM live in the f4 page tests; loaded as a module object so their test classes are
# not collected a second time here.
wp = _load("watch_page_helpers", HERE / "test_watch_page.py")


def body(name: str) -> str:
    """One function of the page script, by brace counting."""
    src = wp.js()
    start = src.index("function %s(" % name)
    i, depth = src.index("{", start), 0
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        i += 1
        if depth == 0:
            return src[start:i]


def keyframes(name: str) -> str:
    css = wp.css()
    start = css.index("@keyframes %s{" % name) + len("@keyframes %s{" % name)
    depth, i = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(css[i], 0)
        i += 1
    return css[start:i - 1]


def with_line(model: dict) -> dict:
    model["geometry"] = layout(model)
    return model


def wide_model(n: int = 30) -> dict:
    """A run of n independent features on 30 builders: n lanes, drawn compressed."""
    feats = [{"id": "f%d" % (i + 1), "title": "Feature number %d with a long full title" % (i + 1),
              "status": "building" if i % 3 == 0 else "evaluating" if i % 3 == 1 else "pending",
              "attempts": 1, "after": [], "verdicts_count": 0} for i in range(n)]
    run = {"id": "r-wide", "title": "Thirty at once", "phase": "building", "note": "", "station": "build",
           "features": feats, "created": time.time() - 60}
    return with_line(line_model(run, [], time.time(), 30, STALL_SECONDS, [], []))


class DrawingCodeTests(unittest.TestCase):
    def test_the_diagram_is_drawn_from_the_line_model_only(self):
        self.assertIn("function drawDiagram(line)", wp.js())
        self.assertIn("drawDiagram(data.line);", body("draw"))
        self.assertNotIn("var STATIONS", PAGE)
        self.assertNotIn("['plan', 'review', 'build', 'judge', 'merge']", PAGE)
        self.assertNotIn('data-station="plan"', wp.markup())          # no fixed stations in the markup
        self.assertNotIn("drawLine(", PAGE)
        d = body("drawDiagram")
        self.assertIn("var g = line.geometry", d)
        self.assertIn("root.setAttribute('viewBox', '0 0 ' + g.width + ' ' + g.height);", d)
        self.assertIn("$('lanes-note').textContent = line.lanes_text", d)
        self.assertIn("$('line-counts').textContent = line.counts_text", d)

    def test_layers_and_elements(self):
        svg = wp.element("line")
        self.assertLess(svg.index('id="track"'), svg.index('id="items"'))      # tokens over the tracks
        self.assertIn("$('track')", body("drawTracks"))
        self.assertIn("$('items')", body("drawTokens"))
        tok = body("newToken")
        self.assertIn("svg('g', {'class': 'tok', 'data-item': item})", tok)
        self.assertIn("svg('title', {})", tok)
        self.assertIn("'tok tok-' + t.state", body("drawTokens"))
        st = body("drawStations")
        self.assertIn("'data-station': s.id", st)
        self.assertIn("s.state === 'active' ? ' on' : s.state === 'slow' ? ' slow'", st)
        self.assertIn("createElementNS(SVGNS, tag)", body("svg"))

    def test_lanes_note_and_counts_sit_above_the_diagram(self):
        m = wp.markup()
        self.assertLess(m.index('id="lanes-note"'), m.index('<svg id="line"'))
        self.assertLess(m.index('id="line-counts"'), m.index('<svg id="line"'))
        self.assertEqual(m.count('id="lanes-note"'), 1)
        self.assertEqual(m.count('id="line-counts"'), 1)

    def test_just_now_line_falls_back_to_the_line_caption(self):
        now = body("drawNow")
        self.assertIn("data.line && data.line.caption", now)
        self.assertIn("$('now-title').textContent = now.title;", now)
        self.assertIn("nowTick();", now)
        self.assertIn("nowTick();", body("tick"))
        self.assertNotIn("fetch", body("tick"))


class MotionTests(unittest.TestCase):
    def test_keyframes_change_only_transform_and_opacity(self):
        for name in ("breathe", "turn", "flash"):
            frames = keyframes(name)
            props = set(re.findall(r"([\w-]+)\s*:", frames))
            self.assertTrue(props, name)
            self.assertLessEqual(props, {"transform", "opacity"}, name)

    def test_each_animation_is_applied_where_the_spec_says(self):
        rules = wp.rules(wp.css())
        applied = {name: [s for s, d in rules if re.search(r"animation:%s(?![\w-])" % name, d)] for name in ("breathe", "turn", "flash")}
        self.assertTrue(any(s.startswith(".station.on") for s in applied["breathe"]), applied)
        self.assertIn(".station.on .ring", applied["turn"])
        self.assertTrue(any(s.startswith(".tok.flash") for s in applied["flash"]), applied)
        self.assertFalse([s for s in applied["flash"] if s.startswith("#status")])   # the headline sweeps instead

    def test_motion_is_off_when_reduced_and_in_still_mode(self):
        reduced = wp.media("(prefers-reduced-motion: reduce)")
        off = next(s for s, d in wp.rules(reduced) if d.strip() == "animation:none" and ".tok.flash" in s)
        for sel in (".station.on .glow", ".station.on .ring", ".tok.flash .flare"):
            self.assertIn(sel, off.split(","))
        self.assertIn(".still *,.still *::before,.still *::after{animation:none!important;transition:none!important}", PAGE)

    def test_live_orange_only_marks_active_work_in_the_diagram(self):
        start = wp.css().index("/* The living diagram")
        part = wp.css()[start:wp.css().index(".empty-line", start)]
        for sel, decl in wp.rules(part):
            if "var(--live)" in decl:
                self.assertTrue(".on" in sel or "tok-active" in sel, sel)

    def test_station_names_are_large_italic_serif(self):
        decl = dict(wp.rules(wp.css()))[".st-name"]
        self.assertIn("italic", decl)
        self.assertIn("28px var(--serif)", decl)


RUN = r"""
function report() {
  var toks = $('items').children.filter(function (e) { return e.getAttribute('data-item') !== null; });
  var texts = [];
  $('line').walk(function (e) { if (e.tagName === 'TEXT') texts.push(e.textContent); });
  return {
    items: toks.map(function (e) { return {item: e.getAttribute('data-item'), cls: e.getAttribute('class'),
                                           title: e.querySelector('title').textContent, el: e}; }),
    on: $('line').querySelectorAll('g').filter(function (e) { return (' ' + e.getAttribute('class') + ' ').indexOf(' on ') >= 0; })
          .map(function (e) { return e.getAttribute('data-station'); }),
    slow: $('line').querySelectorAll('g').filter(function (e) { return (' ' + e.getAttribute('class') + ' ').indexOf(' slow ') >= 0; })
          .map(function (e) { return e.getAttribute('data-station'); }),
    stations: $('line').querySelectorAll('g').filter(function (e) { return e.getAttribute('data-station') !== null; }).length,
    texts: texts, viewBox: $('line').getAttribute('viewBox'), tracks: $('track').children.length,
    lanes: $('lanes-note').textContent, counts: $('line-counts').textContent,
    empty: $('now-empty').textContent, emptyHidden: $('now-empty').hidden, captionHidden: $('caption').hidden,
    list: $('line-list').children.filter(function (e) { return e.getAttribute('class') !== 'grp'; }).length
  };
}
function strip(r) { r.items.forEach(function (x) { delete x.el; }); return r; }
setTimeout(function () {
  var out = {};
  try { STEPS(out); } catch (e) { console.error(e.stack); process.exit(3); }
  console.log(JSON.stringify(out));
}, 50);
"""


@unittest.skipUnless(NODE, "node is not installed; the string checks above still cover the diagram code")
class DiagramScriptTests(unittest.TestCase):
    """The whole page script under node, against the fake DOM from the f4 page tests."""

    @classmethod
    def setUpClass(cls):
        cls.snap = wp.fixture_snapshot()

    def run_js(self, steps: str, data: dict | None = None, extra: dict | None = None, search: str = "?still") -> dict:
        tree = wp._Tree()
        tree.feed(wp.markup())
        data = self.snap if data is None else data
        src = ("var TREE = %s, DATA = %s, SEARCH = %s, EXTRA = %s;\n" % (json.dumps(tree.root), json.dumps(data),
                                                                       json.dumps(search), json.dumps(extra or {}))
               + wp.FAKE_PAGE + wp.js() + "\nfunction STEPS(out) {\n" + steps + "\n}\n" + RUN)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.js"
            path.write_text(src)
            r = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_the_fixture_draws_every_token_and_the_working_stations(self):
        out = self.run_js("out.r = strip(report());")["r"]
        line = self.snap["line"]
        self.assertEqual(len(line["tokens"]), 4)
        self.assertEqual(len(out["items"]), len(line["tokens"]))
        self.assertEqual([x["item"] for x in out["items"]], [t["item"] for t in line["tokens"]])
        self.assertIn("build-0", out["on"])
        self.assertIn("judge-1", out["on"])
        self.assertEqual(out["stations"], len(line["stations"]))
        self.assertEqual(out["viewBox"], "0 0 %d %d" % (line["geometry"]["width"], line["geometry"]["height"]))
        self.assertEqual(out["lanes"], line["lanes_text"])
        self.assertEqual(out["counts"], line["counts_text"])
        for x, t in zip(out["items"], line["tokens"]):
            self.assertIn("tok-" + t["state"], x["cls"].split())
            self.assertIn(t["title"], x["title"])                   # the full title, never cut
            self.assertIn(t["step"], x["title"])
        for name in ("Backlog", "Plan", "Review", "Combine", "Merge", "Main", "Build · lane 1", "Judge · lane 2"):
            self.assertIn(name, out["texts"])
        self.assertIn("does not combine → built again on top", out["texts"])
        self.assertEqual(out["list"], len(line["table_rows"]))      # the text list keeps every row

    def test_render_problems_passes_for_the_drawn_fixture(self):
        steps = r"""
          function html(n) {
            if (n.nodeType === 3) return n.data.replace(/&/g, '&amp;').replace(/</g, '&lt;');
            var a = '', tag = n.tagName.toLowerCase();
            for (var k in n.attrs) a += ' ' + k + '="' + String(n.attrs[k]).replace(/"/g, '&quot;') + '"';
            return '<' + tag + a + '>' + n.childNodes.map(html).join('') + '</' + tag + '>';
          }
          out.dom = html(htmlEl);
        """
        for search in ("?still", ""):
            out = self.run_js(steps, search=search)
            self.assertEqual(wp.load_screenshot().render_problems(out["dom"]), [], search)
            self.assertEqual(out["dom"].count('data-item="'), len(self.snap["line"]["tokens"]), search)

    def test_a_changed_state_flashes_that_token_only(self):
        steps = r"""
          var a = JSON.parse(JSON.stringify(DATA.line)), b = JSON.parse(JSON.stringify(DATA.line));
          var keep = findItem(a.tokens[1].item);
          drawDiagram(a);
          out.same = strip(report());
          drawDiagram(a);
          out.twice = strip(report());
          b.tokens[1].state = 'passed';
          drawDiagram(b);
          out.changed = strip(report());
          out.reused = findItem(a.tokens[1].item) === keep;
          out.count = $('items').children.length;
        """
        out = self.run_js(steps)
        line = self.snap["line"]
        self.assertEqual(line["tokens"][1]["state"], "active")
        for k in ("same", "twice"):
            self.assertFalse([x for x in out[k]["items"] if "flash" in x["cls"].split()], k)
        flashed = [x["item"] for x in out["changed"]["items"] if "flash" in x["cls"].split()]
        self.assertEqual(flashed, [line["tokens"][1]["item"]])
        self.assertIn("tok-passed", out["changed"]["items"][1]["cls"].split())
        self.assertTrue(out["reused"])                              # kept, not re-created
        self.assertEqual(out["count"], len(line["tokens"]))

    def test_thirty_lanes_draw_compressed_with_no_lane_text(self):
        model = wide_model(30)
        self.assertTrue(model["compressed"])
        data = copy.deepcopy(self.snap)
        data["line"] = model
        out = self.run_js("out.r = strip(report());", data=data)["r"]
        self.assertEqual(len(out["items"]), 30)
        self.assertFalse([t for t in out["texts"] if re.search(r"\blane\b", t, re.I)], out["texts"])
        self.assertIn("Build", out["texts"])
        self.assertIn("Judge", out["texts"])
        self.assertEqual(out["lanes"], "30 lanes in use · up to 30 at once")
        self.assertIn("build", out["on"])

    def test_with_no_one_at_work_the_line_caption_is_the_sentence(self):
        now = time.time()
        paused = {"id": "r-p", "title": "Dark mode", "phase": "building", "note": "paused: daily budget reached",
                  "features": [], "created": now - 100}
        waiting = {"id": "r-w", "title": "Shortcuts", "phase": "awaiting-spec", "note": "", "features": [],
                   "created": now - 100}
        job = [{"id": "j1", "kind": "design", "status": "running", "line": "design: drawing concept 2 of 3"}]
        cases = {"idle": (None, []), "job": (None, job), "paused": (paused, []), "waiting": (waiting, [])}
        for mode, (run, jobs) in cases.items():
            model = with_line(line_model(run, [], now, 2, STALL_SECONDS, jobs, []))
            self.assertEqual(model["mode"], mode)
            data = copy.deepcopy(self.snap)
            data["now"], data["line"] = None, model
            out = self.run_js("out.r = strip(report());", data=data)["r"]
            self.assertFalse(out["emptyHidden"], mode)
            self.assertTrue(out["captionHidden"], mode)
            self.assertEqual(out["empty"], model["caption"], mode)
            self.assertTrue(out["empty"].strip(), mode)

    def test_the_just_now_line_is_filled_from_snap_now(self):
        out = self.run_js("out.title = $('now-title').textContent; out.id = $('now-id').textContent;"
                          "out.role = $('now-role').textContent; out.clock = $('now-clock').textContent;"
                          "out.hidden = $('caption').hidden;")
        now = self.snap["now"]
        self.assertIsNotNone(now)
        self.assertFalse(out["hidden"])
        self.assertEqual((out["title"], out["id"], out["role"]), (now["title"], now["id"], now["role"]))
        self.assertTrue(out["clock"])


if __name__ == "__main__":
    unittest.main()
