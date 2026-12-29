"""The factory's self-running loop: its state file, its waits and its status line.

These helpers are pure or nearly so (they take `now` and the pid check as arguments), so the loop's timing
and bookkeeping can be tested without sleeping, spawning processes or depending on the host.
"""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path

from . import product, autoexam
from . import pause as pausemod
from .budget import BudgetExceeded
from .pause import PausedByPerson
from .run import RESUMABLE, Factory, Pause, Stop
from .state import state_dir, RunState, Store


def loop_json(root: Path) -> Path:
    return state_dir(Path(root)) / "loop.json"


def loop_log(root: Path) -> Path:
    return state_dir(Path(root)) / "loop.log"


def stop_file(root: Path) -> Path:
    return state_dir(Path(root)) / "STOP"


def loop_out(root: Path) -> Path:
    return state_dir(Path(root)) / "loop.out"


def read_loop(root: Path) -> dict | None:
    """The loop's state, or None when there is none or it cannot be read: a garbled file must not stop a new loop."""
    try:
        data = json.loads(loop_json(root).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_loop(root: Path, data: dict) -> None:
    """Write through a temporary file and `os.replace`, so a reader never sees half a file."""
    path = loop_json(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def pid_alive(pid) -> bool:
    """Whether a process with this pid exists. One we may not signal still exists."""
    if pid is None:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


_EPOCH = re.compile(r"\|(\d{6,10})(?!\d)")   # real ones are 10 digits; shorter ones keep small test clocks working
_RESET = re.compile(r"reset(?:s| at)?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)", re.I)


def _next_local(now: float, hour: int, minute: int) -> float:
    """The next local time hour:minute strictly after `now`."""
    base = datetime.fromtimestamp(now)
    target = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target.timestamp() <= now:
        target += timedelta(days=1)
    return target.timestamp()


def wait_seconds(error: str, now: float, tries: int) -> tuple[float, str]:
    """How long to wait out a transient pause, and why: a reset time the error names beats a guess."""
    m = _EPOCH.search(error or "")
    if m:
        return max(0.0, int(m.group(1)) - now) + 60, "reset time in the error"
    m = _RESET.search(error or "")
    if m:
        hour, minute = int(m.group(1)) % 12, int(m.group(2) or 0)
        if m.group(3).lower() == "pm":
            hour += 12
        if minute < 60:
            return _next_local(now, hour, minute) - now + 60, "reset time in the error"
    return float(min(1800, 60 * 2 ** tries)), "backoff"


def budget_wait(now: float) -> float:
    """The day's spending limit resets at local midnight: wait until just after it."""
    return _next_local(now, 0, 0) - now + 60


def keep_awake(pid: int):
    """Keep a Mac awake for as long as `pid` lives; elsewhere there is nothing standard to call, so None."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        return subprocess.Popen(["caffeinate", "-i", "-w", str(pid)])
    return None


def _argv(root: Path) -> list[str]:
    return [sys.executable, "-m", "weld", "improve", str(root), "--forever"]


def _env() -> dict:
    """PYTHONPATH finds this factory package wherever it was run from; unbuffered so loop.out is current."""
    return os.environ | {"PYTHONPATH": str(Path(__file__).resolve().parent.parent), "PYTHONUNBUFFERED": "1"}


def launch(root: Path) -> int:
    """Start `weld improve ROOT --forever` in its own session, detached from this terminal; return its pid."""
    root = Path(root)
    out = loop_out(root)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("ab") as fh:   # the child keeps its own copy of the descriptor
        proc = subprocess.Popen(_argv(root), cwd=root, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                start_new_session=True, env=_env())
    return proc.pid


def agent_label(root: Path) -> str:
    """One launchd label per project path: the dir name to read it, a hash of the path so two checkouts differ."""
    root = Path(root)
    slug = re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-") or "project"
    return f"com.software-weld.loop.{slug}-{hashlib.sha1(str(root).encode()).hexdigest()[:8]}"


def plist(root: Path) -> dict:
    """The launchd agent: start the loop at login, and again after a non-zero exit (a crash or a self-stop, which
    then finds STOP and exits 0 at once), never more than once a minute."""
    root = Path(root)
    env = _env()
    out = str(loop_out(root))
    return {"Label": agent_label(root), "ProgramArguments": _argv(root), "WorkingDirectory": str(root),
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 60,
            "StandardOutPath": out, "StandardErrorPath": out,
            "EnvironmentVariables": {"PATH": env.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
                                     "HOME": env.get("HOME", str(Path.home())), "PYTHONPATH": env["PYTHONPATH"],
                                     "PYTHONUNBUFFERED": "1"}}


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"


def install_agent(root: Path, agents_dir: Path | None = None, launchctl=_launchctl) -> Path:
    """Write the plist and (re)load it: an old copy is booted out first, so a reinstall picks up the new file."""
    root = Path(root)
    label, domain = agent_label(root), f"gui/{os.getuid()}"
    path = Path(agents_dir or LAUNCH_AGENTS) / f"{label}.plist"
    path.parent.mkdir(parents=True, exist_ok=True)
    loop_out(root).parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        plistlib.dump(plist(root), fh)
    launchctl("bootout", f"{domain}/{label}")   # fails when it was not loaded; that is fine
    r = launchctl("bootstrap", domain, str(path))
    if getattr(r, "returncode", 0) != 0:
        raise RuntimeError(f"launchctl bootstrap {domain} {path} failed: {(getattr(r, 'stderr', '') or '').strip()}; "
                           f"check the file with `plutil {path}`, then run weld start --at-login again")
    return path


def uninstall_agent(root: Path, agents_dir: Path | None = None, launchctl=_launchctl) -> Path:
    """Unload the agent and delete its plist; neither being there already is not an error."""
    label = agent_label(root)
    path = Path(agents_dir or LAUNCH_AGENTS) / f"{label}.plist"
    launchctl("bootout", f"gui/{os.getuid()}/{label}")
    path.unlink(missing_ok=True)
    return path


def _clock(ts: float, fmt: str = "%H:%M") -> str:
    return time.strftime(fmt, time.localtime(ts))


def waiting_pausing_text(kind: str | None) -> str:
    """Why a pause asked for during a wait is not instant: the wait looks again within a minute."""
    return f"pausing: the loop stops waiting out the {kind or 'pause'} within a minute"


def pause_line(root: Path, state: RunState, events: list[dict], waiting_kind: str | None = None) -> str | None:
    """What a person's pause means for one run: paused, still pausing, or None when it does not apply.
    With waiting_kind, the loop is in a wait and the pause waits for its next check, not for a step."""
    try:
        note = state.note or ""
        if pausemod.is_person_note(note):
            return "paused (" + note[len("paused "):] + ")"
        if waiting_kind and pausemod.requested(root):
            return waiting_pausing_text(waiting_kind)
        if pausemod.requested(root) and state.phase in ("planning", "building") and not note.startswith("paused"):
            return pausemod.pausing_text(pausemod.in_flight(events, state.features))
    except Exception:   # a status line must never fail on a half-written run
        return None
    return None


def _loop_pause_line(root: Path, run_id: str | None) -> str:
    """The pause part of a running loop's status line, from its current run when it can be read."""
    if run_id:
        try:
            store = Store(Path(root), create=False)
            line = pause_line(root, store.load(run_id), store.events(run_id))
            if line:
                return line
        except Exception:
            pass
    return pausemod.pausing_text([])


def status_text(root: Path, now: float, alive=pid_alive) -> str:
    """One line on the loop for `weld status`: running, stopped and why, or not running.
    A pending person's pause, or one that ended the loop, is part of the line."""
    data = read_loop(root) or {}
    if data and alive(data.get("pid")):
        line = f"loop: running (pid {data['pid']}), round {int(data.get('rounds') or 0) + 1}, run {data.get('current_run') or '-'}"
        if data.get("waiting_until"):
            line += f", waiting until {_clock(data['waiting_until'])} ({data.get('waiting_kind') or 'pause'})"
        if pausemod.requested(root):
            if data.get("waiting_until"):
                line += ", " + waiting_pausing_text(data.get("waiting_kind"))
            else:
                line += ", " + _loop_pause_line(root, data.get("current_run"))
        return line
    stopped = data.get("stopped")
    if stopped and pausemod.is_person_note(stopped.get("reason")):
        note = stopped["reason"]
        line = (f"loop: paused ({note[len('paused '):]}) after round {stopped.get('rounds', 0)}; "
                f"carry on with: weld start")
    elif stopped:
        line = (f"loop: not running; stopped after round {stopped.get('rounds', 0)} at "
                f"{_clock(stopped.get('at') or now, '%Y-%m-%d %H:%M')}: {stopped.get('reason', '')}")
    else:
        line = "loop: not running (start it with: weld start)"
    if stop_file(root).exists():
        line += " (.weld/STOP is present; weld start clears it)"
    return line


class _StopFileDuringWait(Exception):
    """STOP turned up while a pause was being waited out: the loop ends at once, the run stays current."""


class _PauseDuringWait(Exception):
    """A person asked for a pause while a wait was on: the loop ends at once, the run stays current."""

    def __init__(self, note: str):
        super().__init__(note)
        self.note = note


CHUNK = 60   # the longest single sleep: STOP and PAUSE are both checked between chunks, so `weld stop` and `weld pause` act within a minute


class Loop:
    """`weld improve` as a loop: one backlog item per round, a fresh Factory (so a re-read config) every round.

    A transient pause is waited out and the same run resumed, so its backlog item is ticked as if it never paused.
    A crash is never waited out. What it does goes to `.weld/loop.log`, its state to `loop.json`.
    """

    def __init__(self, root: Path, make_factory, *, max_rounds: int | None = None, propose: bool = False, sleep=None,
                 now=None, alive=pid_alive, awake=None, run_tests=None, say=print):
        self.root, self.make_factory, self.max_rounds, self.propose = Path(root), make_factory, max_rounds, propose
        self._sleep, self._now, self.alive, self.awake, self.say = sleep, now, alive, awake, say
        self.run_tests = run_tests or (lambda p: Factory._sh(p.root, p.test, 1800))
        self.data: dict = {}

    # time.sleep and time.time are looked up at call time, so a test that patches weld.loop.time takes effect
    def sleep(self, seconds: float) -> None:
        (self._sleep or time.sleep)(seconds)

    def now(self) -> float:
        return (self._now or time.time)()

    def log(self, text: str) -> None:
        """Lines to loop.log, written and closed at once so `tail -f` sees them now; the same text to `say`."""
        path = loop_log(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = _clock(self.now(), "%Y-%m-%d %H:%M:%S")
        with path.open("a") as fh:
            fh.write("".join(f"{stamp} {line}\n" for line in text.splitlines() or [""]))
        self.say(text)

    def save(self, **changes) -> None:
        self.data.update(changes)
        write_loop(self.root, self.data)

    def _phase(self, run_id: str | None, f=None) -> str | None:
        """The run's phase as stored now, or None when there is no such run."""
        try:
            return (f.store if f is not None else Store(self.root, create=False)).load(run_id).phase if run_id else None
        except (OSError, ValueError, TypeError):
            return None

    def _stop_reason(self) -> str | None:
        path = stop_file(self.root)
        if not path.exists():
            return None
        try:
            first = (path.read_text().splitlines() or [""])[0].strip()
        except OSError:
            first = ""
        return f"stop file: {first or '(empty)'}"

    def run(self) -> int:
        """Run rounds until a stop. Exit 0: stop file, or a bounded run that merged every round; 1: a self-stop;
        2: a bounded run with a round that did not merge; 3: another loop is running."""
        Store(self.root)   # makes .weld/ with its .gitignore first, so loop.json and loop.log never make main look dirty
        prev = read_loop(self.root) or {}
        if prev.get("pid") not in (None, os.getpid()) and self.alive(prev["pid"]):   # its loop.json is left alone
            self.log(f"another loop is running (pid {prev['pid']})")
            return 3
        self.data = {"pid": os.getpid(), "started": self.now(), "rounds": 0, "max_rounds": self.max_rounds, "misses": 0,
                     "current_run": None, "current_item": None, "waiting_until": None, "waiting_kind": None, "stopped": None}
        self.save()
        self.log(f"loop started (pid {os.getpid()}), " + ("forever" if self.max_rounds is None else f"up to {self.max_rounds} rounds"))
        self._carry_over(prev)
        keeper = (self.awake or keep_awake)(os.getpid())
        self.log(f"keeping the machine awake with caffeinate (pid {keeper.pid})" if keeper is not None
                 else "no way to keep the machine awake on this platform")
        try:
            return self._rounds()
        finally:   # however the loop ends, Ctrl-C included, the machine may sleep again
            if keeper is not None:
                keeper.terminate()
                try:   # reaped, so no zombie; no timeout, because Popen.wait(timeout) polls with time.sleep
                    keeper.wait()   # and caffeinate exits at once on SIGTERM
                except Exception:
                    pass

    def _rounds(self) -> int:
        all_merged = True
        if reason := self._stop_reason():
            return self._end(reason, 0)
        while True:
            if note := pausemod.requested(self.root):   # a person's pause: no new round starts
                return self._end(note, 0)
            outcome, self_stop = self._round(self.data["rounds"] + 1)
            if outcome in ("stop file", "paused"):   # the round has not ended, so it is not counted
                return self._end(self_stop, 0)
            all_merged = all_merged and outcome == "merged"
            self.save(rounds=self.data["rounds"] + 1)
            if self_stop:
                return self._end(self_stop, 1)
            if note := pausemod.requested(self.root):
                return self._end(note, 0)
            if self.data["misses"] >= 3:
                return self._end("three rounds in a row ended without merging", 1)
            if self.max_rounds is not None and self.data["rounds"] >= self.max_rounds:
                return self._end(f"{self.data['rounds']} rounds done", 0 if all_merged else 2)
            if reason := self._stop_reason():
                return self._end(reason, 0)

    def _carry_over(self, prev: dict) -> None:
        """Keep the previous loop's run while it can still be resumed, so a restart picks it up on its own branch.
        One merged while the loop was down gets its tick now; one that ended any other way is dropped."""
        run_id, item = prev.get("current_run"), prev.get("current_item")
        phase = self._phase(run_id)
        if phase in RESUMABLE:
            self.save(current_run=run_id, current_item=item)
        elif phase == "merged" and item:
            try:
                self.make_factory().tick_backlog(item)
            except Exception as e:   # the backlog still lists it, so a later round would redo it: say so, do not crash
                self.log(f"could not tick {item} (run {run_id} merged while the loop was down): "
                         f"{type(e).__name__}: {e}; tick it in the backlog by hand")
                return
            self.log(f"ticked {item} (run {run_id} merged while the loop was down)")

    def _end(self, reason: str, code: int) -> int:
        """Record why the loop stopped. A forever loop's self-stop also writes STOP, so a relaunch does not run on.
        A person's pause has been carried out once the loop ends, so its request file is removed."""
        if code == 1 and self.max_rounds is None:
            stop_file(self.root).write_text(reason + "\n")
        self.save(pid=None, waiting_until=None, waiting_kind=None,
                  stopped={"reason": reason, "at": self.now(), "rounds": self.data["rounds"]})
        if pausemod.is_person_note(reason):
            pausemod.clear(self.root)
            self.log(f"loop paused: {reason}; carry on with: weld start")
            return code
        tail = "; delete .weld/STOP or run weld start to clear it" if reason.startswith("stop file:") else ""
        self.log(f"loop stopped: {reason}{tail}")
        return code

    def _resume(self, f, run_id: str, R: int, after_wait: bool = False):
        state = f.store.load(run_id)
        f.store.log(state, "run.resumed", phase=state.phase, was=state.note, by="loop")
        self.log(f"round {R}: resuming run {run_id}" + (" after the wait" if after_wait else ""))
        return f.resume(state)

    def _record_pause(self, note: str) -> None:
        """Put a person's pause on the current run, so status and the event log show it. Never crashes the loop."""
        run_id = self.data.get("current_run")
        if not run_id:
            return
        try:
            store = Store(self.root, create=False)
            state = store.load(run_id)
            state.note = note
            store.save(state)
            store.log(state, "run.paused", why=note, by="person")
        except Exception as e:   # a missing or half-written run: the pause still ends the loop
            self.log(f"could not record the pause on run {run_id}: {type(e).__name__}: {e}")

    def _wait(self, R: int, paused, tries: int) -> None:
        """Wait out a Pause or the spend limit in chunks of at most a minute, looking for STOP and for a person's
        pause before each chunk and after the last, so either is seen before the next make_factory or resume."""
        if isinstance(paused, Pause):
            seconds, kind = wait_seconds(paused.error or str(paused), self.now(), tries)[0], paused.kind or "pause"
        else:
            seconds, kind = budget_wait(self.now()), "spend limit"
        until = self.now() + seconds
        self.log(f"round {R} paused ({kind}): waiting {round(seconds)}s until {_clock(until)}")
        self.save(waiting_until=until, waiting_kind=kind)
        left = seconds
        while True:
            if reason := self._stop_reason():
                raise _StopFileDuringWait(reason)
            if note := pausemod.requested(self.root):
                raise _PauseDuringWait(note)
            if left <= 0:
                break
            chunk = min(CHUNK, left)
            self.sleep(chunk)
            left -= chunk
        self.save(waiting_until=None, waiting_kind=None)

    def _propose(self, f, R: int):
        """The planner's proposal; a pause while proposing is waited out and the proposal asked for again."""
        tries = 0
        while True:
            try:
                return f, f.propose()["brief"]
            except (Pause, BudgetExceeded) as e:
                self._wait(R, e, tries)
                tries += 1
                f = self.make_factory()

    def _round(self, R: int) -> tuple[str, str | None]:
        """Start or resume one run and carry it until it merges, ends or crashes. Returns (outcome, self-stop reason)."""
        f = None
        try:
            f = self.make_factory()
            if self.data["current_run"]:
                state = self._resume(f, self.data["current_run"], R)
            else:
                item = None if self.propose else f.next_backlog_item()
                brief = item
                if item is None:
                    try:
                        f, brief = self._propose(f, R)
                    except Stop:
                        self.save(misses=self.data["misses"] + 1)
                        self.log(f"round {R} not merged (no proposal): -")
                        return "not merged", None
                try:
                    state = f.start(brief)
                finally:   # also when start raised: the run it created is the one this round is about
                    if f.last_run is not None:
                        self.save(current_run=f.last_run.id, current_item=item)
                        how = f"from the backlog: {item[:80]}" if item else f"proposed: {brief[:80]}"
                        source = "backlog" if item else ("roadmap" if product.roadmap_block(f.store.root) else "proposed")
                        f.store.log(f.last_run, "run.source", source=source)
                        self.log(f"round {R}: run {f.last_run.id} {how}")
                if not f.paused and state.phase in RESUMABLE:
                    state = f.resume(state)
            tries = 0
            while isinstance(f.paused, (Pause, BudgetExceeded)) and self._phase(state.id, f) in RESUMABLE:
                self._wait(R, f.paused, tries)
                tries += 1
                f = self.make_factory()   # a fresh config and today's spend recounted
                state = self._resume(f, state.id, R, after_wait=True)
            if isinstance(f.paused, PausedByPerson):   # never waited out; the run stays current for weld start
                return "paused", f.paused.note
            phase = self._phase(state.id, f)
        except PausedByPerson as e:   # one that escaped the engine is the same pause, not a crash
            return "paused", e.note
        except _PauseDuringWait as e:   # current_run and current_item stay, so the next loop resumes the run
            self._record_pause(e.note)
            return "paused", e.note
        except _StopFileDuringWait as e:   # current_run and current_item stay, so the next loop resumes the run
            return "stop file", str(e)
        except Stop:   # a plain Stop from start or resume (no usable plan, a gate waits): never waited out
            rid = f.last_run.id if f is not None and f.last_run is not None else self.data["current_run"]
            self.save(misses=self.data["misses"] + 1, current_run=None, current_item=None)
            self.log(f"round {R} not merged ({self._phase(rid, f) or 'stopped'}): {rid or '-'}")
            return "not merged", None
        except Exception as e:   # a crash: no wait; a run still resumable is picked up by the next round, on its branch
            rid = (f.last_run.id if f is not None and f.last_run is not None else None) or self.data["current_run"]
            keep = self._phase(rid, f) in RESUMABLE
            self.save(misses=self.data["misses"] + 1, current_run=rid if keep else None,
                      current_item=self.data["current_item"] if keep else None)
            self.log(f"round {R} crashed: {type(e).__name__}: {e}\n" + traceback.format_exc().rstrip())
            return "crashed", None
        if phase == "merged":
            if self.data["current_item"]:
                f.tick_backlog(self.data["current_item"])   # the same call and commit a run that never paused gets
            self.save(misses=0, current_run=None, current_item=None)
            self.log(f"round {R} merged: {state.id}")
            autoexam.after_merge(self.root, state.id, say=self.log)
            code, _ = self.run_tests(f.p)
            return "merged", (f"tests fail on main after merging {state.id}" if code != 0 else None)
        if phase == "pr-opened":           # delivered as a pull request: a good round; the backlog tick is on its branch
            self.save(misses=0, current_run=None, current_item=None)
            self.log(f"round {R} opened a pull request: {state.id} {state.note}")
            return "merged", None
        self.save(misses=self.data["misses"] + 1, current_run=None, current_item=None)
        self.log(f"round {R} not merged ({phase}): {state.id}")
        return "not merged", None
