"""The dashboard's token figures: per run and per role, today's total in the snapshot's spend, and per merged item
in /api/memory, with the JS and CSS that show them."""
from __future__ import annotations

import http.client
import json
import re
import threading
import time
import unittest
from pathlib import Path

from weld import memory, tokens
from weld.state import Store
from weld.watch import PAGE, make_server, run_view, snapshot

from test_factory import make_repo


def done(store, state, role, i, c, o, cost=0.01):
    store.log(state, "agent.done", role=role, cost_usd=cost, turns=1, input_tokens=i, cached_tokens=c, output_tokens=o)


def with_run(root: Path):
    store = Store(root)
    s = store.new_run("t", "add things")
    store.log(s, "run.started")
    done(store, s, "planner", 1000, 5000, 200)
    done(store, s, "builder", 2000, 100000, 3000)
    done(store, s, "builder", 500, 20000, 100)
    store.save(s)
    return store, s


class Data(unittest.TestCase):
    def setUp(self):
        self.root = make_repo()
        self.store, self.state = with_run(self.root)

    def test_run_view_has_tokens_by_role(self):
        v = run_view(self.store, self.state, time.time())
        self.assertEqual(set(v["tokens"]), {"planner", "builder"})
        b = v["tokens"]["builder"]
        self.assertEqual((b["sessions"], b["input"], b["cached"], b["output"]), (2, 2500, 120000, 3100))
        self.assertAlmostEqual(b["cost_usd"], 0.02)
        self.assertEqual(v["tokens"], tokens.by_role(self.store.events(self.state.id)))

    def test_snapshot_spend_has_todays_tokens(self):
        sp = snapshot(self.root)["spend"]["tokens"]
        self.assertEqual((sp["total"]["input"], sp["total"]["cached"], sp["total"]["output"]), (3500, 125000, 3300))
        self.assertEqual([r["role"] for r in sp["by_role"]], ["builder", "planner"])
        self.assertEqual(sp["by_role"][0]["output"], 3100)

    def test_yesterdays_events_do_not_count(self):
        path = self.store.dir(self.state.id) / "events.jsonl"
        old = [dict(json.loads(l), t=time.time() - 3 * 86400) for l in path.read_text().splitlines()]
        path.write_text("".join(json.dumps(e) + "\n" for e in old))
        sp = snapshot(self.root)["spend"]
        self.assertEqual(sp["tokens"]["total"]["input"], 0)
        self.assertEqual(sp["tokens"]["by_role"], [])
        self.assertEqual(sp["spent"], 0)

    def test_run_without_tokens_gives_zeros(self):
        store = Store(self.root)
        s = store.new_run("t", "old")
        store.log(s, "agent.done", role="builder", cost_usd=0.5, turns=1)
        store.save(s)
        v = run_view(store, s, time.time())
        self.assertEqual(v["tokens"]["builder"]["input"], 0)


class Api(unittest.TestCase):
    def test_memory_entries_carry_tokens(self):
        root = make_repo()
        store, s = with_run(root)
        other = store.new_run("t", "no tokens")
        store.save(other)
        memory.write_index(root, [
            {"id": s.id, "title": "A", "ended": 2.0, "cost_usd": 0.03},
            {"id": other.id, "title": "B", "ended": 1.0, "cost_usd": 0.0},
            {"id": "gone", "title": "C", "ended": 0.5}])
        before = (root / ".weld" / "memory" / "index.jsonl").read_text()
        server = make_server(root, 0)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        c = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        c.request("GET", "/api/memory")
        entries = json.loads(c.getresponse().read())["entries"]
        c.close()
        by = {e["id"]: e for e in entries}
        self.assertEqual(by[s.id]["tokens"], {"input": 3500, "cached": 125000, "output": 3300})
        self.assertEqual(by[other.id]["tokens"], {"input": 0, "cached": 0, "output": 0})
        self.assertEqual(by["gone"]["tokens"], {"input": 0, "cached": 0, "output": 0})
        self.assertEqual((root / ".weld" / "memory" / "index.jsonl").read_text(), before)


class Page(unittest.TestCase):
    def css(self) -> str:
        return PAGE[PAGE.index("<style>"):PAGE.index("</style>")]

    def test_js_and_markup_are_present(self):
        for needle in ("function compactTokens(", "function drawSpendTokens(", "id=\"spend-tokens\"",
                       "id=\"spend-roles\"", "' tokens · '", "' cached · '", "' out'",
                       "' tokens']", "drawSpendTokens(sp.tokens)"):
            self.assertIn(needle, PAGE, needle)
        mem = PAGE[PAGE.index("function fillMemItem"):PAGE.index("function drawMemory")]
        self.assertIn("compactTokens", mem)
        self.assertIn("tokenSum(e.tokens) > 0", mem)

    def test_js_formatter_matches_python(self):
        js = PAGE[PAGE.index("function compactTokens"):PAGE.index("function tokenSum")]
        self.assertIn("Math.round(n / 1000) + 'k'", js)
        self.assertIn("(n / 1000000).toFixed(1) + 'M'", js)
        self.assertEqual([tokens.compact(n) for n in (940, 85000, 1_200_000)], ["940", "85k", "1.2M"])

    def test_css_uses_only_existing_variables(self):
        rules = [l for l in self.css().splitlines() if l.startswith((".spend-tokens", ".spend-roles", ".spend-role"))]
        self.assertGreaterEqual(len(rules), 3)
        text = "\n".join(rules)
        self.assertNotRegex(text, r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(")
        self.assertIn("var(--ink-2)", text)
        for var in re.findall(r"var\((--[\w-]+)\)", text):
            self.assertIn(f"{var}:", self.css(), var)
        self.assertIn("flex-wrap:wrap", text)
        self.assertIn("overflow-wrap:anywhere", text)
        self.assertNotIn("@media", text)

    def test_roles_without_tokens_are_left_out_of_the_breakdown(self):
        fn = PAGE[PAGE.index("function drawSpendTokens"):PAGE.index("function drawSpend(")]
        self.assertIn("if (tokenSum(r) <= 0) return;", fn)

    def test_still_focus_modes_exist_in_page_and_css(self):
        self.assertIn("focus=(spend|memory)", PAGE)
        self.assertIn("'focus-' + stillFocus[2]", PAGE)
        self.assertIn("setView('memory'); loadMemory();", PAGE)
        rules = [l for l in self.css().splitlines() if l.startswith((".focus-spend", ".focus-memory"))]
        self.assertGreaterEqual(len(rules), 3)
        self.assertNotRegex("\n".join(rules), r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(|@media")
        self.assertIn('id="spend-col"', PAGE)      # the tile the spend close-up shows


class ScreenshotCloseUps(unittest.TestCase):
    """The pictures the judge looks at must include the Spend tile at phone width and in dark, and the Memory tab."""

    def test_close_ups_are_listed_named_and_focused(self):
        import importlib.util
        path = Path(__file__).resolve().parent.parent / "scripts" / "screenshot.py"
        spec = importlib.util.spec_from_file_location("screenshot_f3", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        names = {c[0]: c for c in mod.FOCUS_CAPTURES}
        self.assertEqual(set(names), {f"{b}-{t}.png" for b in ("spend-phone", "spend-desktop", "memory-desktop")
                                      for t in ("light", "dark")})
        self.assertEqual(names["spend-phone-dark.png"][2][0], 390)
        self.assertIn("--force-dark-mode", names["spend-phone-dark.png"][3])
        self.assertEqual({c[1] for c in mod.FOCUS_CAPTURES}, {"spend", "memory"})
        for name in names:
            self.assertIn(name, mod.USAGE)
        self.assertTrue(set(mod.SHOTS) <= set(mod.DASHBOARD_SHOTS))


if __name__ == "__main__":
    unittest.main()
