"""f6: the Memory tab on `weld watch`: the third tab, its list, the search box and the empty state.

String checks on PAGE for the tab and its panel, the readable CSS of the list and that the memory code sets text
only; and, where node is installed, the whole page script run against the fake DOM from tests/test_watch_page.py,
with /api/runs answered by the screenshot fixture's snapshot and /api/memory by the fixture's memory index."""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from weld import memory
from weld.watch import PAGE, snapshot

HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Helpers and the fake DOM from the f4 page tests, loaded as a module object so their tests are not collected twice.
wp = _load("watch_page_helpers_memory_view", HERE / "test_watch_page.py")


def memory_code() -> str:
    """The page script's memory part: from the Memory list comment to the poll."""
    src = wp.js()
    start = src.index("/* The Memory tab's list")
    return src[start:src.index("var poll;", start)]


def fixture() -> tuple[dict, dict]:
    """The screenshot fixture's snapshot and what /api/memory answers for it."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        wp.load_screenshot().make_fixture(root)
        return snapshot(root), {"entries": memory.index(root)}


class MarkupTests(unittest.TestCase):
    def test_third_tab_after_the_table_tab(self):
        views = wp.element("views")
        tab = re.search(r'<button id="view-memory"[^>]*>([^<]*)</button>', views)
        self.assertIsNotNone(tab)
        self.assertEqual(tab.group(1), "Memory")
        for attr in ('role="tab"', 'aria-controls="memory-view"', 'tabindex="-1"', 'aria-selected="false"'):
            self.assertIn(attr, tab.group(0))
        self.assertLess(views.index('id="view-table"'), views.index('id="view-memory"'))
        self.assertEqual(re.findall(r'role="tab"', views), ['role="tab"'] * 3)

    def test_the_panel_is_hidden_by_default(self):
        panel = re.search(r'<div id="memory-view"[^>]*>', PAGE).group(0)
        self.assertIn('role="tabpanel"', panel)
        self.assertIn('aria-labelledby="view-memory"', panel)
        self.assertRegex(panel, r"\bhidden\b")
        for i in ("memory-search", "memory-list", "memory-empty"):
            self.assertIn('id="%s"' % i, wp.element("memory-view") + PAGE[PAGE.index('id="memory-view"'):])
        self.assertRegex(PAGE, r'<label[^>]*for="memory-search"')

    def test_the_list_reads_in_full_ink(self):
        css = dict(wp.rules(wp.css()))
        for sel in (".mem-sum", ".mem-title"):
            decl = css[sel]
            self.assertIn("color:var(--ink)", decl, sel)
            self.assertNotIn("--ink-2", decl, sel)
            size = float(re.search(r"font(?:-size)?:[^;]*?(\d+(?:\.\d+)?)px", decl).group(1))
            self.assertGreaterEqual(size, 13, sel)
        for sel, decl in wp.rules(wp.css()):
            if "mem" in sel:
                for value in re.findall(r"font(?:-size)?:([^;]*)", decl):
                    m = re.search(r"(\d+(?:\.\d+)?)px", value)
                    if m:
                        self.assertGreaterEqual(float(m.group(1)), 11.5, sel)

    def test_text_only_and_no_ellipsis(self):
        code = memory_code()
        self.assertNotIn("innerHTML", code)
        self.assertIn("textContent = e.title", code)
        self.assertIn("textContent = e.summary", code)
        for s in ("…", "&hellip;", "&#8230;"):
            self.assertNotIn(s, PAGE)

    def test_memory_is_fetched_when_shown_and_on_each_poll(self):
        src = wp.js()
        self.assertIn("if (which === 'memory') loadMemory();", src)
        poll = src[src.index("var poll;"):]
        self.assertIn("if (!$('memory-view').hidden) loadMemory();", poll)
        self.assertIn("getJSON('/api/memory')", memory_code())


RUN = r"""
function view() {
  return {wrap: $('line-wrap').hidden, table: $('now-table').hidden, memory: $('memory-view').hidden,
          d: [$('view-diagram').getAttribute('aria-selected'), $('view-diagram').getAttribute('tabindex')],
          t: [$('view-table').getAttribute('aria-selected'), $('view-table').getAttribute('tabindex')],
          m: [$('view-memory').getAttribute('aria-selected'), $('view-memory').getAttribute('tabindex')]};
}
function items() {
  return $('memory-list').children.map(function (b) {
    var part = function (c) { var e = b.querySelector('.' + c); return e ? e.textContent : null; };
    return {tag: b.tagName, cls: b.getAttribute('class'), id: b.getAttribute('data-run'), hidden: b.hidden,
            title: part('mem-title'), meta: part('mem-meta'), sum: part('mem-sum')};
  });
}
function empty() { return {hidden: $('memory-empty').hidden, text: $('memory-empty').textContent}; }
function key(k) { var stopped = false; viewKey({key: k, preventDefault: function () { stopped = true; }}); return stopped; }
var at = 0;
function next() {
  if (at >= STEPS.length) { console.log(JSON.stringify(OUT)); return; }
  try { STEPS[at++](OUT); } catch (e) { console.error(e.stack); process.exit(3); }
  setTimeout(next, 30);
}
var OUT = {};
setTimeout(next, 50);
"""

# After the fake DOM: /api/memory answers MEMORY and anything else the snapshot; focus is recorded.
WIRING = r"""
fetch = function (url) {
  FETCHED.push(url);
  var body = url === '/api/memory' ? MEMORY : DATA;
  return Promise.resolve({ok: true, status: 200, json: function () { return Promise.resolve(body); }});
};
P.focus = function () { FOCUSED = this.getAttribute('id'); };
"""

STORE = ("var localStorage = {v: {}, getItem: function (k) { return k in this.v ? this.v[k] : null; },"
         " setItem: function (k, v) { this.v[k] = String(v); }};\n")
BLOCKED = ("var localStorage = {getItem: function () { throw new Error('blocked'); },"
           " setItem: function () { throw new Error('blocked'); }};\n")


@unittest.skipUnless(NODE, "node is not installed; the string checks above still cover the memory code")
class MemoryScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap, cls.memory = fixture()

    def run_js(self, steps: list[str], memory_data: dict | None = None, search: str = "",
               store: str = STORE, saved: str | None = None) -> dict:
        tree = wp._Tree()
        tree.feed(wp.markup())
        data = self.memory if memory_data is None else memory_data
        prelude = store + ("localStorage.v['factory-view'] = %s;\n" % json.dumps(saved) if saved else "")
        src = ("var TREE = %s, DATA = %s, SEARCH = %s, MEMORY = %s, FETCHED = [], FOCUSED = null;\n"
               % (json.dumps(tree.root), json.dumps(self.snap), json.dumps(search), json.dumps(data))
               + prelude + wp.FAKE_PAGE + WIRING + wp.js()
               + "\nvar STEPS = [%s];\n" % ",\n".join("function (out) {\n%s\n}" % s for s in steps) + RUN)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.js"
            path.write_text(src)
            r = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_choosing_memory_shows_its_panel_and_saves_the_choice(self):
        out = self.run_js(["out.start = view(); out.fetchedAtStart = FETCHED.slice(); chooseView('memory');",
                           "out.v = view(); out.saved = localStorage.v['factory-view']; out.fetched = FETCHED.slice();"
                           " out.n = items().length;"])
        self.assertEqual(out["start"]["memory"], True)
        self.assertNotIn("/api/memory", out["fetchedAtStart"])        # nothing is fetched until the tab is shown
        v = out["v"]
        self.assertEqual((v["memory"], v["wrap"], v["table"]), (False, True, True))
        self.assertEqual(v["m"], ["true", "0"])
        self.assertEqual(v["d"], ["false", "-1"])
        self.assertEqual(v["t"], ["false", "-1"])
        self.assertEqual(out["saved"], "memory")
        self.assertIn("/api/memory", out["fetched"])
        self.assertEqual(out["n"], len(self.memory["entries"]))

    def test_a_saved_memory_choice_is_read_back(self):
        out = self.run_js(["out.v = view(); out.n = items().length;"], saved="memory")
        self.assertEqual((out["v"]["memory"], out["v"]["wrap"], out["v"]["table"]), (False, True, True))
        self.assertEqual(out["v"]["m"], ["true", "0"])
        self.assertEqual(out["n"], len(self.memory["entries"]))        # the first poll fetched the list

    def test_blocked_storage_still_switches(self):
        out = self.run_js(["out.a = view(); chooseView('memory'); out.b = view();"], store=BLOCKED)
        self.assertEqual(out["a"]["d"][0], "true")
        self.assertEqual(out["b"]["m"][0], "true")
        self.assertFalse(out["b"]["memory"])

    def test_keys_move_between_the_three_tabs(self):
        steps = r"""
          var seen = [];
          function press(k) { var stopped = key(k); seen.push([k, view(), FOCUSED, stopped]); }
          chooseView('table');
          press('ArrowRight'); press('ArrowRight'); press('ArrowLeft'); press('Home'); press('End');
          chooseView('table'); press('ArrowLeft');
          out.seen = seen;
          out.other = key('a');
        """
        out = self.run_js([steps])
        want = [("ArrowRight", "m", "view-memory"), ("ArrowRight", "d", "view-diagram"),
                ("ArrowLeft", "m", "view-memory"), ("Home", "d", "view-diagram"), ("End", "m", "view-memory"),
                ("ArrowLeft", "d", "view-diagram")]
        self.assertEqual(len(out["seen"]), len(want))
        for (k, v, focused, stopped), (wk, tab, wf) in zip(out["seen"], want):
            self.assertEqual(k, wk)
            self.assertEqual(v[tab], ["true", "0"], (k, v))
            for other in {"d", "t", "m"} - {tab}:
                self.assertEqual(v[other], ["false", "-1"], (k, other))
            self.assertEqual(focused, wf, k)
            self.assertTrue(stopped, k)
        self.assertFalse(out["other"])                                    # other keys are left alone

    def test_the_fixture_fills_the_list_newest_first(self):
        out = self.run_js(["chooseView('memory');", "out.items = items(); out.empty = empty();"])
        entries = self.memory["entries"]
        self.assertGreaterEqual(len(entries), 3)
        got = out["items"]
        self.assertEqual([i["id"] for i in got], [e["id"] for e in entries])
        ended = [e["ended"] for e in entries]
        self.assertEqual(ended, sorted(ended, reverse=True))
        for item, e in zip(got, entries):
            self.assertEqual(item["tag"], "BUTTON")
            self.assertIn("mem-item", item["cls"].split())
            self.assertFalse(item["hidden"])
            self.assertEqual(item["title"], e["title"])
            self.assertEqual(item["sum"], e["summary"])
            meta = item["meta"]
            self.assertIn(e["outcome"], meta)
            self.assertRegex(meta, r"(ago|just now)")
            self.assertRegex(meta, r"\d+(s|m\d\ds|h\d\dm)\b")
            self.assertIn("$%.2f" % e["cost_usd"], meta)
        self.assertTrue(out["empty"]["hidden"])

    def test_a_poll_refills_the_list_in_place(self):
        out = self.run_js(["chooseView('memory');",
                           "out.first = $('memory-list').children[0]; MEMORY.entries[0].summary = 'Changed since.'; poll();",
                           "out.same = $('memory-list').children[0] === out.first; delete out.first;"
                           " out.sum = items()[0].sum; out.n = items().length;"])
        self.assertTrue(out["same"])
        self.assertEqual(out["sum"], "Changed since.")
        self.assertEqual(out["n"], len(self.memory["entries"]))

    def test_search_keeps_only_the_entries_with_every_word(self):
        entries = self.memory["entries"]
        word, owner = None, None
        for e in entries:
            others = " ".join((o["title"] + " " + o["summary"]).lower() for o in entries if o is not e)
            for w in re.findall(r"[A-Za-z]{5,}", e["summary"]):
                if w.lower() not in others:
                    word, owner = w, e["id"]
                    break
            if word:
                break
        self.assertIsNotNone(word, "the fixture's summaries share every word")
        typed = word.upper()                                              # case does not matter
        steps = ["chooseView('memory');",
                 "$('memory-search').value = %s; filterMemory(); out.one = items(); out.e1 = empty();" % json.dumps(typed),
                 "$('memory-search').value = %s; filterMemory(); out.both = items();" % json.dumps(typed + " zzqxnothing"),
                 "out.e2 = empty();",
                 "$('memory-search').value = ''; filterMemory(); out.all = items(); out.e3 = empty();"]
        out = self.run_js(steps)
        shown = [i["id"] for i in out["one"] if not i["hidden"]]
        self.assertEqual(shown, [owner])
        self.assertTrue(out["e1"]["hidden"])
        self.assertEqual([i for i in out["both"] if not i["hidden"]], [])          # every word must match
        self.assertFalse(out["e2"]["hidden"])
        self.assertIn("nothing", out["e2"]["text"].lower())
        self.assertIn("matches", out["e2"]["text"].lower())
        self.assertEqual(len([i for i in out["all"] if not i["hidden"]]), len(entries))
        self.assertTrue(out["e3"]["hidden"])

    def test_no_entries_says_how_memory_fills(self):
        out = self.run_js(["chooseView('memory');", "out.items = items(); out.empty = empty();"],
                          memory_data={"entries": []})
        self.assertEqual(out["items"], [])
        self.assertFalse(out["empty"]["hidden"])
        text = out["empty"]["text"]
        self.assertIn("weld memory --rebuild", text)
        self.assertIn("when a run ends", text)

    def test_the_still_pictures_still_draw(self):
        steps = r"""
          function html(n) {
            if (n.nodeType === 3) return n.data.replace(/&/g, '&amp;').replace(/</g, '&lt;');
            var a = '', tag = n.tagName.toLowerCase();
            for (var k in n.attrs) a += ' ' + k + '="' + String(n.attrs[k]).replace(/"/g, '&quot;') + '"';
            return '<' + tag + a + '>' + n.childNodes.map(html).join('') + '</' + tag + '>';
          }
          out.dom = html(htmlEl);
        """
        out = self.run_js([steps], search="?still", saved="memory")
        self.assertEqual(wp.load_screenshot().render_problems(out["dom"]), [])


if __name__ == "__main__":
    unittest.main()
