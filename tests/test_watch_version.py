"""f2: /api/runs carries X-Factory-Version, and the page reloads itself once when that version changes."""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from weld import watch

NODE = shutil.which("node")


def script() -> str:
    return watch.PAGE[watch.PAGE.index("<script>") + len("<script>"):watch.PAGE.index("</script>")]


class VersionHeader(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.server = watch.make_server(self.root, 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.root, ignore_errors=True)

    def get(self, path: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path)
        res = conn.getresponse()
        body = res.read().decode("utf-8")
        conn.close()
        return res, body

    def test_version_is_the_sha1_of_the_sources(self) -> None:
        digest = hashlib.sha1()
        for path in sorted(Path(watch.__file__).parent.glob("*.py"), key=lambda p: p.name):
            digest.update(path.read_bytes())
        self.assertRegex(watch.VERSION, r"^[0-9a-f]{12}$")
        self.assertEqual(watch.VERSION, digest.hexdigest()[:12])

    def test_runs_has_version_and_no_store(self) -> None:
        res, body = self.get("/api/runs")
        self.assertEqual(res.status, 200)
        self.assertEqual(res.getheader("X-Factory-Version"), watch.VERSION)
        self.assertEqual(res.getheader("Cache-Control"), "no-store")
        json.loads(body)

    def test_page_is_unchanged(self) -> None:
        res, body = self.get("/")
        self.assertEqual(res.status, 200)
        self.assertEqual(body, watch.PAGE)


class PageScript(unittest.TestCase):
    def test_strings(self) -> None:
        js = script()
        self.assertIn("X-Factory-Version", js)
        self.assertEqual(js.count("location.reload()"), 1)
        self.assertIn("res.headers && res.headers.get", js)
        self.assertLess(js.index("reloading = true"), js.index("location.reload()"))
        self.assertEqual(js.count("fetch("), 2)

    @unittest.skipUnless(NODE, "node is not installed")
    def test_reloads_once_in_node(self) -> None:
        """Run the poll's first .then step over fake responses 'a', 'a', 'b', 'c': one reload, on 'b'."""
        js = script()
        m = re.search(r"\.then\(function \(res\) \{(.*?)\n  \}\)\.then\(function \(data\)", js[js.index("var version = null"):], re.S)
        self.assertIsNotNone(m)
        harness = (
            "var version = null, reloading = false, reloads = 0;\n"
            "var location = {reload: function () { reloads++; }};\n"
            "function step(res) {" + m.group(1) + "\n}\n"
            "var at = [];\n"
            "['a', 'a', 'b', 'c'].forEach(function (v) {\n"
            "  step({ok: true, headers: {get: function () { return v; }}, json: function () { return {}; }});\n"
            "  at.push(reloads);\n"
            "});\n"
            "step({ok: true, json: function () { return {}; }});\n"
            "console.log(JSON.stringify(at.concat([reloads])));\n"
        )
        out = subprocess.run([NODE, "-e", harness], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), [0, 0, 1, 1, 1])


if __name__ == "__main__":
    unittest.main()
