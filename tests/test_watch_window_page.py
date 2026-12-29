"""f4: the spend tile shows the usage window: PAGE markup, script and CSS, and the screenshot fixture's snapshot."""
from __future__ import annotations

import importlib.util
import re
import tempfile
import unittest
from pathlib import Path

from weld.watch import PAGE, snapshot

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "screenshot.py"
KEPT_IDS = "spend-col spend-h spend spend-fill spend-label spend-left spend-tokens spend-roles".split()
NEW_IDS = "window-resets window-holding window-basis window-kept".split()


def _body(name: str) -> str:
    """The text of `function name(...) {...}` in PAGE, up to the next top-level function."""
    start = PAGE.index(f"function {name}(")
    m = re.search(r"\nfunction ", PAGE[start + 1:])
    return PAGE[start:start + 1 + m.start()] if m else PAGE[start:]


class WindowPageTest(unittest.TestCase):
    def test_heading_and_old_note(self):
        self.assertRegex(PAGE, r'<h2 id="spend-h">Usage window</h2>')
        self.assertNotIn("estimate at API rates", PAGE)

    def test_ids(self):
        for i in KEPT_IDS + NEW_IDS:
            self.assertIn(f'id="{i}"', PAGE, i)

    def test_draw_window(self):
        body = _body("drawWindow")
        for k in ("label", "fraction", "over", "left", "resets", "holding_text", "basis", "kept", "note"):
            self.assertIn(f"w.{k}", body)
        self.assertIn("toggle('over'", body)
        self.assertIn("$('spend-col')", body)
        self.assertIn("aria-valuemax', 100", body)
        self.assertIn("aria-valuenow', pct", body)
        self.assertIn("* 100", body)
        self.assertNotIn("$(", body.replace("$('", ""))
        self.assertNotIn("money(", body)
        self.assertNotIn("$ ", body.replace("$('", ""))
        self.assertIn("drawWindow(data.window)", PAGE)
        self.assertIn("drawSpendTokens(data.spend.tokens)", PAGE)

    def test_draw_spend_after_tokens(self):
        self.assertGreater(PAGE.index("function drawSpend("), PAGE.index("function drawSpendTokens"))

    def test_css_wraps(self):
        rules = re.findall(r"([^{}]*(?:window-(?:resets|holding|basis|kept)|\.spend-left|\.spend-note)[^{}]*)\{([^}]*)\}", PAGE)
        self.assertTrue(rules)
        for sel, decl in rules:
            self.assertNotIn("nowrap", decl, sel)
            self.assertNotIn("ellipsis", decl, sel)
        self.assertRegex(PAGE, r"\.spend-left,\.spend-note\{overflow-wrap:anywhere\}")
        self.assertRegex(PAGE, r"#window-resets[^{]*\{overflow-wrap:anywhere\}")


class FixtureWindowTest(unittest.TestCase):
    def test_fixture_window(self):
        spec = importlib.util.spec_from_file_location("screenshot_script", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            mod.make_fixture(Path(d))
            snap = snapshot(Path(d))
        w = snap["window"]
        self.assertGreaterEqual(w["fraction"], 0.70)
        self.assertLessEqual(w["fraction"], 1.0)
        self.assertTrue(w["holding_text"].startswith("holding back: "))
        self.assertEqual(snap["spend"]["limit"], 20.0)
        self.assertIn("$", snap["spend"]["label"])


if __name__ == "__main__":
    unittest.main()
