"""f4: the `weld watch` page shell, rebuilt to the chosen concept (docs/design/concepts/living-diagram/readable.html).

String checks on PAGE for the paper look, the header, the Live badge, the orientation sentence and the legend, the
drafting grid behind the diagram only, the quieter lower sections and readability; the behaviour the old page tests
held (polling, the 1 s tick, text only, a lost connection removes nothing); and, where node is installed, the whole
page script run against a small fake DOM fed the screenshot fixture's real snapshot."""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from weld.watch import PAGE, snapshot

REPO = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")

# Every id the page had before the rebuild keeps its meaning (the spec's old -> new mapping), plus the new ones.
OLD_IDS = """updated conn status now now-h line track items caption now-title now-id now-sentence now-role now-clock
now-empty line-list jobs-now jobs-now-h job-run jobs jobs-h job-done attention att-h att-list att-empty spend-col
spend-h spend spend-fill spend-label spend-left shipped ship-h ship-list ship-empty ship-all ship-more next next-h
next-list next-more next-empty overall ov-h ov-list ov-empty feed-h feed feed-empty foot""".split()
NEW_IDS = ["live-badge", "orient", "legend"]
LEGEND = [("being worked on", "--live"), ("slow or waiting", "--wait"), ("passed", "--pass"), ("failed", "--fail"),
          ("not started", "--idle")]


def css() -> str:
    return PAGE[PAGE.index("<style>") + len("<style>"):PAGE.index("</style>")]


def js() -> str:
    return PAGE[PAGE.index("<script>") + len("<script>"):PAGE.index("</script>")]


def markup() -> str:
    return PAGE[PAGE.index("<body>") + len("<body>"):PAGE.index("<script>")]


def rules(text: str) -> list[tuple[str, str]]:
    """(selector, declarations) for every innermost rule; @media wrappers are dropped, their rules kept."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return [(s.strip().split("{")[-1].strip(), d) for s, d in re.findall(r"([^{}]+)\{([^{}]*)\}", text)]


def first(selector: str) -> str:
    """The declarations of the first rule with exactly this selector (later ones are media overrides)."""
    return next(d for s, d in rules(css()) if s == selector)


def media(query: str) -> str:
    """The body of one @media block, by brace counting."""
    src = css()
    start = src.index("@media %s{" % query) + len("@media %s{" % query)
    depth, i = 1, start
    while depth:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        i += 1
    return src[start:i - 1]


def variables(block: str) -> dict[str, str]:
    return dict(re.findall(r"(--[\w-]+):([^;}]+)", block))


def luminance(hex_colour: str) -> float:
    """WCAG relative luminance of a `#rrggbb` colour."""
    h = hex_colour.strip().lstrip("#")
    chans = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in chans]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def element(tag_id: str) -> str:
    """The markup of the element with this id, up to its closing tag (no nesting of the same tag inside)."""
    m = re.search(r'<(\w+)[^>]*\bid="%s"' % re.escape(tag_id), PAGE)
    return PAGE[m.start():PAGE.index("</%s>" % m.group(1), m.start())]


def load_screenshot():
    spec_ = importlib.util.spec_from_file_location("screenshot_script", REPO / "scripts" / "screenshot.py")
    mod = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(mod)
    return mod


def fixture_snapshot() -> dict:
    screenshot = load_screenshot()
    with tempfile.TemporaryDirectory() as d:
        screenshot.make_fixture(Path(d))
        return snapshot(Path(d))


class IdTests(unittest.TestCase):
    def test_every_old_and_new_id_is_in_the_page(self):
        ids = re.findall(r'\bid="([^"]+)"', markup())
        for i in OLD_IDS + NEW_IDS:
            self.assertEqual(ids.count(i), 1, i)

    def test_every_id_the_script_reads_is_in_the_markup(self):
        read = set(re.findall(r"""\$\('([^']+)'\)""", js())) | set(re.findall(r"""getElementById\('([^']+)'\)""", js()))
        self.assertTrue(read)
        ids = set(re.findall(r'\bid="([^"]+)"', markup()))
        self.assertEqual(sorted(read - ids), [])

    def test_the_jobs_and_line_list_stay_in_now(self):
        now = PAGE[PAGE.index('<section id="now"'):PAGE.index("</section>", PAGE.index('<section id="now"'))]
        for i in ("line", "caption", "now-empty", "line-list", "jobs-now", "jobs", "live-badge", "orient", "legend"):
            self.assertIn('id="%s"' % i, now)
        self.assertLess(now.index('id="line-list"'), now.index('id="jobs-now"'))


class LookTests(unittest.TestCase):
    def test_paper_palette_and_its_dark_variant(self):
        root = variables(css()[:css().index("@media")])
        want = {"--paper": "#efe9dc", "--ink": "#17150f", "--ink-2": "#4a463c", "--rule": "#cfc6b2", "--live": "#ff4a1c",
                "--pass": "#167a52", "--wait": "#b77a00", "--fail": "#c8243a", "--idle": "#8b8574"}
        for k, v in want.items():
            self.assertEqual(root[k], v, k)
        self.assertEqual(root["--accent"], root["--live"])
        dark = variables(media("(prefers-color-scheme: dark)"))
        self.assertNotEqual(dark["--paper"], root["--paper"])
        self.assertNotEqual(dark["--ink"], root["--ink"])
        self.assertNotIn("--live", dark)                     # the same live orange at night

    def test_local_font_stacks_only(self):
        root = variables(css()[:css().index("@media")])
        self.assertEqual(root["--serif"], '"Instrument Serif", "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif')
        self.assertEqual(root["--sans"], '"Geist", ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif')
        self.assertEqual(root["--mono"], '"Geist Mono", ui-monospace, SFMono-Regular, Menlo, monospace')
        for bad in ("http://", "https://", "@import", "fonts.googleapis", "@font-face", "url("):
            self.assertNotIn(bad, PAGE)

    def test_one_style_and_one_script(self):
        self.assertEqual(PAGE.count("<style>"), 1)
        self.assertEqual(PAGE.count("<script>"), 1)
        self.assertIn('<html lang="en" class="pre">', PAGE)

    def test_header_has_the_mark_and_clock_then_the_headline_row(self):
        head = PAGE[PAGE.index('<header class="top"'):PAGE.index("</header>")]
        self.assertLess(head.index('class="mark"'), head.index('id="updated"'))
        self.assertLess(head.index('id="updated"'), head.index('id="conn"'))
        self.assertLess(head.index('id="conn"'), head.index('class="headline"'))
        self.assertIn('<p id="status" class="st-idle" aria-live="polite">', head)
        self.assertIn('grid-template-areas:"mark clock" "head head"', first("header.top"))
        self.assertIn("grid-area:head", first(".headline"))

    def test_status_is_a_serif_headline_on_one_line_from_1024px(self):
        status = dict(rules(css()[:css().index("@media (min-width:1024px)")]))["#status"]
        self.assertIn("var(--serif)", status)
        sizes = [float(n) for n in re.findall(r"(\d+(?:\.\d+)?)px", re.search(r"font(?:-size)?:([^;]*)", status).group(1))]
        self.assertLessEqual(sizes[0], 38)
        self.assertIn("#status{white-space:nowrap}", media("(min-width:1024px)"))
        # every px font size given to #status anywhere stays at or under 38px
        for sel, decl in rules(css()):
            if sel == "#status":
                for v in re.findall(r"font(?:-size)?:[^;]*?(\d+(?:\.\d+)?)px", decl):
                    self.assertLessEqual(float(v), 38)

    def test_fixture_status_fits_one_line_at_1280(self):
        text = fixture_snapshot()["status"]["text"]
        self.assertTrue(text)
        self.assertLessEqual(len(text) * 38 * 0.5, 1232, text)   # 1280 less the page's 24px sides

    def test_live_badge_orientation_and_legend_come_before_the_diagram(self):
        body = markup()
        self.assertLess(body.index('id="status"'), body.index('id="live-badge"'))
        self.assertLess(body.index('id="live-badge"'), body.index('id="orient"'))
        self.assertLess(body.index('id="legend"'), body.index('<svg id="line"'))
        self.assertIn("Live", element("live-badge"))
        sentence = re.sub(r"<[^>]+>", "", element("orient")).lower()
        for words in ("factory line", "right now", "left to right", "backlog", "main", "each dot"):
            self.assertIn(words, sentence)

    def test_legend_has_the_five_states_with_their_colours(self):
        legend = PAGE[PAGE.index('id="legend"'):PAGE.index("</ul>", PAGE.index('id="legend"'))]
        items = re.findall(r'<li><i style="background:var\((--[\w-]+)\)"></i>([^<]+)</li>', legend)
        self.assertEqual([(w, c) for c, w in items], LEGEND)
        self.assertEqual(legend.count("<li"), 5)

    def test_grid_is_drawn_behind_the_diagram_only(self):
        grids = [(s, d) for s, d in rules(css()) if "40px 40px" in d]
        self.assertTrue(grids)
        for sel, decl in grids:
            self.assertEqual(sel, "#now .diagram")
            self.assertIn("linear-gradient", decl)
        for sel, decl in rules(css()):
            if sel in ("body", "html"):
                self.assertNotIn("gradient", decl, sel)
        now = PAGE[PAGE.index('<section id="now"'):PAGE.index("</section>", PAGE.index('<section id="now"'))]
        self.assertLess(now.index('class="diagram"'), now.index('<svg id="line"'))

    def test_lower_sections_are_quiet(self):
        size = float(re.search(r"font:[^;]*?(\d+(?:\.\d+)?)px", first("h2")).group(1))
        self.assertTrue(24 <= size <= 30, size)
        self.assertRegex(first(".spend-label"), r"font:400 40px")
        start = css().index("/* Lower sections")
        lower = css()[start:css().index("/* End of the lower sections")]
        cards = rules(lower)
        for sel in (".att-item", ".ship", ".ship-more li", ".next-list li", ".feed-item", ".ov-item", ".verdict", ".chip"):
            self.assertIn(sel, dict(cards), sel)
        for sel, decl in cards:
            if "::before" in sel or "::after" in sel:          # the coloured dots, not cards
                continue
            for value in re.findall(r"background(?:-color)?:([^;]*)", decl):
                self.assertIn(value.strip(), ("transparent", "none"), sel)
            for value in re.findall(r"border(?:-(?:top|right|bottom|left))?(?:-width)?:([^;]*)", decl):
                for width in re.findall(r"(\d+(?:\.\d+)?)px", value):
                    self.assertEqual(width, "1", sel)
        # the lower sections sit after the diagram, in order: needs you with spend, shipped, next, feed, overall, foot
        body = markup()
        order = [body.index('id="%s"' % i) for i in ("now", "attention", "spend-col", "shipped", "next", "feed",
                                                     "overall", "foot")]
        self.assertEqual(order, sorted(order))


class ReadabilityTests(unittest.TestCase):
    def test_no_font_is_smaller_than_11_5px(self):
        sizes = []
        for _, decl in rules(css()):
            for value in re.findall(r"font(?:-size)?:([^;]*)", decl):
                m = re.search(r"(\d+(?:\.\d+)?)px", value)
                if m:
                    sizes.append(float(m.group(1)))
        self.assertGreater(len(sizes), 20)
        self.assertGreaterEqual(min(sizes), 11.5)

    def test_no_ellipsis(self):
        for s in ("…", "&hellip;", "&#8230;"):
            self.assertNotIn(s, PAGE)

    def test_secondary_ink_reads_on_paper_in_both_themes(self):
        light = variables(css()[:css().index("@media")])
        dark = {**light, **variables(media("(prefers-color-scheme: dark)"))}
        for name, theme in (("light", light), ("dark", dark)):
            self.assertGreaterEqual(contrast(theme["--ink-2"], theme["--paper"]), 4.5, name)
            self.assertGreaterEqual(contrast(theme["--ink"], theme["--paper"]), 7, name)

    def test_reduced_motion_holds_everything_still(self):
        reduced = media("(prefers-reduced-motion: reduce)")
        self.assertIn(".job-running::before{animation:none}", reduced)
        self.assertIn(".live-badge i,#status.st-running::before{animation:none}", reduced)
        self.assertIn(".still *,.still *::before,.still *::after{animation:none!important;transition:none!important}", PAGE)


class BehaviourTests(unittest.TestCase):
    """Re-stated from the old PageTests: polling, the tick, text only, and a lost connection."""

    def test_polls_every_two_seconds_with_a_busy_guard(self):
        src = js()
        poll = src[src.index("var poll;"):]
        self.assertIn("fetch('/api/runs'", poll)
        self.assertIn("if (busy) return;", poll)
        self.assertIn("busy = true;", poll)
        self.assertIn("}, 2000);", poll)
        self.assertIn("poll();", poll)
        # the poll's fetch, and one more since the memory spec's f6: getJSON, which the Memory tab reads through
        self.assertEqual(src.count("fetch("), 2)
        self.assertEqual(src.count("return fetch(url, {cache: 'no-store'})"), 1)

    def test_one_second_tick_does_no_fetch(self):
        src = js()
        self.assertIn("setInterval(function () { tick(); }, 1000);", src)
        tick = src[src.index("function tick()"):src.index("}", src.index("function tick()"))]
        self.assertNotIn("fetch", tick)

    def test_still_mode_clocks_drop_their_seconds(self):
        # Without this every screenshot capture differs and the settle loop calls Chrome nine times per picture.
        src = js()
        self.assertIn("function stillClock(d) { return clock(d).slice(0, 5); }", src)
        self.assertIn("(still ? stillClock(new Date()) : clock(new Date()))", src)
        self.assertIn("if (still) return m ? m + 'm' : 'under a minute';", src)

    def test_text_only(self):
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(bad, PAGE)
        self.assertIn("var SVGNS = $('line').namespaceURI;", js())
        self.assertIn("createElementNS(SVGNS", js())

    def test_a_lost_connection_says_so_and_removes_nothing(self):
        start = PAGE.index(".catch(")
        catch = PAGE[start:PAGE.index("busy = false", start)]
        self.assertIn("$('conn').textContent = 'connection lost';", catch)
        for bad in ("removeChild", "remove()", "textContent = ''", ".hidden = true"):
            self.assertNotIn(bad, catch)

    def test_the_headline_keeps_its_state_class(self):
        self.assertIn("el.className = 'st-' + state;", js())
        for state in ("st-running", "st-paused", "st-stopped"):
            self.assertIn("#status.%s" % state, css())

    def test_fixture_snapshot_has_what_the_first_screen_reads(self):
        path = Path(__file__).resolve().parent.parent / "scripts" / "screenshot.py"
        spec_ = importlib.util.spec_from_file_location("screenshot_script", path)
        screenshot = importlib.util.module_from_spec(spec_)
        spec_.loader.exec_module(screenshot)
        with tempfile.TemporaryDirectory() as d:
            screenshot.make_fixture(Path(d))
            snap = snapshot(Path(d))
        self.assertIn(snap["status"]["state"], ("running", "paused", "stopped", "idle"))
        self.assertTrue(snap["status"]["text"].startswith("Running: "))
        for k in ("title", "id", "role", "sentence", "since"):
            self.assertIn(k, snap["now"])
        self.assertTrue(snap["attention"])
        self.assertLessEqual(len(snap["attention"]), 5)
        for x in snap["attention"]:
            self.assertTrue(x["kind"] and x["text"])
        self.assertIn("$", snap["spend"]["label"])
        self.assertEqual(snap["spend"]["limit"], 20.0)

    def test_fixture_snapshot_has_what_the_lower_sections_read(self):
        path = Path(__file__).resolve().parent.parent / "scripts" / "screenshot.py"
        spec_ = importlib.util.spec_from_file_location("screenshot_script", path)
        screenshot = importlib.util.module_from_spec(spec_)
        spec_.loader.exec_module(screenshot)
        with tempfile.TemporaryDirectory() as d:
            screenshot.make_fixture(Path(d))
            snap = snapshot(Path(d))
        self.assertEqual(len(snap["shipped"]), 5)
        for s in snap["shipped"]:
            for k in ("title", "id", "merged_t", "sentence", "report_url", "features"):
                self.assertIn(k, s)
            self.assertNotIn("…", s["title"])
            for f in s["features"]:
                for k in ("id", "title", "short_title", "status", "attempts", "score", "summary", "issues"):
                    self.assertIn(k, f)
        self.assertTrue(snap["shipped_more"])
        self.assertEqual(set(snap["shipped_more"][0]), {"title", "id", "merged_t", "sentence"})
        self.assertEqual(len(snap["next_up"]["items"]), 5)
        self.assertGreater(snap["next_up"]["remaining"], 5)
        for f in snap["overall"]:
            self.assertTrue(f["label"] and f["value"] and f["comparison"])
            self.assertIn(f["trend"], ("up", "down", "flat"))
        self.assertLessEqual(len(snap["feed_sentences"]), 10)
        shown = json.dumps([snap["shipped"], snap["shipped_more"], snap["next_up"], snap["overall"],
                            snap["feed_sentences"]])
        self.assertNotIn("eval rounds", shown)
        self.assertNotIn("evaluator rounds", shown)


class _Tree(HTMLParser):
    """The page's body markup as nested [tag, attrs, children] lists, for the fake DOM below."""
    VOID = {"br", "hr", "img", "input", "meta", "link"}

    def __init__(self):
        super().__init__()
        self.root = ["body", {}, []]
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = [tag, {k: ("" if v is None else v) for k, v in attrs}, []]
        self.stack[-1][2].append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1][2].append([tag, {k: ("" if v is None else v) for k, v in attrs}, []])

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if data:
            self.stack[-1][2].append(data)


# A fake DOM just big enough for the whole page script: elements built from the real markup, the selectors the
# script uses ([attr="v"], .class, tag, comma lists), text nodes, classList, hidden, and stubs for timers, media
# queries and fetch. It serialises the drawn page back to HTML for scripts/screenshot.py's render_problems.
FAKE_PAGE = r"""
function Txt(t) { this.nodeType = 3; this.data = String(t); this.parentNode = null; }
Object.defineProperty(Txt.prototype, 'textContent', {get: function () { return this.data; }});
function El(tag, ns) {
  this.nodeType = 1; this.tagName = tag.toUpperCase(); this.namespaceURI = ns; this.attrs = {};
  this.childNodes = []; this.parentNode = null; this.style = {setProperty: function () {}};
}
var P = El.prototype;
function attrProp(name, attr) {
  Object.defineProperty(P, name, {get: function () { return this.attrs[attr] || ''; },
                                  set: function (v) { this.attrs[attr] = String(v); }});
}
attrProp('className', 'class'); attrProp('id', 'id'); attrProp('title', 'title');
Object.defineProperty(P, 'hidden', {get: function () { return 'hidden' in this.attrs; },
  set: function (v) { if (v) this.attrs.hidden = ''; else delete this.attrs.hidden; }});
Object.defineProperty(P, 'children', {get: function () { return this.childNodes.filter(function (c) { return c.nodeType === 1; }); }});
Object.defineProperty(P, 'firstChild', {get: function () { return this.childNodes[0] || null; }});
Object.defineProperty(P, 'textContent', {
  get: function () { return this.childNodes.map(function (c) { return c.textContent; }).join(''); },
  set: function (v) { this.childNodes.forEach(function (c) { c.parentNode = null; }); this.childNodes = [];
                      if (String(v) !== '') this.appendChild(new Txt(v)); }});
function names(el) { return (el.attrs['class'] || '').split(/\s+/).filter(Boolean); }
Object.defineProperty(P, 'classList', {get: function () {
  var el = this;
  function set(list) { el.attrs['class'] = list.join(' '); }
  return {
    contains: function (c) { return names(el).indexOf(c) >= 0; },
    add: function (c) { var l = names(el); if (l.indexOf(c) < 0) l.push(c); set(l); },
    remove: function (c) { set(names(el).filter(function (x) { return x !== c; })); },
    toggle: function (c, on) { if (on === undefined) on = names(el).indexOf(c) < 0; if (on) this.add(c); else this.remove(c); return on; }
  }; }});
function detach(c) { if (c.parentNode) { var a = c.parentNode.childNodes; a.splice(a.indexOf(c), 1); c.parentNode = null; } }
P.appendChild = function (c) { detach(c); c.parentNode = this; this.childNodes.push(c); return c; };
P.insertBefore = function (c, ref) {
  if (!ref) return this.appendChild(c);
  detach(c); c.parentNode = this; this.childNodes.splice(this.childNodes.indexOf(ref), 0, c); return c; };
P.removeChild = function (c) { if (c.parentNode !== this) throw new Error('not a child'); detach(c); return c; };
P.setAttribute = function (k, v) { this.attrs[k] = String(v); };
P.getAttribute = function (k) { return k in this.attrs ? this.attrs[k] : null; };
P.removeAttribute = function (k) { delete this.attrs[k]; };
P.addEventListener = function () {};
P.focus = function () {};
P.closest = function () { return null; };
P.getBoundingClientRect = function () { return {left: 0, top: 0, width: 0, height: 0}; };
P.contains = function (el) { for (var n = el; n; n = n.parentNode) if (n === this) return true; return false; };
P.walk = function (fn) { this.childNodes.forEach(function (c) { if (c.nodeType === 1) { fn(c); c.walk(fn); } }); };
function matches(el, sel) {
  var rest = sel.trim(), tag = /^[a-z][a-z0-9]*/i.exec(rest), m, re = /\.([\w-]+)|\[([\w-]+)="([^"]*)"\]/g;
  if (tag) { if (el.tagName !== tag[0].toUpperCase()) return false; rest = rest.slice(tag[0].length); }
  while ((m = re.exec(rest))) {
    if (m[1] && names(el).indexOf(m[1]) < 0) return false;
    if (m[2] && el.attrs[m[2]] !== m[3]) return false;
  }
  return true;
}
P.querySelectorAll = function (sel) {
  var out = [], sels = sel.split(',');
  this.walk(function (e) { if (sels.some(function (s) { return matches(e, s); })) out.push(e); });
  return out; };
P.querySelector = function (sel) { return this.querySelectorAll(sel)[0] || null; };
function build(node, ns) {
  if (typeof node === 'string') return new Txt(node);
  var inner = node[0] === 'svg' ? 'svg-namespace' : ns, el = new El(node[0], inner);
  for (var k in node[1]) el.attrs[k] = node[1][k];
  node[2].forEach(function (c) { el.appendChild(build(c, inner)); });
  return el;
}
var htmlEl = new El('html', 'html'), bodyEl = build(TREE, 'html');
htmlEl.attrs = {lang: 'en', 'class': 'pre'};
htmlEl.appendChild(bodyEl);
htmlEl.scrollWidth = htmlEl.clientWidth = bodyEl.scrollWidth = bodyEl.clientWidth = 1280;
var document = {
  documentElement: htmlEl, body: bodyEl,
  getElementById: function (id) { return htmlEl.querySelector('[id="' + id + '"]'); },
  createElement: function (t) { return new El(t, 'html'); },
  createElementNS: function (ns, t) { return new El(t, ns); },
  createTextNode: function (t) { return new Txt(t); },
  querySelectorAll: function (s) { return htmlEl.querySelectorAll(s); },
  addEventListener: function () {}
};
var window = {matchMedia: function () { return {matches: false, addEventListener: function () {}}; }};
var location = {search: SEARCH};
var requestAnimationFrame = function () { return 1; };
var setInterval = function () { return 1; };
var fetch = function () {
  return Promise.resolve({ok: true, status: 200, json: function () { return Promise.resolve(DATA); }}); };
process.on('unhandledRejection', function (e) { console.error(String(e && e.stack || e)); process.exit(4); });
"""

DUMP = r"""
try { draw(JSON.parse(JSON.stringify(DATA))); } catch (e) { console.error(e.stack); process.exit(3); }
function html(n) {
  if (n.nodeType === 3) return n.data.replace(/&/g, '&amp;').replace(/</g, '&lt;');
  var a = '', tag = n.tagName.toLowerCase();
  for (var k in n.attrs) a += ' ' + k + '="' + String(n.attrs[k]).replace(/"/g, '&quot;') + '"';
  return '<' + tag + a + '>' + n.childNodes.map(html).join('') + '</' + tag + '>';
}
setTimeout(function () {
  var items = htmlEl.querySelectorAll('g').filter(function (e) { return e.getAttribute('data-item') !== null; });
  var ship = document.getElementById('ship-list').children.filter(function (e) { return e.getAttribute('data-run') !== null; });
  console.log(JSON.stringify({dom: html(htmlEl), conn: document.getElementById('conn').textContent,
    items: items.length, ship: ship.length, status: document.getElementById('status').textContent,
    em: document.getElementById('status').querySelectorAll('em').length,
    badge: document.getElementById('live-badge').className, cls: htmlEl.attrs['class'],
    updated: document.getElementById('updated').textContent, clock: document.getElementById('now-clock').textContent}));
}, 50);
"""


@unittest.skipUnless(NODE, "node is not installed; the static checks above still cover the page script")
class WholeScriptTests(unittest.TestCase):
    """The whole page script, run under node against a fake DOM fed the screenshot fixture's snapshot."""

    def test_the_script_parses(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "page.js"
            path.write_text(js())
            r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def run_page(self, search: str) -> dict:
        tree = _Tree()
        tree.feed(markup())
        snap = fixture_snapshot()
        src = ("var TREE = %s, DATA = %s, SEARCH = %s;\n" % (json.dumps(tree.root), json.dumps(snap), json.dumps(search))
               + FAKE_PAGE + js() + DUMP)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "run.js"
            path.write_text(src)
            r = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        out["snap"] = snap
        return out

    def test_the_fixture_draws_without_an_error(self):
        out = self.run_page("?still")
        self.assertEqual(out["conn"], "live")
        self.assertGreaterEqual(out["ship"], 1)
        self.assertGreaterEqual(out["items"], 1)
        self.assertEqual(out["status"], out["snap"]["status"]["text"])     # the italic middle keeps the words
        self.assertEqual(out["em"], 1)
        self.assertNotIn("lost", out["badge"])
        self.assertNotIn("pre", out["cls"].split())
        self.assertEqual(load_screenshot().render_problems(out["dom"]), [])

    def test_the_page_draws_with_motion_on_too(self):
        out = self.run_page("")
        self.assertEqual(out["conn"], "live")
        self.assertEqual(load_screenshot().render_problems(out["dom"]), [])
        self.assertRegex(out["updated"], r"^updated \d\d:\d\d:\d\d$")     # a live session keeps its seconds

    def test_still_pictures_show_no_seconds(self):
        # scripts/screenshot.py keeps a picture once two fresh loads a moment apart match; seconds never match.
        out = self.run_page("?still")
        self.assertRegex(out["updated"], r"^updated \d\d:\d\d$")
        self.assertNotRegex(out["clock"], r"\d+s\b")


if __name__ == "__main__":
    unittest.main()
