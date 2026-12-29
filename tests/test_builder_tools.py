"""The builder can run the project's own commands, including each part of a compound one (found on Page to Piano, 17 Dec)."""
from __future__ import annotations

import unittest
from pathlib import Path

from weld import roles
from weld.project import Project
from tests.test_factory import make_repo


def project_with(commands: str) -> Project:
    root = Path(make_repo())
    text = (root / "weld.toml").read_text()
    start = text.index("[commands]")
    end = text.index("[", start + 1)
    (root / "weld.toml").write_text(text[:start] + "[commands]\n" + commands + "\n\n" + text[end:])
    return Project.load(root)


class BuilderToolTests(unittest.TestCase):
    def test_each_part_of_a_compound_test_command_may_run_on_its_own(self):
        p = project_with('test = "npm run -s test:web && .venv/bin/python scripts/test_backend.py"')
        tools = roles.builder_tools(p)
        self.assertTrue(roles.allows(tools, "npm run -s test:web"))
        self.assertTrue(roles.allows(tools, ".venv/bin/python scripts/test_backend.py"))
        self.assertTrue(roles.allows(tools, "npm run -s test:web && .venv/bin/python scripts/test_backend.py"))

    def test_extra_commands_from_builder_may_run(self):
        p = project_with('test = "npm test"\nbuilder_may_run = ["node --import tsx --test", "mkdir -p"]')
        tools = roles.builder_tools(p)
        self.assertTrue(roles.allows(tools, "node --import tsx --test tests/pieces.test.ts"))
        self.assertTrue(roles.allows(tools, "mkdir -p app/pieces"))
        self.assertFalse(roles.allows(tools, "git push origin main"))
        self.assertFalse(roles.allows(tools, "rm -rf app"))

    def test_no_rule_is_listed_twice(self):
        p = project_with('test = "make test"\ncheck = ["make test"]')
        tools = roles.builder_tools(p)
        self.assertEqual(len(tools), len(set(tools)))

    def test_builder_may_run_must_be_a_list_of_strings(self):
        with self.assertRaises(ValueError):
            project_with('test = "make test"\nbuilder_may_run = "mkdir -p"')


if __name__ == "__main__":
    unittest.main()
