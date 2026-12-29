"""The token-reduction settings: [agents] flags, `--without`, the run's recorded reductions, the doctor line, the prompt hooks."""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from weld import cli
from weld.gates import Gates
from weld.project import Project, write_template
from weld.run import Factory
from weld.state import RunState

from test_factory import make_repo
from test_parallel import RoleWorker, own_files, plan

ONE = plan(("f1", "subtract-feature", None))


def load_with(extra: str) -> Project:
    root = make_repo()
    with (root / "weld.toml").open("a") as f:
        f.write(extra)
    return Project.load(root)


def make_factory(root: Path, worker, **kw) -> Factory:
    return Factory(Project.load(root), worker, Gates(), say=lambda *_: None, **kw)


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


class SettingsTests(unittest.TestCase):
    def test_defaults_are_true(self):
        p = Project.load(make_repo())
        self.assertEqual((p.project_map, p.spec_slices, p.trust_tests), (True, True, True))

    def test_each_can_be_turned_off(self):
        p = load_with("project_map = false\nspec_slices = false\ntrust_tests = false\n")
        self.assertEqual((p.project_map, p.spec_slices, p.trust_tests), (False, False, False))

    def test_non_boolean_is_refused_naming_the_key(self):
        for key in ("project_map", "spec_slices", "trust_tests"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError) as e:
                    load_with(f'{key} = "yes"\n')
                self.assertIn(key, str(e.exception))
                self.assertIn("must be true or false", str(e.exception))

    def test_template_has_all_three_keys_with_an_explanation(self):
        with tempfile.TemporaryDirectory() as d:
            text = write_template(Path(d)).read_text()
        for key, name in (("project_map", "map"), ("spec_slices", "slices"), ("trust_tests", "trust")):
            line = next(l for l in text.splitlines() if l.startswith(f"# {key} ="))
            self.assertIn(f"--without {name}", line)


class WithoutFlagTests(unittest.TestCase):
    def test_unknown_name_exits_2(self):
        code, _, err = run_cli(["run", "x", "-b", "b", "--without", "map,bogus"])
        self.assertEqual(code, 2)
        self.assertIn("unknown reduction 'bogus': use map, slices or trust", err)

    def test_every_agent_command_accepts_a_subset(self):
        for argv, fn in ((["run", "x", "-b", "b"], "cmd_run"), (["resume", "RID", "x"], "cmd_resume"), (["improve", "x"], "cmd_improve")):
            with self.subTest(argv[0]), mock.patch.object(cli, fn, return_value=0) as m:
                self.assertEqual(run_cli(argv + ["--without", "map,trust"])[0], 0)
                self.assertEqual(m.call_args.args[0].without, ["map", "trust"])

    def test_factory_gets_it(self):
        root = make_repo()
        ns = SimpleNamespace(worker="fake", script=None, model=None, gate="", budget=None, without=["slices"])
        self.assertEqual(cli._factory(ns, Project.load(root)).without, frozenset({"slices"}))


class RecordedReductionsTests(unittest.TestCase):
    def test_start_records_and_logs(self):
        root = make_repo()
        f = make_factory(root, RoleWorker(ONE, own_files), without={"map"})
        s = f.start("add subtract")
        want = {"map": False, "slices": True, "trust": True}
        self.assertEqual(f.store.load(s.id).reductions, want)
        logged = [e for e in f.store.events(s.id) if e["event"] == "run.reductions"]
        self.assertEqual(len(logged), 1)
        self.assertEqual({k: logged[0][k] for k in want}, want)
        self.assertEqual(logged[0]["without"], ["map"])

    def test_project_settings_are_the_starting_point(self):
        root = make_repo()
        with (root / "weld.toml").open("a") as fh:
            fh.write("spec_slices = false\n")
        f = make_factory(root, RoleWorker(ONE, own_files))
        self.assertEqual(f.start("b").reductions, {"map": True, "slices": False, "trust": True})

    def test_old_state_without_reductions_loads_and_uses_project(self):
        root = make_repo()
        f = make_factory(root, RoleWorker(ONE, own_files))
        s = f.start("b")
        d = json.loads(s.to_json())
        del d["reductions"]
        old = RunState.from_json(json.dumps(d))
        self.assertEqual(old.reductions, {})
        self.assertTrue(all(f._on(old, n) for n in ("map", "slices", "trust")))

    def test_resume_keeps_recorded_reductions(self):
        root = make_repo()
        s = make_factory(root, RoleWorker(ONE, own_files), without={"map"}).start("b")
        worker = RoleWorker(ONE, own_files)
        with mock.patch.object(cli, "_worker", return_value=worker):
            code, out, _ = run_cli(["resume", s.id, str(root), "--without", "trust", "--worker", "fake"])
        self.assertIn("reductions are fixed when a run starts; ignoring --without", out)
        self.assertEqual(code, 0)
        f = make_factory(root, worker)
        self.assertEqual(f.store.load(s.id).phase, "merged")
        self.assertEqual(f.store.load(s.id).reductions, {"map": False, "slices": True, "trust": True})
        self.assertEqual(len([e for e in f.store.events(s.id) if e["event"] == "run.reductions"]), 1)


class DoctorTests(unittest.TestCase):
    def test_doctor_line(self):
        root = make_repo()
        with (root / "weld.toml").open("a") as fh:
            fh.write("trust_tests = false\n")
        _, out, _ = run_cli(["doctor", str(root)])
        line = next(l for l in out.splitlines() if l.startswith("  ok   token reductions:"))
        self.assertIn("project map on", line)
        self.assertIn("spec slices on", line)
        self.assertIn("trust tests off", line)
        self.assertIn("--without", line)


class HooksTests(unittest.TestCase):
    def test_stubs(self):
        root = make_repo()
        f = make_factory(root, RoleWorker(ONE, own_files))
        s = f.start("b")
        self.assertEqual(f._map_block(s, "builder"), "")
        self.assertEqual(f._spec_for(s, s.features[0], "builder"), s.spec)

    def test_prompts_still_carry_the_whole_spec(self):
        root = make_repo()
        worker = RoleWorker(ONE, own_files)
        f = make_factory(root, worker)
        s = f.resume(f.start("b"))
        self.assertEqual(s.phase, "merged")
        for role in ("reviewer", "builder", "evaluator"):
            prompts = [c["prompt"] for c in worker.calls if c["role"] == role]
            self.assertTrue(prompts, role)
            self.assertTrue(all(ONE["spec"] in p for p in prompts), role)
            self.assertNotIn("Project map", prompts[0])


if __name__ == "__main__":
    unittest.main()
