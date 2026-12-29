"""f3: feature ids are reduced to safe characters before they are used in file names."""
from __future__ import annotations

import unittest

from weld.gates import Gates
from weld.project import Project
from weld.run import Factory
from weld.state import safe_feature_id
from weld.worker import FakeWorker
from tests.test_factory import APPROVE, builder, make_repo

PLAN_ODD = {"spec": "Add subtract(a, b).", "features": [
    {"id": "ui/header", "title": "subtract", "acceptance": ["app.subtract(3, 1) == 2"]},
    {"id": "../../../x", "title": "more", "acceptance": ["app.subtract(3, 1) == 2"], "after": ["ui/header"]}]}


class SafeIdTests(unittest.TestCase):
    def test_unsafe_characters_become_dashes(self):
        self.assertEqual(safe_feature_id("ui/header"), "ui-header")
        self.assertEqual(safe_feature_id("a b_c.d-e"), "a-b_c.d-e")

    def test_a_path_climb_is_neutralised(self):
        s = safe_feature_id("../../../x")
        self.assertNotIn("/", s)
        self.assertFalse(s.startswith("."))

    def test_never_empty_dot_or_dotdot(self):
        for raw in ("", ".", "..", "/", "---", "...", "./"):
            s = safe_feature_id(raw)
            self.assertNotIn(s, ("", ".", ".."), raw)
            self.assertFalse(s.startswith((".", "-")), raw)


class FeaturesOfTests(unittest.TestCase):
    def test_ids_and_after_are_cleaned_and_kept_unique(self):
        fs = Factory._features_of({"features": [
            {"id": "a/b", "title": "t"}, {"id": "a-b", "title": "t"}, {"id": "a b", "title": "t", "after": ["a/b", "../z"]}]})
        self.assertEqual([f.id for f in fs], ["a-b", "a-b-2", "a-b-3"])
        self.assertEqual(fs[2].after, ["a-b", "z"])


class RunTests(unittest.TestCase):
    def test_odd_ids_stay_inside_the_run_directory(self):
        root = make_repo()
        f = Factory(Project.load(root), FakeWorker([PLAN_ODD, APPROVE, builder()]), Gates(), say=lambda *_: None)
        s = f.start("Add subtract")
        try:
            f.resume(s)
        except Exception:
            pass   # the run's outcome does not matter here, only where it wrote
        run_dir = (root / ".weld" / "runs" / s.id).resolve()
        self.assertTrue(run_dir.is_dir())
        for p in run_dir.rglob("*"):
            self.assertTrue(p.resolve().is_relative_to(run_dir), p)
        self.assertEqual([p.name for p in (root / ".weld" / "runs").iterdir()], [s.id])
        self.assertFalse((root.parent / "x").exists())
        self.assertFalse((root / "x").exists())
        for feat in f.store.load(s.id).features:
            self.assertNotIn("/", feat.id)
            self.assertFalse(feat.id.startswith("."))


if __name__ == "__main__":
    unittest.main()
