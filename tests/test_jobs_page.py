"""f5: the dashboard shows jobs (design, jury, exam work outside a run) beside the current run, today's finished
jobs with their results, links and spend, and serves `weld design`'s pages read-only under /design/."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from weld.watch import PAGE, job_entry, job_links, make_server, snapshot

REPO = Path(__file__).resolve().parent.parent
PNG = b"\x89PNG\r\n\x1a\n fake picture"
CONCEPT = "<!doctype html>\n<html><body><h1>Living diagram</h1></body></html>\n"


def dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def write_job(root: Path, job_id: str, events: list[dict]) -> None:
    d = root / ".weld" / "jobs" / job_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "events.jsonl").write_text("".join(json.dumps({"job": job_id, **e}) + "\n" for e in events))


def design_result(winner="living-diagram", names=("control-room", "living-diagram", "editorial")) -> dict:
    return {"concepts": [{"name": n, "ok": True, "page": f"docs/design/concepts/{n}/index.html", "shots": []}
                         for n in names],
            "winner": winner, "decision": "docs/design/decision.md" if winner else None}


def js() -> str:
    return PAGE[PAGE.index("<script>") + len("<script>"):PAGE.index("</script>")]


def css() -> str:
    return PAGE[PAGE.index("<style>"):PAGE.index("</style>")]


def body(name: str) -> str:
    """One function of the page script, by brace counting (one-line functions included)."""
    src = js()
    start = src.index("function %s(" % name)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        i += 1
        if depth == 0:
            return src[start:i] + "\n"


class Server:
    def __init__(self, root: Path):
        self.server = make_server(root, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def req(self, method: str, path: str):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            c.request(method, path)
            r = c.getresponse()
            return r.status, r, r.read()
        finally:
            c.close()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class DesignRoutesTest(unittest.TestCase):
    """GET /design/<name>/, /design/<name>/shots/<file>.png and /design/decision: read-only, [a-z0-9-] names only."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-jobs-page-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        concept = self.root / "docs" / "design" / "concepts" / "living-diagram"
        (concept / "shots").mkdir(parents=True)
        (concept / "index.html").write_text(CONCEPT)
        (concept / "shots" / "desktop-light.png").write_bytes(PNG)
        (self.root / "docs" / "design" / "decision.md").write_text("# Design decision\n\nWinner: living-diagram\n")
        (self.root / "secret.html").write_text("not for the dashboard")
        self.srv = Server(self.root)
        self.addCleanup(self.srv.close)

    def files(self):
        return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in self.root.rglob("*")}

    def test_concept_page_and_picture_are_served(self):
        status, r, data = self.srv.req("GET", "/design/living-diagram/")
        self.assertEqual(status, 200)
        self.assertEqual(r.getheader("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(data.decode(), CONCEPT)
        status, r, data = self.srv.req("GET", "/design/living-diagram/shots/desktop-light.png")
        self.assertEqual(status, 200)
        self.assertEqual(r.getheader("Content-Type"), "image/png")
        self.assertEqual(data, PNG)
        status, r, data = self.srv.req("GET", "/design/decision")
        self.assertEqual(status, 200)
        self.assertIn("Winner: living-diagram", data.decode())

    def test_head_matches_get_without_a_body(self):
        _, _, got = self.srv.req("GET", "/design/living-diagram/")
        status, r, data = self.srv.req("HEAD", "/design/living-diagram/")
        self.assertEqual(status, 200)
        self.assertEqual(r.getheader("Content-Length"), str(len(got)))
        self.assertEqual(data, b"")

    def test_bad_names_and_missing_files_are_404(self):
        for path in ("/design/../secret.html", "/design/..%2f..%2fsecret.html/", "/design/%2e%2e/",
                     "/design/../", "/design/./", "/design/Living-Diagram/", "/design/living_diagram/",
                     "/design/living.diagram/", "/design/living-diagram", "/design/living-diagram/index.html",
                     "/design/a/b/", "/design//", "/design/nope/", "/design/living-diagram/shots/missing.png",
                     "/design/living-diagram/shots/../index.html", "/design/living-diagram/shots/desktop-light.jpg",
                     "/design/living-diagram/shots/..%2f..%2findex.png", "/design/nope/shots/desktop-light.png",
                     "/design/", "/design/decision.md", "/design/references/"):
            self.assertEqual(self.srv.req("GET", path)[0], 404, path)

    def test_a_symlink_out_of_the_concepts_folder_is_404(self):
        link = self.root / "docs" / "design" / "concepts" / "outside"
        link.mkdir()
        (link / "index.html").symlink_to(self.root / "secret.html")
        self.assertEqual(self.srv.req("GET", "/design/outside/")[0], 404)

    def test_post_is_refused_and_nothing_is_written(self):
        before = self.files()
        for path in ("/design/living-diagram/", "/design/living-diagram/shots/desktop-light.png", "/design/decision"):
            status, r, _ = self.srv.req("POST", path)
            self.assertEqual(status, 405, path)
            self.assertEqual(r.getheader("Allow"), "GET, HEAD")
            self.srv.req("GET", path)
        self.assertEqual(self.files(), before)
        self.assertFalse((self.root / ".weld").exists())

    def test_no_design_folder_is_404(self):
        shutil.rmtree(self.root / "docs")
        self.assertEqual(self.srv.req("GET", "/design/living-diagram/")[0], 404)
        self.assertEqual(self.srv.req("GET", "/design/decision")[0], 404)


class JobEntriesTest(unittest.TestCase):
    """What /api/runs adds to each job for the page: `today` and `links`."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factory-jobs-page-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.now = time.time()

    def test_design_links_point_at_each_concept_and_the_decision(self):
        view = {"kind": "design", "status": "done", "result": design_result()}
        self.assertEqual(job_links(view), [
            {"text": "control-room", "href": "/design/control-room/"},
            {"text": "living-diagram (the jury's pick)", "href": "/design/living-diagram/"},
            {"text": "editorial", "href": "/design/editorial/"},
            {"text": "the decision", "href": "/design/decision"}])

    def test_no_links_for_bad_names_failed_concepts_other_kinds_or_running_jobs(self):
        result = design_result(winner=None, names=("../etc", "Bad Name", "ok-one"))
        result["concepts"].append({"name": "broken", "ok": False})
        self.assertEqual(job_links({"kind": "design", "status": "done", "result": result}),
                         [{"text": "ok-one", "href": "/design/ok-one/"}])
        self.assertEqual(job_links({"kind": "design", "status": "running", "result": None}), [])
        self.assertEqual(job_links({"kind": "jury", "status": "done", "result": {"winner": "A"}}), [])
        self.assertEqual(job_links({"kind": "design", "status": "done", "result": {"concepts": [None, "x"]}}), [])

    def test_today_is_since_local_midnight_and_running_always_counts(self):
        midnight = time.mktime(time.localtime(self.now)[:3] + (0, 0, 0, 0, 0, -1))
        self.assertTrue(job_entry({"status": "done", "started": midnight + 1, "ended": midnight + 2}, self.now)["today"])
        self.assertFalse(job_entry({"status": "stopped", "started": midnight - 7200, "ended": midnight - 3600},
                                   self.now)["today"])
        self.assertTrue(job_entry({"status": "done", "started": midnight - 60, "ended": midnight + 1}, self.now)["today"])
        self.assertTrue(job_entry({"status": "running", "started": midnight - 86400 * 3, "ended": None}, self.now)["today"])

    def test_snapshot_jobs_carry_links_and_today_without_writing(self):
        t = self.now - 600
        write_job(self.root, "20261216-100000-dsgn", [
            {"t": t, "event": "job.start", "kind": "design", "title": "the dashboard", "pid": dead_pid()},
            {"t": t + 300, "event": "job.done", "result": design_result()}])
        before = sorted(str(p) for p in self.root.rglob("*"))
        snap = snapshot(self.root, self.now)
        self.assertEqual(sorted(str(p) for p in self.root.rglob("*")), before)
        (job,) = snap["jobs"]
        self.assertEqual(job["status"], "done")
        self.assertTrue(job["today"])
        self.assertEqual(job["result_text"], "3 concepts; jury picked living-diagram")
        self.assertIn({"text": "the decision", "href": "/design/decision"}, job["links"])


class JobsOnThePageTest(unittest.TestCase):
    """The page script: where jobs are drawn, how a stopped job looks, and that job text never becomes markup."""

    def test_markup_has_the_now_list_and_the_finished_section(self):
        now = PAGE[PAGE.index('<section id="now"'):PAGE.index("</section>", PAGE.index('<section id="now"'))]
        self.assertIn('id="jobs-now"', now)                # running jobs live in Now, under the line
        self.assertIn('id="job-run"', now)
        self.assertIn('id="jobs"', now)                    # and today's finished ones under them
        self.assertIn('id="job-done"', now)
        self.assertIn("Jobs finished today", now)
        self.assertLess(now.index('id="line-list"'), now.index('id="jobs-now"'))

    def test_draw_draws_jobs_and_now_speaks_of_them_when_no_run_is_on_the_line(self):
        self.assertIn("drawJobs(data);", body("draw"))
        now = body("drawNow")
        self.assertIn("runningJobs(data)", now)
        self.assertIn("No run on the line; the jobs below are running.", now)
        draw = body("drawJobs")
        self.assertIn("j.status !== 'running' && j.today", draw)
        self.assertIn("$('jobs-now').hidden = !running.length;", draw)

    def test_rows_show_kind_progress_result_and_spend(self):
        what = body("jobWhat")
        self.assertIn("return j.line", what)
        self.assertIn("'stopped: ' + (j.why", what)
        self.assertIn("return j.result_text", what)
        row = body("jobRow")
        self.assertIn("mk('span', 'job-kind', String(j.kind))", row)
        self.assertIn("money(j.spent)", row)
        self.assertIn("' estimated'", row)

    def test_a_stopped_job_has_no_running_mark_or_animation(self):
        style = css()
        self.assertIn(".job-running::before{background:var(--accent);animation:job-pulse", style)
        stopped = re.findall(r"\.job-stopped[^{]*\{([^}]*)\}", style)
        self.assertTrue(stopped)
        for rule in stopped:
            self.assertNotIn("animation", rule)
            self.assertNotIn("accent", rule)
        self.assertIn("'job job-' + state", body("jobRow"))
        self.assertIn("j.status === 'running' || j.status === 'done' ? j.status : 'stopped'", body("jobState"))
        # reduced motion holds the running mark still too
        reduced = style[style.index("@media (prefers-reduced-motion: reduce)"):]
        self.assertIn(".job-running::before{animation:none}", reduced)

    def test_job_text_goes_in_with_textcontent_only(self):
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(bad, PAGE)
        row = body("jobRow")
        self.assertIn("mk('span', 'job-title', String(j.title || j.id))", row)
        self.assertIn("mk('span', 'job-what', jobWhat(j))", row)
        self.assertIn("JOB_HREF.test(String(l.href))", row)
        self.assertIn("if (text !== undefined) e.textContent = text;", body("mk"))

    def test_a_script_title_reaches_the_page_as_data(self):
        root = Path(tempfile.mkdtemp(prefix="factory-jobs-page-"))
        self.addCleanup(shutil.rmtree, root, True)
        title = "<script>alert('x')</script> & <b>bold</b>"
        write_job(root, "20261216-100000-evil", [
            {"t": time.time() - 60, "event": "job.start", "kind": "design", "title": title, "pid": os.getpid()}])
        srv = Server(root)
        self.addCleanup(srv.close)
        page = srv.req("GET", "/")[2].decode()
        self.assertNotIn(title, page)                       # the page itself carries no job data
        data = json.loads(srv.req("GET", "/api/runs")[2])
        self.assertEqual(data["jobs"][0]["title"], title)   # it arrives as JSON and is drawn with textContent
        self.assertEqual(data["jobs"][0]["status"], "running")


NODE = shutil.which("node")

FAKE_DOM = r"""
function El(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.attrs = {}; this.className = '';
  this.hidden = false; this.parentNode = null; }
function Txt(t) { this.textContent = String(t); this.tagName = '#text'; }
Object.defineProperty(El.prototype, 'textContent', {
  get: function () { return this.children.map(function (c) { return c.textContent; }).join(''); },
  set: function (v) { this.children = String(v) ? [new Txt(v)] : []; }});
Object.defineProperty(El.prototype, 'firstChild', {get: function () { return this.children[0] || null; }});
El.prototype.appendChild = function (c) { c.parentNode = this; this.children.push(c); return c; };
El.prototype.removeChild = function (c) { this.children.splice(this.children.indexOf(c), 1); return c; };
El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); };
El.prototype.removeAttribute = function (k) { delete this.attrs[k]; };
El.prototype.walk = function (fn) { fn(this); this.children.forEach(function (c) { if (c.walk) c.walk(fn); }); };
El.prototype.querySelectorAll = function (sel) {
  var cls = sel.slice(1), out = [];
  this.children.forEach(function (c) { if (c.walk) c.walk(function (e) { if ((' ' + e.className + ' ').indexOf(' ' + cls + ' ') >= 0) out.push(e); }); });
  return out; };
var ids = {};
var document = {createElement: function (t) { return new El(t); }, createTextNode: function (t) { return new Txt(t); }};
var $ = function (id) { return ids[id] || (ids[id] = new El('div')); };
var snap = {generated: 1000}, fetchedAt = Date.now();
"""


@unittest.skipUnless(NODE, "node is not installed; the static checks above still cover the page script")
class JobsScriptRunsTest(unittest.TestCase):
    """The page's own job functions, run under node against a tiny fake DOM."""

    def run_js(self, jobs: list[dict]) -> dict:
        jobs = [{**j, "spent": j.pop("cost_usd")} if "cost_usd" in j else j for j in jobs]
        names = ("mk", "money", "since", "relText", "setTime", "runningJobs", "jobState", "jobWhat", "jobRow",
                 "fillJobs", "drawJobs")
        src = FAKE_DOM + js()[js().index("var JOB_HREF"):js().index("\n", js().index("var JOB_HREF"))] + "\n"
        src += "\n".join(body(n) for n in names)
        src += r"""
drawJobs({jobs: %s});
function dump(el) {
  var out = {hidden: el.hidden, rows: []};
  el.children.forEach(function (li) {
    var row = {cls: li.className, text: li.textContent, tags: [], links: [], title: ''};
    li.walk(function (e) { row.tags.push(e.tagName);
      if (e.className === 'job-title') row.title = e.textContent;
      if (e.tagName === 'A') row.links.push([e.textContent, e.attrs.href]); });
    out.rows.push(row);
  });
  return out;
}
console.log(JSON.stringify({run: dump($('job-run')), done: dump($('job-done')), nowHidden: $('jobs-now').hidden,
                            sectionHidden: $('jobs').hidden}));
""" % json.dumps(jobs)
        r = subprocess.run([NODE, "-e", src], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_running_done_and_stopped_jobs_are_drawn_where_they_belong(self):
        evil = "<script>alert(1)</script>"
        out = self.run_js([
            {"id": "j1", "kind": "design", "title": evil, "status": "running", "today": True, "cost_usd": 0.42,
             "line": "design: designer 2 of 3, living-diagram, 4 minutes in", "links": []},
            {"id": "j2", "kind": "design", "title": "report page", "status": "done", "today": True, "cost_usd": 2.2,
             "ended": 990, "result_text": "3 concepts; jury picked editorial",
             "links": [{"text": "editorial (the jury's pick)", "href": "/design/editorial/"},
                       {"text": "the decision", "href": "/design/decision"},
                       {"text": "evil", "href": "javascript:alert(1)"}]},
            {"id": "j3", "kind": "exam", "title": "exam", "status": "done", "today": True, "cost_usd": 3.1,
             "ended": 900, "result_text": "caught 4 of 5 defects; 1 of 5 good features wrongly failed", "links": []},
            {"id": "j4", "kind": "jury", "title": "a vs b", "status": "stopped", "today": True, "cost_usd": 0.09,
             "ended": 800, "why": "the process ended without finishing", "links": []},
            {"id": "j5", "kind": "jury", "title": "last week", "status": "done", "today": False, "cost_usd": 1,
             "ended": 1, "result_text": "undecided", "links": []}])
        self.assertFalse(out["nowHidden"])
        self.assertFalse(out["sectionHidden"])
        (run,) = out["run"]["rows"]
        self.assertEqual(run["cls"], "job job-running")
        self.assertEqual(run["title"], evil)                   # kept as text: no element was made from it
        self.assertNotIn("SCRIPT", run["tags"])
        self.assertIn("design: designer 2 of 3, living-diagram, 4 minutes in", run["text"])
        self.assertIn("$0.42 so far", run["text"])
        done = out["done"]["rows"]
        self.assertEqual([r["cls"] for r in done], ["job job-done", "job job-done", "job job-stopped"])
        self.assertEqual(done[0]["links"], [["editorial (the jury's pick)", "/design/editorial/"],
                                            ["the decision", "/design/decision"]])
        self.assertIn("jury picked editorial", done[0]["text"])
        self.assertIn("$2.20 estimated", done[0]["text"])
        self.assertIn("caught 4 of 5 defects", done[1]["text"])
        self.assertIn("stopped: the process ended without finishing", done[2]["text"])
        self.assertNotIn("running", done[2]["text"])
        self.assertNotIn("running", done[2]["cls"])

    def test_the_whole_page_script_parses(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "page.js"
            path.write_text(js())
            r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_nothing_shown_without_jobs(self):
        out = self.run_js([])
        self.assertTrue(out["nowHidden"])
        self.assertTrue(out["sectionHidden"])
        self.assertTrue(out["run"]["hidden"])


class FixtureJobsTest(unittest.TestCase):
    """scripts/screenshot.py's fixture has a running design job, a finished exam, a stopped job and a finished design."""

    def test_fixture_snapshot_shows_the_jobs(self):
        path = REPO / "scripts" / "screenshot.py"
        spec = importlib.util.spec_from_file_location("screenshot_script_jobs", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            mod.make_fixture(Path(d))
            snap = snapshot(Path(d))
        by = {(j["kind"], j["status"]): j for j in snap["jobs"]}
        running = by[("design", "running")]
        self.assertRegex(running["line"], r"^design: designer 2 of 3, living-diagram, 4 minutes in$")
        exam = by[("exam", "done")]
        self.assertEqual(exam["result_text"], "caught 4 of 5 defects; 1 of 5 good features wrongly failed")
        self.assertEqual((exam["cost_usd"], exam["spent"]), (3.1, 3.1))
        stopped = by[("jury", "stopped")]
        self.assertEqual(stopped["why"], "the process ended without finishing")
        design = by[("design", "done")]
        self.assertIn({"text": "editorial (the jury's pick)", "href": "/design/editorial/"}, design["links"])
        self.assertTrue(all(j["today"] for j in snap["jobs"]))
        # a run is still the headline, and the spend includes the jobs' sessions
        self.assertTrue(snap["status"]["text"].startswith("Running: "))
        self.assertIsNotNone(snap["now"])


if __name__ == "__main__":
    unittest.main()
