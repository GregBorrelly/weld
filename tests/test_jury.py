"""`weld.jury`: blind pairwise comparison by fresh judge sessions, with FakeWorker only."""
from __future__ import annotations

import random
import shutil
import tempfile
import unittest
from pathlib import Path

from weld import jury
from weld.jury import JUDGE_SCHEMA, compare, judge_once
from weld.worker import FakeWorker, Result

QUESTION = "Which picture better serves the factory dashboard?"


def make_pictures(test: unittest.TestCase) -> tuple[Path, Path, Path]:
    root = Path(tempfile.mkdtemp(prefix="factory-jury-test-"))
    test.addCleanup(shutil.rmtree, root, True)
    folder = root / "concepts-secret-folder"
    folder.mkdir()
    a = folder / "editorial-alpha.png"
    b = folder / "instrument-beta.png"
    a.write_bytes(b"\x89PNG picture A bytes " + bytes(range(50)))
    b.write_bytes(b"\x89PNG picture B bytes " + bytes(range(50, 120)))
    return root, a, b


def answer(choice: str, reason: str = "clearer hierarchy", seen: list | None = None):
    """A callable FakeWorker answer that records what the judge's folder held and what it was told."""
    def run(cwd, prompt):
        cwd = Path(cwd)
        if seen is not None:
            seen.append({"cwd": cwd, "prompt": prompt,
                         "files": {f.name: f.read_bytes() for f in sorted(cwd.iterdir())}})
        return {"choice": choice, "reason": reason}
    return run


class JudgeOnceTest(unittest.TestCase):
    def test_pictures_are_copied_under_neutral_names_and_prompt_hides_origin(self):
        root, a, b = make_pictures(self)
        seen: list = []
        worker = FakeWorker([answer("first", seen=seen)])
        out = judge_once(worker, a, b, QUESTION, rng=random.Random(1))
        self.assertIsNone(out["error"])
        files = seen[0]["files"]
        self.assertEqual(sorted(files), ["first.png", "second.png"])
        by_side = {"A": a.read_bytes(), "B": b.read_bytes()}
        self.assertEqual(files["first.png"], by_side[out["order"][0]])
        self.assertEqual(files["second.png"], by_side[out["order"][1]])
        prompt = seen[0]["prompt"]
        for secret in (a.name, b.name, a.stem, b.stem, str(a.parent), a.parent.name, str(root)):
            self.assertNotIn(secret, prompt)
        self.assertIn(QUESTION, prompt)
        self.assertIn("first.png", prompt)
        self.assertIn("second.png", prompt)
        self.assertNotIn("{question}", prompt)
        self.assertNotIn("{pictures}", prompt)
        self.assertNotIn("{references}", prompt)

    def test_temporary_folder_is_removed(self):
        _, a, b = make_pictures(self)
        seen: list = []
        judge_once(FakeWorker([answer("second", seen=seen)]), a, b, QUESTION)
        self.assertFalse(seen[0]["cwd"].exists())

    def test_answer_maps_back_to_side_by_order(self):
        _, a, b = make_pictures(self)
        orders = set()
        for seed in range(20):
            for choice in ("first", "second"):
                out = judge_once(FakeWorker([answer(choice)]), a, b, QUESTION, rng=random.Random(seed))
                orders.add(tuple(out["order"]))
                expected = out["order"][0] if choice == "first" else out["order"][1]
                self.assertEqual(out["vote"], expected)
                self.assertEqual(out["reason"], "clearer hierarchy")
        self.assertEqual(orders, {("A", "B"), ("B", "A")})

    def test_failed_session_and_bad_json_give_no_vote(self):
        _, a, b = make_pictures(self)
        failed = judge_once(FakeWorker([Result(text="", cost_usd=0, turns=0, ok=False, error="boom")]), a, b, QUESTION)
        self.assertIsNone(failed["vote"])
        self.assertIn("boom", failed["error"])
        for bad in ("not json at all", {"choice": "third", "reason": "x"}, {"choice": "first"}):
            out = judge_once(FakeWorker([bad]), a, b, QUESTION)
            self.assertIsNone(out["vote"])
            self.assertTrue(out["error"])

    def test_worker_that_raises_gives_no_vote(self):
        _, a, b = make_pictures(self)

        def explode(cwd, prompt):
            raise RuntimeError("worker crashed")
        out = judge_once(FakeWorker([explode]), a, b, QUESTION)
        self.assertIsNone(out["vote"])
        self.assertIn("worker crashed", out["error"])


class ReferencesTest(unittest.TestCase):
    def test_references_copied_and_named_as_standard(self):
        root, a, b = make_pictures(self)
        r1 = root / "stripe-dashboard.png"
        r2 = root / "linear-home.jpg"
        r1.write_bytes(b"ref one")
        r2.write_bytes(b"ref two")
        seen: list = []
        out = compare(FakeWorker([answer("first", seen=seen) for _ in range(3)]), a, b, QUESTION,
                      references=[r1, r2], rng=random.Random(3))
        self.assertEqual(len(out["judges"]), 3)
        for s in seen:
            self.assertEqual(s["files"]["reference-1.png"], b"ref one")
            self.assertEqual(s["files"]["reference-2.jpg"], b"ref two")
            self.assertIn("reference-1.png", s["prompt"])
            self.assertIn("reference-2.jpg", s["prompt"])
            self.assertIn("standard", s["prompt"])
            self.assertNotIn(r1.name, s["prompt"])

    def test_no_references_says_there_are_none(self):
        _, a, b = make_pictures(self)
        seen: list = []
        judge_once(FakeWorker([answer("first", seen=seen)]), a, b, QUESTION)
        self.assertIn("There are no reference pictures", seen[0]["prompt"])
        self.assertFalse(any(name.startswith("reference") for name in seen[0]["files"]))


class CompareTest(unittest.TestCase):
    def scripted(self, sides: list, seed: int = 7) -> tuple[dict, FakeWorker]:
        """Answers that vote for the given sides (A, B, or an answer that fails) whatever order each judge drew."""
        _, a, b = make_pictures(self)
        by_side = {"A": a.read_bytes(), "B": b.read_bytes()}

        def vote_for(side):
            if side not in ("A", "B"):
                return side
            def run(cwd, prompt):
                first = (Path(cwd) / "first.png").read_bytes()
                return {"choice": "first" if first == by_side[side] else "second", "reason": f"{side} reads better"}
            return run
        worker = FakeWorker([vote_for(s) for s in sides])
        return compare(worker, a, b, QUESTION, sessions=3, rng=random.Random(seed)), worker

    def test_majority_a(self):
        out, _ = self.scripted(["A", "A", "B"])
        self.assertEqual(out["winner"], "A")
        self.assertEqual(out["votes"], {"A": 2, "B": 1})
        self.assertEqual([j["vote"] for j in out["judges"]], ["A", "A", "B"])
        self.assertEqual(out["judges"][2]["reason"], "B reads better")

    def test_majority_b(self):
        out, _ = self.scripted(["B", "B", "A"])
        self.assertEqual(out["winner"], "B")
        self.assertEqual(out["votes"], {"A": 1, "B": 2})

    def test_two_failed_sessions_is_undecided(self):
        fail = Result(text="", cost_usd=0, turns=0, ok=False, error="session died")
        out, _ = self.scripted(["A", fail, fail])
        self.assertIsNone(out["winner"])
        self.assertEqual(out["votes"], {"A": 1, "B": 0})
        self.assertEqual(sum(j["vote"] is None for j in out["judges"]), 2)

    def test_two_invalid_answers_is_undecided(self):
        out, _ = self.scripted(["not json", "B", "{broken"])
        self.assertIsNone(out["winner"])
        self.assertEqual(out["votes"], {"A": 0, "B": 1})

    def test_three_fresh_sessions_with_read_only_and_schema(self):
        out, worker = self.scripted(["A", "B", "A"], seed=11)
        self.assertEqual(len(worker.calls), 3)
        self.assertEqual(len({c["cwd"] for c in worker.calls}), 3)
        for c in worker.calls:
            self.assertEqual(c["tools"], ["Read"])
            self.assertEqual(c["schema"], JUDGE_SCHEMA)
            self.assertLessEqual(c["max_turns"], jury.JUDGE_TURNS)
        self.assertEqual(set(JUDGE_SCHEMA["required"]), {"choice", "reason"})

    def test_seeded_order_differs_across_sessions(self):
        out, _ = self.scripted(["A", "A", "A", ], seed=2)
        orders = {tuple(j["order"]) for j in out["judges"]}
        self.assertEqual(orders, {("A", "B"), ("B", "A")})
        self.assertEqual(out["winner"], "A")


class MissingFilesTest(unittest.TestCase):
    def test_missing_picture_or_reference_raises_naming_path(self):
        root, a, b = make_pictures(self)
        missing = root / "nope.png"
        for args, refs in (((missing, b), ()), ((a, missing), ()), ((a, b), (missing,))):
            worker = FakeWorker([])
            with self.assertRaises(FileNotFoundError) as ctx:
                compare(worker, *args, QUESTION, references=refs)
            self.assertIn(str(missing), str(ctx.exception))
            self.assertEqual(worker.calls, [])


class PromptFileTest(unittest.TestCase):
    def test_judge_prompt_has_placeholders(self):
        text = (Path(jury.__file__).parent / "prompts" / "judge.md").read_text()
        for blank in ("{question}", "{pictures}", "{references}"):
            self.assertIn(blank, text)
        self.assertIn("Read", text)


if __name__ == "__main__":
    unittest.main()
