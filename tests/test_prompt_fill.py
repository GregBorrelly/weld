"""f6: prompt placeholders are filled in one pass, so text inside a filled value is never filled again."""
from __future__ import annotations

import re
import unittest

from weld import roles

BUILDER = dict(name="n", test="t", checks="c", feedback="fb", protected="p", acceptance="a", feature_title="T")
EVALUATOR = dict(name="n", test="t", checks="c", test_result="r", spec="s", feature_id="f1", feature_title="T",
                 acceptance="a", commits="c", files="f", scenarios="sc", base="b")


class PromptFill(unittest.TestCase):
    def test_value_is_not_filled_again(self):
        out = roles.prompt("builder", spec="use {feature_id} here", feature_id="f9", **BUILDER)
        self.assertIn("use {feature_id} here", out)
        self.assertIn("f9", out)

    def test_unknown_placeholder_left_alone(self):
        out = roles.prompt("builder", spec="{nope} and { braces }", feature_id="f9", **BUILDER)
        self.assertIn("{nope} and { braces }", out)

    def test_evaluator_json_braces_unchanged(self):
        raw = (roles.PROMPTS / "evaluator.md").read_text()
        out = roles.prompt("evaluator", **EVALUATOR)
        for block in re.findall(r"\{[^{}]*\"[^{}]*\}", raw):    # JSON example objects
            self.assertIn(block, out)
        self.assertNotIn("{spec}", out)


if __name__ == "__main__":
    unittest.main()
