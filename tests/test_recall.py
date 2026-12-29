"""Reading the memory: which earlier entries are relevant to a text, and the block given to the planner and builder."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from weld import memory, recall

T0 = 1_700_000_000.0


def entry(n: int, title: str, summary: str, files=(), ended: float | None = None, outcome: str = "merged") -> dict:
    return {"id": f"20261216-1200{n:02d}-abcd", "item": title, "title": title, "outcome": outcome, "note": "",
            "started": T0, "ended": T0 + n * 60 if ended is None else ended, "duration_s": 60.0, "cost_usd": 0.5,
            "summary": summary, "decisions": [], "plan_rounds": 1, "features": [], "sent_back": [],
            "files": list(files), "diff_stat": "", "merge_sha": "", "used": [], "used_by": [], "written": 0.0}


def filler(k: int) -> str:
    """A summary of exactly k words that share nothing with any query in these tests."""
    return " ".join(["zz"] * k)


class RelevantTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def write(self, *entries):
        for e in entries:
            self.assertTrue(memory.write(self.root, e))

    def ids(self, lines):
        return [l["id"] for l in lines]

    def test_no_memory_folder_gives_nothing(self):
        self.assertFalse(memory.memory_dir(self.root).exists())
        self.assertEqual(recall.relevant(self.root, "dashboard memory shelf weld/watch.py"), [])
        self.assertEqual(recall.block(recall.relevant(self.root, "anything at all")), "")

    def test_seven_entries_give_at_most_five_best_first_newest_on_ties(self):
        query = "dashboard memory shelf diagram arrows"
        es = [
            entry(1, "dashboard", filler(80)),                                  # score 1, oldest
            entry(2, "dashboard memory", filler(80)),                           # score 2
            entry(3, "dashboard memory shelf", filler(80)),                     # score 3
            entry(4, "dashboard", filler(80)),                                  # score 1
            entry(5, "dashboard memory shelf diagram", filler(80)),             # score 4
            entry(6, "dashboard memory", filler(80)),                           # score 2, newer than 2
            entry(7, "dashboard", filler(80)),                                  # score 1, newest
        ]
        self.write(*es)
        got = recall.relevant(self.root, query)
        self.assertLessEqual(len(got), 5)
        self.assertEqual(self.ids(got), [es[4]["id"], es[2]["id"], es[5]["id"], es[1]["id"], es[6]["id"]])
        self.assertLessEqual(sum(len(l["summary"].split()) for l in got), 400)

    def test_word_budget_holds_with_seven_entries(self):
        es = [entry(i, f"dashboard shelf {i}", "dashboard " + filler(119)) for i in range(1, 8)]
        self.write(*es)
        got = recall.relevant(self.root, "dashboard shelf")
        self.assertEqual(len(got), 3)                                       # 3 x 120 = 360; a fourth would be 480
        self.assertLessEqual(sum(len(l["summary"].split()) for l in got), 400)
        self.assertEqual(self.ids(got), [es[6]["id"], es[5]["id"], es[4]["id"]])   # all tie, so newest first

    def test_shared_path_outranks_one_shared_word(self):
        by_path = entry(1, "Unrelated title", "Nothing in common here.", files=["weld/recall.py"])
        by_word = entry(2, "Shelf work", "Another thing.")
        nothing = entry(3, "Totally different", "Zebra quokka.", files=["factory/other.py"])
        self.write(by_path, by_word, nothing)
        got = recall.relevant(self.root, "Put the shelf in weld/recall.py")
        self.assertEqual(self.ids(got), [by_path["id"], by_word["id"]])
        self.assertNotIn(nothing["id"], self.ids(got))

    def test_exclude_is_never_returned(self):
        a, b = entry(1, "memory shelf", "memory shelf"), entry(2, "memory shelf", "memory shelf")
        self.write(a, b)
        got = recall.relevant(self.root, "memory shelf", exclude=b["id"])
        self.assertEqual(self.ids(got), [a["id"]])

    def test_long_summary_is_skipped_not_cut(self):
        long = entry(5, "memory shelf", "memory " + filler(420))
        short = entry(1, "memory", "memory shelf in short")
        self.write(long, short)
        got = recall.relevant(self.root, "memory shelf")
        self.assertEqual(self.ids(got), [short["id"]])
        self.assertEqual(got[0]["summary"], "memory shelf in short")
        alone = recall.relevant(self.root, "memory shelf", exclude=short["id"])
        self.assertEqual(alone, [])

    def test_limit_and_stopwords(self):
        es = [entry(i, "memory", "memory") for i in range(1, 4)]
        self.write(*es)
        self.assertEqual(len(recall.relevant(self.root, "memory", limit=2)), 2)
        self.assertEqual(recall.relevant(self.root, "this that with from"), [])   # stopwords and short words only
        self.assertEqual(recall.relevant(self.root, "the and of a"), [])


class BlockTests(unittest.TestCase):
    def test_empty_is_empty(self):
        self.assertEqual(recall.block([]), "")

    def test_one_line_per_entry(self):
        a = entry(1, "Add the memory", "It writes entries.", ended=T0, outcome="merged")
        b = entry(2, "Fix the shelf", "It failed twice.", ended=T0 + 86400 * 3, outcome="failed")
        text = recall.block([memory.index_line(a), memory.index_line(b)])
        lines = text.split("\n")
        self.assertTrue(text.startswith("What earlier runs learned (from the factory's memory):"))
        self.assertEqual(lines[0], "What earlier runs learned (from the factory's memory):")
        day = lambda t: time.strftime("%Y-%m-%d", time.localtime(t))
        self.assertEqual(lines[1:], [f"- Add the memory (merged, {day(T0)}): It writes entries.",
                                     f"- Fix the shelf (failed, {day(T0 + 86400 * 3)}): It failed twice."])


if __name__ == "__main__":
    unittest.main()
