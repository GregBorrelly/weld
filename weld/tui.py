"""The factory in a terminal: watch it work, give it work, start and stop the loop.

`weld` alone opens it: on the repo you are in, or on Home. A brand bar with what is at work and what
needs a look; a sidebar with the project, the plan's usage, today's figures, what is next and the keys; and four
pages: Overview (figures, the factory line, what needs a look, who is at work, the feed, what shipped), Work
(every item on the line as a table), Runs (choose one, Enter reads its report) and Memory.

It reads `watch.snapshot`, the function the web page's JSON comes from, so the two views cannot disagree.
Looking changes nothing. These act, and each says what it will do first: `n` gives work (a form with the task,
the repo it is for, and whether to run it now or add it to the backlog), `r` opens another repo, `s` starts the
loop, `x` stops it after the round, `p` pauses the run. The mouse works: click a page, a repo, a key in the
sidebar, a run or a form field, and scroll with the wheel. Repos opened before are remembered in
`~/.weld/projects.json` (or under WELD_HOME).

`View` holds what is on screen and what a key does, and draws to a list of lines; it touches no terminal and
takes its actions as an object, so tests drive it with keys and a stand-in. `run` owns the terminal: alternate
screen, a redraw twice a second, a fresh snapshot every two seconds. Without a terminal, or with `--once`, one
frame is printed. Standard library only; works over SSH.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from .project import is_set_up
from .state import state_dir
from .term import ANSI, MIN_WIDTH, POLL_S, TICK_S, Pen, _clock, _num, _plain_ok, ago, clip, diagram, vis_len

TABS = ("overview", "work", "runs", "memory", "activity")
SIDEBAR_W = 30
SIDEBAR_FROM = 112            # narrower screens get no sidebar
BADGE_STATE = {"merged": "passed", "pr-opened": "passed", "failed": "failed", "paused": "warn", "building": "active", "planning": "active",
               "stopped": "idle"}
FIELDS = ("task", "repo", "where", "deliver", "model")
MOUSE = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
MOUSE_ON, MOUSE_OFF = "\x1b[?1000h\x1b[?1006h", "\x1b[?1006l\x1b[?1000l"
HOME_POLL_S = 5.0             # the home screen reads every repo this often
BRAND = "weld"
HELP = """# Weld in one minute

You say what you want. Agents plan it, build it, judge it against your tests and merge what passes.
Nobody approves a diff. You come back to results, and to anything that needs a look.

# Home

Every repo Weld works on, and repos found nearby that are not set up yet.
  enter or click     open a repo; one that is not set up is set up first, after a yes
  n                  give work: the task, the repo it is for, run it now or add it to the backlog
  r                  open any folder by typing its path

# Inside a repo

  Overview           figures, the line (plan, review, build, judge, merge), who is at work, what shipped
  Work               every item on the line as a table
  Runs               every run; enter or click reads its report
  Memory             what Weld remembers of the runs that ended
  Activity           everything the agents and Weld did in the newest run, in full, as it happens
  tab, 1-5, click    change page; on Work, enter or a click opens an item in full
  left arrow         move into the sidebar: up and down choose a button, enter presses it, right comes back
  d                  what happens to work that passes: merged by Weld, or opened as a pull request for you
                     (the Give work form has the same choice for one task)
  m                  the next model for this repo's agents (the sidebar lists them; the form has it for one task)
  t                  the command that runs this repo's tests: change it, and check that it passes
  u                  carry on a run that paused or is waiting
  g                  open the newest pull request in your browser
  s                  start the loop: it works through the backlog, round after round
  x                  stop the loop after the round it is on
  p                  pause the run at its next safe point
  o                  the web dashboard, with screenshots
  esc or h           back to Home

# Everywhere

  arrows, j k, wheel move        space   read on        ?   this page        q   quit
  The mouse works on anything that looks like a button. Hold Option (macOS) or Shift to select text.

# What costs something

Giving work and starting the loop run agents on your Claude plan. Both ask first or need Enter.
Looking, opening repos and reading reports cost nothing.
"""
KEYS = (("h", "home"), ("n", "give work"), ("r", "open a repo"), ("t", "the test command"), ("u", "carry on a paused run"), ("s", "start the loop"), ("x", "stop after the round"), ("p", "pause the run"),
        ("o", "web dashboard"), ("?", "help"), ("q", "quit"))


def pad(text: str, width: int) -> str:
    return text + " " * max(0, width - vis_len(text))


def fit(text: str, width: int, pen: Pen) -> str:
    """`text` at exactly `width` columns; styled text that is too long loses its style, never its width."""
    if vis_len(text) <= width:
        return pad(text, width)
    return pad(clip(ANSI.sub("", text), width, pen.g["ell"]), width)


def sides(left: str, right: str, width: int, pen: Pen) -> str:
    gap = width - vis_len(left) - vis_len(right)
    return left + " " * gap + right if gap >= 1 else fit(left, width, pen)


def box(title: str, lines: list[str], width: int, pen: Pen, style: str = "dim", tag: str = "") -> list[str]:
    """A rounded card with its title in the top border."""
    g, inner = pen.g, max(1, width - 4)
    title = clip(title, max(0, width - 8 - len(tag)), g["ell"])
    head = f"{g['h']} {title} " if title else ""
    tail = f" {tag} {g['h']}" if tag else ""
    fill = max(0, width - 2 - len(head) - len(tail))
    top = pen.c(g["tl"] + head[:2], style) + pen.c(head[2:-1], "bold" if style == "dim" else style) + pen.c(head[-1:] + g["h"] * fill, style) if head \
        else pen.c(g["tl"] + g["h"] * fill, style)
    top += (pen.c(" " + tag + " ", style) + pen.c(g["h"], style) if tag else "") + pen.c(g["tr"], style)
    side = pen.c(g["v"], style)
    return [top] + [f"{side} {fit(line, inner, pen)} {side}" for line in lines] + [pen.c(g["bl"] + g["h"] * (width - 2) + g["br"], style)]


def hjoin(blocks: list[list[str]], widths: list[int], gap: int = 1) -> list[str]:
    rows = max((len(b) for b in blocks), default=0)
    return [(" " * gap).join(pad(b[i], w) if i < len(b) else " " * w for b, w in zip(blocks, widths)) for i in range(rows)]


def meter(fraction: float, width: int, pen: Pen, style: str = "active") -> str:
    """A usage bar: filled part bright, the rest a faint rail."""
    n = max(0, min(width, round(max(0.0, min(1.0, fraction)) * width)))
    return pen.c(pen.g["bar"] * n, style) + pen.c(pen.g["rail"] * (width - n), "dim")


def registry_path() -> Path:
    """Where the list of repos this person has opened is kept: WELD_HOME, else ~/.weld."""
    return Path(os.environ.get("WELD_HOME") or Path.home() / ".weld") / "projects.json"


def known_projects() -> list[Path]:
    """The repos opened before that still exist, most recent first."""
    items = []
    for path in (registry_path(), Path.home() / ".factory" / "projects.json"):     # the second: the list from before the rename
        if path != registry_path() and os.environ.get("WELD_HOME"):
            continue
        try:
            got = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        items += got if isinstance(got, list) else []
    out = []
    for item in items:
        path = Path(str(item))
        if path.is_dir() and path not in out:
            out.append(path)
    return out


def remember_project(root: Path) -> None:
    """Put a repo at the front of the list. Failing to write the list never stops the view."""
    root = Path(root).resolve()
    paths = [root] + [p for p in known_projects() if p != root]
    try:
        registry_path().parent.mkdir(parents=True, exist_ok=True)
        registry_path().write_text(json.dumps([str(p) for p in paths[:20]], indent=1) + "\n")
    except OSError:
        pass


def short_path(path, width: int | None = None) -> str:
    """A path with the home folder as ~; with `width`, cut from the left so the folder's own name stays in sight."""
    text, home = str(path), str(Path.home())
    text = "~" + text[len(home):] if text == home or text.startswith(home + os.sep) else text
    if width is not None and len(text) > width:
        text = "…" + text[-max(1, width - 1):]
    return text


def detect_test(root: Path) -> tuple[str, str] | None:
    """The command that runs a repo's tests and what gave it away, or None. Reads a few files, runs nothing."""
    root = Path(root)

    def text(name: str) -> str:
        try:
            return (root / name).read_text(errors="ignore")
        except OSError:
            return ""

    for name in ("README.md", "README.rst", "README.txt", "CONTRIBUTING.md"):      # what the project's own words say wins
        said = re.search(r"^[ \t$>]*((?:[\w./-]*python[\w.]*|uv run|poetry run|pipenv run)\s+(?:-m\s+)?(?:pytest|unittest)\b[^#\n`]*|pytest\b[^#\n`]*|"
                         r"(?:npm|pnpm|yarn)\s+(?:run\s+)?test\b[^#\n`]*|cargo test\b[^#\n`]*|go test\b[^#\n`]*|make test\b)",
                         text(name), re.M)
        if said and "=" not in said.group(1).split()[0]:
            return " ".join(said.group(1).split()), f"{name} says so"
    if (root / "package.json").is_file():
        try:
            scripts = json.loads(text("package.json")).get("scripts") or {}
        except ValueError:
            scripts = {}
        if isinstance(scripts, dict) and scripts.get("test") and "no test specified" not in str(scripts["test"]):
            runner = "pnpm test" if (root / "pnpm-lock.yaml").is_file() else "yarn test" if (root / "yarn.lock").is_file() else "npm test"
            return runner, "package.json has a test script"
    if (root / "Cargo.toml").is_file():
        return "cargo test", "Cargo.toml"
    if (root / "go.mod").is_file():
        return "go test ./...", "go.mod"
    tests = next((d for d in ("tests", "test") if (root / d).is_dir()), None)
    if tests or any((root / n).is_file() for n in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")):
        if "pytest" in text("pyproject.toml") + text("requirements.txt") + text("setup.cfg") or (root / "pytest.ini").is_file() or (root / "conftest.py").is_file():
            return "python3 -m pytest -q", "pytest is set up"
        if tests and any((root / tests).glob("test*.py")):
            return f"python3 -m unittest discover -s {tests} -q", f"the {tests}/ folder"
    if re.search(r"^test:", text("Makefile"), re.M):
        return "make test", "the Makefile has a test target"
    return None


def nearby_repos(cwd: Path, known: list[Path], limit: int = 8) -> list[Path]:
    """Git repositories in or just under `cwd` that are not in `known`: what a person most likely means to open."""
    cwd = Path(cwd).resolve()
    found, looked = [], 0
    try:
        children = sorted(d for d in cwd.iterdir() if d.is_dir() and not d.name.startswith("."))
    except OSError:
        children = []
    candidates = [cwd] + children
    for child in children[:40]:
        if (child / ".git").exists():
            continue
        try:
            candidates += sorted(d for d in child.iterdir() if d.is_dir() and not d.name.startswith(".") and d.name != "node_modules")[:30]
        except OSError:
            pass
    for d in candidates:
        looked += 1
        if looked > 400 or len(found) >= limit:
            break
        if d not in known and d not in found and ((d / ".git").exists() or is_set_up(d)):
            found.append(d)
    return found


def repo_summary(root: Path) -> dict:
    """One repo as the home screen shows it. Never raises: a repo that cannot be read says so."""
    root = Path(root)
    out = {"path": root, "name": root.name, "configured": is_set_up(root)}
    if not out["configured"]:
        out["test"] = detect_test(root)
        return out
    try:
        from . import watch
        snap = watch.snapshot(root)
    except Exception as e:
        out["error"] = str(e)
        return out
    line, shipped = snap.get("line") or {}, snap.get("shipped") or []
    out.update(status=str((snap.get("status") or {}).get("text") or ""),
               at_work=int(_num((line.get("counts") or {}).get("active")) or 0),
               look=len(snap.get("attention") or []), runs=len(snap.get("runs") or []),
               loop=bool((snap.get("loop") or {}).get("running")),
               shipped=({"title": shipped[0].get("title"), "t": shipped[0].get("merged_t")} if shipped and isinstance(shipped[0], dict) else None))
    return out


class Notice(Exception):
    """Something an action has to tell the person that is not a crash: shown as it is, in the warning colour."""


class Actions:
    """What the keys do to a project. Each returns one line to show the person."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def _env(self) -> dict:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _cli(self, command: str, *extra: str) -> str:
        r = subprocess.run([sys.executable, "-m", "weld", command, str(self.root), *extra], capture_output=True, text=True,
                           timeout=120, env=self._env(), stdin=subprocess.DEVNULL)
        out = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        return out[0] if out else f"weld {command}: done"

    def models(self) -> list[tuple[str, str]]:
        """(what is passed, what a person reads) for each model the repo's provider offers."""
        from . import providers
        from .project import Project
        try:
            return list(providers.get(Project.load(self.root).provider).models)
        except Exception:
            return list(providers.get(None).models)

    def model(self) -> str:
        from .project import Project
        try:
            return Project.load(self.root).model or ""
        except Exception:
            return ""

    def provider_name(self) -> str:
        from . import providers
        from .project import Project
        try:
            return providers.get(Project.load(self.root).provider).name
        except Exception:
            return providers.get(None).name

    def set_model(self, model: str) -> str:
        from . import providers
        from .project import set_model
        path = set_model(self.root, model)
        return f"{self.root.name} now uses {providers.model_label(None, model)} for its agents ({path.name} changed)"

    def give_work(self, brief: str, backlog: bool = False, deliver: str | None = None, model: str | None = None) -> str:
        brief = " ".join(brief.split())
        if not brief:
            return "nothing was typed, so nothing was started"
        if backlog:
            from .project import Project
            path = Project.load(self.root).backlog
            if path is None:
                return "this project has no backlog file: set [project] backlog in weld.toml, or run it now instead"
            text = path.read_text() if path.exists() else "# Backlog\n\n"
            path.write_text(text + ("" if text.endswith("\n") else "\n") + f"- [ ] {brief}\n")
            return f"added to {path.name}: the loop takes it in its turn"
        logs = state_dir(self.root) / "view"
        logs.mkdir(parents=True, exist_ok=True)
        log = logs / f"run-{time.strftime('%Y%m%d-%H%M%S')}.log"
        with open(log, "w") as out:
            out.write(f"task: {brief}\n")
            out.flush()
            subprocess.Popen([sys.executable, "-m", "weld", "run", str(self.root), "-b", brief]
                             + (["--deliver", deliver] if deliver else []) + (["--model", model] if model else []), stdout=out,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
                             env=self._env(), cwd=self.root)
        return f"started; it appears on the line in a moment (log: {log.relative_to(self.root)})"

    def delivery(self) -> str:
        """"merge" or "pr": what this repo does with work that passed."""
        from .project import Project
        try:
            return Project.load(self.root).deliver
        except Exception:
            return "merge"

    def set_delivery(self, mode: str) -> str:
        from .project import set_deliver
        path = set_deliver(self.root, mode)
        if mode == "pr":
            return f"{self.root.name} now opens a pull request for work that passes, and leaves your branch alone ({path.name} changed)"
        return f"{self.root.name} now merges work that passes into your branch ({path.name} changed)"

    def resume(self, run_id: str) -> str:
        """Carry on a run that paused or is waiting, in the background, with its output in the view's log folder."""
        logs = state_dir(self.root) / "view"
        logs.mkdir(parents=True, exist_ok=True)
        log = logs / f"resume-{time.strftime('%Y%m%d-%H%M%S')}.log"
        with open(log, "w") as out:
            subprocess.Popen([sys.executable, "-m", "weld", "resume", run_id, str(self.root)], stdout=out,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
                             env=self._env(), cwd=self.root)
        return f"carrying on with run {run_id} (log: {log.relative_to(self.root)})"

    def activity(self, run_id: str | None = None, feature: str | None = None) -> list[dict]:
        """What happened in a run, oldest first, in full: each agent step, each thing Weld did, each result.
        Without `run_id` the newest run; with `feature`, only what concerned that feature."""
        runs = state_dir(self.root) / "runs"
        try:
            if run_id is None:
                ids = sorted(d.name for d in runs.iterdir() if (d / "events.jsonl").is_file())
                run_id = ids[-1] if ids else None
            if not run_id:
                return []
            path = runs / run_id / "events.jsonl"
            size = path.stat().st_size
        except OSError:
            return []
        cached = getattr(self, "_activity", None)
        if not cached or cached[0] != (run_id, size):
            events = []
            for line in path.read_text(errors="ignore").splitlines():
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
            self._activity = ((run_id, size), events)
        out = []
        for e in self._activity[1]:
            name, who = str(e.get("event")), str(e.get("role") or "weld")
            if name == "agent.activity":
                text = str(e.get("what") or "")
            elif name == "agent.start":
                text = "started"
            elif name == "agent.done":
                text = ("finished" if e.get("ok") else "stopped: " + str(e.get("error") or "no reason given")) + f" ({e.get('turns', 0)} turns)"
            elif name == "agent.denied":
                text = f"was refused: {e.get('tool', '')} {e.get('target', '')}".rstrip()
            elif name == "step.start":
                who, text = "weld", str(e.get("name") or "") + (f": {e['cmd']}" if e.get("cmd") else "")
            elif name == "step.done":
                who, text = "weld", f"{e.get('name', '')}: {e.get('outcome', '')}" + (f", exit {e['code']}" if e.get("code") not in (None, 0) else "")
            elif name in ("run.created", "feature.passed", "feature.failed", "run.merged", "run.pr_opened", "run.stopped", "run.paused",
                          "baseline.failed", "spec.reviewed", "agent.retry", "merge.conflict"):
                extra = e.get("url") or e.get("why") or e.get("sha") or ""
                who, text = "weld", name.replace(".", " ").replace("_", " ") + (f": {extra}" if extra else "")
            else:
                continue
            if feature and e.get("feature") != feature:
                continue
            out.append({"t": e.get("t"), "who": who, "feature": str(e.get("feature") or ""), "text": text, "run": run_id})
        return out

    def open_url(self, url: str) -> str:
        import webbrowser
        webbrowser.open(url)
        return f"opened {url}"

    def sign_in_saved(self) -> bool:
        """True when a sign-in for unattended work is in this shell or was saved with `weld token`."""
        from .worker import ENV_KEYS, saved_env
        return bool(saved_env()) or any(os.environ.get(k) for k in ENV_KEYS)

    def test_command(self) -> str:
        from .project import Project
        try:
            return Project.load(self.root).test
        except Exception:
            return ""

    def set_test(self, command: str) -> str:
        from .project import set_test
        path = set_test(self.root, command)
        return f"the test command is saved in {path.name}"

    def check_tests(self, timeout: int = 300) -> tuple[bool, str]:
        """Run the repo's test command where the person's work is: (passes, one line about how it ended)."""
        command = self.test_command()
        if not command:
            return False, "no test command is set"
        try:
            r = subprocess.run(command, shell=True, cwd=self.root, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return False, f"it did not finish in {timeout} seconds"
        last = next((l.strip() for l in reversed((r.stdout + r.stderr).splitlines()) if l.strip()), "no output")
        return r.returncode == 0, ("passes" if r.returncode == 0 else f"exits {r.returncode}: {last[:160]}")

    def has_config(self) -> bool:
        return is_set_up(self.root)

    def init(self, test: str | None = None) -> str:
        return self._cli("init", *(["--test", test] if test else []))

    def asked(self, within_s: float = 1200.0) -> list[dict]:
        """Tasks given from this view lately, newest first, each with the last thing its run printed."""
        out = []
        for log in sorted((state_dir(self.root) / "view").glob("run-*.log"), reverse=True)[:5]:
            try:
                started = log.stat().st_ctime
                lines = [l.strip() for l in log.read_text(errors="ignore").splitlines() if l.strip()]
            except OSError:
                continue
            if time.time() - started > within_s or not lines or not lines[0].startswith("task: "):
                continue
            out.append({"task": lines[0][6:], "t": started, "last": lines[-1] if len(lines) > 1 else "starting"})
        return out

    def start(self) -> str:
        return self._cli("start")

    def stop(self) -> str:
        return self._cli("stop")

    def pause(self) -> str:
        return self._cli("pause")

    def report(self, run_id: str) -> str:
        from .report import report
        from .state import Store
        store = Store(self.root, create=False)
        return report(store, store.load(run_id))

    def web(self) -> str:
        import threading
        import webbrowser
        from . import watch
        if getattr(self, "_server", None) is None:
            self._server = watch.make_server(self.root, 0)
            threading.Thread(target=self._server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self._server.server_address[1]}/"
        webbrowser.open(url)
        return f"the web dashboard is at {url} while this view is open"

    def close(self) -> None:
        server = getattr(self, "_server", None)
        if server is not None:
            server.shutdown()
            server.server_close()


class View:
    """What is on screen and what each key does."""

    def __init__(self, project: str, actions, pen: Pen | None = None, tab: str = "overview", root=None,
                 projects=None, open_project=None, screen: str | None = None):
        self.project, self.actions, self.pen = project, actions, pen or Pen(color=False)
        self.root = Path(root).resolve() if root else None
        self.projects = [Path(p).resolve() for p in (projects or ([root] if root else []))]
        self.open_project = open_project          # path -> the actions for that repo
        self.tab = tab if tab in TABS else TABS[0]
        self.scroll = self.cursor = 0
        self.mode = "browse"                 # browse, form, confirm or detail
        self.fields = {"task": "", "repo": short_path(self.root) if self.root else "", "where": "now", "deliver": "merge", "model": "", "test": ""}
        self.focus, self.form_kind = 0, "work"
        self.confirm: tuple[str, object] | None = None
        self.detail: tuple[str, list[str]] | None = None
        self.message, self.message_style = "", "active"
        self.snap: dict = {}
        self.memory: list[dict] = []
        self._span = (0, 0, 0)
        self.hits: list[tuple[int, int, int, tuple]] = []      # (x0, y, x1, action): what a click there does
        self._side: list[tuple[int, tuple]] = []
        self._body: list[tuple[int, tuple]] = []
        self._form: list[tuple[int, tuple]] = []
        self.quit = False
        self.side_focus: int | None = None   # which sidebar button the keyboard is on; None when it is on the page
        self._side_last: list[tuple[int, tuple]] = []
        self.screen = screen or ("repo" if self.root is not None or actions is not None else "home")
        self.home: list[dict] = []           # a summary per repo, filled in by whoever owns the terminal
        self.home_cursor = 0
        self.nearby: list[Path] = []

    # ---- keys -------------------------------------------------------------------------------------------------

    def _say(self, fn) -> None:
        try:
            self.message, self.message_style = str(fn()), "active"
        except Notice as e:
            self.message, self.message_style = str(e), "failed"
        except Exception as e:           # an action that fails is reported, and the view lives on
            self.message, self.message_style = f"that did not work: {e}", "failed"

    def _rows(self) -> list[dict]:
        if self.tab == "work":
            return [r for r in (self.snap.get("line") or {}).get("table_rows") or [] if isinstance(r, dict)]
        if self.tab == "runs":
            return [r for r in self.snap.get("runs") or [] if isinstance(r, dict)]
        if self.tab == "memory":
            return [e for e in self.memory or [] if isinstance(e, dict)]
        return []

    def key(self, key: str) -> bool:
        """Apply one key, one pasted chunk or one mouse report. True means quit."""
        if key.startswith("\x1b[<"):
            for b, x, y, kind in MOUSE.findall(key):
                if kind == "M":
                    self._mouse(int(b), int(x) - 1, int(y) - 1)
            return self.quit
        if self.mode == "form":
            self._form_key(key)
            return False
        if self.mode == "confirm":
            question, fn = self.confirm or ("", None)
            self.mode, self.confirm = "browse", None
            if key.lower() == "y" and fn:
                self._say(fn)
            else:
                self.message, self.message_style = "left as it was", "active"
            return False
        self.message = ""
        if key in ("q", "Q", "\x03", "\x04"):
            return True
        if self.mode == "detail":
            if key in ("\x1b", "\x7f", "h", "\x1b[D", "?"):
                self.mode, self.detail, self.scroll = "browse", None, 0
            elif key in ("j", "\x1b[B"):
                self.scroll += 1
            elif key in ("k", "\x1b[A"):
                self.scroll = max(0, self.scroll - 1)
            elif key == " ":
                self.scroll += 10
            return False
        if self.side_focus is not None and self.screen == "repo":       # the keyboard is in the sidebar
            n = len(self._side_last)
            if key in ("\x1b[C", "\x1b", "\t") or not n:
                self.side_focus = None
            elif key in ("j", "\x1b[B"):
                self.side_focus = (self.side_focus + 1) % n
            elif key in ("k", "\x1b[A"):
                self.side_focus = (self.side_focus - 1) % n
            elif key in ("\r", "\n", " "):
                action = self._side_last[min(self.side_focus, n - 1)][1]
                self._click(action)
                if self.mode != "browse" or self.screen != "repo":
                    self.side_focus = None
                return self.quit
            else:
                self.side_focus = None
                return self.key(key)
            return False
        if key == "\x1b[D" and self.screen == "repo" and self._side_last:     # left: into the sidebar
            self.side_focus = 0
            return False
        if key == "?":
            self.mode, self.detail, self.scroll = "detail", ("Help", HELP.splitlines()), 0
        elif key in ("j", "\x1b[B"):
            self._move(1)
        elif key in ("k", "\x1b[A"):
            self._move(-1)
        elif key == " ":
            self._move(8)
        elif key == "n":
            self._open_form("work")
        elif key == "r":
            self._open_form("open")
        elif self.screen == "home":
            if key in ("\r", "\n"):
                self._home_open()
            elif key in ("s", "x", "p", "o", "g", "\t", "1", "2", "3", "4", "5"):
                self.message, self.message_style = "open a repo first: that key acts on one repo", "active"
        elif key in ("\x1b", "h"):
            self._go_home()
        elif key in ("\t", "\x1b[C"):
            self._go(TABS[(TABS.index(self.tab) + 1) % len(TABS)])
        elif key == "\x1b[Z":
            self._go(TABS[(TABS.index(self.tab) - 1) % len(TABS)])
        elif key in ("1", "2", "3", "4", "5"):
            self._go(TABS[int(key) - 1])
        elif key in ("\r", "\n"):
            self._open()
        elif key == "s":
            self._ask("Start the loop? It works through the backlog round after round and uses your plan.", self.actions.start)
        elif key == "x":
            self._ask("Stop the loop after the round it is on?", self.actions.stop)
        elif key == "p":
            self._ask("Pause the run at its next safe point?", self.actions.pause)
        elif key == "o":
            self._say(self.actions.web)
        elif key == "d":                   # one line in the config, easily switched back: no question asked
            to = "merge" if self._delivery() == "pr" else "pr"
            self._say(lambda: self.actions.set_delivery(to))
            self.snap = dict(self.snap, deliver=to) if self.message_style == "active" else self.snap
        elif key == "t":
            self._open_test_form()
        elif key == "g":
            pr = self._pull_requests()
            if pr:
                self._say(lambda: self.actions.open_url(str(pr[0].get("note"))))
            else:
                self.message, self.message_style = "no pull request is open from this repo's runs", "active"
        elif key == "m":                   # the next model in the list, saved at once
            to = self._next_model(self._model())
            if self._models():
                self._say(lambda: self.actions.set_model(to))
                self.snap = dict(self.snap, model=to) if self.message_style == "active" else self.snap
        elif key == "u":
            run = self._resumable()
            if run is None:
                self.message, self.message_style = "nothing is paused or waiting in this repo", "active"
            else:
                self._say(lambda: self.actions.resume(str(run.get("id"))))
        return False

    def _delivery(self) -> str:
        """"merge" or "pr" for the repo on screen: what its snapshot says, else what its config says."""
        if self.snap.get("deliver") in ("merge", "pr"):
            return self.snap["deliver"]
        try:
            return self.actions.delivery() if hasattr(self.actions, "delivery") else "merge"
        except Exception:
            return "merge"

    def _field_count(self) -> int:
        return len(FIELDS) if self._models() else len(FIELDS) - 1      # no Model row when the provider lists none

    def _models(self) -> list[tuple[str, str]]:
        try:
            return list(self.actions.models()) if hasattr(self.actions, "models") else []
        except Exception:
            return []

    def _model_of_actions(self) -> str:
        try:
            return str(self.actions.model()) if hasattr(self.actions, "model") else ""
        except Exception:
            return ""

    def _model(self) -> str:
        """The model the repo on screen uses: what its snapshot says, else what its config says."""
        return str(self.snap["model"]) if isinstance(self.snap.get("model"), str) else self._model_of_actions()

    def _next_model(self, current: str, step: int = 1) -> str:
        values = [v for v, _ in self._models()]
        if not values:
            return current
        return values[(values.index(current) + step) % len(values)] if current in values else values[0]

    def _delivery_of_actions(self) -> str:
        try:
            return self.actions.delivery() if hasattr(self.actions, "delivery") else "merge"
        except Exception:
            return "merge"

    def _pull_requests(self) -> list[dict]:
        """Runs that ended as an open pull request, newest first."""
        return [r for r in self.snap.get("runs") or [] if isinstance(r, dict) and r.get("phase") == "pr-opened"
                and str(r.get("note") or "").startswith("http")]

    def _resumable(self) -> dict | None:
        """The newest run that stopped part-way and can be carried on: paused, or waiting at a gate or a delivery."""
        for r in self.snap.get("runs") or []:
            if isinstance(r, dict) and r.get("phase") in ("planning", "awaiting-spec", "building", "awaiting-merge") and not r.get("in_progress"):
                return r
            if isinstance(r, dict) and r.get("phase") in ("planning", "building") and str(r.get("note") or "").startswith("paused"):
                return r
        return None

    def _signed_out(self) -> bool:
        """True when the newest run stopped because Claude is not signed in."""
        for r in (self.snap.get("runs") or [])[:1]:
            note = str(r.get("note") or "").lower() if isinstance(r, dict) else ""
            return "not signed in" in note or "failed to authenticate" in note
        return False

    def _go_home(self) -> None:
        self.screen, self.mode, self.detail, self.scroll = "home", "browse", None, 0
        paths = [r.get("path") for r in self._home_rows()]
        if self.root in paths:
            self.home_cursor = paths.index(self.root)

    def _home_rows(self) -> list[dict]:
        """What can be chosen on the home screen: every repo, then the row that opens another."""
        return [r for r in self.home if isinstance(r, dict) and r.get("path")] + [{"open": True}]

    def _home_row(self) -> dict:
        rows = self._home_rows()
        return rows[max(0, min(len(rows) - 1, self.home_cursor))]

    def _home_open(self) -> None:
        row = self._home_row()
        if row.get("open"):
            self._open_form("open")
        elif row.get("configured"):
            self._say(lambda: self._switch(row["path"]))
        else:
            self._setup(Path(row["path"]))

    def _setup(self, repo: Path, task: str = "", backlog: bool = False) -> None:
        """Ask before writing a config into a folder that has none; with a test command found, the task can follow."""
        repo = Path(repo).resolve()
        found = detect_test(repo)

        def go():
            self._switch(repo)
            self.actions.init(found[0] if found else None)
            if found and hasattr(self.actions, "check_tests"):
                ok, how = self.actions.check_tests()
                if not ok:                 # a guess that does not run is worse than no guess: say so, and take the right one now
                    self._open_test_form()
                    raise Notice(f"{repo.name} is set up, but `{found[0]}` does not pass here ({how}). Type the command that "
                                       f"runs its tests below" + (" (your task is kept)." if task else "."))
            if found and task:
                self.fields["task"] = ""
                return f"{repo.name} is set up. " + str(self.actions.give_work(task, backlog))
            if found:
                return f"{repo.name} is set up; its tests run with `{found[0]}`. Press n to give it work."
            return (f"{repo.name} is set up, but no test command was found: put one in weld.toml, then press n"
                    + (" (your task is kept)" if task else ""))
        question = (f"Set up {repo.name}? This writes weld.toml and a scenarios folder there, and nothing else. "
                    + (f"Tests: {found[0]} ({found[1]})." if found else "No test command was found, so you add one before anything is built.")
                    + (" Then your task starts." if found and task else ""))
        self.mode, self.confirm = "confirm", (question, go)

    def _open_form(self, kind: str) -> None:
        """The form that takes a task and the repo it is for; `open` starts on the repo and needs no task."""
        self.mode, self.form_kind, self.focus = "form", kind, 0 if kind == "work" else 1
        chosen = self._home_row().get("path") if self.screen == "home" else self.root
        self.fields["repo"] = short_path(chosen) if chosen else ""
        self.fields["deliver"] = self._delivery() if self.screen == "repo" else "merge"
        self.fields["model"] = self._model() if self.screen == "repo" else (self._models()[0][0] if self._models() else "")
        if kind == "open":
            self.fields["repo"] = ""

    def _open_test_form(self) -> None:
        """One field: the command that runs this repo's tests. Enter saves it and runs it once."""
        try:
            current = self.actions.test_command() if hasattr(self.actions, "test_command") else ""
        except Exception:
            current = ""
        self.mode, self.form_kind = "form", "test"
        self.fields["test"] = current

    def _save_test(self) -> None:
        command = " ".join(self.fields["test"].split())
        if not command:
            return self._fail("type the command that runs this repo's tests, for example: npm test")
        self.mode = "browse"

        def go():
            self.actions.set_test(command)
            ok, how = self.actions.check_tests()
            if not ok:
                raise Notice(f"saved, but `{command}` does not pass here yet ({how}). Press t to change it.")
            return f"saved, and the tests pass with `{command}`. Press n to give this repo work."
        self._say(go)

    def _form_key(self, key: str) -> None:
        if self.form_kind == "test":
            if key in ("\r", "\n"):
                self._save_test()
            elif key == "\x1b":
                self.mode, self.message, self.message_style = "browse", "the test command was left as it was", "active"
            elif key in ("\x7f", "\b"):
                self.fields["test"] = self.fields["test"][:-1]
            elif key == "\x15":
                self.fields["test"] = ""
            elif not key.startswith("\x1b"):
                self.fields["test"] += "".join(ch if ch.isprintable() else " " for ch in key)
            return
        name = FIELDS[self.focus]
        if key in ("\r", "\n"):
            self._submit()
        elif key == "\x1b":
            self.mode, self.message, self.message_style = "browse", "nothing was started", "active"
            self.fields["task"] = ""
        elif key in ("\t", "\x1b[B"):
            self.focus = (self.focus + 1) % self._field_count()
        elif key in ("\x1b[Z", "\x1b[A"):
            self.focus = (self.focus - 1) % self._field_count()
        elif name == "where":
            if key in (" ", "\x1b[C", "\x1b[D"):
                self.fields["where"] = "backlog" if self.fields["where"] == "now" else "now"
        elif name == "deliver":
            if key in (" ", "\x1b[C", "\x1b[D"):
                self.fields["deliver"] = "pr" if self.fields["deliver"] == "merge" else "merge"
        elif name == "model":
            if key in (" ", "\x1b[C", "\x1b[D"):
                self.fields["model"] = self._next_model(self.fields["model"], -1 if key == "\x1b[D" else 1)
        elif name == "repo" and key in ("\x1b[C", "\x1b[D") and self.projects:
            shown = [short_path(p) for p in self.projects]
            at = shown.index(self.fields["repo"]) if self.fields["repo"] in shown else -1
            self.fields["repo"] = shown[(at + (1 if key == "\x1b[C" else -1)) % len(shown)]
        elif key in ("\x7f", "\b"):
            self.fields[name] = self.fields[name][:-1]
        elif key == "\x15":
            self.fields[name] = ""
        elif not key.startswith("\x1b"):
            self.fields[name] += "".join(ch if ch.isprintable() else " " for ch in key)

    def _fail(self, text: str) -> None:
        self.message, self.message_style = text, "failed"

    def _submit(self) -> None:
        task = " ".join(self.fields["task"].split())
        typed = self.fields["repo"].strip()
        if not typed and self.root is None:
            return self._fail("say which repo: type its folder in the Repo field")
        repo = Path(os.path.expanduser(typed)).resolve() if typed else self.root
        if not repo.is_dir():
            return self._fail(f"{short_path(repo)} is not a folder")
        if self.form_kind == "work" and not task:
            self.focus = 0
            return self._fail("type the task first: what should be built, in your own words")
        backlog = self.fields["where"] == "backlog"
        deliver = self.fields["deliver"]
        if not is_set_up(repo):
            return self._setup(repo, task, backlog)

        def go():
            said = self._switch(repo)
            if not task:
                return said
            self.fields["task"] = ""
            extra = {}
            if not backlog and deliver != self._delivery_of_actions():
                extra["deliver"] = deliver                      # this one task, the other way
            if not backlog and self.fields["model"] != self._model_of_actions():
                extra["model"] = self.fields["model"]           # this one task, another model
            return self.actions.give_work(task, backlog, **extra)
        self.mode = "browse"
        self._say(go)

    def _switch(self, repo: Path) -> str:
        """Make `repo` the one on screen."""
        repo = Path(repo).resolve()
        if self.root is not None and repo == self.root:
            self.screen = "repo"
            return f"on {repo.name}"
        if self.open_project:
            old = self.actions
            self.actions = self.open_project(repo)
            if hasattr(old, "close"):
                old.close()
        self.root, self.project = repo, repo.name
        self.projects = [repo] + [p for p in self.projects if p != repo]
        self.snap, self.memory, self.detail = {}, [], None
        self.tab, self.scroll, self.cursor, self.screen = TABS[0], 0, 0, "repo"
        return f"now on {repo.name}"

    def _mouse(self, button: int, x: int, y: int) -> None:
        if button & 64:                                  # the wheel
            step = 3 if button & 1 else -3
            if self.mode == "detail":
                self.scroll = max(0, self.scroll + step)
            elif self.mode == "browse":
                self._move(step)
            return
        if button & 3 or button & 32:                    # only a plain left press
            return
        for x0, yy, x1, action in self.hits:
            if yy == y and x0 <= x < x1:
                return self._click(action)

    def _click(self, action: tuple) -> None:
        kind = action[0]
        if self.mode == "confirm":
            return
        if self.mode == "form":
            if kind == "field":
                if action[1] == 2:
                    self.fields["where"] = "backlog" if self.fields["where"] == "now" else "now"
                elif action[1] == 3:
                    self.fields["deliver"] = "pr" if self.fields["deliver"] == "merge" else "merge"
                elif action[1] == 4:
                    self.fields["model"] = self._next_model(self.fields["model"])
                self.focus = action[1]
            return
        self.message = ""
        if kind == "tab":
            self.mode, self.detail = "browse", None
            self._go(action[1])
        elif kind == "key":
            if self.mode == "detail":
                self.mode, self.detail, self.scroll = "browse", None, 0
            if self.key(action[1]):
                self.quit = True
        elif kind == "project":
            self._say(lambda: self._switch(action[1]))
        elif kind == "home":
            self._go_home()
        elif kind == "url":
            self._say(lambda: self.actions.open_url(action[1]))
        elif kind == "model":
            if action[1] != self._model():
                self._say(lambda: self.actions.set_model(action[1]))
                self.snap = dict(self.snap, model=action[1]) if self.message_style == "active" else self.snap
        elif kind == "deliver":
            if action[1] != self._delivery():
                self._say(lambda: self.actions.set_delivery(action[1]))
                self.snap = dict(self.snap, deliver=action[1]) if self.message_style == "active" else self.snap
        elif kind == "homerow" and self.mode == "browse":
            self.home_cursor = action[1]
            self._home_open()
        elif kind == "row" and self.mode == "browse":      # a click on a row chooses it and opens it
            self.cursor = action[1]
            self._open()

    def _ask(self, question: str, fn) -> None:
        self.mode, self.confirm = "confirm", (question, fn)

    def _go(self, tab: str) -> None:
        self.tab, self.scroll, self.cursor = tab, 0, 0

    def _move(self, by: int) -> None:
        if self.screen == "repo" and self.tab == "activity" and self.mode == "browse":
            self.scroll = max(0, self.scroll - by)          # up is back in time; the newest line is scroll 0
            return
        if self.screen == "home":
            self.home_cursor = max(0, min(len(self._home_rows()) - 1, self.home_cursor + by))
            return
        rows = self._rows()
        if rows:
            self.cursor = max(0, min(len(rows) - 1, self.cursor + by))
        else:
            self.scroll = max(0, self.scroll + by)

    def _open(self) -> None:
        rows = self._rows()
        if not rows:
            return
        row = rows[min(self.cursor, len(rows) - 1)]
        if self.tab == "work":
            return self._open_work(row)
        if self.tab == "runs":
            title = str(row.get("title") or row.get("brief") or row.get("id"))
            try:
                body = str(self.actions.report(str(row.get("id"))))
            except Exception as e:
                body = f"The report could not be read: {e}"
        else:
            title = str(row.get("title") or row.get("id"))
            ended = _num(row.get("ended"))
            body = "\n".join(x for x in (
                f"{row.get('outcome', '')}  {time.strftime('%d %b %Y %H:%M', time.localtime(ended)) if ended else ''}".strip(),
                "", str(row.get("summary") or "No summary was written."), "",
                f"Run {row.get('id', '')}" + (f", ${_num(row.get('cost_usd')) or 0:.2f} (estimate)" if row.get("cost_usd") is not None else "")) if x is not None)
        self.mode, self.detail, self.scroll = "detail", (title, body.splitlines() or [""]), 0

    def _open_work(self, row: dict) -> None:
        """One item on the line in full: what it is, who has it, everything it must meet, and all that was done on it."""
        run_id, _, fid = str(row.get("item") or "").partition(":")
        run = next((r for r in self.snap.get("runs") or [] if isinstance(r, dict) and r.get("id") == run_id), None) or {}
        feat = next((f for f in run.get("features") or [] if isinstance(f, dict) and f.get("id") == fid), None) or {}
        since = _num(row.get("since"))
        lines = [f"# {row.get('work', '')}", "",
                 f"Step: {row.get('step', '')}    Who: {row.get('who') or 'nobody yet'}    Attempt: {row.get('attempt') or '-'}"
                 + (f"    For: {ago(time.time() - since)}" if since else "")]
        if row.get("doing"):
            lines += ["", "## Doing now", str(row["doing"])]
        if feat.get("title") and str(feat["title"]) not in str(row.get("work")):
            lines += ["", "## The feature", str(feat["title"])]
        if feat.get("criteria"):
            lines += ["", "## What it must meet, and what the judge found"]
            for c in feat["criteria"]:
                met = "yes" if c.get("met") else "no" if c.get("met") is False else "not judged yet"
                lines += [f"{c.get('n', '')}. {c.get('criterion', '')}", f"   met: {met}" + (f". {c.get('evidence')}" if c.get("evidence") else "")]
        if feat.get("summary"):
            lines += ["", "## The judge said", str(feat["summary"])] + [f"- {i}" for i in feat.get("issues") or []]
        try:
            done = self.actions.activity(run_id or None, fid or None) if hasattr(self.actions, "activity") else []
        except Exception:
            done = []
        if done:
            lines += ["", "## Everything done on it"] + [f"{time.strftime('%H:%M:%S', time.localtime(_num(a.get('t')) or 0))}  {a.get('who', '')}: {a.get('text', '')}" for a in done]
        self.mode, self.detail, self.scroll = "detail", (str(row.get("work") or "Work"), "\n".join(lines).splitlines()), 0

    # ---- drawing ----------------------------------------------------------------------------------------------

    def _brand(self, width: int) -> str:
        """Where you are, as a trail you can click, and what is going on."""
        pen, g = self.pen, self.pen.g
        if self.screen == "home":
            at_work = sum(int(r.get("at_work") or 0) for r in self.home)
            look = sum(int(r.get("look") or 0) for r in self.home)
        else:
            line = self.snap.get("line") or {}
            at_work = int(_num((line.get("counts") or {}).get("active")) or 0)
            look = len(self.snap.get("attention") or [])
        sep = f"  {g['crumb']}  "
        here = self.screen == "home"
        left = "  " + pen.c(g["sq"], "brand") + " " + pen.c(BRAND, "bold") + pen.c(sep, "dim") + pen.c("Home", "bold" if here else "dim")
        x = 4 + len(BRAND) + len(sep)
        self.hits += [(2, 0, 4 + len(BRAND), ("home",)), (x, 0, x + 4, ("home",))]
        if not here:
            left += pen.c(sep, "dim") + pen.c(self.project, "bold")
        planning = not here and not at_work and (self.snap.get("status") or {}).get("state") == "running"
        doing = "planning" if planning else f"{at_work} at work"
        right = (pen.c(g["done"], "passed" if at_work or planning else "dim") + f" {doing}   "
                 + pen.c(g["done"], "warn" if look else "dim") + f" {look} need a look  ")
        return sides(left, right, width, pen)

    def _sidebar(self, rows: int) -> list[str]:
        pen, g, w, snap = self.pen, self.pen.g, SIDEBAR_W, self.snap
        out: list[str] = []
        self._side = []

        def head(text: str) -> None:
            if out:
                out.append("")
            out.append(pen.c(" " + text, "dim"))

        loop = snap.get("loop") or {}
        self._side.append((len(out), ("home",)))
        out.append(" " + pen.c(f"{g['crumb']} Home", "dim") + pen.c("   every repo", "dim"))
        head("REPOS")
        shown = self.projects[:5] if self.projects else ([self.root] if self.root else [])
        if not shown:
            out.append("  " + pen.c(g["sq"], "brand") + " " + pen.c(clip(self.project, w - 5, g["ell"]), "bold"))
        for path in shown:
            here = self.root is not None and path == self.root
            self._side.append((len(out), ("project", path)))
            out.append((pen.c(g["cur"], "sel") if here else " ") + " " + pen.c(g["sq"], "brand" if here else "dim") + " "
                       + pen.c(clip(path.name, w - 5, g["ell"]), "bold" if here else ""))
            if here:
                if loop.get("running"):
                    rounds = f", round {loop['rounds']}" + (f" of {loop['max_rounds']}" if loop.get("max_rounds") else "") if loop.get("rounds") else ""
                    out.append("    " + pen.c(clip("loop running" + rounds, w - 5, g["ell"]), "active"))
                else:
                    out.append("    " + pen.c("loop not running", "dim"))
        self._side.append((len(out), ("key", "r")))
        out.append("  " + pen.c("+ open a repo", "dim"))
        window = snap.get("window") or {}
        frac = _num(window.get("fraction"))
        if frac is not None:
            head("PLAN")
            out.append("  " + meter(frac, w - 10, pen, "failed" if window.get("over") else "active") + f" {min(999, round(frac * 100)):>3}%")
            out.append("  " + pen.c(clip("of the factory's share", w - 3, g["ell"]), "dim"))
            if window.get("resets"):
                out.append("  " + pen.c(clip(str(window["resets"]), w - 3, g["ell"]), "dim"))
        summary, spend = snap.get("summary") or {}, snap.get("spend") or {}
        head("TODAY")
        out.append(f"  ${_num(spend.get('spent')) or 0:.2f} " + pen.c("estimate, not a bill", "dim"))
        out.append("  " + clip(f"{summary.get('features_passed', 0)} of {summary.get('features_built', 0)} features passed", w - 3, g["ell"]))
        n_runs = summary.get("runs_today", 0)
        out.append("  " + pen.c(clip(f"{n_runs} run{'' if n_runs == 1 else 's'}, {summary.get('merged_today', 0)} merged, {summary.get('failed_today', 0)} failed", w - 3, g["ell"]), "dim"))
        nxt = snap.get("next_up") or {}
        if nxt.get("items") and rows >= 52:
            head("NEXT UP")
            for item in nxt["items"][:3]:
                out.append("  " + pen.c(g["dot"], "dim") + " " + clip(str(item), w - 5, g["ell"]))
            if nxt.get("remaining"):
                out.append("    " + pen.c(f"and {nxt['remaining'] + max(0, len(nxt['items']) - 3)} more", "dim"))
        head("WHEN WORK PASSES")
        pr = self._delivery() == "pr"
        for mode, text in (("merge", "merge it for me"), ("pr", "open a pull request")):
            on = (mode == "pr") == pr
            self._side.append((len(out), ("deliver", mode)))
            out.append("  " + (pen.c("(*) " + text, "active") if on else pen.c("( ) " + text, "dim")))
        models = self._models()
        if models and rows >= 40:
            head("MODEL")
            current = self._model()
            for value, label in models:
                self._side.append((len(out), ("model", value)))
                name = label.split(":")[0]
                out.append("  " + (pen.c("(*) " + name, "active") if value == current else pen.c("( ) " + name, "dim")))
            try:
                via = self.actions.provider_name() if hasattr(self.actions, "provider_name") else ""
            except Exception:
                via = ""
            if via:
                out.append("  " + pen.c(clip(f"via {via}", w - 3, g["ell"]), "dim"))
        head("KEYS")
        for k, what in KEYS:
            self._side.append((len(out), ("key", k)))
            out.append("  " + pen.c(k, "brand") + "  " + what)
        self._side_last = [(i, a) for i, a in self._side if i < rows]
        if self.side_focus is not None and self._side_last:
            at = self._side_last[min(self.side_focus, len(self._side_last) - 1)][0]
            plain = ANSI.sub("", out[at])
            out[at] = pen.c(g["cur"], "sel") + pen.c(plain[1:].ljust(w - 1)[: w - 1], "tab")     # the button the keyboard is on
        return [pad(fit(line, w, pen), w) for line in out[:rows]] + [" " * w] * max(0, rows - len(out))
    def _tiles(self, width: int) -> list[str]:
        pen, g, snap = self.pen, self.pen.g, self.snap
        overall = {o.get("key"): o for o in snap.get("overall") or [] if isinstance(o, dict)}
        summary, line = snap.get("summary") or {}, snap.get("line") or {}
        look = len(snap.get("attention") or [])
        at_work = int(_num((line.get("counts") or {}).get("active")) or 0)

        def trend(o: dict | None) -> str:
            if not o:
                return ""
            arrow = {"up": g["up"] + " ", "down": g["down"] + " "}.get(str(o.get("trend")), "")
            return f"{arrow}{o.get('previous', '')} last week" if o.get("previous") else ""

        first, merged = overall.get("first_pass"), overall.get("merged")
        tiles = [("Shipped today" if width >= 96 else "Shipped", str(summary.get("merged_today", 0)), f"{(merged or {}).get('value', '')} this week".strip(), "dim"),
                 ("First try", str((first or {}).get("value", "-")), trend(first), "dim"),
                 ("At work now" if width >= 96 else "At work", str(at_work), "feature" + ("" if at_work == 1 else "s"), "active" if at_work else "dim"),
                 ("For you", str(look), "to look at" if look else "nothing waits", "warn" if look else "dim")]
        if width < 76:
            tiles = tiles[2:]
        n = len(tiles)
        w = (width - (n - 1)) // n
        widths = [w] * (n - 1) + [width - (n - 1) - w * (n - 1)]
        blocks = [box(t, [pen.c(v, "bold" if st == "dim" else st), pen.c(sub, "dim")], wd, pen, st) for (t, v, sub, st), wd in zip(tiles, widths)]
        return hjoin(blocks, widths)

    def _overview(self, width: int, room: int, now: float, tick: int) -> list[str]:
        pen, g, snap = self.pen, self.pen.g, self.snap
        line = snap.get("line") or {}
        inner = width - 4
        out = self._tiles(width)
        prs = self._pull_requests()
        if prs:
            card = []
            for r in prs[:3]:
                feats = [f for f in r.get("features") or [] if isinstance(f, dict)]
                passed = sum(1 for f in feats if f.get("status") == "passed")
                self._body.append((len(out) + 1 + len(card), ("url", str(r.get("note")))))
                card.append(pen.c(g["ok"] + " ", "passed") + pen.c(clip(str(r.get("title") or r.get("brief") or ""), inner - 30, g["ell"]), "bold")
                            + pen.c(f"   {passed} of {len(feats)} features passed and judged", "dim"))
                self._body.append((len(out) + 1 + len(card), ("url", str(r.get("note")))))
                card.append("  " + pen.c(str(r.get("note")), "active"))          # the whole address, never cut
            card.append(pen.c("  click the address or press ", "dim") + pen.c("g", "brand") + pen.c(" to open it in your browser. Your branch was not touched.", "dim"))
            out += box("Pull request ready for you" if len(prs) == 1 else "Pull requests ready for you", card, width, pen, "passed", str(len(prs)))
        try:
            asked = self.actions.asked() if hasattr(self.actions, "asked") else []
        except Exception:
            asked = []
        if asked:
            spin0 = g["spin"][tick % len(g["spin"])]
            ended = {"merged": ("passed", g["ok"], "merged into your branch"), "pr-opened": ("passed", g["ok"], "pull request opened"),
                     "failed": ("failed", g["no"], "failed: open Runs to see why"), "stopped": ("warn", g["no"], "stopped: open Runs to see why")}
            signed_out = self._signed_out()
            rows_asked, live = [], False
            for a in asked[:3]:
                task = " ".join(str(a.get("task", "")).split())
                run = next((r for r in snap.get("runs") or [] if isinstance(r, dict) and " ".join(str(r.get("brief", "")).split()) == task), None)
                style, mark, said = ended.get(str((run or {}).get("phase")), ("active", spin0, str(a.get("last", ""))))
                if style == "active" and run is not None:      # at work: say what it is doing now, not what the log began with
                    playing = snap.get("now") if isinstance(snap.get("now"), dict) and (snap.get("now") or {}).get("id") == run.get("id") else None
                    said = str((playing or {}).get("sentence") or {"planning": "being planned", "building": "being built",
                                                                    "awaiting-merge": "passed; being delivered"}.get(str(run.get("phase")), said))
                if (run or {}).get("phase") == "pr-opened":
                    said = f"pull request opened: {run.get('note', '')}"
                if run is not None and signed_out and run is (snap.get("runs") or [None])[0]:
                    style, mark, said = "failed", g["no"], "stopped: Claude was not signed in (see below)"
                live = live or style == "active"
                rows_asked.append(sides(pen.c(mark, style) + " " + pen.c(clip(task, max(10, inner // 2), g["ell"]), "bold")
                                        + "  " + pen.c(clip(said, max(0, inner // 2 - 14), g["ell"]), style if style != "active" else "dim"),
                                        pen.c(ago(now - (_num(a.get("t")) or now)) + " ago", "dim"), inner, pen))
            out += box("You asked", rows_asked, width, pen, "active" if live else "passed")
        drawn = diagram(line, inner, pen, bool(tick % 2), max_lanes=4 if room >= 34 else 2 if room >= 16 else 1)
        out += box("The line", [""] + drawn + [""], width, pen, tag=clip(str(line.get("caption") or ""), max(0, width - 22), g["ell"]))
        if self._signed_out():
            newest = (snap.get("runs") or [{}])[0]          # the run that stopped for it: carried on if it paused, given again if it failed
            can_resume = isinstance(newest, dict) and newest.get("phase") in ("planning", "awaiting-spec", "building", "awaiting-merge")
            again = ("press " + pen.c("u", "brand") + " to carry on the run where it stopped.") if can_resume \
                else ("press " + pen.c("n", "brand") + " and give the task again.")
            try:
                saved = bool(self.actions.sign_in_saved()) if hasattr(self.actions, "sign_in_saved") else False
            except Exception:
                saved = False
            if saved:
                self._body.append((len(out) + 2, ("key", "u" if can_resume else "n")))
                out += box("Signed in now", [pen.c("The last run stopped because Claude was not signed in. A sign-in is in place now.", "bold"),
                                             "So: " + again], width, pen, "passed")
            else:
                self._body.append((len(out) + 4, ("key", "u" if can_resume else "n")))
                out += box("Claude is not signed in", [
                    pen.c("Weld runs agents on your own Claude plan, and no sign-in for unattended work was found.", "bold"),
                    pen.c("1", "brand") + "  In another terminal:  " + pen.c("claude setup-token", "bold") + pen.c("      it prints a long token", "dim"),
                    pen.c("2", "brand") + "  Then:                 " + pen.c("weld token", "bold") + pen.c("              paste it; it is kept in ~/.weld/env, readable only by you", "dim"),
                    pen.c("3", "brand") + "  Back here, " + again], width, pen, "failed")
        elif isinstance((snap.get("runs") or [None])[0], dict) and (snap["runs"][0].get("phase") in ("failed", "stopped")
                                                                    and snap["runs"][0].get("note") and "proposal probe" not in str(snap["runs"][0].get("note"))):
            last_run = snap["runs"][0]              # the newest run ended badly: say why in full, and what to press
            note = " ".join(str(last_run.get("note")).split())
            tests = "tests do not pass yet" in note
            why = textwrap.wrap(note, inner)[:6]
            if len(textwrap.wrap(note, inner)) > 6:
                why[-1] = clip(why[-1] + " " + g["ell"], inner, g["ell"])
            nxt = (pen.c("t", "brand") + " set the test command and check it     " if tests else "") + pen.c("n", "brand") + " give the task again     " \
                + pen.c("3", "brand") + " Runs, for the full report"
            self._body.append((len(out) + len(why) + 1, ("key", "t" if tests else "n")))
            out += box("The tests do not pass yet" if tests else "Why the last run stopped", why + [nxt], width, pen, "failed")
        elif self._resumable() is not None:
            run = self._resumable()
            self._body.append((len(out) + 2, ("key", "u")))
            out += box("Waiting", [clip(str(run.get("alert") or run.get("note") or "A run stopped part-way."), inner, g["ell"]),
                                   pen.c("u", "brand") + " carries it on where it stopped"], width, pen, "warn")
        busy = any(isinstance(r, dict) and r.get("state") in ("active", "slow") for r in line.get("table_rows") or [])
        if not busy and not asked and not (snap.get("loop") or {}).get("running"):
            nxt = (snap.get("next_up") or {}).get("items") or []
            idle = [pen.c("Nothing is running in this repo.", "bold")]
            if nxt:
                idle.append(pen.c("Next in the backlog: ", "dim") + clip(str(nxt[0]), max(10, inner - 22), g["ell"]))
                idle.append(pen.c("s", "brand") + " starts the loop on the backlog     " + pen.c("n", "brand") + " gives it something else, now")
            else:
                idle.append(pen.c("n", "brand") + " gives it work, in your own words. The backlog is empty.")
            self._body.append((len(out) + len(idle), ("key", "s" if nxt else "n")))
            out += box("Idle", idle, width, pen)
        look = [pen.c("! ", "failed" if a.get("kind") == "failed" else "warn") + clip(str(a.get("text", "")), inner - 2, g["ell"])
                for a in snap.get("attention") or [] if isinstance(a, dict) and "is a pull request waiting for you" not in str(a.get("text"))]
        if look:
            out += box("Needs a look", look[:5], width, pen, "warn", f"{len(look)}")
        spin = g["spin"][tick % len(g["spin"])]
        work = []
        for r in line.get("table_rows") or []:
            if not isinstance(r, dict) or r.get("state") not in ("active", "slow"):
                continue
            since = _num(r.get("since"))
            mark = pen.c(spin, "active") if r.get("state") == "active" else pen.c(g["slow"], "warn")
            who = str(r.get("who") or "").replace("the ", "")
            left = f"{mark} " + pen.c(clip(who, 10).ljust(10), "dim") + " " + clip(str(r.get("work", "")), max(12, inner // 2 - 14), g["ell"])
            doing = str(r.get("doing") or r.get("step") or "")
            right = pen.c(ago(now - since) if since else "", "dim")
            work.append(sides(left + "  " + pen.c(clip(doing, max(0, inner - vis_len(left) - 10), g["ell"]), "dim"), right, inner, pen))
        if work:
            out += box("At work", work[:6], width, pen, "active" if any(True for _ in work) else "dim")
        playing = snap.get("now")
        if isinstance(playing, dict) and playing.get("sentence") and not work:
            out += box("Now", [pen.c(spin, "active") + " " + clip(str(playing["sentence"]), inner - 2, g["ell"])], width, pen, "active")
        feed = [pen.c(_clock(f.get("t"), now), "dim") + " " + clip(str(f.get("text", "")), inner - 8, g["ell"])
                for f in snap.get("feed_sentences") or [] if isinstance(f, dict)]
        if feed:
            out += box("Lately", feed[:8], width, pen)
        shipped = []
        for s in snap.get("shipped") or []:
            if isinstance(s, dict):
                tw = max(12, inner * 2 // 5)
                shipped.append(pen.c(_clock(s.get("merged_t"), now), "dim") + " " + pen.c(clip(str(s.get("title", "")), tw, g["ell"]).ljust(tw), "passed")
                               + "  " + pen.c(clip(str(s.get("sentence", "")), max(0, inner - tw - 10), g["ell"]), "dim"))
        if shipped:
            out += box("Shipped", shipped[:5], width, pen, "passed")
        return out

    def _work(self, width: int, room: int, now: float) -> list[str]:
        pen, g = self.pen, self.pen.g
        line = self.snap.get("line") or {}
        inner = width - 6
        narrow = inner < 84
        cols = [("WORK", 0), ("STEP", 12 if narrow else 16)] + ([] if narrow else [("WHO", 13)]) + [("DOING", 0), ("TRY", 3), ("FOR", 6)]
        rest = max(14, inner - 2 * (len(cols) - 1) - sum(w for _, w in cols))
        work_w = max(10, rest * 55 // 100)
        widths = [work_w if n == "WORK" else max(4, rest - work_w) if n == "DOING" else w for n, w in cols]
        rows = [pen.c("  ".join(n.ljust(w) for (n, _), w in zip(cols, widths)), "dim")]
        for r in line.get("table_rows") or []:
            if not isinstance(r, dict):
                continue
            since = _num(r.get("since"))
            cells = [str(r.get("work", "")), str(r.get("step", ""))] + ([] if narrow else [str(r.get("who", ""))]) \
                + [str(r.get("doing", "")), str(r.get("attempt") or ""), ago(now - since) if since else ""]
            text = "  ".join(clip(c, w, g["ell"]).ljust(w) for c, w in zip(cells, widths)).rstrip()
            state = str(r.get("state"))
            rows.append(pen.c(text, {"slow": "warn"}.get(state, state)) if state in ("active", "slow", "passed", "failed") else text)
        if len(rows) == 1:
            return box("Everything on the line", [pen.c("Nothing is on the line right now.", "dim")], width, pen)
        marked = [(pen.c(g["cur"], "sel") if k == self.cursor else " ") + " " + row for k, row in enumerate(rows[1:])]
        return self._list(width, room, marked, {0: "  " + rows[0]}, "Everything on the line", "Nothing is on the line right now.")

    def _activity_page(self, width: int, room: int, now: float) -> list[str]:
        """Everything the agents and Weld did in the newest run, in full, newest at the bottom. k scrolls back."""
        pen, g = self.pen, self.pen.g
        inner = width - 4
        try:
            items = self.actions.activity() if hasattr(self.actions, "activity") else []
        except Exception:
            items = []
        if not items:
            return box("Activity", [pen.c("Nothing has been done here yet. Give this repo work and every step shows up here, in full.", "dim")], width, pen)
        lines: list[str] = []
        for a in items:
            head = f"{time.strftime('%H:%M:%S', time.localtime(_num(a.get('t')) or 0))}  {str(a.get('who', ''))[:10]:<10} {str(a.get('feature', ''))[:3]:<3} "
            wrapped = textwrap.wrap(str(a.get("text") or ""), max(20, inner - len(head))) or [""]
            style = "dim" if a.get("who") == "weld" else ""
            lines.append(pen.c(head, "dim") + (pen.c(wrapped[0], style) if style else wrapped[0]))
            lines += [" " * len(head) + (pen.c(w, style) if style else w) for w in wrapped[1:]]
        space = max(3, room - 2)
        self.scroll = max(0, min(self.scroll, max(0, len(lines) - space)))      # scroll counts back from the newest line
        end = len(lines) - self.scroll
        shown = lines[max(0, end - space): end]
        tag = "live" if self.scroll == 0 else f"{self.scroll} lines back; j comes forward"
        return box(f"Activity of run {items[-1].get('run', '')}", shown, width, pen, "active" if self.scroll == 0 else "dim", tag)

    def _list(self, width: int, room: int, rows: list[str], heads: dict[int, str], title: str, empty: str) -> list[str]:
        """A card of selectable rows, scrolled so the cursor stays in sight; `heads` are day headings before a row."""
        pen = self.pen
        if not rows:
            return box(title, [pen.c(empty, "dim")], width, pen)
        lines, at = [], {}
        for i, row in enumerate(rows):
            if i in heads:
                if lines:
                    lines.append("")
                lines.append(pen.c(heads[i], "dim"))
            at[i] = len(lines)
            lines.append(row)
        self.cursor = max(0, min(len(rows) - 1, self.cursor))
        space = max(3, room - 2)
        y = at[self.cursor]
        if y < self.scroll:
            self.scroll = max(0, y - 1)
        elif y >= self.scroll + space:
            self.scroll = y - space + 1
        self.scroll = max(0, min(self.scroll, max(0, len(lines) - space)))
        self._span = (self.cursor + 1, self.cursor + 1, len(rows))
        self._body = [(1 + y - self.scroll, ("row", i)) for i, y in at.items() if self.scroll <= y < self.scroll + space]
        return box(title, lines[self.scroll: self.scroll + space], width, pen, tag=f"{self.cursor + 1} of {len(rows)}")

    def _runs(self, width: int, room: int) -> list[str]:
        pen, g = self.pen, self.pen.g
        inner = width - 4
        rows, heads, day = [], {}, None
        title_w = max(14, inner - 50)
        for i, run in enumerate(self._rows()):
            if run.get("day_label") != day:
                day = run.get("day_label")
                heads[i] = str(day or "")
            sel = i == self.cursor
            badge = str(run.get("badge") or run.get("phase") or "")
            chips, used = "", 0
            for f in run.get("features") or []:
                st = str(f.get("status"))
                chip = f"{f.get('id', '')}{g['ok'] if st == 'passed' else g['no'] if st == 'failed' else g['dot']}"
                if used + len(chip) + 1 > 20:
                    chips += pen.c(g["ell"], "dim")
                    break
                chips += pen.c(chip, "passed" if st == "passed" else "failed" if st == "failed" else "dim") + " "
                used += len(chip) + 1
            title = clip(str(run.get("title") or run.get("brief") or ""), title_w, g["ell"]).ljust(title_w)
            left = (pen.c(g["cur"], "sel") if sel else " ") + " " + pen.c(badge.ljust(9), BADGE_STATE.get(badge, "idle")) + " " + (pen.c(title, "bold") if sel else title)
            right = pen.c(f"{ago(_num(run.get('duration_s'))):>7} {'$%.2f' % (_num(run.get('cost_usd')) or 0):>8}", "dim")
            rows.append(sides(left + "  " + chips, right, inner, pen))
        return self._list(width, room, rows, heads, "Runs", "No runs yet. Press n to give the factory its first piece of work.")

    def _memory(self, width: int, room: int) -> list[str]:
        pen, g = self.pen, self.pen.g
        inner = width - 4
        rows = []
        for i, e in enumerate(self._rows()):
            sel = i == self.cursor
            outcome = str(e.get("outcome") or "")
            ended = _num(e.get("ended"))
            when = time.strftime("%d %b %H:%M", time.localtime(ended)) if ended else ""
            title = clip(str(e.get("title") or ""), max(10, inner - 28), g["ell"])
            rows.append((pen.c(g["cur"], "sel") if sel else " ") + " " + pen.c(outcome.ljust(8), "passed" if outcome == "merged" else "failed" if outcome == "failed" else "idle")
                        + pen.c(when.ljust(14), "dim") + (pen.c(title, "bold") if sel else title))
        return self._list(width, room, rows, {}, "What the factory remembers", "Nothing remembered yet: a summary is written when a run ends.")

    def _detail(self, width: int, room: int) -> list[str]:
        pen = self.pen
        title, body = self.detail or ("", [])
        inner = width - 4
        lines: list[str] = []
        for raw in body:
            lines += textwrap.wrap(raw, inner, replace_whitespace=False, drop_whitespace=False) or [""]
        space = max(3, room - 2)
        self.scroll = max(0, min(self.scroll, max(0, len(lines) - space)))
        shown = lines[self.scroll: self.scroll + space]
        self._span = (self.scroll + 1, self.scroll + len(shown), len(lines))
        styled = []
        for l in shown:                      # a report is markdown: show headings as headings, and drop the marks
            if l.startswith("#"):
                styled.append(pen.c(l.lstrip("# "), "brand" if l.startswith("# ") else "bold"))
            else:
                styled.append(l.replace("**", "").replace("`", ""))
        return box(title, styled, width, pen, tag=f"{self.scroll + 1}-{self.scroll + len(shown)} of {len(lines)}")

    def _prompt(self, width: int) -> list[str]:
        pen, g = self.pen, self.pen.g
        self._form = []
        if self.mode == "form" and self.form_kind == "test":
            inner = width - 4
            value = self.fields["test"]
            room = max(8, inner - 12)
            shown = value[-room:] if len(value) > room else value
            self._form = []
            return box("The command that runs this repo's tests", [
                pen.c(g["cur"] + " Tests ", "sel") + " " + shown + pen.c(g["caret"], "active"),
                pen.c("  Weld runs it before any work starts and after every build. It must pass on your branch as it is.", "dim"),
                pen.c("  enter save it and run it once   esc leave it", "dim")], width, pen, "active")
        if self.mode == "form":
            inner = width - 4

            def label(i: int, text: str) -> str:
                return (pen.c(g["cur"] + " " + text.ljust(6), "sel") if self.focus == i else "  " + pen.c(text.ljust(6), "dim")) + " "

            def typed(i: int, value: str, hint: str) -> str:
                room = max(8, inner - 12)
                shown = value[-room:] if len(value) > room else value
                if self.focus == i:
                    return shown + pen.c(g["caret"], "active")
                return shown if shown else pen.c(hint, "dim")

            now = self.fields["where"] == "now"
            choice = (pen.c("(*) run it now", "active") if now else pen.c("( ) run it now", "dim")) + "    " \
                + (pen.c("(*) add to the backlog", "active") if not now else pen.c("( ) add to the backlog", "dim"))
            merge = self.fields["deliver"] == "merge"
            then = (pen.c("(*) merge it for me", "active") if merge else pen.c("( ) merge it for me", "dim")) + "    " \
                + (pen.c("(*) open a pull request", "active") if not merge else pen.c("( ) open a pull request", "dim"))
            lines = [label(0, "Task") + typed(0, self.fields["task"], "what should be built, in your own words"),
                     label(1, "Repo") + typed(1, self.fields["repo"], "a folder, like ~/code/my-app"),
                     label(2, "Start") + choice,
                     label(3, "Then") + then + pen.c("   when it passes" if now else "   (the backlog uses the repo's setting)", "dim")]
            choices = self._models()
            if choices:
                picks = "   ".join((pen.c("(*) " + lab.split(":")[0], "active") if val == self.fields["model"] else pen.c("( ) " + lab.split(":")[0], "dim"))
                                   for val, lab in choices)
                lines.append(label(4, "Model") + picks)
            keys = "enter go   tab next field   " + ("left/right a repo you opened before   " if self.focus == 1 and self.projects else "") \
                + ("space change   " if self.focus in (2, 3, 4) else "") + "esc cancel"
            self._form = [(i + 1, ("field", i)) for i in range(len(lines))]
            return box("Give work" if self.form_kind == "work" else "Open a repo", lines + [pen.c("  " + keys, "dim")], width, pen, "active")
        if self.mode == "confirm" and self.confirm:
            asked = textwrap.wrap(self.confirm[0], max(20, width - 4)) or [""]
            return box("Before it happens", asked + [pen.c("y yes   any other key no", "dim")], width, pen, "warn")
        return []
    def _composer(self, width: int, height: int) -> list[str]:
        """The task box as it rests: always on screen, so nobody has to know a key to give work."""
        pen, g = self.pen, self.pen.g
        chosen = self._home_row().get("path") if self.screen == "home" else self.root
        where = short_path(chosen) if chosen else "a repo you choose"
        lines = [pen.c("> ", "brand") + pen.c("What should be built? ", "bold") + pen.c("Click here or press n, then type it in your own words.", "dim")]
        if height >= 30:
            tail = f" {g['dot']} runs now, or goes to the backlog"
            where = short_path(chosen, max(12, width - 12 - len(tail))) if chosen else where
            lines.append(pen.c(f"for {where}{tail}", "dim"))
        self._form = [(i, ("key", "n")) for i in range(len(lines) + 2)]
        return box("Give work", lines, width, pen, "active")

    def _home_screen(self, width: int, rows: int, now: float, tick: int) -> list[str]:
        """Home: every repo at a glance, and the task box. No sidebar: the repos are the page."""
        pen, g = self.pen, self.pen.g
        main_w, main_x = width - 4, 2
        prompt = self._prompt(main_w)
        if not prompt and self.mode == "browse":
            prompt = self._composer(main_w, rows + 3)
        ready = sum(1 for r in self.home if r.get("configured"))
        head = [pen.c("Home", "bold") + pen.c(f"   {ready} repo{'' if ready == 1 else 's'} set up" + (f", {len(self.home) - ready} found nearby" if len(self.home) > ready else ""), "dim"), ""]
        room = rows - len(head) - len(prompt)
        body = self._detail(main_w, room) if self.detail else self._home(main_w, room, now, tick)
        body = body[:room]
        main = head + prompt + body + [""] * (room - len(body))
        self.hits += [(main_x, 2 + len(head) + len(prompt) + i, main_x + main_w, a) for i, a in self._body if i < room]
        self.hits += [(main_x, 2 + len(head) + i, main_x + main_w, a) for i, a in self._form]
        return [self._brand(width), ""] + ["  " + fit(main[i], main_w, pen) for i in range(rows)] + [self._footer(width, now)]

    def _home(self, width: int, room: int, now: float, tick: int) -> list[str]:
        pen, g = self.pen, self.pen.g
        inner = width - 4
        rows = self._home_rows()
        self.home_cursor = max(0, min(len(rows) - 1, self.home_cursor))
        spin = g["spin"][tick % len(g["spin"])]
        out: list[str] = []
        self._body = []

        def mark(i: int) -> str:
            return pen.c(g["cur"], "sel") if i == self.home_cursor else " "

        def card(title: str, lines: list[str], at: list[tuple[int, int]], style: str = "dim", tag: str = "") -> None:
            self._body += [(len(out) + 1 + y, ("homerow", i)) for y, i in at]
            out.extend(box(title, lines, width, pen, style, tag))

        name_w = max(14, min(30, inner // 4))
        lines, at = [], []
        for i, r in enumerate(rows):
            if not r.get("configured"):
                continue
            sel = i == self.home_cursor
            work, look = int(r.get("at_work") or 0), int(r.get("look") or 0)
            if r.get("error"):
                state = pen.c("could not be read", "failed")
            elif work:
                state = pen.c(f"{spin} {work} at work", "active")
            elif r.get("loop"):
                state = pen.c(f"{g['active']} loop running", "active")
            else:
                state = pen.c(f"{g['idle']} idle", "dim")
            need = pen.c(f"   ! {look} need a look", "warn") if look else ""
            name = clip(str(r.get("name", "")), name_w, g["ell"]).ljust(name_w)
            at += [(len(lines), i), (len(lines) + 1, i)]
            lines.append(sides(mark(i) + " " + pen.c(g["sq"], "brand") + " " + (pen.c(name, "sel") if sel else pen.c(name, "bold")) + "  " + state + need,
                               pen.c(f"{r.get('runs', 0)} run{'' if r.get('runs') == 1 else 's'}", "dim"), inner, pen))
            shipped = r.get("shipped") or {}
            sub = (f"last shipped {_clock(shipped.get('t'), now).strip()}: {shipped.get('title')}" if shipped.get("title")
                   else str(r.get("error") or r.get("status") or "nothing has run here yet"))
            path_w = max(16, min(40, inner // 3))
            lines.append("    " + pen.c(short_path(r.get("path"), path_w).ljust(path_w) + "  " + clip(sub, max(0, inner - path_w - 8), g["ell"]), "dim"))
        if not lines:
            lines = [pen.c("No repo is set up yet. Choose one below, or press r and type a folder.", "dim")]
        i_open = len(rows) - 1
        at.append((len(lines), i_open))
        lines.append(mark(i_open) + " " + pen.c("+ Open another repo", "sel" if self.home_cursor == i_open else "bold") + pen.c("   any folder on this computer", "dim"))
        card("Your repos", lines, at)
        lines, at = [], []
        for i, r in enumerate(rows):
            if r.get("configured") or r.get("open"):
                continue
            sel = i == self.home_cursor
            test = r.get("test")
            name = clip(str(r.get("name", "")), name_w, g["ell"]).ljust(name_w)
            at += [(len(lines), i)]
            test_w = max(14, min(46, inner - name_w - 26))
            found = clip(f"tests: {test[0]}" if test else "no test command found", test_w, g["ell"]).ljust(test_w)
            hint = "enter sets it up" if sel else ""
            path_w = max(0, inner - name_w - test_w - 10 - len(hint))
            lines.append(sides(mark(i) + " " + pen.c(g["hollow"], "dim") + " " + (pen.c(name, "sel") if sel else name) + "  "
                               + pen.c(found, "passed" if test else "warn") + "  " + pen.c(short_path(r.get("path"), path_w) if path_w > 3 else "", "dim"),
                               pen.c(hint, "dim"), inner, pen))
        if lines:
            card("Found nearby, not set up yet", lines, at)
        if room - len(out) >= 6:
            out.extend(box("How it works", [
                pen.c("1", "brand") + "  Open a repo. Weld writes one small config file and finds the test command.",
                pen.c("2", "brand") + "  Say what you want built, in your own words.",
                pen.c("3", "brand") + "  Agents plan it, build it, judge it against your tests, and merge what passes.",
                pen.c("   You come back to results, and to anything that needs a look.   ? for help", "dim")], width, pen))
        return out

    def _footer(self, width: int, now: float) -> str:
        pen, g = self.pen, self.pen.g
        if self.message:
            return pen.c(fit("  " + self.message, width, pen), self.message_style)
        if self.mode == "detail":
            keys = f"esc back   {g['up']}{g['down']} read   space more   q quit"
        elif self.mode == "form":
            keys = "enter go   tab next field   esc cancel   or click a field"
        elif self.mode == "confirm":
            keys = "y yes   any other key no"
        elif self.screen == "home":
            keys = f"{g['up']}{g['down']} or click choose   enter open   n give work   r open a repo   ? help   q quit"
        elif self.tab == "activity":
            keys = f"everything the agents did, in full   {g['up']} back in time   {g['down']} forward   tab next page   esc home   q quit"
        elif self.tab in ("runs", "memory", "work"):
            keys = f"{g['up']}{g['down']} or click choose   enter open it in full   tab next page   n give work   esc home   ? help   q quit"
        elif self.side_focus is not None:
            keys = f"in the sidebar:   {g['up']}{g['down']} choose   enter press it   right or esc back to the page"
        else:
            keys = f"tab next page   left: the sidebar   n give work   s start   x stop   esc home   ? help   q quit"
        right = time.strftime("%H:%M:%S", time.localtime(_num(self.snap.get("generated")) or now)) + "  "
        keys = keys if len(keys) <= width - len(right) - 3 else keys[: max(0, width - len(right) - 4)].rstrip() + g["ell"]
        return sides(pen.c("  " + keys, "dim"), pen.c(right, "dim"), width, pen)

    def render(self, snap: dict, width: int = 120, height: int = 40, now: float | None = None, tick: int = 0,
               memory: list[dict] | None = None) -> list[str]:
        """One screen: exactly `height` lines, none wider than `width`."""
        pen, g = self.pen, self.pen.g
        self.snap, self.memory = snap or {}, (memory if memory is not None else self.memory) or []
        self.hits, self._side, self._body = [], [], []
        width, height = max(MIN_WIDTH, int(width)), max(14, int(height))
        now = time.time() if now is None else now
        side = width >= SIDEBAR_FROM
        main_w = width - (SIDEBAR_W + 3 if side else 2) - 1
        prompt = self._prompt(main_w)
        if not prompt and self.mode == "browse":
            prompt = self._composer(main_w, height)
        rows = height - 3                        # the brand bar, a blank line, the footer
        if self.screen == "home":
            return self._home_screen(width, rows, now, tick)
        status = self.snap.get("status") or {}
        look = len(self.snap.get("attention") or [])
        title = sides(pen.c(clip(str(status.get("text") or "No runs yet"), main_w - 18, g["ell"]), "bold"),
                      pen.c(" ! Needs a look ", "warntag") if look else "", main_w, pen)
        counts = {"work": len((self.snap.get("line") or {}).get("table_rows") or []), "runs": len(self.snap.get("runs") or [])}
        labels = [f" {t.capitalize()}{' ' + str(counts[t]) if counts.get(t) else ''} " for t in TABS]
        tabs = "  ".join(pen.c(label, "tab" if t == self.tab else "dim") for t, label in zip(TABS, labels))
        head = [title, "", tabs, ""]
        main_x, x = (SIDEBAR_W + 3 if side else 2), 0
        for t, label in zip(TABS, labels):
            self.hits.append((main_x + x, 4, main_x + x + len(label), ("tab", t)))
            x += len(label) + 2
        room = rows - len(head) - len(prompt)
        if self.mode == "detail" or (self.detail and self.mode in ("form", "confirm")):
            body = self._detail(main_w, room)
        elif self.tab == "work":
            body = self._work(main_w, room, now)
        elif self.tab == "activity":
            body = self._activity_page(main_w, room, now)
        elif self.tab == "runs":
            body = self._runs(main_w, room)
        elif self.tab == "memory":
            body = self._memory(main_w, room)
        else:
            body = self._overview(main_w, room, now, tick)
        if self.tab == "overview" and self.mode != "detail" and not self.detail:
            self.scroll = max(0, min(self.scroll, max(0, len(body) - room)))
            body = body[self.scroll: self.scroll + room]
        body = body[:room]
        main = head + prompt + body + [""] * (room - len(body))       # the task box sits on top, always in sight
        self.hits += [(main_x, 2 + len(head) + len(prompt) + i, main_x + main_w, a) for i, a in self._body if i < room]
        self.hits += [(main_x, 2 + len(head) + i, main_x + main_w, a) for i, a in self._form]
        if side:
            bar = self._sidebar(rows)
            self.hits += [(1, 2 + i, 1 + SIDEBAR_W, a) for i, a in self._side if i < rows]
            lines = [" " + bar[i] + "  " + fit(main[i], main_w, pen) for i in range(rows)]
        else:
            lines = ["  " + fit(main[i], main_w, pen) for i in range(rows)]
        return [self._brand(width), ""] + lines + [self._footer(width, now)]


def _load(root: Path, want_memory: bool):
    from . import watch
    return watch.snapshot(root), (watch.memory_entries(root) if want_memory else None)


def _home_view(root: Path | None, pen: Pen, tab: str, opener=None) -> View:
    """The view as it starts: on `root` when that is a set-up repo, else on Home (asking to set `root` up, if given)."""
    root = Path(root).resolve() if root else None
    ready = root is not None and is_set_up(root)
    known = known_projects()
    projects = ([root] if ready else []) + [p for p in known if p != root]
    view = View(root.name if ready else "", Actions(root) if ready else None, pen, tab, root=root if ready else None,
                projects=projects, open_project=opener or Actions, screen="repo" if ready else "home")
    view.nearby = ([root] if root and not ready else []) + [p for p in nearby_repos(Path.cwd(), projects) if p != root]
    return view


def _summaries(view: View) -> list[dict]:
    paths = view.projects + [p for p in view.nearby if p not in view.projects]
    return [repo_summary(p) for p in paths[:16]]


def once(root: Path | None, tab: str = "overview", width: int | None = None, height: int | None = None) -> int:
    """Print one frame and return. It writes nothing, not even the list of repos."""
    size = shutil.get_terminal_size((120, 44))
    color, uni = _plain_ok()
    view = _home_view(root, Pen(color, uni), tab)
    snap, mem = ({}, None)
    if view.screen == "home":
        view.home = _summaries(view)
    else:
        snap, mem = _load(view.root, tab == "memory")
    lines = view.render(snap, width or size.columns, height or size.lines - 1, memory=mem)
    print("\n".join(line.rstrip() for line in lines))
    return 0


def run(root: Path | None = None, tab: str = "overview") -> int:
    """The live view. One printed frame when stdout or stdin is not a terminal."""
    try:
        import select
        import termios
        import tty
    except ImportError:
        return once(root, tab)
    if not (sys.stdout.isatty() and sys.stdin.isatty()):
        return once(root, tab)
    color, uni = _plain_ok()

    def opener(path: Path) -> Actions:
        remember_project(path)
        return Actions(path)

    view = _home_view(root, Pen(color, uni), tab, opener)
    if view.root is not None:
        remember_project(view.root)
    elif root is not None:
        view._setup(Path(root))              # a folder that is not set up: offer to, on Home
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    snap, mem, err, last, tick, out, shown, home_last = {}, None, "", 0.0, 0, sys.stdout, view.root, 0.0
    try:
        tty.setcbreak(fd)
        out.write("\x1b[?1049h\x1b[?25l" + MOUSE_ON)
        while True:
            if view.root != shown:               # another repo was opened: nothing of the old one stays on screen
                shown, snap, mem, last = view.root, {}, None, 0.0
            if view.screen == "home":
                if time.monotonic() - home_last >= HOME_POLL_S or not view.home:
                    try:
                        view.home, err = _summaries(view), ""
                    except Exception as e:
                        err = f"could not read the repos: {e}"
                    home_last = time.monotonic()
            elif shown is not None and (time.monotonic() - last >= POLL_S or not snap):
                try:
                    snap, mem = _load(shown, view.tab == "memory")
                    err = ""
                except Exception as e:      # a half-written state file must not end the view
                    err = f"could not read the project: {e}"
                last = time.monotonic()
            size = shutil.get_terminal_size((120, 44))
            lines = view.render(snap if view.screen == "repo" else {}, size.columns, size.lines, tick=tick, memory=mem)
            if err:
                lines[-1] = view.pen.c(fit("  " + err, max(MIN_WIDTH, size.columns), view.pen), "failed")
            out.write("\x1b[H" + "".join(line + "\x1b[K\r\n" for line in lines[:-1]) + lines[-1] + "\x1b[K\x1b[J")
            out.flush()
            tick += 1
            ready, _, _ = select.select([fd], [], [], TICK_S)
            if not ready:
                continue
            key = os.read(fd, 4096).decode("utf-8", "ignore")
            before = (view.tab, view.screen)
            if view.key(key):
                return 0
            if (view.tab, view.screen) != before or view.message:
                last = home_last = 0.0       # a new page or an action: read again at once
    except KeyboardInterrupt:
        return 0
    finally:
        out.write(MOUSE_OFF + "\x1b[?25h\x1b[?1049l")
        out.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        if hasattr(view.actions, "close"):
            view.actions.close()
