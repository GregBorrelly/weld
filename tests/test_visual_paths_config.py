"""Tests for `[commands] visual_paths` in weld.toml and its commented line in the init template."""
from __future__ import annotations

import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

from weld import project
from weld.project import DEFAULT_VISUAL_PATHS, Project, write_template

REPO = Path(__file__).resolve().parent.parent

BASE = """[project]
name = "x"

[commands]
test = "true"
"""


class VisualPathsConfigTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def load(self, line: str = "") -> Project:
        (self.root / "weld.toml").write_text(BASE + line)
        return Project.load(self.root)

    def test_default_constant(self):
        self.assertEqual(DEFAULT_VISUAL_PATHS, ["weld/watch.py", "weld/line.py", "scripts/screenshot.py"])

    def test_absent_key_gives_default(self):
        self.assertEqual(self.load().visual_paths, DEFAULT_VISUAL_PATHS)

    def test_mutating_loaded_list_leaves_default_alone(self):
        p = self.load()
        p.visual_paths.append("x.py")
        self.assertEqual(DEFAULT_VISUAL_PATHS, ["weld/watch.py", "weld/line.py", "scripts/screenshot.py"])
        self.assertEqual(self.load().visual_paths, DEFAULT_VISUAL_PATHS)

    def test_this_repository_uses_the_default(self):
        self.assertEqual(Project.load(REPO).visual_paths, DEFAULT_VISUAL_PATHS)

    def test_custom_list(self):
        p = self.load('visual_paths = ["src/ui/**", "app.css"]\n')
        self.assertEqual(p.visual_paths, ["src/ui/**", "app.css"])

    def test_empty_list_is_kept(self):
        self.assertEqual(self.load("visual_paths = []\n").visual_paths, [])

    def test_string_raises(self):
        with self.assertRaises(ValueError) as cm:
            self.load('visual_paths = "weld/watch.py"\n')
        msg = str(cm.exception)
        self.assertIn("visual_paths", msg)
        self.assertIn("weld/watch.py", msg)
        self.assertIn("weld.toml", msg)

    def test_non_string_items_raise(self):
        with self.assertRaises(ValueError) as cm:
            self.load("visual_paths = [1, 2]\n")
        msg = str(cm.exception)
        self.assertIn("visual_paths", msg)
        self.assertIn("[1, 2]", msg)


class TemplateTest(unittest.TestCase):
    def test_commented_line_after_screenshot_line(self):
        lines = project.TEMPLATE.splitlines()
        shot = next(i for i, l in enumerate(lines) if l.startswith("# screenshot = "))
        vis = next(i for i, l in enumerate(lines) if l.startswith("# visual_paths = "))
        self.assertGreater(vis, shot)

    def test_filled_template_has_no_visual_paths_key(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        write_template(root, "true")
        data = tomllib.loads((root / "weld.toml").read_text())
        self.assertNotIn("visual_paths", data["commands"])
        self.assertEqual(Project.load(root).visual_paths, DEFAULT_VISUAL_PATHS)


if __name__ == "__main__":
    unittest.main()
