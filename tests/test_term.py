"""The factory in a terminal (`weld view`): drawn from a real snapshot of the screenshot fixture project, and
driven with keys against a stand-in for the actions."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

# The list of repos a person has opened lives under WELD_HOME: never the real home directory in a test.
os.environ["WELD_HOME"] = tempfile.mkdtemp(prefix="factory-term-home-")

import screenshot  # noqa: E402
from weld import term, tui, watch  # noqa: E402


def lane_line(n: int, busy: int = 1) -> dict:
    """A line model with `n` lanes, the first `busy` of them holding a feature at their build station."""
    st = [{"id": k, "kind": k, "lane": None, "label": k.capitalize(), "state": "done", "count": 0}
          for k in ("backlog", "plan", "review", "split")]
    tokens = []
    for i in range(n):
        st.append({"id": f"build-{i}", "kind": "build", "lane": i, "label": f"Build · lane {i + 1}",
                   "state": "active" if i < busy else "idle", "count": 0})
        st.append({"id": f"judge-{i}", "kind": "judge", "lane": i, "label": f"Judge · lane {i + 1}", "state": "idle", "count": 0})
        if i < busy:
            tokens.append({"feature": f"f{i + 1}", "title": f"feature {i + 1}", "state": "active", "at": f"build-{i}"})
    st += [{"id": k, "kind": k, "lane": None, "label": k.capitalize(), "state": "idle", "count": 0}
           for k in ("combine", "merge", "main")]
    return {"stations": st, "tokens": tokens}


class Fake:
    """Stands in for the actions: records what was asked and answers with one line."""

    def __init__(self):
        self.calls = []

    def give_work(self, text, backlog=False, deliver=None, model=None):
        call = ("give_work", text, backlog) + (() if deliver is None else (deliver,)) + (() if model is None else ("model", model))
        self.calls.append(call)
        return "started"

    tests_pass, test_cmd = True, "true"

    def test_command(self):
        return self.test_cmd

    def set_test(self, command):
        self.calls.append(("set_test", command))
        self.test_cmd = command
        return "saved"

    def check_tests(self):
        self.calls.append(("check_tests",))
        return (True, "passes") if self.tests_pass else (False, "exits 5: NO TESTS RAN")

    def activity(self, run_id=None, feature=None):
        self.calls.append(("activity", run_id, feature))
        rows = [{"t": 1798550000.0 + i, "who": "builder" if i % 2 else "weld", "feature": "f2", "run": "20261229-000008-bild",
                 "text": f"step {i}: " + ("python3 -m unittest discover -s tests -q and a very long tail of words " * 3 if i == 3 else "ok")} for i in range(40)]
        return [r for r in rows if not feature or r["feature"] == feature]

    def open_url(self, url):
        self.calls.append(("open_url", url))
        return f"opened {url}"

    def resume(self, run_id):
        self.calls.append(("resume", run_id))
        return "carrying on"

    def start(self):
        self.calls.append(("start",))
        return "loop started"

    def stop(self):
        self.calls.append(("stop",))
        return "the loop will stop"

    def pause(self):
        raise RuntimeError("no run to pause")

    mode = "merge"

    def delivery(self):
        return self.mode

    def set_delivery(self, mode):
        self.calls.append(("set_delivery", mode))
        self.mode = mode
        return f"now {mode}"

    def init(self, test=None):
        self.calls.append(("init",) if test is None else ("init", test))
        return "written"

    def report(self, run_id):
        self.calls.append(("report", run_id))
        return "# Run " + run_id + "\n\n" + "\n".join(f"line {i}" for i in range(80))

    def web(self):
        self.calls.append(("web",))
        return "opened"


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="factory-term-test-")).resolve()
        screenshot.make_fixture(cls.dir)
        cls.snap = watch.snapshot(cls.dir)
        cls.memory = watch.memory_entries(cls.dir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def view(self, tab="overview", pen=None):
        self.fake = Fake()
        self.opened = []

        def opener(path):
            self.opened.append(path)
            return self.fake
        return tui.View("fixture", self.fake, pen or term.Pen(False), tab, root=self.dir, projects=[self.dir, ROOT], open_project=opener)

    def click(self, view, needle, width=140, height=50, dx=1, below=0):
        """Click on the first place `needle` is drawn, looking from row `below` down (1 skips the bar at the top)."""
        lines = [term.ANSI.sub("", l) for l in self.draw(view, width, height)]
        y = next(i for i, l in enumerate(lines) if i >= below and needle in l)
        x = lines[y].index(needle) + dx
        return view.key(f"\x1b[<0;{x + 1};{y + 1}M")

    def draw(self, view, width=140, height=50):
        return view.render(self.snap, width, height, now=self.snap["generated"], memory=self.memory)

    def text(self, view, width=140, height=50):
        return "\n".join(self.draw(view, width, height))

    def test_every_size_page_and_mode_fits_the_screen(self):
        for tab in tui.TABS:
            for width, height in ((60, 14), (80, 24), (111, 30), (112, 40), (140, 50), (220, 70)):
                for pen in (term.Pen(False), term.Pen(True), term.Pen(False, unicode=False)):
                    for keys in ("", "n", "s", "\r", "t"):
                        v = self.view(tab, pen)
                        self.draw(v, width, height)
                        for k in keys:
                            v.key(k)
                        lines = self.draw(v, width, height)
                        self.assertEqual(len(lines), height, (tab, width, height, keys))
                        self.assertEqual([l for l in lines if term.vis_len(l) > width], [], (tab, width, height, keys))

    def test_overview_says_what_the_snapshot_says(self):
        text = self.text(self.view(), 150, 80)
        self.assertIn(self.snap["status"]["text"], text)
        self.assertIn(self.snap["attention"][0]["text"], text)
        self.assertIn(self.snap["feed_sentences"][0]["text"], text)
        self.assertIn(self.snap["shipped"][0]["title"], text)
        for label in ("Shipped today", "First try", "At work now", "For you", "The line", "Needs a look", "At work", "Lately", "Shipped"):
            self.assertIn(label, text)
        for station in ("Backlog", "Plan", "Review", "Split", "Build 1", "Judge 2", "Combine", "Merge", "Main"):
            self.assertIn(station, text)
        self.assertIn(f"{len(self.snap['attention'])} need a look", text)

    def test_sidebar_only_on_a_wide_screen(self):
        wide, narrow = self.text(self.view(), tui.SIDEBAR_FROM, 50), self.text(self.view(), tui.SIDEBAR_FROM - 1, 50)
        for word in ("REPOS", "PLAN", "TODAY", "KEYS", "give work", "open a repo", "Home"):
            self.assertIn(word, wide)
        self.assertNotIn("TODAY", narrow)
        self.assertIn("n give work", narrow)                 # the footer still says how

    def test_work_page_lists_each_row_and_enter_opens_one_in_full(self):
        v = self.view("work")
        text = self.text(v, 170, 50)
        rows = self.snap["line"]["table_rows"]
        for row in rows:
            self.assertIn(row["work"][:20], text)
        v.key("j"); v.key("\r")                               # the second row, in full
        self.assertEqual(v.mode, "detail")
        item = rows[1]["item"]
        self.assertEqual(self.fake.calls, [("activity", item.split(":")[0], item.split(":")[1])])
        text = " ".join(self.text(v, 170, 60).replace("│", " ").split())
        for word in (rows[1]["work"], "Doing now", rows[1]["doing"], "Everything done on it", "builder: step 1: ok"):
            self.assertIn(word, text)
        v.key("\x1b")
        self.click(v, rows[2]["work"][:18], 170, 50)            # a click opens one too
        self.assertEqual((v.mode, v.cursor), ("detail", 2))

    def test_activity_page_shows_every_step_in_full_and_scrolls_back(self):
        v = self.view("activity")
        text = self.text(v, 150, 40)
        self.assertIn("Activity of run 20261229-000008-bild", text)
        self.assertIn("step 39: ok", text)                     # the newest is in sight
        self.assertIn("live", text)
        whole = " ".join(self.text(v, 100, 80).replace("│", " ").split())
        self.assertIn("step 3: " + " ".join(("python3 -m unittest discover -s tests -q and a very long tail of words " * 3).split()), whole)   # wrapped, never cut
        for _ in range(30):
            v.key("k")                                          # back in time
        text = self.text(v, 150, 20)
        self.assertNotIn("step 39: ok", text)
        self.assertIn("lines back", text)
        for _ in range(40):
            v.key("j")
        self.assertIn("step 39: ok", self.text(v, 150, 20))
        v.key("5")
        self.assertEqual(v.tab, "activity")

    def test_a_pull_request_gets_its_own_card_with_the_whole_address_and_g_opens_it(self):
        url = "https://github.com/someone/a-repository-with-a-long-name/pull/1234"
        runs = [dict(self.snap["runs"][0], phase="pr-opened", note=url, title="Answer bad requests with 400", in_progress=False)]
        snap = dict(self.snap, runs=runs + self.snap["runs"][1:],
                    attention=[{"kind": "waiting", "text": f'"Answer bad requests with 400" is a pull request waiting for you: {url}', "run": "x"}])
        v = self.view()
        text = "\n".join(v.render(snap, 110, 70, now=self.snap["generated"]))
        self.assertIn("Pull request ready for you", text)
        self.assertIn(url, text)                                # whole, on a narrow screen too
        self.assertNotIn("is a pull request waiting for you", text)     # not also as a cut-off warning
        v.key("g")
        self.assertEqual(self.fake.calls, [("open_url", url)])
        lines = [term.ANSI.sub("", l) for l in v.render(snap, 110, 70, now=self.snap["generated"])]
        y = next(i for i, l in enumerate(lines) if url in l)
        v.key(f"\x1b[<0;{lines[y].index(url) + 5};{y + 1}M")     # a click on the address
        self.assertEqual(self.fake.calls[-1], ("open_url", url))
        none = self.view()
        none.render(self.snap, 110, 70)
        none.key("g")
        self.assertIn("no pull request is open", none.render(self.snap, 110, 70)[-1])

    def test_runs_page_moves_a_cursor_and_enter_reads_the_report(self):
        v = self.view("runs")
        self.draw(v)
        v.key("j"); v.key("j")
        text = self.text(v)
        self.assertIn(f"3 of {len(self.snap['runs'])}", text)
        v.key("\r")
        self.assertEqual(self.fake.calls, [("report", self.snap["runs"][2]["id"])])
        text = self.text(v, 140, 30)
        self.assertIn("Run " + self.snap["runs"][2]["id"], text)       # the heading, without its markdown mark
        self.assertIn("line 5", text)
        v.key(" ")
        self.assertIn("line 20", self.text(v, 140, 30))      # space reads on
        v.key("\x1b")
        self.assertIn("Runs", self.text(v))
        self.assertEqual(v.mode, "browse")

    def test_the_cursor_stays_in_sight_in_a_long_list(self):
        v = self.view("runs")
        for _ in range(len(self.snap["runs"]) + 5):
            self.draw(v, 120, 20)
            v.key("j")
        text = self.text(v, 120, 20)
        self.assertIn(self.pen_cursor(), text)
        self.assertIn(f"{len(self.snap['runs'])} of {len(self.snap['runs'])}", text)

    def pen_cursor(self):
        return term.GLYPHS["cur"]

    def test_memory_page_opens_an_entry(self):
        v = self.view("memory")
        self.assertIn(self.memory[0]["title"][:30], self.text(v))
        v.key("\r")
        self.assertIn(self.memory[0]["summary"][:40], self.text(v))
        empty = tui.View("x", Fake(), term.Pen(False), "memory")
        self.assertIn("Nothing remembered yet", "\n".join(empty.render(self.snap, 120, 40, memory=[])))

    def test_n_opens_a_form_with_the_task_the_repo_and_when(self):
        v = self.view()
        v.key("n")
        text = self.text(v)
        for word in ("Give work", "Task", "Repo", "Start", "run it now", "add to the backlog", tui.short_path(self.dir)):
            self.assertIn(word, text)
        for ch in "Add CSV export":
            v.key(ch)
        v.key("\x7f"); v.key("t")
        self.assertIn("Add CSV export", self.text(v))
        v.key("\r")
        self.assertEqual(self.fake.calls, [("give_work", "Add CSV export", False)])
        self.assertEqual(self.opened, [])                    # the same repo: nothing is reopened
        self.assertIn("started", self.draw(v)[-1])
        self.assertEqual(v.mode, "browse")
        self.assertNotIn("Start  ", self.text(v))             # the form is put away

    def test_a_task_box_is_on_every_page_and_a_click_on_it_opens_the_form(self):
        for tab in tui.TABS:
            for width, height in ((80, 24), (140, 50)):
                v = self.view(tab)
                text = self.text(v, width, height)
                self.assertIn("What should be built?", text, (tab, width))
                self.click(v, "What should be built?", width, height)
                self.assertEqual(v.mode, "form", (tab, width))
                self.assertIn("Start  ", self.text(v, width, height))
        v = self.view()
        self.click(v, "Give work", dx=2)                      # its border counts too
        self.assertEqual(v.mode, "form")

    def test_the_form_can_send_the_task_to_the_backlog(self):
        v = self.view()
        v.key("n"); v.key("pasted text in one chunk"); v.key("\t"); v.key("\t"); v.key(" ")
        self.assertIn("(*) add to the backlog", self.text(v))
        v.key("\r")
        self.assertEqual(self.fake.calls, [("give_work", "pasted text in one chunk", True)])

    def test_an_empty_task_and_a_missing_folder_start_nothing_and_say_why(self):
        v = self.view()
        v.key("n"); v.key("\r")
        self.assertIn("type the task first", self.draw(v)[-1])
        self.assertEqual(v.mode, "form")
        v.key("x"); v.key("\t"); v.key("\x15"); v.key("/no/such/folder"); v.key("\r")
        self.assertIn("is not a folder", self.draw(v)[-1])
        v.key("q"); v.key("\x1b")                          # q is a letter while typing, not quit
        self.assertEqual(self.fake.calls, [])
        self.assertIn("nothing was started", self.draw(v)[-1])

    def test_the_task_can_be_for_another_repo_which_then_shows(self):
        v = self.view()
        v.key("n"); v.key("fix the README"); v.key("\t"); v.key("\x1b[C")      # right arrow: the next repo opened before
        self.assertIn(tui.short_path(ROOT), self.text(v))
        v.key("\r")
        self.assertEqual(self.opened, [ROOT])
        self.assertEqual(self.fake.calls, [("give_work", "fix the README", False)])
        self.assertEqual((v.root, v.project), (ROOT, ROOT.name))
        self.assertEqual(v.projects[0], ROOT)

    def test_a_folder_without_a_config_is_set_up_only_after_a_yes_and_nothing_is_built(self):
        with tempfile.TemporaryDirectory() as bare:
            bare = Path(bare).resolve()
            v = self.view()
            v.key("n"); v.key("first task"); v.key("\t"); v.key("\x15"); v.key(str(bare)); v.key("\r")
            self.assertIn("Before it happens", self.text(v))
            text = v.confirm[0]
            self.assertIn(f"Set up {bare.name}?", text)
            self.assertIn("No test command was found", text)
            v.key("n")                                           # any key but y: left as it was
            self.assertEqual(self.fake.calls, [])
            self.assertEqual(v.root, self.dir)
            v.key("n"); v.key("\t"); v.key("\x15"); v.key(str(bare)); v.key("\r"); v.key("y")     # the task typed before is still there
            self.assertEqual(self.fake.calls, [("init",)])    # set up, and no run started
            self.assertEqual(v.root, bare)
            self.assertIn("your task is kept", self.draw(v)[-1])
            self.assertEqual(v.fields["task"], "first task")

    def test_r_opens_a_repo_without_a_task(self):
        v = self.view()
        v.key("r")
        self.assertIn("Open a repo", self.text(v))
        v.key(str(ROOT)); v.key("\r")
        self.assertEqual(self.opened, [ROOT])
        self.assertEqual(self.fake.calls, [])
        self.assertIn("now on " + ROOT.name, self.draw(v)[-1])

    def test_clicks_change_page_choose_and_open_a_run(self):
        v = self.view()
        self.click(v, " Runs ")
        self.assertEqual(v.tab, "runs")
        third = self.snap["runs"][2]
        self.click(v, third["title"][:24])                    # a click on a run chooses it and opens its report
        self.assertEqual(v.cursor, 2)
        self.assertEqual(self.fake.calls, [("report", third["id"])])
        self.assertEqual(v.mode, "detail")
        self.click(v, " Overview ")
        self.assertEqual((v.tab, v.mode), ("overview", "browse"))

    def test_clicks_in_the_sidebar_press_keys_and_switch_repos(self):
        v = self.view()
        self.click(v, "give work", dx=2)
        self.assertEqual(v.mode, "form")
        self.click(v, "Start  ", dx=2)                        # a click on the Start row changes it
        self.assertEqual(v.focus, 2)
        self.assertEqual(v.fields["where"], "backlog")
        self.click(v, "Task  ", dx=2)
        self.assertEqual(v.focus, 0)
        v.key("\x1b")
        self.click(v, ROOT.name, dx=1, below=2)               # the repo's row in the sidebar, not the name in the top bar
        self.assertEqual(self.opened, [ROOT])
        self.assertEqual(v.root, ROOT)
        self.assertTrue(self.click(v, "  quit", dx=3))        # the q row quits

    def test_the_sidebar_can_be_worked_from_the_keyboard(self):
        v = self.view()
        self.draw(v)
        v.key("\x1b[D")                                        # left: into the sidebar
        self.assertEqual(v.side_focus, 0)
        self.assertIn("in the sidebar", self.draw(v)[-1])
        actions = [a for _, a in v._side_last]
        for wanted in (("home",), ("deliver", "merge"), ("deliver", "pr"), ("key", "n"), ("key", "q")):
            self.assertIn(wanted, actions)                      # every button in the sidebar can be reached
        v.key("j"); v.key("j"); v.key("k")
        self.assertEqual(v.side_focus, 1)
        coloured = tui.View("fixture", self.fake, term.Pen(True), root=self.dir, projects=[self.dir])
        coloured.render(self.snap, 140, 50)
        coloured.key("\x1b[D")
        self.assertIn("\x1b[7m", coloured.render(self.snap, 140, 50)[2])     # the button the keyboard is on is drawn reversed
        v.side_focus = next(i for i, (_, a) in enumerate(v._side_last) if a == ("deliver", "pr"))
        v.key("\r")                                            # enter presses the button the keyboard is on
        self.assertEqual(self.fake.calls, [("set_delivery", "pr")])
        self.assertIsNotNone(v.side_focus)                      # and stays, to press another
        v.key("\x1b[C")                                        # right: back to the page
        self.assertIsNone(v.side_focus)
        v.key("\x1b[D")
        v.side_focus = next(i for i, (_, a) in enumerate(v._side_last) if a == ("key", "n"))
        v.key("\r")
        self.assertEqual((v.mode, v.side_focus), ("form", None))   # a button that opens the form hands the keyboard to it

    def test_the_wheel_scrolls_and_other_buttons_do_nothing(self):
        v = self.view("runs")
        self.draw(v)
        v.key("\x1b[<65;10;10M")
        self.assertEqual(v.cursor, 3)
        v.key("\x1b[<64;10;10M")
        self.assertEqual(v.cursor, 0)
        v.key("\x1b[<2;40;5M"); v.key("\x1b[<0;40;5m")       # a right press, and a release: nothing
        self.assertEqual(v.tab, "runs")

    def test_delivery_is_two_buttons_in_the_sidebar_and_d_flips_it_at_once(self):
        v = self.view()
        text = self.text(v)
        self.assertIn("WHEN WORK PASSES", text)
        self.assertIn("(*) merge it for me", text)
        self.assertIn("( ) open a pull request", text)
        self.click(v, "( ) open a pull request", dx=5)        # one click, no question
        self.assertEqual(self.fake.calls, [("set_delivery", "pr")])
        self.assertEqual(v.snap["deliver"], "pr")             # shown at once, before the next reading of the repo
        self.snap = dict(self.snap, deliver="pr")              # ...which then says the same
        self.assertIn("(*) open a pull request", self.text(v))
        self.click(v, "(*) open a pull request", dx=5)        # a click on what is already chosen changes nothing
        self.assertEqual(len(self.fake.calls), 1)
        v.key("d")
        self.assertEqual(self.fake.calls[-1], ("set_delivery", "merge"))
        self.assertEqual(v.snap["deliver"], "merge")

    def test_the_form_lets_one_task_be_delivered_the_other_way(self):
        v = self.view()
        v.key("n"); v.key("add search")
        self.assertIn("Then", self.text(v))
        v.key("\x1b[A"); v.key(" ")                           # up from Task wraps to the last field: Then
        self.assertEqual(v.fields["deliver"], "pr")
        v.key("\r")
        self.assertEqual(self.fake.calls, [("give_work", "add search", False, "pr")])
        v.key("n"); v.key("fix a typo"); v.key("\r")            # left as the repo is set: nothing extra is passed
        self.assertEqual(self.fake.calls[-1], ("give_work", "fix a typo", False))
        self.fake.mode = "pr"
        v.snap = dict(v.snap, deliver="pr")
        v.key("n")
        self.assertEqual(v.fields["deliver"], "pr")            # the form starts on what the repo does
        self.click(v, "Then  ", dx=2)
        self.assertEqual(v.fields["deliver"], "merge")

    def test_the_model_is_chosen_in_the_sidebar_with_m_and_in_the_form_for_one_task(self):
        self.fake_models = (("sonnet", "Sonnet: quick"), ("opus", "Opus: strongest"), ("", "your plan's default model"))
        self.snap = dict(self.snap, model="sonnet")           # what the repo's config says
        v = self.view()
        f = self.fake
        f.current = "sonnet"
        f.models = lambda: list(self.fake_models)
        f.model = lambda: f.current
        f.provider_name = lambda: "Claude Code"

        def set_model(m):
            f.calls.append(("set_model", m))
            f.current = m
            return f"now {m or 'default'}"
        f.set_model = set_model
        text = self.text(v, 140, 60)
        for word in ("MODEL", "(*) Sonnet", "( ) Opus", "( ) your plan's default model", "via Claude Code"):
            self.assertIn(word, text)
        self.click(v, "( ) Opus", width=140, height=60, dx=5)
        self.assertEqual(f.calls, [("set_model", "opus")])
        self.assertEqual(v.snap["model"], "opus")
        self.snap = dict(self.snap, model="opus")
        v.key("m")                                              # m: the next one in the list
        self.assertEqual(f.calls[-1], ("set_model", ""))
        self.snap = dict(self.snap, model="sonnet")
        f.calls.clear()
        f.current = "sonnet"
        v.snap = dict(v.snap, model="sonnet")
        v.key("n"); v.key("add search")
        self.assertIn("Model", self.text(v, 140, 60))
        v.key("\x1b[A"); v.key(" ")                           # up from Task wraps to the last field, Model; space: the next model
        self.assertEqual(v.fields["model"], "opus")
        v.key("\r")
        self.assertEqual(f.calls, [("give_work", "add search", False, "model", "opus")])   # this task only; the repo's setting is not touched
        v.key("n"); v.key("fix a typo"); v.key("\r")
        self.assertEqual(f.calls[-1], ("give_work", "fix a typo", False))

    def test_a_run_stopped_for_sign_in_says_exactly_what_to_do_and_u_carries_it_on(self):
        v = self.view()
        runs = [dict(self.snap["runs"][0], phase="planning", in_progress=False, id="20261229-071334-7b14",
                     note="paused: Claude is not signed in for unattended work. In a terminal run `claude setup-token`, then `weld token`")]
        snap = dict(self.snap, runs=runs + self.snap["runs"][1:])
        text = "\n".join(v.render(snap, 140, 60, now=self.snap["generated"]))
        for word in ("Claude is not signed in", "claude setup-token", "weld token", "press u to carry on"):
            self.assertIn(word, text)
        failed = dict(snap, runs=[dict(runs[0], phase="failed", note="the planner gave no usable plan: Failed to authenticate: this login")] + self.snap["runs"][1:])
        text = "\n".join(v.render(failed, 140, 60, now=self.snap["generated"]))
        self.assertIn("and give the task again", text)          # a run that failed outright cannot be carried on
        self.fake.sign_in_saved = lambda: True
        text = "\n".join(v.render(failed, 140, 60, now=self.snap["generated"]))
        self.assertIn("Signed in now", text)                    # once a sign-in is saved the card stops asking for one
        self.assertNotIn("claude setup-token", text)
        v.render(snap, 140, 60, now=self.snap["generated"])
        v.key("u")
        self.assertEqual(self.fake.calls, [("resume", "20261229-071334-7b14")])
        self.assertIn("carrying on", v.render(snap, 140, 60)[-1])
        fine = tui.View("x", self.fake, term.Pen(False), root=self.dir)
        fine.render(dict(self.snap, runs=[r for r in self.snap["runs"] if r.get("phase") in ("merged", "failed")]), 140, 60)
        fine.key("u")
        self.assertIn("nothing is paused or waiting", fine.render(fine.snap, 140, 60)[-1])

    def test_loop_keys_ask_first(self):
        v = self.view()
        v.key("s")
        self.assertIn("Start the loop?", self.text(v))
        v.key("n")
        self.assertEqual(self.fake.calls, [])
        v.key("s"); v.key("y")
        v.key("x"); v.key("y")
        self.assertEqual(self.fake.calls, [("start",), ("stop",)])

    def test_an_action_that_fails_is_reported_and_the_view_lives(self):
        v = self.view()
        v.key("p"); v.key("y")
        self.assertIn("that did not work: no run to pause", self.draw(v)[-1])
        self.assertFalse(v.key("j"))

    def test_q_quits_and_tab_goes_round_the_pages(self):
        v = self.view()
        seen = []
        for _ in tui.TABS:
            v.key("\t")
            seen.append(v.tab)
        self.assertEqual(seen, list(tui.TABS[1:]) + [tui.TABS[0]])
        self.assertTrue(v.key("q"))

    def test_colour_only_when_asked(self):
        plain = self.text(self.view(pen=term.Pen(False)), 120, 40)
        coloured = self.text(self.view(pen=term.Pen(True)), 120, 40)
        self.assertNotIn("\x1b", plain)
        self.assertIn("\x1b[", coloured)
        self.assertEqual(term.ANSI.sub("", coloured), plain)

    def test_once_prints_a_frame_and_changes_nothing(self):
        def listing():
            return sorted((str(p.relative_to(self.dir)), p.stat().st_mtime_ns, p.stat().st_size)
                          for p in self.dir.rglob("*") if p.is_file())
        before = listing()
        r = subprocess.run([sys.executable, "-m", "weld", "view", str(self.dir), "--once", "--width", "120", "--height", "40"],
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(self.snap["status"]["text"][:30], r.stdout)
        self.assertNotIn("\x1b", r.stdout)                 # a pipe gets no colour and no screen codes
        self.assertEqual(listing(), before)

    def test_factory_alone_in_a_project_shows_the_view(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        r = subprocess.run([sys.executable, "-m", "weld"], cwd=self.dir, capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("The line", r.stdout)
        with tempfile.TemporaryDirectory() as empty:
            r = subprocess.run([sys.executable, "-m", "weld"], cwd=empty, capture_output=True, text=True, timeout=60, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)      # outside a repo it opens Home
            for word in ("Home", "Your repos", "Open another repo", "How it works"):
                self.assertIn(word, r.stdout)
            r = subprocess.run([sys.executable, "-m", "weld", str(self.dir)], cwd=empty, capture_output=True, text=True, timeout=60, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)      # and a folder alone means: open that repo
            self.assertIn("The line", r.stdout)


class Home(unittest.TestCase):
    """The home screen: every repo, repos found nearby, and the way into each."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="factory-term-home-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ready = self.tmp / "ready-app"
        self.fresh = self.tmp / "fresh-app"
        self.bare = self.tmp / "bare-app"
        for d in (self.ready, self.fresh, self.bare):
            (d / ".git").mkdir(parents=True)
        (self.ready / "weld.toml").write_text('[project]\nname = "ready"\n[commands]\ntest = "true"\n')
        (self.fresh / "package.json").write_text('{"scripts": {"test": "vitest run"}}')
        self.fake, self.opened = Fake(), []

        def opener(path):
            self.opened.append(path)
            return self.fake
        self.view = tui.View("", None, term.Pen(False), root=None, projects=[self.ready], open_project=opener, screen="home")
        self.view.nearby = tui.nearby_repos(self.tmp, [self.ready])
        self.view.home = tui._summaries(self.view)

    def text(self, width=130, height=40):
        return "\n".join(self.view.render({}, width, height))

    def click(self, needle, dx=1):
        lines = [term.ANSI.sub("", l) for l in self.view.render({}, 130, 40)]
        y = next(i for i, l in enumerate(lines) if needle in l)
        return self.view.key(f"\x1b[<0;{lines[y].index(needle) + dx + 1};{y + 1}M")

    def test_it_lists_repos_that_are_set_up_and_those_found_nearby(self):
        self.assertEqual(self.view.nearby, [self.bare, self.fresh])
        text = self.text()
        for word in ("Home", "Your repos", "ready-app", "0 runs", "Found nearby, not set up yet", "fresh-app",
                     "tests: npm test", "bare-app", "no test command found", "Open another repo", "How it works", "What should be built?"):
            self.assertIn(word, text)
        self.assertNotIn("REPOS", text)                       # no sidebar on Home

    def test_every_size_fits(self):
        for width, height in ((60, 14), (80, 24), (130, 40), (220, 70)):
            for keys in ("", "n", "?", "jj\r"):
                for k in keys:
                    self.view.key(k)
                lines = self.view.render({}, width, height)
                self.assertEqual(len(lines), height)
                self.assertEqual([l for l in lines if term.vis_len(l) > width], [])
                self.view.key("\x1b"); self.view.key("\x1b")

    def test_enter_opens_a_repo_and_escape_comes_back(self):
        self.view.key("\r")
        self.assertEqual((self.opened, self.view.screen, self.view.root), ([self.ready], "repo", self.ready))
        self.assertIn(f"Home  ›  ready-app", self.text())
        self.view.key("\x1b")
        self.assertEqual(self.view.screen, "home")
        self.assertEqual(self.view._home_row()["path"], self.ready)

    def test_a_click_opens_a_repo_and_a_click_on_home_comes_back(self):
        self.click("■ ready-app", dx=3)
        self.assertEqual(self.view.screen, "repo")
        self.click("Home")
        self.assertEqual(self.view.screen, "home")

    def test_a_repo_that_is_not_set_up_asks_first_and_names_the_tests_it_found(self):
        self.click("□ fresh-app", dx=3)
        self.assertIn("Set up fresh-app?", self.text())
        text = self.view.confirm[0]
        self.assertIn("Tests: npm test (package.json has a test script)", text)
        self.assertEqual(self.fake.calls, [])
        self.view.key("y")
        self.assertEqual(self.fake.calls, [("init", "npm test"), ("check_tests",)])       # set up, and the tests run once
        self.assertEqual((self.view.screen, self.view.root), ("repo", self.fresh))

    def test_setup_runs_the_tests_it_found_and_asks_for_the_right_command_when_they_fail(self):
        v = self.view
        self.fake.tests_pass = False
        v.key("j"); v.key("j"); v.key("n"); v.key("add a dark theme"); v.key("\r"); v.key("y")
        self.assertEqual(self.fake.calls, [("init", "npm test"), ("check_tests",)])       # set up, checked, and nothing started
        v.render({}, 130, 40)
        self.assertIn("`npm test` does not pass here (exits 5: NO TESTS RAN)", v.message)
        self.assertIn("your task is kept", v.message)
        text = self.text()
        self.assertIn("The command that runs this repo's tests", text)
        self.assertIn("npm test", text)                        # what was guessed, ready to be corrected
        v.key("\x15"); v.key("npx vitest run")
        self.fake.tests_pass = True
        v.key("\r")
        self.assertEqual(self.fake.calls[-2:], [("set_test", "npx vitest run"), ("check_tests",)])
        self.assertIn("the tests pass with `npx vitest run`", v.render({}, 130, 40)[-1])
        self.assertEqual(v.fields["task"], "add a dark theme")  # still there for n

    def test_t_changes_the_test_command_and_says_when_it_still_fails(self):
        v = tui.View("app", self.fake, term.Pen(False), root=self.ready)
        v.render({}, 130, 40)
        self.fake.tests_pass = False
        v.key("t")
        self.assertIn("The command that runs this repo's tests", "\n".join(v.render({}, 130, 40)))
        v.key("\x15"); v.key("pytest -q"); v.key("\r")
        self.assertIn("saved, but `pytest -q` does not pass here yet (exits 5: NO TESTS RAN)", v.render({}, 130, 40)[-1])
        v.key("t"); v.key("\x15"); v.key("\r")
        self.assertIn("type the command that runs", v.render({}, 130, 40)[-1])
        v.key("\x1b")
        self.assertEqual(v.mode, "browse")

    def test_a_run_that_stopped_says_why_in_full_and_what_to_press(self):
        v = tui.View("app", self.fake, term.Pen(False), root=self.ready)
        note = ("the tests do not pass yet, before any work: `python3 -m unittest discover -s tests -q` exits 5 (NO TESTS RAN). "
                "Weld judges every build with this command, so it has to pass on your branch first.")
        snap = {"status": {"text": "Stopped"}, "line": {"stations": [], "table_rows": []},
                "runs": [{"id": "r1", "phase": "failed", "note": note, "title": "improve it", "brief": "improve it"}]}
        text = " ".join("\n".join(v.render(snap, 120, 44)).replace("│", " ").split())
        self.assertIn("The tests do not pass yet", text)
        self.assertIn("Weld judges every build with this command", text)       # the whole reason, not a cut-off line
        self.assertIn("t set the test command and check it", text)
        other = dict(snap, runs=[dict(snap["runs"][0], note="the reviewer did not approve the spec after 5 rounds: too vague")])
        text = "\n".join(v.render(other, 120, 44))
        self.assertIn("Why the last run stopped", text)
        self.assertIn("too vague", text)

    def test_a_task_for_a_repo_that_is_not_set_up_starts_after_the_setup_when_tests_were_found(self):
        v = self.view
        v.key("j"); v.key("j")                                # ready, bare, fresh: the third row
        self.assertEqual(v._home_row()["path"], self.fresh)
        v.key("n")
        self.assertIn(tui.short_path(self.fresh), self.text())       # the form is for the chosen repo
        v.key("add a dark theme"); v.key("\r")
        self.assertIn("Before it happens", self.text())
        self.assertIn("Then your task starts.", v.confirm[0])
        v.key("y")
        self.assertEqual(self.fake.calls, [("init", "npm test"), ("check_tests",), ("give_work", "add a dark theme", False)])

    def test_keys_that_act_on_one_repo_say_so_on_home(self):
        for k in "sxpo":
            self.view.key(k)
            self.assertIn("open a repo first", self.view.render({}, 130, 40)[-1])
        self.assertEqual(self.fake.calls, [])

    def test_an_idle_repo_says_what_to_do_next(self):
        idle = {"status": {"text": "Loop stopped"}, "line": {"stations": [], "table_rows": []}, "next_up": {"items": ["Add search"], "remaining": 2}}
        v = tui.View("app", self.fake, term.Pen(False), root=self.ready)
        text = "\n".join(v.render(idle, 120, 40))
        for word in ("Nothing is running in this repo.", "Next in the backlog: Add search", "starts the loop on the backlog"):
            self.assertIn(word, text)
        busy = dict(idle, line={"stations": [], "table_rows": [{"state": "active", "work": "f1", "who": "the builder"}]})
        self.assertNotIn("Nothing is running", "\n".join(v.render(busy, 120, 40)))

    def test_help_opens_and_closes(self):
        self.view.key("?")
        self.assertIn("Weld in one minute", self.text())
        self.view.key("\x1b")
        self.assertIn("Your repos", self.text())

    def test_detect_test(self):
        cases = {"package.json": ('{"scripts": {"test": "jest"}}', "npm test"), "Cargo.toml": ("", "cargo test"),
                 "go.mod": ("", "go test ./..."), "Makefile": ("all:\n\ttrue\ntest:\n\ttrue\n", "make test"),
                 "pytest.ini": ("", None)}
        for name, (body, want) in cases.items():
            with tempfile.TemporaryDirectory() as d:
                (Path(d) / name).write_text(body)
                got = tui.detect_test(Path(d))
                self.assertEqual(got[0] if got else None, want, name)
        with tempfile.TemporaryDirectory() as d:                # what the project's README says wins over a guess
            (Path(d) / "package.json").write_text('{"scripts": {"test": "jest"}}')
            (Path(d) / "README.md").write_text("# App\n\nRun the tests:\n\n```bash\n.venv/bin/python -m pytest tests   # fast\n```\n")
            self.assertEqual(tui.detect_test(Path(d)), (".venv/bin/python -m pytest tests", "README.md says so"))
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tests").mkdir()
            (Path(d) / "tests" / "test_a.py").write_text("")
            self.assertEqual(tui.detect_test(Path(d))[0], "python3 -m unittest discover -s tests -q")
            (Path(d) / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
            self.assertEqual(tui.detect_test(Path(d))[0], "python3 -m pytest -q")
            (Path(d) / "package.json").write_text('{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}')
            self.assertEqual(tui.detect_test(Path(d))[0], "python3 -m pytest -q")     # npm's placeholder is not a test


class RealActions(unittest.TestCase):
    """What the keys really do to a project, without ever starting an agent."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factory-term-act-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / "weld.toml").write_text('[project]\nname = "t"\nbacklog = "BACKLOG.md"\n[commands]\ntest = "true"\n')
        (self.dir / "BACKLOG.md").write_text("# Backlog\n- [x] done\n- [ ] first")       # no newline at the end
        self.actions = tui.Actions(self.dir)

    def test_backlog_gets_the_brief_as_its_last_open_item(self):
        said = self.actions.give_work("  Add   CSV export ", backlog=True)
        self.assertIn("BACKLOG.md", said)
        self.assertEqual((self.dir / "BACKLOG.md").read_text(), "# Backlog\n- [x] done\n- [ ] first\n- [ ] Add CSV export\n")

    def test_an_empty_brief_starts_nothing(self):
        before = (self.dir / "BACKLOG.md").read_text()
        self.assertIn("nothing was started", self.actions.give_work("   ", backlog=True))
        self.assertIn("nothing was started", self.actions.give_work(""))
        self.assertEqual((self.dir / "BACKLOG.md").read_text(), before)
        self.assertFalse((self.dir / ".weld").exists())

    def test_run_now_can_carry_a_delivery_and_resume_runs_detached(self):
        started = []

        class Popen:
            def __init__(self, cmd, **kw):
                started.append((cmd, kw))

        real, tui.subprocess.Popen = tui.subprocess.Popen, Popen
        self.addCleanup(setattr, tui.subprocess, "Popen", real)
        self.actions.give_work("Add CSV export", deliver="pr")
        self.assertEqual(started[0][0][1:], ["-m", "weld", "run", str(self.dir), "-b", "Add CSV export", "--deliver", "pr"])
        said = self.actions.resume("20261229-071334-7b14")
        self.assertEqual(started[1][0][1:], ["-m", "weld", "resume", "20261229-071334-7b14", str(self.dir)])
        self.assertTrue(started[1][1]["start_new_session"])
        self.assertIn("carrying on with run 20261229-071334-7b14", said)

    def test_run_now_starts_factory_run_detached_with_a_log(self):
        started = []

        class Popen:
            def __init__(self, cmd, **kw):
                started.append((cmd, kw))

        real, tui.subprocess.Popen = tui.subprocess.Popen, Popen
        self.addCleanup(setattr, tui.subprocess, "Popen", real)
        said = self.actions.give_work("Add CSV export")
        (cmd, kw), = started
        self.assertEqual(cmd[1:], ["-m", "weld", "run", str(self.dir), "-b", "Add CSV export"])
        self.assertTrue(kw["start_new_session"])                 # it outlives the view
        self.assertEqual(kw["cwd"], self.dir)
        logs = list((self.dir / ".weld" / "view").glob("run-*.log"))
        self.assertEqual(len(logs), 1)
        self.assertIn(str(logs[0].relative_to(self.dir)), said)
        self.assertEqual(self.actions.asked(), [{"task": "Add CSV export", "t": logs[0].stat().st_ctime, "last": "starting"}])
        logs[0].write_text(logs[0].read_text() + "planning\n\n")
        self.assertEqual(self.actions.asked()[0]["last"], "planning")
        self.assertEqual(self.actions.asked(within_s=-1), [])

    def test_delivery_is_read_from_and_written_to_the_config(self):
        self.assertEqual(self.actions.delivery(), "merge")
        self.assertIn("opens a pull request", self.actions.set_delivery("pr"))
        self.assertEqual(self.actions.delivery(), "pr")
        self.assertIn('deliver = "pr"', (self.dir / "weld.toml").read_text())
        self.assertIn("merges work that passes", self.actions.set_delivery("merge"))
        self.assertEqual(self.actions.delivery(), "merge")

    def test_the_model_is_read_from_and_written_to_the_config(self):
        self.assertEqual(self.actions.model(), "")
        self.assertEqual([v for v, _ in self.actions.models()][:3], ["sonnet", "opus", "haiku"])
        self.assertIn("Sonnet", self.actions.set_model("sonnet"))
        self.assertEqual(self.actions.model(), "sonnet")
        self.actions.set_model("opus")
        text = (self.dir / "weld.toml").read_text()
        self.assertEqual((text.count("model ="), 'model = "opus"' in text), (1, True))
        self.actions.set_model("")                              # the default: the line goes
        self.assertEqual((self.actions.model(), "model =" in (self.dir / "weld.toml").read_text()), ("", False))
        self.assertEqual(self.actions.provider_name(), "Claude Code")
        from weld import providers
        from weld.project import _provider
        self.assertEqual(sorted(providers.PROVIDERS), ["claude"])
        for key in providers.PROVIDERS:                         # the config accepts exactly the providers there are
            self.assertEqual(_provider(self.dir, key), key)
        with self.assertRaisesRegex(ValueError, "Codex is planned, not built yet"):
            providers.get("codex")
        with self.assertRaisesRegex(ValueError, "provider must be one of claude"):
            _provider(self.dir, "codex")

    def test_run_now_can_carry_a_model(self):
        started = []

        class Popen:
            def __init__(self, cmd, **kw):
                started.append(cmd)

        real, tui.subprocess.Popen = tui.subprocess.Popen, Popen
        self.addCleanup(setattr, tui.subprocess, "Popen", real)
        self.actions.give_work("Add CSV export", model="opus")
        self.assertEqual(started[0][-2:], ["--model", "opus"])

    def test_the_test_command_is_written_and_really_run(self):
        self.assertEqual(self.actions.test_command(), "true")
        self.assertEqual(self.actions.check_tests(), (True, "passes"))
        self.actions.set_test('sh -c "echo one failure; exit 3"')
        text = (self.dir / "weld.toml").read_text()
        self.assertEqual(text.count("test ="), 1)
        self.assertEqual(self.actions.test_command(), 'sh -c "echo one failure; exit 3"')
        self.assertEqual(self.actions.check_tests(), (False, "exits 3: one failure"))
        with self.assertRaises(ValueError):
            self.actions.set_test("   ")

    def test_a_project_without_a_backlog_says_so(self):
        (self.dir / "weld.toml").write_text('[project]\nname = "t"\n[commands]\ntest = "true"\n')
        self.assertIn("no backlog file", self.actions.give_work("x", backlog=True))


class Lanes(unittest.TestCase):
    def test_one_three_and_four_lanes_each_draw_every_lane(self):
        for n in (1, 2, 3, 4):
            rows = term.diagram(lane_line(n, busy=n), 120, term.Pen(False), max_lanes=4)
            text = "\n".join(rows)
            for i in range(1, n + 1):
                self.assertIn(f"Build {i}", text, n)
                self.assertIn(f"f{i} feature {i}", text, n)
            self.assertNotIn("not shown", text)

    def test_more_lanes_than_fit_keeps_the_busy_ones_and_says_how_many_are_hidden(self):
        line = lane_line(8, busy=0)
        line["tokens"] = [{"feature": "f7", "title": "late", "state": "active", "at": "build-6"}]
        line["stations"][4 + 12]["state"] = "active"
        text = "\n".join(term.diagram(line, 120, term.Pen(False), max_lanes=2))
        self.assertIn("Build 7", text)
        self.assertIn("f7 late", text)
        self.assertIn("and 6 more lanes not shown", text)

    def test_a_line_without_lanes_is_one_row_of_stations(self):
        line = {"stations": [{"id": k, "kind": k, "lane": None, "label": k.capitalize(), "state": "idle"} for k in ("backlog", "plan", "main")],
                "tokens": []}
        rows = term.diagram(line, 80, term.Pen(False))
        self.assertEqual(len(rows), 3)
        self.assertIn("Backlog", rows[0])

    def test_an_empty_snapshot_still_draws(self):
        lines = tui.View("new", Fake(), term.Pen(False)).render({}, 100, 30)
        self.assertEqual(len(lines), 30)
        text = "\n".join(lines)
        self.assertIn("No runs yet", text)
        self.assertIn("Nothing is running in this repo.", text)     # a first screen that says what to press
        self.assertIn("gives it work, in your own words", text)


class Small(unittest.TestCase):
    def test_ago(self):
        self.assertEqual([term.ago(x) for x in (0, 59, 60, 3599, 3720, 90000)], ["0s", "59s", "1m", "59m", "1h02m", "1d"])

    def test_clip(self):
        self.assertEqual(term.clip("abcdef", 4), "abc…")
        self.assertEqual(term.clip("abc", 4), "abc")
        self.assertEqual(term.clip("a\n b", 9), "a b")


if __name__ == "__main__":
    unittest.main()


class Live(unittest.TestCase):
    """The live loop in a real pseudo-terminal: it draws, answers keys and gives the terminal back."""

    def test_pages_task_entry_and_quit(self):
        try:
            import pty
            import select
        except ImportError:
            self.skipTest("no pty on this platform")
        d = Path(tempfile.mkdtemp(prefix="factory-term-live-"))
        self.addCleanup(shutil.rmtree, d, True)
        screenshot.make_fixture(d)
        env = dict(os.environ, PYTHONPATH=str(ROOT), TERM="xterm-256color", COLUMNS="100", LINES="44", WELD_HOME=str(d / "home"))
        env.pop("NO_COLOR", None)
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(ROOT)
            os.execve(sys.executable, [sys.executable, "-m", "weld", "view", str(d)], env)
        seen = b""

        def read_until(marker: bytes, seconds: float = 20.0) -> bool:
            nonlocal seen
            import time as _t
            end = _t.monotonic() + seconds
            while _t.monotonic() < end:
                ready, _, _ = select.select([fd], [], [], 0.2)
                if ready:
                    try:
                        chunk = os.read(fd, 65536)
                    except OSError:
                        return marker in seen
                    if not chunk:
                        return marker in seen
                    seen += chunk
                if marker in seen:
                    return True
            return False

        def press(keys: bytes, marker: bytes) -> None:
            nonlocal seen
            seen = b""
            os.write(fd, keys)
            self.assertTrue(read_until(marker), (keys, marker))

        try:
            self.assertTrue(read_until(b"Needs a look"), seen[-400:])
            self.assertIn(b"\x1b[?1049h", seen)                 # the alternate screen, so the scrollback is left alone
            self.assertIn(b"\x1b[?1000h", seen)                 # the terminal is asked to report clicks
            press(b"2", b"Everything on the line")
            press(b"3", b"1 of ")
            press(b"1", b"The line")
            press(b"\x1b[<0;17;5M", b"Everything on the line")   # a click on the Work page (no sidebar at 100 columns)
            press(b"\x1b[<0;30;8M", b"add to the backlog")       # a click on the task box opens the form
            press(b"hello there", b"hello there")
            press(b"\x1b", b"nothing was started")
            self.assertFalse((d / ".weld" / "view").exists())
            self.assertIn(str(d.resolve()), (d / "home" / "projects.json").read_text())     # the repo is remembered
            press(b"\x1b", b"Your repos")                        # escape: back to Home
            press(b"?", b"Weld in one minute")
            press(b"\x1b", b"Your repos")
            press(b"q", b"\x1b[?1049l")                         # and it is given back on the way out
            self.assertIn(b"\x1b[?25h", seen)
            _, status = os.waitpid(pid, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        finally:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
            os.close(fd)
