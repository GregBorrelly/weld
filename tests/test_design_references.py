"""Tests for `[design] references` in weld.toml and the commented [design] section of the init template."""
from __future__ import annotations

import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

from weld.project import Project, write_template

REPO = Path(__file__).resolve().parent.parent

BASE = """[project]
name = "x"

[commands]
test = "true"
"""


class DesignReferencesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def load(self, extra: str = "") -> Project:
        (self.root / "weld.toml").write_text(BASE + extra)
        return Project.load(self.root)

    def test_absent_section_is_empty(self):
        self.assertEqual(self.load().design_references, [])

    def test_absent_key_is_empty(self):
        self.assertEqual(self.load("\n[design]\n").design_references, [])

    def test_paths_resolved_against_root(self):
        p = self.load('\n[design]\nreferences = ["refs/a.png", "b.jpg"]\n')
        self.assertEqual(p.design_references, [self.root / "refs/a.png", self.root / "b.jpg"])
        self.assertTrue(all(isinstance(r, Path) for r in p.design_references))

    def test_missing_files_do_not_fail_load(self):
        p = self.load('\n[design]\nreferences = ["nowhere/missing.png"]\n')
        self.assertFalse(p.design_references[0].exists())

    def test_non_list_raises(self):
        with self.assertRaises(ValueError) as cm:
            self.load('\n[design]\nreferences = "a.png"\n')
        msg = str(cm.exception)
        self.assertIn("[design] references", msg)
        self.assertIn("list", msg)

    def test_list_with_non_string_raises(self):
        with self.assertRaises(ValueError) as cm:
            self.load('\n[design]\nreferences = ["a.png", 3]\n')
        self.assertIn("[design] references", str(cm.exception))
        self.assertIn("strings", str(cm.exception))

    def test_design_not_a_table_raises(self):
        (self.root / "weld.toml").write_text('design = 3\n' + BASE)
        with self.assertRaises(ValueError) as cm:
            Project.load(self.root)
        self.assertIn("[design] references", str(cm.exception))


class TemplateTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_template_has_commented_design_section_and_loads(self):
        path = write_template(self.root, test="true")
        text = path.read_text()
        self.assertIn("# [design]", text)
        self.assertIn('# references = ["docs/design/references/example.png"]', text)
        self.assertIn("design jury compares against", text)
        self.assertNotIn("design", tomllib.loads(text))   # commented out, not live
        self.assertEqual(Project.load(self.root).design_references, [])

    def test_uncommented_example_loads(self):
        path = write_template(self.root, test="true")
        text = path.read_text().replace("# [design]", "[design]").replace("# references =", "references =")
        path.write_text(text)
        self.assertEqual(Project.load(self.root).design_references,
                         [self.root / "docs/design/references/example.png"])


class OwnConfigTest(unittest.TestCase):
    def test_this_repository_lists_three_references(self):
        if not (REPO / "docs/design/references/linear.jpg").exists():
            self.skipTest("the reference screenshots are of other people's sites and are not in this copy of the repository")
        refs = Project.load(REPO).design_references
        self.assertEqual(len(refs), 3)
        self.assertEqual([r.name for r in refs], ["linear.jpg", "stripe-sessions.jpg", "igloo.jpg"])


if __name__ == "__main__":
    unittest.main()
