"""f7: opening a memory entry in place on `weld watch`: verdicts, evidence, the timeline and the change.

String checks on PAGE for the detail's CSS (readable sizes, sentences in full ink) and that its code sets text
only; and, where node is installed, the whole page script run against the fake DOM from tests/test_watch_page.py.
There /api/runs answers the screenshot fixture's snapshot and every memory URL answers what the dashboard's own
`Handler._memory_json` gives for the fixture (a 404 where it gives None). The fixture is not a git repository, so
its diffs are all 404s; one test hands the merged run a made-up diff to show how a real one is drawn. Clicks are
dispatched to the listeners the page script added, and counted."""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from weld import memory
from weld.watch import PAGE, Handler, snapshot

HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Helpers and the fake DOM from the f4 page tests, loaded as a module object so their tests are not collected twice.
wp = _load("watch_page_helpers_memory_detail", HERE / "test_watch_page.py")


def detail_code() -> str:
    """The page script's part that opens an entry: from its comment to the poll."""
    src = wp.js()
    start = src.index("/* Opening an entry")
    return src[start:src.index("var poll;", start)]


def fixture() -> tuple[dict, list[dict], dict]:
    """The screenshot fixture's snapshot, its memory entries (newest first, in full) and what every memory URL
    answers, as {url: [status, body]}, straight from the dashboard's handler."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        wp.load_screenshot().make_fixture(root)
        handler = SimpleNamespace(root=root)
        routes = {}
        entries = []
        for line in memory.index(root):
            entries.append(memory.load(root, line["id"]))
            for url in ("/api/memory/%s" % line["id"], "/api/runs/%s/events" % line["id"],
                        "/api/runs/%s/diff" % line["id"]):
                body = Handler._memory_json(handler, url)
                routes[url] = [404, None] if body is None else [200, body]
        routes["/api/memory"] = [200, Handler._memory_json(handler, "/api/memory")]
        return snapshot(root), entries, routes


# After the fake DOM: fetch answers from ROUTES (anything else is the snapshot), click listeners are kept on the
# element and click(el) runs them, counting every activation in CLICKS.
WIRING = r"""
var CLICKS = 0;
P.addEventListener = function (type, fn) { if (type === 'click') (this.onclicks = this.onclicks || []).push(fn); };
function click(el) {
  CLICKS++;
  (el.onclicks || []).forEach(function (fn) { fn({target: el, preventDefault: function () {}}); });
}
fetch = function (url) {
  FETCHED.push(url);
  var r = url in ROUTES ? ROUTES[url] : [200, DATA];
  return Promise.resolve({ok: r[0] === 200, status: r[0], json: function () { return Promise.resolve(r[1]); }});
};
"""

RUN = r"""
function item(id) { return $('memory-list').querySelector('[data-run="' + id + '"]'); }
function button(label) {
  return $('memory-list').querySelectorAll('button').filter(function (b) { return b.textContent === label; })[0] || null;
}
function state() {
  var list = $('memory-list'), d = list.querySelector('.mem-detail');
  return {
    order: list.children.map(function (k) {
      return {run: k.getAttribute('data-run'), detail: k.getAttribute('data-for'), cls: k.getAttribute('class'),
              expanded: k.getAttribute('aria-expanded'), hidden: k.hidden};
    }),
    text: d ? d.textContent : null,
    lines: d ? d.querySelectorAll('p,li').map(function (t) { return t.textContent; }) : [],
    events: d ? d.querySelectorAll('li').filter(function (l) { return l.parentNode.getAttribute('class') === 'mem-events'; })
                 .map(function (l) { return {time: l.querySelector('.mem-time').textContent, text: l.textContent}; }) : [],
    pre: d ? d.querySelectorAll('pre').map(function (p) { return {cls: p.getAttribute('class'), text: p.textContent}; }) : [],
    buttons: d ? d.querySelectorAll('button').map(function (b) { return b.textContent; }) : []
  };
}
var at = 0;
function next() {
  if (at >= STEPS.length) { console.log(JSON.stringify(OUT)); return; }
  try { STEPS[at++](OUT); } catch (e) { console.error(e.stack); process.exit(3); }
  setTimeout(next, 30);
}
var OUT = {};
setTimeout(next, 50);
"""

STORE = ("var localStorage = {v: {}, getItem: function (k) { return k in this.v ? this.v[k] : null; },"
         " setItem: function (k, v) { this.v[k] = String(v); }};\n")

DIFF = {"sha": "0123456789abcdef0123456789abcdef01234567",
        "stat": " factory/export.py | 48 ++++++++\n 1 file changed, 48 insertions(+)",
        "patch": "diff --git a/factory/export.py b/factory/export.py\n+def export(store):\n+    return rows\n",
        "cut": False}


class StaticTests(unittest.TestCase):
    def test_detail_sentences_read_in_full_ink_at_13px_or_more(self):
        css = wp.rules(wp.css())
        found = [d for s, d in css if ".mem-detail p" in s and ".mem-detail li" in s]
        self.assertTrue(found, "no rule for .mem-detail p and li")
        for decl in found:
            self.assertIn("color:var(--ink)", decl)
            self.assertNotIn("--ink-2", decl)
            size = float(re.search(r"font(?:-size)?:[^;]*?(\d+(?:\.\d+)?)px", decl).group(1))
            self.assertGreaterEqual(size, 13)

    def test_every_memory_font_is_11_5px_or_more(self):
        seen = 0
        for sel, decl in wp.rules(wp.css()):
            if "mem" in sel:
                for value in re.findall(r"font(?:-size)?:([^;]*)", decl):
                    m = re.search(r"(\d+(?:\.\d+)?)px", value)
                    if m:
                        seen += 1
                        self.assertGreaterEqual(float(m.group(1)), 11.5, sel)
        self.assertGreater(seen, 8)

    def test_the_detail_sets_text_only(self):
        code = detail_code()
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
            self.assertNotIn(bad, code)
        self.assertIn("textContent", code)
        for url in ("getJSON('/api/memory/' + id)", "getJSON('/api/runs/' + id + '/events')",
                    "getJSON('/api/runs/' + id + '/diff')"):
            self.assertIn(url, code)
        for label in ("'Full timeline'", "'The change'"):
            self.assertIn(label, code)


@unittest.skipUnless(NODE, "node is not installed; the string checks above still cover the detail code")
class DetailScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap, cls.entries, cls.routes = fixture()
        cls.by_outcome = {e["outcome"]: e for e in cls.entries}

    def run_js(self, steps: list[str], routes: dict | None = None) -> dict:
        tree = wp._Tree()
        tree.feed(wp.markup())
        src = ("var TREE = %s, DATA = %s, SEARCH = '', ROUTES = %s, FETCHED = [];\n"
               % (json.dumps(tree.root), json.dumps(self.snap), json.dumps(routes or self.routes))
               + STORE + wp.FAKE_PAGE + WIRING + wp.js()
               + "\nvar STEPS = [%s];\n" % ",\n".join("function (out) {\n%s\n}" % s for s in steps) + RUN)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.js"
            path.write_text(src)
            r = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def open_steps(self, run_id: str) -> list[str]:
        return ["chooseView('memory');", "click(item(%s));" % json.dumps(run_id)]

    def assert_open_under(self, order: list[dict], run_id: str):
        runs = [o["run"] for o in order]
        i = runs.index(run_id)
        self.assertEqual(order[i]["expanded"], "true")
        self.assertEqual(order[i + 1]["detail"], run_id)                  # directly under its item
        self.assertIn("mem-detail", order[i + 1]["cls"].split())
        self.assertEqual(len([o for o in order if o["detail"]]), 1)
        for o in order:
            if o["run"] and o["run"] != run_id:
                self.assertEqual(o["expanded"], "false")

    def test_the_fixture_has_what_the_detail_shows(self):
        self.assertEqual(set(self.by_outcome), {"merged", "failed", "stopped"})
        merged = self.by_outcome["merged"]
        self.assertTrue(merged["decisions"] and merged["files"] and merged["sent_back"])
        self.assertTrue(any(c["evidence"] for f in merged["features"] for v in f["verdicts"] for c in v["criteria"]))

    def test_selecting_an_item_fills_the_detail_under_it(self):
        for outcome in ("merged", "failed", "stopped"):
            e = self.by_outcome[outcome]
            out = self.run_js(self.open_steps(e["id"]) + ["out.s = state();"])
            s = out["s"]
            self.assert_open_under(s["order"], e["id"])
            text = s["text"]
            for f in e["features"]:
                self.assertIn(f["id"], text, outcome)
                self.assertIn(f["title"], text, outcome)
                for i, v in enumerate(f["verdicts"]):
                    self.assertIn("Attempt %d: %s, score %s/10" % (i + 1, "passed" if v["pass"] else "sent back",
                                                                   v["score"]), text)
                    for c in v["criteria"]:
                        self.assertIn(c["evidence"], text, outcome)
                        self.assertIn(c["criterion"], text, outcome)
            for sb in e["sent_back"]:
                line = next(x for x in s["lines"] if x.startswith("%s, attempt %s:" % (sb["feature"], sb["attempt"])))
                for issue in sb["issues"]:
                    self.assertIn(issue, line)
            self.assertTrue(e["sent_back"], outcome)                     # every fixture entry was sent back once
            for dec in e["decisions"]:
                self.assertIn(dec, s["lines"])
            for path in e["files"]:
                self.assertIn(path, s["lines"])
            self.assertEqual(s["buttons"], ["Full timeline", "The change"])

    def test_selecting_it_again_collapses_it(self):
        e = self.by_outcome["merged"]
        out = self.run_js(self.open_steps(e["id"]) + ["click(item(%s)); out.s = state();" % json.dumps(e["id"])])
        order = out["s"]["order"]
        self.assertIsNone(out["s"]["text"])
        self.assertEqual([o for o in order if o["detail"]], [])
        self.assertEqual({o["expanded"] for o in order}, {"false"})
        self.assertEqual(len(order), len(self.entries))

    def test_selecting_another_item_moves_the_detail(self):
        a, b = self.by_outcome["merged"], self.by_outcome["failed"]
        out = self.run_js(self.open_steps(a["id"]) + ["click(item(%s));" % json.dumps(b["id"]), "out.s = state();"])
        self.assert_open_under(out["s"]["order"], b["id"])
        self.assertIn(b["features"][0]["title"], out["s"]["text"])

    def test_a_poll_and_a_search_keep_the_detail_with_its_item(self):
        e = self.by_outcome["failed"]
        word = "asyncio"
        self.assertIn(word, (e["title"] + e["summary"]).lower())
        out = self.run_js(self.open_steps(e["id"]) + [
            "out.d = $('memory-list').querySelector('.mem-detail'); poll();",
            "out.same = $('memory-list').querySelector('.mem-detail') === out.d; delete out.d; out.a = state();",
            "$('memory-search').value = 'zzqxnothing'; filterMemory(); out.b = state();",
            "$('memory-search').value = %s; filterMemory(); out.c = state();" % json.dumps(word)])
        self.assertTrue(out["same"])
        self.assert_open_under(out["a"]["order"], e["id"])
        self.assertEqual(len(out["a"]["order"]), len(self.entries) + 1)
        self.assertTrue(all(o["hidden"] for o in out["b"]["order"]))     # the detail hides with its item
        shown = [o for o in out["c"]["order"] if not o["hidden"]]
        self.assertEqual([(o["run"], o["detail"]) for o in shown], [(e["id"], None), (None, e["id"])])

    def test_full_timeline_lists_one_line_per_event(self):
        e = self.by_outcome["merged"]
        events = self.routes["/api/runs/%s/events" % e["id"]][1]["events"]
        self.assertGreater(len(events), 3)
        out = self.run_js(self.open_steps(e["id"]) + ["click(button('Full timeline'));",
                                                       "out.s = state(); out.fetched = FETCHED.slice();"])
        self.assertIn("/api/runs/%s/events" % e["id"], out["fetched"])
        got = out["s"]["events"]
        self.assertEqual(len(got), len(events))
        for line, ev in zip(got, events):
            self.assertEqual(line["time"], time.strftime("%H:%M:%S", time.localtime(ev["t"])))
            self.assertEqual(line["text"], line["time"] + (ev["text"] or ev["event"]), (line, ev))
        self.assertTrue(any("merged" in ev["text"].lower() for ev in events))

    def test_the_change_shows_the_stat_and_patch_in_a_pre(self):
        e = self.by_outcome["merged"]
        routes = dict(self.routes)
        routes["/api/runs/%s/diff" % e["id"]] = [200, DIFF]
        out = self.run_js(self.open_steps(e["id"]) + ["click(button('The change'));",
                                                       "out.s = state(); out.fetched = FETCHED.slice();"], routes)
        self.assertIn("/api/runs/%s/diff" % e["id"], out["fetched"])
        pre = out["s"]["pre"]
        self.assertEqual(len(pre), 1)
        self.assertIn(DIFF["stat"], pre[0]["text"])
        self.assertIn(DIFF["patch"], pre[0]["text"])
        self.assertLess(pre[0]["text"].index(DIFF["stat"]), pre[0]["text"].index(DIFF["patch"]))

    def test_a_cut_change_says_so(self):
        e = self.by_outcome["merged"]
        routes = dict(self.routes)
        routes["/api/runs/%s/diff" % e["id"]] = [200, {**DIFF, "cut": True}]
        out = self.run_js(self.open_steps(e["id"]) + ["click(button('The change'));", "out.s = state();"], routes)
        self.assertIn("cut", out["s"]["pre"][0]["text"])
        self.assertIn(DIFF["sha"], out["s"]["pre"][0]["text"])

    def test_a_missing_change_says_it_is_not_in_this_history(self):
        for outcome in ("merged", "failed"):                              # the fixture is not a git repository
            e = self.by_outcome[outcome]
            self.assertEqual(self.routes["/api/runs/%s/diff" % e["id"]][0], 404)
            out = self.run_js(self.open_steps(e["id"]) + ["click(button('The change'));", "out.s = state();"])
            self.assertEqual(out["s"]["pre"], [])
            self.assertTrue(any("not in this repository's history" in x for x in out["s"]["lines"]), out["s"]["lines"])

    def test_the_change_is_three_clicks_from_the_memory_tab(self):
        e = self.by_outcome["merged"]
        routes = dict(self.routes)
        routes["/api/runs/%s/diff" % e["id"]] = [200, DIFF]
        out = self.run_js(["out.start = CLICKS; click($('view-memory'));",
                           "click(item(%s));" % json.dumps(e["id"]),
                           "click(button('The change'));",
                           "out.s = state(); out.clicks = CLICKS - out.start;"], routes)
        self.assertEqual(out["clicks"], 3)
        self.assertEqual(len(out["s"]["pre"]), 1)
        self.assertIn(DIFF["patch"], out["s"]["pre"][0]["text"])


if __name__ == "__main__":
    unittest.main()
