#!/usr/bin/env python3
"""A click-through copy of the `weld watch` dashboard that needs no server: one HTML file for a website.

Usage: python3 scripts/demo_site.py OUT_DIR

Builds the same throwaway fixture project as scripts/screenshot.py (a run in every phase, a fortnight of merged
runs, jobs, memory), serves it with `weld watch` on a free port, and saves the page together with every answer
the page can ask the server for (/api/runs, /api/memory, each run's events, diff and report). The saved page gets
one small script in front of its own that answers `fetch` from that saved data, so the real dashboard code runs
unchanged, in a browser, from a static host. Times in the data are moved forward by the time since the snapshot
was taken, so the clocks tick and "3 minutes ago" stays true whenever the page is opened.

The data is the sample fixture, not anybody's project. Nothing here calls a model or the network. Stdlib only.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import screenshot  # noqa: E402  (the fixture and the server helpers live there)

BANNER = ('<div id="demo-banner" style="position:sticky;top:0;z-index:99;font:13px/1.4 system-ui,sans-serif;'
          'padding:8px 16px;background:#17150f;color:#efe9dc;text-align:center">'
          'Sample data. This is the real <code>weld watch</code> page, replayed without a server.</div>')

SHIM = """<script>
/* Demo shim (scripts/demo_site.py): answers the page's fetches from a snapshot, with its times moved to now. */
(function () {
  var SNAP = __SNAP__, TAKEN = __TAKEN__;
  function shift(v, by) {
    if (typeof v === 'number') return v > 1.5e9 && v < 4e9 ? v + by : v;
    if (Array.isArray(v)) return v.map(function (x) { return shift(x, by); });
    if (v && typeof v === 'object') { var o = {}; for (var k in v) o[k] = shift(v[k], by); return o; }
    return v;
  }
  function answer(body, status, type) {
    var text = typeof body === 'string' ? body : JSON.stringify(body);
    return Promise.resolve({ok: status === 200, status: status, headers: {get: function () { return null; }},
      json: function () { return Promise.resolve(JSON.parse(text)); },
      text: function () { return Promise.resolve(text); }});
  }
  window.fetch = function (url) {
    var path = String(url).split('?')[0];
    if (!(path in SNAP)) return answer({error: 'not in the demo'}, 404);
    return answer(shift(SNAP[path], Date.now() / 1000 - TAKEN), 200);
  };
  /* Report links open the saved report text in place of a server page. */
  document.addEventListener('click', function (e) {
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a) return;
    var path = a.getAttribute('href').split('?')[0];
    if (!(path in SNAP) || typeof SNAP[path] !== 'string') return;
    e.preventDefault();
    var w = window.open('', '_blank');
    if (w) { w.document.title = 'run report'; var pre = w.document.createElement('pre');
      pre.style.cssText = 'font:13px/1.5 ui-monospace,monospace;white-space:pre-wrap;max-width:100ch;margin:24px auto;padding:0 16px';
      pre.textContent = SNAP[path]; w.document.body.appendChild(pre); }
  }, true);
})();
</script>"""


def _get(base: str, path: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(base + path.lstrip("/"), timeout=10) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, ""


def snapshot(base: str) -> tuple[str, dict, float]:
    """The page, every answer it can ask for keyed by path, and the server's clock when they were taken."""
    status, page = _get(base, "/")
    if status != 200 or "<html" not in page:
        raise screenshot.Failed(f"the dashboard page did not load from {base} (status {status})")
    snap: dict[str, object] = {}
    status, body = _get(base, "/api/runs")
    runs = json.loads(body)
    snap["/api/runs"] = runs
    status, body = _get(base, "/api/memory")
    if status == 200:
        memory = json.loads(body)
        snap["/api/memory"] = memory
        for e in memory.get("entries", []):
            rid = e.get("run") or e.get("id")
            if rid:
                s, b = _get(base, f"/api/memory/{rid}")
                if s == 200:
                    snap[f"/api/memory/{rid}"] = json.loads(b)
    ids = {r["id"] for r in runs.get("runs", []) if r.get("id")}
    for key in ("shipped", "shipped_more"):
        ids |= {r["id"] for r in runs.get(key, []) if isinstance(r, dict) and r.get("id")}
    for rid in sorted(ids):
        for kind in ("events", "diff"):
            s, b = _get(base, f"/api/runs/{rid}/{kind}")
            if s == 200:
                snap[f"/api/runs/{rid}/{kind}"] = json.loads(b)
        s, b = _get(base, f"/runs/{rid}/report")
        if s == 200:
            import html as _html
            import re as _re
            m = _re.search(r"<pre>(.*)</pre>", b, _re.S)
            snap[f"/runs/{rid}/report"] = _html.unescape(m.group(1)) if m else b
    return page, snap, float(runs.get("generated") or 0)


def build(page: str, snap: dict, taken: float) -> str:
    """The saved page with the shim in front of its first script and the sample-data banner at the top of the body."""
    data = json.dumps(snap, separators=(",", ":")).replace("</", "<\\/")
    shim = SHIM.replace("__SNAP__", data).replace("__TAKEN__", repr(taken))
    at = page.find("<script")
    if at < 0:
        raise screenshot.Failed("the dashboard page has no script to put the demo shim before")
    page = page[:at] + shim + page[at:]
    body = page.find("<body")
    end = page.find(">", body) + 1 if body >= 0 else -1
    if end > 0:
        page = page[:end] + BANNER + page[end:]
    return page.replace("<title>weld watch</title>", "<title>Software factory: live demo</title>")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print(__doc__, file=sys.stderr)
        return 2
    out = Path(args[0]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    fixture = Path(tempfile.mkdtemp(prefix="factory-demo-"))
    proc = None
    try:
        screenshot.make_fixture(fixture)
        proc = screenshot._start_server(fixture)
        base = screenshot._wait_for_server(proc)
        page, snap, taken = snapshot(base)
        (out / "index.html").write_text(build(page, snap, taken))
    except screenshot.Failed as e:
        print(f"demo site failed: {e}", file=sys.stderr)
        return 1
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
                proc.wait()
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()
        shutil.rmtree(fixture, ignore_errors=True)
    size = (out / "index.html").stat().st_size
    print(f"wrote {out / 'index.html'} ({size // 1024} KB, {len(snap)} saved answers)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
