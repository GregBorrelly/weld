"""The project map: purposes, collapsed tests and images, the size cap and `weld map`.

Throwaway git repositories hold the synthetic projects; the last tests run on this repository itself.
"""
from __future__ import annotations

import contextlib
import io
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from weld import projectmap
from weld.cli import main
from weld.project import Project

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
HERE = Path(__file__).resolve().parent.parent


def repo(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="factory-map-"))
    subprocess.run(GIT + ["init", "-q"], cwd=root, check=True)
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    subprocess.run(GIT + ["add", "-A"], cwd=root, check=True)
    subprocess.run(GIT + ["commit", "-q", "-m", "start"], cwd=root, check=True)
    return root


def big_repo(n_dirs: int = 40, per_dir: int = 50) -> Path:
    doc = "A very long first line of a docstring that goes on and on well past sixty characters in all"
    return repo({f"pkg{d}/mod{i}.py": f'"""{doc}"""\n' for d in range(n_dirs) for i in range(per_dir)})


class Purposes(unittest.TestCase):
    def setUp(self):
        self.root = repo({
            "a.py": '"""Does the A thing.\n\nMore text."""\n',
            "README.md": "intro\n# The readme title\n",
            "web/index.html": "<html><head><title>My page</title></head></html>",
            "conf.toml": "# the settings\nx = 1\n",
            "plain.txt": "nothing\n",
            "long.py": '"""' + "x" * 100 + '"""\n',
        })
        self.addCleanup(shutil.rmtree, self.root, True)
        self.text = projectmap.build(self.root)

    def test_sections_and_sources_of_purpose(self):
        self.assertIn("## Files", self.text)
        self.assertIn("## Conventions", self.text)
        self.assertIn("- a.py: Does the A thing.", self.text)
        self.assertIn("- README.md: The readme title", self.text)
        self.assertIn("- web/index.html: My page", self.text)
        self.assertIn("- conf.toml: the settings", self.text)
        self.assertIn("- plain.txt\n", self.text)

    def test_purpose_cut_at_sixty_characters(self):
        line = next(l for l in self.text.splitlines() if l.startswith("- long.py: "))
        purpose = line[len("- long.py: "):]
        self.assertEqual(len(purpose), 60)
        self.assertTrue(purpose.endswith("…"))


class Collapsed(unittest.TestCase):
    def test_tests_and_images_are_one_line_each(self):
        files = {f"tests/test_t{i}.py": "x = 1\n" for i in range(5)}
        files.update({"docs/a.png": "x", "docs/b.jpg": "x", "docs/c.png": "x", "docs/d.md": "# Doc\n", "app.py": "x = 1\n"})
        root = repo(files)
        self.addCleanup(shutil.rmtree, root, True)
        text = projectmap.build(root)
        self.assertIn("- tests/: 5 files, test_<topic>.py\n", text)
        self.assertNotIn("tests/test_t0.py", text)
        self.assertIn("- docs/: 3 images (jpg, png)\n", text)
        self.assertNotIn("a.png", text)
        self.assertIn("- docs/d.md: Doc", text)
        self.assertIn("tests/test_<topic>.py, one file per topic", text)

    def test_conventions_name_the_project_commands(self):
        root = repo({"app.py": "x = 1\n", "weld.toml": "[commands]\ntest = 'python3 -m unittest'\ncheck = ['ruff .']\n"
                     "[project]\nprotected = ['secret/**']\n", "CLAUDE.md": "# Rules\nBe kind.\n"})
        self.addCleanup(shutil.rmtree, root, True)
        text = projectmap.build(root, Project.load(root))
        self.assertIn("python3 -m unittest", text)
        self.assertIn("ruff .", text)
        self.assertIn("secret/**", text)
        self.assertIn("Be kind.", text)


class Cap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = big_repo(1000, 2)     # 2,000 files with long docstrings, in 1,000 directories
        cls.text, cls.step = projectmap.build_with_step(cls.root)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, True)

    def test_never_longer_than_the_limit_and_cut_is_announced(self):
        self.assertEqual(projectmap.MAP_LIMIT, 8000)
        self.assertLessEqual(len(self.text), 8000)
        self.assertEqual(self.step, 3)
        self.assertRegex(self.text.rstrip(), r"\(map cut at 8000 characters: \d+ files not listed\)$")
        self.assertIn("## Conventions", self.text)

    def test_count_of_unlisted_files_is_true(self):
        # directories are collapsed to one line each by then, so listed + unlisted must be 2,000
        listed = sum(int(m) for m in re.findall(r"^- pkg\d+/: (\d+) files$", self.text, re.M))
        unlisted = int(re.search(r"(\d+) files not listed", self.text).group(1))
        self.assertEqual(listed + unlisted, 2000)

    def test_purposes_go_first_then_directories_then_the_cut(self):
        # 300 files: too long with purposes, short enough without them: step 1 only, every file still listed
        root = big_repo(6, 50)
        self.addCleanup(shutil.rmtree, root, True)
        text, step = projectmap.build_with_step(root)
        self.assertEqual(step, 1)
        self.assertIn("- pkg0/mod0.py\n", text)
        self.assertIn("- pkg0/mod49.py\n", text)
        self.assertNotIn("map cut", text)
        # 800 files: bare names do not fit, collapsing does: step 2, no cut
        root = big_repo(16, 50)
        self.addCleanup(shutil.rmtree, root, True)
        text, step = projectmap.build_with_step(root)
        self.assertEqual(step, 2)
        self.assertIn("files\n", text)
        self.assertNotIn("map cut", text)
        self.assertLessEqual(len(text), 8000)

    def test_small_project_is_untouched(self):
        root = repo({"a.py": '"""A."""\n'})
        self.addCleanup(shutil.rmtree, root, True)
        self.assertEqual(projectmap.build_with_step(root)[1], 0)

    def test_write_creates_the_file(self):
        root = repo({"a.py": '"""A."""\n'})
        self.addCleanup(shutil.rmtree, root, True)
        path = projectmap.write(root)
        self.assertEqual(path, root / ".weld" / "map.md")
        self.assertEqual(path.read_text(), projectmap.build(root))


class OnThisRepository(unittest.TestCase):
    def test_lists_every_factory_module_under_the_limit(self):
        text = projectmap.build(HERE, Project.load(HERE))
        self.assertLess(len(text), 8000)
        tracked = subprocess.run(["git", "ls-files", "weld/*.py"], cwd=HERE, capture_output=True, text=True).stdout.split()
        self.assertGreater(len(tracked), 10)
        for f in tracked:
            self.assertIn(f, text)


class Command(unittest.TestCase):
    def test_factory_map_prints_and_writes(self):
        root = repo({"a.py": '"""The A module."""\n'})
        self.addCleanup(shutil.rmtree, root, True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["map", str(root)])
        self.assertEqual(code, 0)
        text = (root / ".weld" / "map.md").read_text()
        self.assertTrue(out.getvalue().startswith(text))
        self.assertTrue(out.getvalue().rstrip().endswith(f"written to .weld/map.md ({len(text)} characters)"))


if __name__ == "__main__":
    unittest.main()
