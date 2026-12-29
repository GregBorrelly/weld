"""f6: the Diagram / Table switch, the table view and the phone layout on `weld watch`.

String checks on PAGE for the switch (tabs, the saved choice behind a try/catch), the table's caption, header cells
and group headings, the state dots shared with the diagram, the phone rules, and that setView only toggles `hidden`
and `aria-selected`; and, where node is installed, the whole page script run against the fake DOM from
tests/test_watch_page.py, fed the screenshot fixture's snapshot."""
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

from weld.watch import PAGE

HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Helpers and the fake DOM from the f4 page tests, loaded as a module object so their tests are not collected twice.
wp = _load("watch_page_helpers_table", HERE / "test_watch_page.py")

GROUP_WORDS = ["This run", "Also on the line", "Running outside a run", "Waiting for you"]
HEADERS = ["Work", "Step", "Who", "Doing now", "Try", "In this step", "State"]
FEATURES = ["Filter box", "Highlight the match", "Remember the filter in the URL", "Clear the filter with Escape"]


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


def now_section() -> str:
    start = PAGE.index('<section id="now"')
    return PAGE[start:PAGE.index("</section>", start)]


class SwitchTests(unittest.TestCase):
    def test_views_sit_directly_above_the_diagram(self):
        now = now_section()
        self.assertIn('id="views"', now)
        self.assertLess(now.index('id="legend"'), now.index('id="views"'))
        # nothing but the tab buttons between the switch and the diagram wrapper (Diagram, Table and, since the
        # memory spec's f6, Memory)
        between = now[now.index('id="views"'):now.index('id="line-wrap"')]
        self.assertEqual(re.findall(r"<(\w+)", between), ["button", "button", "button", "div"])
        self.assertLess(now.index('id="line-wrap"'), now.index('<svg id="line"'))

    def test_two_tabs_with_the_diagram_selected(self):
        views = wp.element("views")
        self.assertIn('role="tablist"', views)
        d = re.search(r'<button id="view-diagram"[^>]*>', PAGE).group(0)
        t = re.search(r'<button id="view-table"[^>]*>', PAGE).group(0)
        for b in (d, t):
            self.assertIn('role="tab"', b)
        self.assertIn('aria-selected="true"', d)
        self.assertIn('aria-selected="false"', t)
        self.assertIn('<div id="now-table" class="now-table" role="tabpanel" aria-labelledby="view-table" hidden>', PAGE)
        self.assertNotRegex(re.search(r'<div id="line-wrap"[^>]*>', PAGE).group(0), r"\bhidden\b")

    def test_set_view_only_toggles_hidden_and_aria_selected(self):
        fn = body("setView")
        lines = [l.strip() for l in fn.splitlines()[1:-1] if l.strip()]
        self.assertTrue(lines)
        for line in lines:
            ok = (line.startswith("var table = ")
                  or re.match(r"\$\('[\w-]+'\)\.hidden = !?table;$", line)
                  or re.match(r"\$\('[\w-]+'\)\.setAttribute\('(aria-selected|tabindex)', ", line))
            self.assertTrue(ok, line)
        for bad in ("draw", "clear(", "appendChild", "insertBefore", "removeChild", "textContent", "fetch"):
            self.assertNotIn(bad, fn)
        self.assertIn("$('line-wrap').hidden = table;", fn)
        self.assertIn("$('now-table').hidden = !table;", fn)

    def test_the_choice_is_saved_and_read_back_inside_try(self):
        src = wp.js()
        self.assertIn("try { localStorage.setItem('factory-view', which); } catch (e) {}", body("chooseView"))
        self.assertIn("try { return localStorage.getItem('factory-view') === 'table'", body("savedView"))
        self.assertIn("$('view-diagram').addEventListener('click', function () { chooseView('diagram'); });", src)
        self.assertIn("$('view-table').addEventListener('click', function () { chooseView('table'); });", src)
        self.assertIn("setView(still ? (stillWidth && +stillWidth[2] <= 640 ? 'table' : 'diagram') : savedView());", src)


class TableTests(unittest.TestCase):
    def test_caption_and_header_cells(self):
        table = wp.element("now-table")
        self.assertIn("<caption>", table)
        self.assertEqual(re.findall(r"<th[^>]*>([^<]+)</th>", table), HEADERS)
        self.assertIn('<tbody id="line-list"', table)

    def test_group_words_and_state_dots(self):
        src = wp.js()
        for w in GROUP_WORDS:
            self.assertIn("'%s'" % w, src)
        fill = body("fillRow")
        self.assertIn("mk('i', 'dot tok-' + state)", fill)
        self.assertIn("STATE_WORDS[state]", fill)
        self.assertIn("setTime(t, r.since);", fill)
        self.assertIn("tableTick();", body("tick"))
        self.assertNotIn("fetch", body("tableTick"))
        # the legend's words, in the legend's order
        legend = re.findall(r"</i>([^<]+)</li>", wp.element("legend"))
        words = re.search(r"var STATE_WORDS = \{([^}]*)\}", src).group(1)
        pairs = re.findall(r"(\w+): '([^']+)'", words)
        self.assertEqual([w for _, w in pairs], legend)
        self.assertEqual([k for k, _ in pairs], ["active", "slow", "passed", "failed", "idle"])
        css = dict(wp.rules(wp.css()))
        for state, colour in (("active", "--live"), ("slow", "--wait"), ("passed", "--pass"), ("failed", "--fail")):
            self.assertIn("var(%s)" % colour, css[".now-table i.tok-%s" % state])
        self.assertIn(".tok-%s .body" % "active", css)                     # the diagram uses the same class

    def test_jobs_stay_in_now_after_the_table(self):
        now = now_section()
        order = [now.index('id="%s"' % i) for i in ("line-list", "jobs-now", "job-run", "jobs", "job-done")]
        self.assertEqual(order, sorted(order))

    def test_phone_shows_the_table_and_scrolls_inside(self):
        phone = wp.media("(max-width:640px)")
        self.assertIn("#line-wrap,#views{display:none!important}", phone)
        self.assertIn("#now-table{display:block!important", phone)
        self.assertIn("overflow-x:auto", dict(wp.rules(wp.css()))[".now-table"])

    def test_phone_caption_spans_the_card(self):
        # A table-caption box inside a block table shrinks to a narrow column; on a phone it must be a full block.
        phone = dict(wp.rules(wp.media("(max-width:640px)")))
        self.assertIn("display:block", phone[".now-table caption"])
        self.assertIn("width:100%", phone[".now-table caption"])

    def test_phone_row_cells_have_separators(self):
        # The mono line reads `combining · the factory · try 1 · 8 minutes ago`, not four runs of words.
        phone = dict(wp.rules(wp.media("(max-width:640px)")))
        self.assertIn("·", phone[".now-table td.who::before,.now-table td.when time:not(:empty)::before"])
        self.assertIn("·", phone[".now-table td.try::before"])

    def test_every_id_the_script_reads_exists(self):
        read = set(re.findall(r"""\$\('([^']+)'\)""", wp.js()))
        ids = set(re.findall(r'\bid="([^"]+)"', wp.markup()))
        for i in ("views", "view-diagram", "view-table", "now-table", "line-wrap", "line-list"):
            self.assertIn(i, read)
        self.assertEqual(sorted(read - ids), [])

    def test_no_ellipsis_or_html_injection(self):
        for bad in ("…", "innerHTML", "http://", "https://"):
            self.assertNotIn(bad, PAGE)


RUN = r"""
function rows() {
  return $('line-list').children.map(function (tr) {
    return {cls: tr.getAttribute('class'), entry: tr.getAttribute('data-entry'), text: tr.textContent,
            cells: tr.children.length,
            dot: (tr.querySelector('i') || {getAttribute: function () { return null; }}).getAttribute('class'),
            time: (tr.querySelector('time') || {textContent: null}).textContent};
  });
}
function view() {
  return {wrap: $('line-wrap').hidden, table: $('now-table').hidden,
          d: $('view-diagram').getAttribute('aria-selected'), t: $('view-table').getAttribute('aria-selected')};
}
setTimeout(function () {
  var out = {};
  try { STEPS(out); } catch (e) { console.error(e.stack); process.exit(3); }
  console.log(JSON.stringify(out));
}, 50);
"""


@unittest.skipUnless(NODE, "node is not installed; the string checks above still cover the table code")
class TableScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap = wp.fixture_snapshot()

    def run_js(self, steps: str, data: dict | None = None, search: str = "?still", prelude: str = "") -> dict:
        tree = wp._Tree()
        tree.feed(wp.markup())
        data = self.snap if data is None else data
        src = ("var TREE = %s, DATA = %s, SEARCH = %s;\n" % (json.dumps(tree.root), json.dumps(data), json.dumps(search))
               + prelude + wp.FAKE_PAGE + wp.js() + "\nfunction STEPS(out) {\n" + steps + "\n}\n" + RUN)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.js"
            path.write_text(src)
            r = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_the_fixture_fills_every_group(self):
        out = self.run_js("out.rows = rows();")
        got = out["rows"]
        heads = [r["text"] for r in got if r["cls"] == "grp"]
        self.assertEqual(heads[0], "This run")
        for w in ("Also on the line", "Running outside a run", "Waiting for you"):
            self.assertIn(w, heads)
        self.assertEqual(heads, [w for w in GROUP_WORDS if w in heads])          # in order, each once
        start = [r["text"] for r in got].index("This run")
        run_rows = []
        for r in got[start + 1:]:
            if r["cls"] == "grp":
                break
            run_rows.append(r)
        self.assertEqual(len(run_rows), 4)
        for r, title in zip(run_rows, FEATURES):
            self.assertIn(title, r["text"])                                      # the full title, not cut
            self.assertEqual(r["cells"], 7)
        # every group named has at least one row after it, and every model row is drawn once
        for i, r in enumerate(got):
            if r["cls"] == "grp":
                self.assertTrue(i + 1 < len(got) and got[i + 1]["cls"] != "grp", r["text"])
        drawn = [r for r in got if r["cls"] != "grp"]
        model = self.snap["line"]["table_rows"]
        self.assertEqual(len(drawn), len(model))
        for r, m in zip(drawn, model):
            self.assertEqual(r["dot"], "dot tok-" + m["state"])
            self.assertEqual(r["entry"], m["group"] + ":" + m["item"])
            if m["since"] is None:
                self.assertEqual(r["time"], "")
            else:
                self.assertTrue(r["time"])
        self.assertGreaterEqual(sum(1 for m in model if m["group"] == "also"), 1)
        self.assertGreaterEqual(sum(1 for m in model if m["group"] == "jobs"), 1)
        self.assertGreaterEqual(sum(1 for m in model if m["group"] == "you"), 1)

    def test_empty_groups_get_no_heading(self):
        data = copy.deepcopy(self.snap)
        data["line"]["table_rows"] = [r for r in data["line"]["table_rows"] if r["group"] == "run"]
        out = self.run_js("out.rows = rows();", data=data)
        self.assertEqual([r["text"] for r in out["rows"] if r["cls"] == "grp"], ["This run"])

    def test_diagram_is_the_default_and_the_switch_toggles(self):
        steps = r"""
          out.start = view();
          var before = $('status').textContent + '|' + $('legend').textContent + '|' + $('ship-list').children.length;
          var firstRow = $('line-list').children[0];
          chooseView('table');
          out.table = view();
          chooseView('diagram');
          out.back = view();
          out.same = before === $('status').textContent + '|' + $('legend').textContent + '|' + $('ship-list').children.length;
          out.kept = $('line-list').children[0] === firstRow;
        """
        out = self.run_js(steps, search="")
        self.assertEqual(out["start"], {"wrap": False, "table": True, "d": "true", "t": "false"})
        self.assertEqual(out["table"], {"wrap": True, "table": False, "d": "false", "t": "true"})
        self.assertEqual(out["back"], out["start"])
        self.assertTrue(out["same"])
        self.assertTrue(out["kept"])

    def test_a_saved_table_choice_is_read_back(self):
        store = "var localStorage = {v: {'factory-view': 'table'}, getItem: function (k) { return this.v[k] || null; }, setItem: function (k, v) { this.v[k] = v; }};\n"
        out = self.run_js("out.v = view(); chooseView('diagram'); out.saved = localStorage.v['factory-view'];",
                          search="", prelude=store)
        self.assertEqual(out["v"]["table"], False)
        self.assertEqual(out["v"]["wrap"], True)
        self.assertEqual(out["saved"], "diagram")

    def test_blocked_storage_still_switches(self):
        blocked = ("var localStorage = {getItem: function () { throw new Error('blocked'); },"
                   " setItem: function () { throw new Error('blocked'); }};\n")
        out = self.run_js("out.a = view(); chooseView('table'); out.b = view();", search="", prelude=blocked)
        self.assertEqual(out["a"]["d"], "true")
        self.assertEqual(out["b"]["t"], "true")

    def test_still_pictures_ignore_the_saved_choice_and_phone_width_shows_the_table(self):
        store = "var localStorage = {getItem: function () { return 'table'; }, setItem: function () {}};\n"
        desk = self.run_js("out.v = view();", search="?still", prelude=store)["v"]
        self.assertEqual(desk["d"], "true")
        phone = self.run_js("out.v = view();", search="?still&w=390", prelude=store)["v"]
        self.assertEqual(phone["t"], "true")

    def test_render_problems_still_pass(self):
        steps = r"""
          function html(n) {
            if (n.nodeType === 3) return n.data.replace(/&/g, '&amp;').replace(/</g, '&lt;');
            var a = '', tag = n.tagName.toLowerCase();
            for (var k in n.attrs) a += ' ' + k + '="' + String(n.attrs[k]).replace(/"/g, '&quot;') + '"';
            return '<' + tag + a + '>' + n.childNodes.map(html).join('') + '</' + tag + '>';
          }
          out.dom = html(htmlEl);
        """
        for search in ("?still", "?still&w=390"):
            out = self.run_js(steps, search=search)
            self.assertEqual(wp.load_screenshot().render_problems(out["dom"]), [], search)


if __name__ == "__main__":
    unittest.main()
