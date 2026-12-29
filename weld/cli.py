"""`weld`: the command line (`factory` is the same program under its old name).

  weld init [path]                  write a weld.toml and a scenarios folder for a project
  weld doctor [path]                check git, the worker, authentication and the test command; warn when there are no scenarios
  weld run [path] -b "brief"        plan, review, build, evaluate, merge (gates only if asked for)
  weld run [path] -b "brief" --dry-run   plan and review only: print the spec and features, build nothing; build it later with weld resume RUN-ID
  weld resume RUN-ID [path]         carry a run on from where it stopped
  weld improve [path] [-n N | --forever]   the self-improvement loop: take the next backlog item (or ask the planner),
                                       run it, wait out usage limits and resume; logs to .weld/loop.log
  weld start [path] [--at-login]    run that loop --forever in the background, keeping the Mac awake (--at-login: under launchd)
  weld stop [path] [--at-login]     ask the running loop to stop after its current round (writes .weld/STOP;
                                       --at-login: also remove the launchd agent) (pause stops sooner, inside the round)
  weld pause [path]                 pause at the next safe point inside the round (the session in flight finishes;
                                       nothing is killed); carry on with weld start or weld resume RUN-ID
  weld status [path]                the loop's state, then every run: its phase, how long it took, evaluator rounds and cost
  weld report RUN-ID [path]         a run written up in markdown
  weld memory [path] [RUN-ID] [--n 10] [--rebuild]   what earlier runs left in .weld/memory: the newest entries,
                                       one in full, or --rebuild to write entries for runs that ended before it existed
  weld map [path]                   rebuild and print the short project map, written to .weld/map.md
  weld watch [path] [--port N]      a live read-only dashboard of the runs on http://127.0.0.1:PORT/ (default 8765)
  weld exam [path] [--features N]   test the judge: re-judge the last N merged features, clean and with known defects seeded in, and print what it caught
  weld design [path] "what the screen is for"   three designer sessions, three art directions: standalone HTML mock-ups
                                       with made-up data in docs/design/concepts/NAME/ (index.html, rationale.md, shots/);
                                       then a round-robin jury of their screenshots writes docs/design/decision.md
  weld jury A B [path] --question "..."   three fresh judge sessions compare two existing screenshots, unlabelled and
                                       in random order, against the [design] references; prints each vote and reason and the majority
  weld demo                      the whole loop on a throwaway project with a scripted worker, no model needed
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import design as designmod
from . import jury as jurymod
from . import autoexam, examscore, gitops, jobs, live, providers, tui, watch
from . import memory as memorymod
from . import projectmap
from . import tokens as tokensmod
from . import loop as loopmod
from . import pause as pausemod
from . import worker as workermod
from .budget import Budget
from .exam import comparison_lines, exams_dir, previous_exam, result_lines, run_exam
from .exam import job_result as exam_job_result
from .gates import Gates
from .project import ROLES, Project, write_template, is_set_up
from .report import report
from .pause import PausedByPerson
from .run import RESUMABLE, Factory, Stop
from .state import Store, format_duration, DELIVERED
from .worker import FakeWorker, Worker


def _project(path: str) -> Project:
    return Project.load(Path(path))


def _worker(args, project: Project):
    if getattr(args, "worker", "claude") == "fake":
        return FakeWorker(json.loads(Path(args.script).read_text()) if getattr(args, "script", None) else [])
    model = getattr(args, "model", None) or project.model
    if project.provider == providers.DEFAULT:
        return Worker(model=model)          # Claude Code, by the name tests replace with a stand-in
    return providers.make_worker(project.provider, model)


def _factory(args, project: Project) -> Factory:
    worker = _worker(args, project)
    required = set(a.strip() for a in (getattr(args, "gate", "") or "").split(",") if a.strip())
    store = Store(project.root)
    budget = Budget(getattr(args, "budget", None) or project.daily_budget_usd, store.spent_today())
    # The real worker also writes the memory summary of a run that ends. A scripted worker does not: its answers are
    # listed in order, and an extra session would take one meant for a later step. Its runs get the plain summary.
    summariser = worker if isinstance(worker, workermod.Worker) else None
    return Factory(project, worker, Gates(required), budget, model_override=getattr(args, "model", None), summariser=summariser,
                   without=getattr(args, "without", None) or (), deliver=getattr(args, "deliver", None),
                   check_baseline=not getattr(args, "no_baseline", False))


REDUCTION_NAMES = ("map", "slices", "trust")


def _without(text: str) -> list[str]:
    """Parse `--without map,slices,trust` (any subset); an unknown name is a usage error (exit 2)."""
    names = [n.strip() for n in text.split(",") if n.strip()]
    for n in names:
        if n not in REDUCTION_NAMES:
            print(f"unknown reduction '{n}': use map, slices or trust", file=sys.stderr)
            raise SystemExit(2)
    return names


def cmd_init(args):
    root = Path(args.path).resolve()
    path = write_template(root, test=args.test or "echo 'no tests yet' && exit 1")
    print(f"wrote {path} and {root / 'scenarios'}/. Edit the commands, then write a scenario or two in scenarios/.")


def scenarios_warning(p: Project) -> str | None:
    """The text doctor prints when the project has no scenarios, or None when it has some."""
    if p.scenario_files():
        return None
    folder = p.scenarios.relative_to(p.root).as_posix() if p.scenarios.is_relative_to(p.root) else str(p.scenarios)
    return (f"no scenarios found in `{folder}/`: write one or two there as markdown files (`*.md`), in plain language.\n"
            "Holdout scenarios are what the evaluator grades the work against and the builder may not edit, "
            "so without them nothing independent says the work does what you wanted.")


def role_lines(p: Project, model: str | None = None) -> list[str]:
    """One line per agent role: the model and turn limit it will use (`--model` wins over the config)."""
    return [f"  ok   {r}: model {model or p.model_for(r) or '(default)'}, max {p.max_turns_for(r)} turns" for r in ROLES]


def cmd_doctor(args):
    root = Path(args.path).resolve()
    ok = True
    def line(good: bool, text: str):
        nonlocal ok
        ok = ok and good
        print(("  ok   " if good else "  FAIL ") + text)
    line(gitops.is_repo(root), f"git repository at {root}")
    try:
        p = _project(args.path)
        line(True, f"weld.toml: project {p.name}, test `{p.test}`, {len(p.scenario_files())} scenario(s)")
        if p.deliver == "pr":
            line(gitops.has_remote(root), "delivers pull requests: a remote named origin" + ("" if gitops.has_remote(root) else " is missing (git remote add origin ...)"))
            line(shutil.which("gh") is not None, "delivers pull requests: the gh command" + ("" if shutil.which("gh") else " is not installed (https://cli.github.com)"))
        if warning := scenarios_warning(p):   # a warning, not a failure: `ok` is left alone
            print("  warn " + warning.replace("\n", "\n       "))
        code, out = Factory._sh(root, p.test, 600)
        line(code == 0, f"test command exits {code}")
        if code != 0:
            print("       " + out[-400:].replace("\n", "\n       "))
    except Exception as e:
        line(False, str(e))
        p = None
    w = Worker(model=getattr(args, "model", None) or (p.model if p else None))
    line(bool(w.available()), f"worker binary `{w.binary}` on PATH")
    passed_over = w.shadowed() if w.available() and hasattr(w, "shadowed") else []
    if passed_over:
        print(f"  note using {w.available()}, the newest; passed over: {', '.join(passed_over)}")
    if p:
        for text in role_lines(p, getattr(args, "model", None)):
            print(text)
        onoff = lambda b: "on" if b else "off"
        print(f"  ok   token reductions: project map {onoff(p.project_map)}, spec slices {onoff(p.spec_slices)}, "
              f"trust tests {onoff(p.trust_tests)} (turn one off for a run with --without map|slices|trust)")
    if w.available():
        r = w.run(root, "Reply with the single word pong.", tools=[], max_turns=1, timeout=120)
        line(r.ok and "pong" in r.text.lower(), f"worker answers: {r.text[:60] if r.ok else r.error[:200]}")
        if not r.ok and "auth" in r.error.lower():
            print("       sign in once with `claude setup-token` (sets CLAUDE_CODE_OAUTH_TOKEN for unattended runs), or export ANTHROPIC_API_KEY")
    print("all good" if ok else "fix the FAIL lines above")
    return 0 if ok else 1


def _clear_leftover_pause(root: Path) -> None:
    """A PAUSE left from earlier would stop new work at its first safe point, so it goes, and the person is told."""
    if pausemod.clear(root):
        print("removed a leftover pause request (.weld/PAUSE)")


def _paused_by_person(f: Factory, state) -> int | None:
    """When a person's pause stopped the run: say how to carry on, remove the carried-out request, and return 2."""
    if not isinstance(f.paused, PausedByPerson):
        return None
    pausemod.clear(f.p.root)
    print(f"run {state.id}: {state.phase} ({state.note or f.paused.note}); carry on with: weld resume {state.id}")
    return 2


def cmd_run(args):
    p = _project(args.path)
    _clear_leftover_pause(p.root)
    f = _factory(args, p)
    try:
        state = f.start(args.brief)
    except Stop as e:
        print(f"stopped: {e}")
        return 1
    if (code := _paused_by_person(f, state)) is not None:   # resuming at once would undo the person's pause
        return code
    if state.phase == "planning":   # start() paused: resuming at once would only fail the same way
        print(f"run {state.id}: {state.note}")
        return 2
    if args.dry_run:   # wins over --gate: the gate is asked on resume, by the flags given then
        print(f.dry_run(state))
        return 0
    state = f.resume(state)
    if (code := _paused_by_person(f, state)) is not None:
        return code
    print(f"run {state.id}: {state.phase}. Report: weld report {state.id}")
    if state.phase == "merged":
        autoexam.after_merge(p.root, state.id)
    return 0 if state.phase in DELIVERED else 2


def cmd_resume(args):
    p = _project(args.path)
    _clear_leftover_pause(p.root)
    f = _factory(args, p)
    state = f.store.load(args.run_id)
    if getattr(args, "without", None):   # a run's reductions are what it started with, or two runs could not be compared
        print("reductions are fixed when a run starts; ignoring --without")
    if state.phase in RESUMABLE:   # the CLI logs the resume; failed, stopped and merged runs are left exactly as they are
        f.store.log(state, "run.resumed", phase=state.phase, was=state.note)
        state = f.resume(state)
        if (code := _paused_by_person(f, state)) is not None:
            return code
    print(f"run {state.id}: {state.phase}" + (f" ({state.note})" if state.note else ""))
    if state.phase == "merged":
        autoexam.after_merge(p.root, state.id)
    return 0 if state.phase in DELIVERED else 2


def cmd_improve(args):
    """The Loop, with a fresh Factory on a freshly loaded weld.toml every round and after every wait."""
    _project(args.path)   # a missing or broken weld.toml fails here, before the loop writes anything
    _clear_leftover_pause(Path(args.path).resolve())
    make_factory = lambda: _factory(args, _project(args.path))
    return loopmod.Loop(Path(args.path).resolve(), make_factory, max_rounds=None if args.forever else args.n,
                        propose=args.propose).run()


def cmd_start(args):
    """Launch the loop in the background unless one already runs. A leftover STOP would end it at once, so it goes."""
    root = Path(args.path).resolve()
    _project(args.path)   # a missing or broken weld.toml fails here, in front of the person, not in loop.out
    pid = (loopmod.read_loop(root) or {}).get("pid")
    if loopmod.pid_alive(pid):
        print(f"a loop is already running (pid {pid}); stop it with: weld stop")
        return 3
    if args.at_login and sys.platform != "darwin":
        print(f"weld start --at-login needs launchd (macOS). Elsewhere, start the loop at boot with a crontab line "
              f"(crontab -e):\n  @reboot cd {root} && python3 -m weld improve . --forever")
        return 1
    loopmod.stop_file(root).unlink(missing_ok=True)
    _clear_leftover_pause(root)   # after the running-loop check, so a pause aimed at a running loop is not undone
    if args.at_login:   # RunAtLoad: launchd starts the loop now, and again at every login
        try:
            path = loopmod.install_agent(root)
        except (OSError, RuntimeError) as e:
            print(f"could not install the launchd agent: {e}")
            return 1
        print(f"launchd agent {loopmod.agent_label(root)} installed at {path}; it starts the loop now and at every login.\n"
              f"follow it with: tail -f .weld/loop.log; remove it with: weld stop --at-login")
        return 0
    pid = loopmod.launch(root)
    print(f"loop started (pid {pid}); follow it with: tail -f .weld/loop.log; stop it with: weld stop")
    return 0


def cmd_stop(args):
    """Ask the loop to stop: it looks for STOP after every round and between the chunks of a wait."""
    root = Path(args.path).resolve()
    path = loopmod.stop_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"requested by weld stop at {time.strftime('%Y-%m-%d %H:%M')}\n")
    pid = (loopmod.read_loop(root) or {}).get("pid")
    print(f"the loop (pid {pid}) will stop after the current round" if loopmod.pid_alive(pid) else "no loop is running")
    if args.at_login:
        if sys.platform != "darwin":
            print("there is no launchd agent on this platform; remove the @reboot line from your crontab (crontab -e)")
            return 0
        try:
            path = loopmod.uninstall_agent(root)
        except OSError as e:
            print(f"could not remove the launchd agent: {e}; delete it by hand from ~/Library/LaunchAgents")
            return 1
        print(f"launchd agent {loopmod.agent_label(root)} removed ({path}); the loop no longer starts at login")
    return 0


def _run_at_work(root: Path, loop_alive: bool, current_run: str | None):
    """The run a pause will stop, with its events: the loop's current run, or else the newest run still at work."""
    store = Store(root)
    if loop_alive:
        if not current_run:
            return None, []
        try:
            return store.load(current_run), store.events(current_run)
        except Exception:   # a missing or half-written run: there is nothing to name
            return None, []
    for s in reversed(store.list_runs()):
        if s.phase in ("planning", "building") and not (s.note or "").startswith("paused"):
            events = store.events(s.id)
            if pausemod.in_flight(events, s.features):
                return s, events
    return None, []


def cmd_pause(args):
    """Ask for a pause: the run stops at its next safe point, after the session or step in flight, and the loop ends."""
    root = Path(args.path).resolve()
    pausemod.request(root)
    data = loopmod.read_loop(root) or {}
    alive = loopmod.pid_alive(data.get("pid"))
    if alive and data.get("waiting_until"):
        kind = data.get("waiting_kind") or "pause"
        run = data.get("current_run")
        print(f"the loop is waiting out the {kind} and stops within a minute"
              + (f"; the run {run} stays resumable" if run else "") + "; carry on with: weld start")
        return 0
    state, events = _run_at_work(root, alive, data.get("current_run"))
    if state is None:
        print("no run is in progress; the loop will not start another round")
        return 0
    text = pausemod.pausing_text(pausemod.in_flight(events, state.features))
    what = text.removeprefix("pausing: waiting for ").removesuffix(" to finish")
    after = "weld start" if alive else f"weld resume {state.id}"
    print(f"the run {state.id} will pause when {what} finishes; carry on with: {after}")
    return 0


def cmd_status(args):
    root = Path(args.path).resolve()
    print(loopmod.status_text(root, time.time(), alive=loopmod.pid_alive))   # first, also when there are no runs
    store = Store(root)
    runs = store.list_runs()
    if not runs:
        print("no runs yet")
    loop = loopmod.read_loop(root) or {}
    waiting = bool(loop.get("waiting_until")) and loopmod.pid_alive(loop.get("pid"))
    for s in runs:
        n = store.evaluator_rounds(s.id)
        print(f"{s.id}  {s.phase:15} {format_duration(store.duration(s)):>7}  {n} round{'' if n == 1 else 's'}  ${s.cost_usd:6.2f}  {s.summary()}  {s.brief[:70]}" + (f" -- {s.note}" if s.note else ""))
        events = store.events(s.id)
        kind = (loop.get("waiting_kind") or "pause") if waiting and loop.get("current_run") == s.id else None
        line = loopmod.pause_line(root, s, events, waiting_kind=kind)   # a person's pause, pending or done, comes before the activity
        if line is None:
            line, _ = watch.activity(s.phase, s.note, events, time.time())
        if line:   # what a run in progress is doing right now, under its own line
            print("    " + line)
    now = time.time()
    # design, jury and exam work started outside a run: the last 7 days' jobs plus any still running, oldest first
    for view in reversed(jobs.recent_jobs(root, now, alive=loopmod.pid_alive)):
        print(jobs.status_line(view, now))
        if view["line"]:   # what a running job is doing right now, like a run's activity line
            print("    " + view["line"])
    score = examscore.latest(root)
    if not runs and not (store.root / "jobs").is_dir() and score is None:
        return 0   # a bare project keeps its two-line status (an existing test pins it)
    for line in examscore.status_lines(score):
        print(line)
    if not runs and not (store.root / "jobs").is_dir():
        return 0
    print(f"spent today: ${store.spent_today():.2f}")
    return 0


def cmd_report(args):
    store = Store(Path(args.path).resolve())
    print(report(store, store.load(args.run_id)))
    return 0


def cmd_tokens(args):
    """Per-role tokens for one run, or two side by side, with each run's reduction settings underneath."""
    if args.run_b and args.path == "." and Path(args.run_b).is_dir():
        args.run_b, args.path = None, args.run_b      # `weld tokens A path`: the second word is the project, not a run
    store = Store(Path(args.path).resolve(), create=False)
    for rid in [args.run_a] + ([args.run_b] if args.run_b else []):
        if not (store.dir(rid) / "state.json").exists():
            print(f"no run {rid} in {store.runs}; see weld status")
            return 1
    print(tokensmod.compare_text(store, args.run_a, args.run_b))
    return 0


MEMORY_RUN_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
NO_MEMORY = ("no memory yet: an entry is written when a run ends; for runs that ended before, run: "
             "weld memory --rebuild")


def memory_target(first: str | None, second: str | None) -> tuple[str, str | None]:
    """The project path and the RUN-ID, if any, from `weld memory [path] [RUN-ID]`. A lone argument shaped like a
    run id that is not a directory is the RUN-ID, with the project in the current directory."""
    if second is not None:
        return first or ".", second
    if first is not None and MEMORY_RUN_ID.match(first) and not Path(first).is_dir():
        return ".", first
    return first or ".", None


def _when(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(t or 0)))


def memory_head(e: dict) -> str:
    """`YYYY-MM-DD HH:MM  <outcome>  <duration>  $<cost>  <title>`: one entry's line."""
    return (f"{_when(e.get('ended'))}  {e.get('outcome', '')}  {format_duration(float(e.get('duration_s') or 0))}  "
            f"${float(e.get('cost_usd') or 0):.2f}  {e.get('title', '')}")


def memory_list_lines(lines: list[dict], n: int) -> list[str]:
    """The newest `n` entries: each head line with its summary under it, indented four spaces."""
    out = []
    for e in lines[:max(0, n)]:
        out.append(memory_head(e))
        out.append("    " + str(e.get("summary") or ""))
    return out


def memory_detail_lines(e: dict) -> list[str]:
    """One entry written out: head, summary, decisions, every verdict with its evidence, what was sent back,
    the files, the diff stat, which runs it used and which used it, and where the full timeline is."""
    out = [memory_head(e), "", str(e.get("summary") or "")]
    if e.get("note"):
        out.append(f"note: {e['note']}")
    out += ["", "decisions:"] + ([f"  - {d}" for d in e.get("decisions") or []] or ["  (none recorded)"])
    out += ["", "features:"]
    for f in e.get("features") or []:
        out.append(f"  {f.get('id')}: {f.get('title')} ({f.get('status')}, {f.get('attempts')} attempts)")
        for n, v in enumerate(f.get("verdicts") or [], 1):
            out.append(f"    attempt {n}: {'pass' if v.get('pass') else 'fail'}, score {v.get('score')}: {v.get('summary', '')}")
            for c in v.get("criteria") or []:
                out.append(f"      {'met    ' if c.get('met') else 'not met'} {c.get('n')}. {c.get('criterion', '')}".rstrip())
                if c.get("evidence"):
                    out.append(f"              evidence: {c['evidence']}")
    if not e.get("features"):
        out.append("  (no features)")
    out += ["", "sent back:"]
    for s in e.get("sent_back") or []:
        out.append(f"  {s.get('feature')} attempt {s.get('attempt')}: {s.get('summary', '')}")
        out += [f"    - {i}" for i in s.get("issues") or []]
    if not e.get("sent_back"):
        out.append("  (nothing was sent back)")
    out += ["", "files:"] + ([f"  {f}" for f in e.get("files") or []] or ["  (none recorded)"])
    if e.get("diff_stat"):
        out += ["", "diff stat:"] + ["  " + l for l in str(e["diff_stat"]).splitlines()]
    out += ["", f"used: {', '.join(e.get('used') or []) or '(none)'}",
            f"used by: {', '.join(e.get('used_by') or []) or '(none)'}",
            "", f"full timeline: weld report {e.get('id')}"]
    return out


def cmd_memory(args):
    """What the factory remembers of the runs that ended: a list, one entry in full, or a rebuild from old runs.

    The rebuild is a job (.weld/jobs/<id>/events.jsonl): its summariser sessions are logged there, never in a
    run's own log. Exits 0, or 1 for an unknown RUN-ID or a worker that cannot run, or 2 when the budget stopped it.
    """
    path, run_id = memory_target(args.path, args.run_id)
    root = Path(path).resolve()
    if args.rebuild:
        p = _project(path)
        worker = _worker(args, p)
        if not worker.available():
            print(f"the worker cannot run: `{getattr(worker, 'binary', 'claude')}` is not on PATH")
            print("run: weld doctor . (it says how to sign in)")
            return 1
        with jobs.job_context(p.root, "memory", "rebuild the memory") as job:
            result = memorymod.rebuild(p.root, worker, job, model=args.model)
            job.done({"written": result["written"], "kept": result["kept"]})
        print(f"memory rebuilt: {result['written']} written, {result['kept']} kept")
        if result.get("stopped"):
            print(f"stopped early: {result['stopped']}; run weld memory --rebuild again to carry on")
            return 2
        return 0
    if run_id is not None:
        e = memorymod.load(root, run_id) if MEMORY_RUN_ID.match(run_id) else None
        if e is None:
            print(f"no memory entry for {run_id}; list them with: weld memory")
            return 1
        print("\n".join(memory_detail_lines(e)))
        return 0
    lines = memorymod.index(root)
    if not lines:
        print(NO_MEMORY)
        return 0
    print("\n".join(memory_list_lines(lines, args.n)))
    return 0


def cmd_map(args):
    """Rebuild the project map and print it: what a session reads instead of exploring the tree."""
    root = Path(args.path).resolve()
    try:
        project = Project.load(root)
    except (FileNotFoundError, ValueError):
        project = None      # a map is still useful without a weld.toml, just without its conventions
    text = projectmap.build(root, project)
    path = projectmap.write(root, project)
    print(text, end="")
    print(f"written to {path.relative_to(root)} ({len(text)} characters)")
    return 0


def cmd_view(args):
    """The factory in the terminal: watch it, give it work, start and stop the loop."""
    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"{root} is not a directory: give the project's directory, e.g. `weld view .`", file=sys.stderr)
        return 1
    if args.no_color:
        os.environ["NO_COLOR"] = "1"
    # No folder named and this one is not set up: Home, with every repo.
    target = None if args.path == "." and not is_set_up(root) else root
    if args.once or args.width or args.height:
        return tui.once(target, args.tab, args.width, args.height)
    return tui.run(target, args.tab)


def cmd_token(args):
    """Save a sign-in for unattended work, so runs started from any shell, the app or the loop can use it."""
    path = workermod.env_file()
    if args.clear:
        path.unlink(missing_ok=True)
        print(f"removed {path}")
        return 0
    if args.check:
        saved = workermod.saved_env()
        print(f"a sign-in is saved in {path} ({', '.join(saved)})" if saved else f"nothing is saved in {path}")
        return 0 if saved else 1
    import getpass
    print("Run `claude setup-token` in another terminal and paste what it prints here. It is not shown as you paste.")
    try:
        token = getpass.getpass("token: ")
    except (EOFError, KeyboardInterrupt):
        print("\nnothing saved")
        return 1
    try:
        path = workermod.save_token(token, "ANTHROPIC_API_KEY" if token.strip().startswith("sk-ant-api") else "CLAUDE_CODE_OAUTH_TOKEN")
    except ValueError as e:
        print(f"nothing saved: {e}")
        return 1
    print(f"saved in {path}, readable only by you. Check it with: weld doctor")
    return 0


def cmd_watch(args):
    """Serve the dashboard on loopback; only a failure to bind is reported as a busy port."""
    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"{root} is not a directory: give the project's directory, e.g. `weld watch .`", file=sys.stderr)
        return 1
    try:
        server = watch.make_server(root, args.port)
    except OSError as e:
        print(f"cannot listen on 127.0.0.1:{args.port} ({e.strerror or e}): is it in use? Pick another with --port N (0 picks a free one).", file=sys.stderr)
        return 1
    port = server.server_address[1]
    stop = threading.Event()
    reloader = live.Reloader("weld", Path(live.__file__).parent)
    threading.Thread(target=live.follow, args=(server, root, reloader, stop), daemon=True).start()
    try:
        print(f"watching {root.name} at http://127.0.0.1:{port}/ (read-only; Ctrl-C to stop)", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
    if getattr(server, "restart", False):
        print(f"weld code changed: restarting on port {port}", flush=True)
        env = dict(os.environ)
        here = str(Path(live.__file__).parent.parent)
        env["PYTHONPATH"] = os.pathsep.join([here] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
        os.execve(sys.executable, [sys.executable, "-m", "weld", "watch", str(root), "--port", str(port)], env)
    return 0


def cmd_exam(args):
    """Run an exam of the judge and print its table, compared with the previous completed exam.

    Except with --dry-run, the exam is a job (.weld/jobs/<id>/events.jsonl, see weld/jobs.py): a "case n of m"
    progress before each judged case, and `job.done` with the exam id, status and scores, also when the budget or a
    pause stopped it early. Its sessions are logged in the exam's case runs only, so their cost is counted once.
    Exits 0 when the exam completes (or with --dry-run), 1 when there is nothing to examine, 2 when it stopped early.
    """
    if args.id is not None and not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", args.id):
        print(f"error: --id {args.id!r} is not an exam id: use the form YYYYMMDD-HHMMSS-xxxx (xxxx is four hex "
              f"digits), or leave --id out to get a new one", file=sys.stderr)
        return 2
    p = _project(args.path)
    budget = Budget(args.budget or p.daily_budget_usd, Store(p.root).spent_today())
    worker = _worker(args, p)
    features = p.exam_features if args.features is None else args.features
    extra = dict(exam_id=args.id, trigger=args.trigger,
                 max_tokens=p.exam_max_tokens if args.max_tokens is None else args.max_tokens)
    if args.dry_run:      # nothing is judged, so a dry run is not a job
        exam = run_exam(p.root, worker, budget, say=print, features=features, model_override=args.model,
                        dry_run=True, **extra)
    else:
        with jobs.job_context(p.root, "exam", f"exam of the last {features} merged feature(s)") as job:
            exam = run_exam(p.root, worker, budget, say=print, features=features, model_override=args.model,
                            job=job, **extra)
            job.done(exam_job_result(exam), cost_usd=float(exam.get("cost_usd") or 0))
    if not exam["features"]:
        return 1
    path = exams_dir(p.root) / exam["id"] / "exam.json"
    if args.dry_run:
        for c in exam["cases"]:
            print(f"{c['id']}  {c['kind']}  " + ("n/a" if c["outcome"] == "n/a" else c["applied"] or "unchanged"))
        print(f"dry run: nothing judged; the case list is in {path}. Run it without --dry-run to judge these cases.")
        return 0
    print(f"exam {exam['id']}: {exam['status']}" + (f" ({exam['note']})" if exam["note"] else "") + f"; results in {path}")
    for line in result_lines(exam) + comparison_lines(exam, previous_exam(p.root, exam)):
        print(line)
    return 0 if exam["status"] == "done" else 2


def design_lines(results: list[dict]) -> list[str]:
    """One line per concept: its files and pictures, or its problems."""
    lines = []
    for r in results:
        if r["ok"]:
            rel = designmod.concept_dir(Path("."), r["name"]).as_posix()
            lines.append(f"  {'kept' if r['kept'] else 'ok  '} {r['name']}: {rel}/index.html, rationale.md, "
                         f"{len(r['shots'])} screenshot(s)")
        else:
            lines.append(f"  FAIL {r['name']}: " + "; ".join(r["problems"]))
    return lines


def decide(p: Project, worker, screen: str, results: list[dict], *, again: bool = False, job=None) -> Path | None:
    """The round-robin jury after the concepts: write docs/design/decision.md, or say why no decision was made.

    An existing decision.md is kept and not judged again unless `again`, because a person may have overruled it.
    The judges use the evaluator's model. Returns the path written, or None.
    """
    path = designmod.decision_path(p.root)
    rel = designmod.DECISION.as_posix()
    if path.exists() and not again:
        print(f"  decision kept: {rel} already exists and a person may have edited it, so it was not judged again; "
              f"run `weld design --again` to judge the concepts afresh")
        return None
    why = designmod.why_no_decision(p, results)
    if why:
        print(f"  {why}")
        return None
    decision = designmod.choose(p, worker, screen, results, say=print, model=p.model_for("evaluator"), job=job)
    if decision["winner"] is None:
        print(f"  no decision was made: not one of the nine judge sessions cast a vote, so {rel} was not written; "
              f"check the worker with `weld doctor`, then run `weld design --again`")
        return None
    for s in decision["standings"]:
        print(f"  {s['name']}: {s['wins']} pair(s) won, {s['votes']} judge vote(s)")
    written = designmod.write_decision(p.root, decision)
    print(f"  winner: {decision['winner']}, written to {rel} with every judge's reason; edit that file to overrule it")
    return written


def cmd_design(args):
    """Three design concepts for one screen, each from a fresh designer session; no run, branch or commit.

    With all three photographed, a round-robin jury picks a winner into docs/design/decision.md. The command is a
    job: its progress, sessions and result go to .weld/jobs/<id>/events.jsonl (see weld/jobs.py).
    Exits 0 when all three concepts are complete and no screenshot failed, 1 otherwise, whatever the jury decided.
    """
    p = _project(args.path)
    worker = _worker(args, p)
    with jobs.job_context(p.root, "design", args.screen) as job:   # job.stopped, then re-raised, if anything raises
        results = designmod.run_design(p, worker, args.screen, say=print, model=args.model, again=args.again, job=job)
        for line in design_lines(results):
            print(line)
        if not p.screenshot:
            print("  warn no pictures were taken: set `[commands] screenshot` in weld.toml (for example "
                  "screenshot = \"python3 scripts/screenshot.py\"); it is given WELD_SCREENSHOT_PAGE=<the concept's index.html>")
        decide(p, worker, args.screen, results, again=args.again, job=job)
        job.done(designmod.job_result(p.root, results))
    ok = all(r["ok"] for r in results)
    if ok:
        print("next: open the index.html files above in a browser and compare them; commit the concepts you keep")
    else:
        print("next: fix what the FAIL lines point at if it is on your side, then run `weld design` again: "
              "it redoes only the missing or broken concepts (--again redoes all three)")
    return 0 if ok else 1


def jury_project(path: str) -> tuple[Project | None, str | None]:
    """The project at `path` for the jury, or None and a note when there is no weld.toml there."""
    root = Path(path).resolve()
    if not is_set_up(root):
        return None, (f"note: no weld.toml in {root}, so the jury runs with no references and the worker's default "
                      f"model; run it in a project that lists `[design] references` to compare against them")
    return Project.load(root), None


def cmd_jury(args):
    """Ask three fresh judges which of two existing screenshots better answers a question.

    The jury is a job: its judge progress, sessions and result go to .weld/jobs/<id>/events.jsonl under the project
    path (see weld/jobs.py); a missing image or a broken weld.toml stops it before any job is made.
    Exits 0 when there is a majority, 1 when the jury is undecided, 2 when an image is missing or weld.toml is broken.
    """
    for image in (args.a, args.b):
        if not Path(image).is_file():
            print(f"{image} does not exist: check the path, or take the screenshot first "
                  f"(for example with `weld design`), then run `weld jury` again", file=sys.stderr)
            return 2
    try:
        p, note = jury_project(args.path)
    except (ValueError, OSError) as e:
        print(f"{e}\nfix weld.toml, or run the jury from a directory without one", file=sys.stderr)
        return 2
    if note:
        print(note)
    references = []
    for ref in (p.design_references if p else []):
        if ref.is_file():
            references.append(ref)
        else:
            print(f"warn: reference {ref} does not exist, skipped; add the file or remove it from `[design] references`")
    model = args.model or (p.model_for("evaluator") if p else None)
    if args.worker == "fake":
        worker = FakeWorker(json.loads(Path(args.script).read_text()) if args.script else [])
    else:
        worker = Worker(model=model)
    root = p.root if p else Path(args.path).resolve()
    with jobs.job_context(root, "jury", args.question, total=3) as job:   # job.stopped, then re-raised, if it raises
        result = jurymod.compare(worker, args.a, args.b, args.question, references, sessions=3, model=model, job=job)
        sessions = len(result["judges"])
        winner = result["winner"]
        job.done({"winner": winner, "path": str({"A": args.a, "B": args.b}[winner]) if winner else None,
                  "votes": result["votes"][winner] if winner else 0, "tally": result["votes"], "sessions": sessions})
    for i, j in enumerate(result["judges"], 1):
        print(f"judge {i}: {j['vote']} — {j['reason']}" if j["vote"] else f"judge {i}: no vote — {j['error']}")
    print(("references shown: " + ", ".join(str(r) for r in references)) if references else "no references")
    if result["winner"]:
        path = args.a if result["winner"] == "A" else args.b
        print(f"winner: {path} ({result['votes'][result['winner']]} of {sessions})")
        return 0
    votes = result["votes"]
    print(f"undecided: no picture won a majority of the {sessions} judges "
          f"(A {votes['A']}, B {votes['B']}, no vote {sessions - votes['A'] - votes['B']})")
    print("next: read the judge lines above; if sessions failed, check the worker with `weld doctor` and run "
          "the jury again; if the votes split, sharpen the --question or choose yourself")
    return 1


def cmd_demo(args):
    """A throwaway project built end to end by a scripted worker, to see the loop without spending a token."""
    root = Path(tempfile.mkdtemp(prefix="factory-demo-"))
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=demo@weld", "-c", "user.name=demo", "commit", "-q", "--allow-empty", "-m", "start"], cwd=root, check=True)
    (root / "greet.py").write_text("def greet(name):\n    return 'Hello, ' + name\n")
    (root / "test_greet.py").write_text("from greet import greet\n\ndef test_greet():\n    assert greet('Ada') == 'Hello, Ada'\n")
    (root / "scenarios").mkdir()
    (root / "scenarios" / "polite.md").write_text("# A greeting is polite\nGiven an empty name, the greeting is 'Hello, friend' rather than 'Hello, '.\n")
    (root / "weld.toml").write_text('[project]\nname = "demo"\nscenarios = "scenarios"\n[commands]\ntest = "python3 -m pytest -q 2>/dev/null || python3 -c \\"import test_greet as t; [getattr(t, n)() for n in dir(t) if n.startswith(\'test_\')]; print(\'ok\')\\""\n[agents]\nmax_turns = 5\n')
    subprocess.run(["git", "-c", "user.email=demo@weld", "-c", "user.name=demo", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=demo@weld", "-c", "user.name=demo", "commit", "-q", "-m", "a greeting"], cwd=root, check=True)

    def build(cwd: Path, prompt: str):
        (cwd / "greet.py").write_text("def greet(name):\n    return 'Hello, ' + (name or 'friend')\n")
        (cwd / "test_greet.py").write_text("from greet import greet\n\ndef test_greet():\n    assert greet('Ada') == 'Hello, Ada'\n\ndef test_empty():\n    assert greet('') == 'Hello, friend'\n")
        subprocess.run(["git", "-c", "user.email=demo@weld", "-c", "user.name=demo", "commit", "-q", "-am", "f1: greet an empty name"], cwd=cwd, check=True)
        return "Changed greet() to fall back to 'friend'; added test_empty; tests pass."

    worker = FakeWorker([
        {"spec": "Make the greeting polite when no name is given.", "features": [{"id": "f1", "title": "Greet an empty name as 'friend'", "acceptance": ["greet('') returns 'Hello, friend'", "a test covers it"]}]},
        {"approve": True, "issues": [], "summary": "one small feature with checkable criteria; matches the brief"},
        build,
        {"pass": True, "score": 8, "issues": [], "scenarios": [{"name": "polite.md", "satisfied": True, "note": "empty name gives 'Hello, friend'"}], "summary": "does what the brief asks, with a test",
         "criteria": [{"n": 1, "met": True, "evidence": "greet.py:2 falls back to 'friend'; `python3 -c \"from greet import greet; print(greet(''))\"` prints Hello, friend"},
                      {"n": 2, "met": True, "evidence": "test_greet.py: test_empty asserts greet('') == 'Hello, friend'"}]},
    ])
    p = Project.load(root)
    f = Factory(p, worker, Gates())
    state = f.resume(f.start("Make the greeting polite when no name is given"))
    print()
    print(report(f.store, state))
    print(f"the demo project is at {root}; `git log --oneline` there shows the merge. Delete it when done.")
    return 0 if state.phase == "merged" else 1


def main(argv=None) -> int:
    prog = os.environ.get("WELD_PROG") or ("factory" if Path(sys.argv[0]).name.startswith("factory") else "weld")
    ap = argparse.ArgumentParser(prog=prog, description="A software factory: agents plan, build and judge; you approve.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("path", nargs="?", default=".")
    agentish = argparse.ArgumentParser(add_help=False)
    agentish.add_argument("--worker", choices=["claude", "fake"], default="claude")
    agentish.add_argument("--script", help="with --worker fake: a JSON file of scripted answers")
    agentish.add_argument("--model")
    agentish.add_argument("--gate", default="", help="gates where a person must say yes: spec, merge, or spec,merge (none by default)")
    agentish.add_argument("--without", type=_without, default=[], metavar="map,slices,trust",
                          help="turn token reductions off for this run only: any of map, slices, trust (comma-separated)")
    agentish.add_argument("--no-baseline", action="store_true",
                          help="start even when the test command fails before any work (for a task that is to fix the tests)")
    agentish.add_argument("--deliver", choices=["merge", "pr"],
                          help="what happens to work that passed: merge it, or pr to push the branch and open a pull request and leave main alone (default: [project] deliver, else merge)")
    agentish.add_argument("--budget",type=float, help="today's spending limit in dollars (overrides weld.toml)")

    s = sub.add_parser("init", parents=[common]); s.add_argument("--test"); s.set_defaults(fn=cmd_init)
    s = sub.add_parser("doctor", parents=[common]); s.add_argument("--model"); s.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("run", parents=[common, agentish]); s.add_argument("-b", "--brief", required=True); s.set_defaults(fn=cmd_run)
    s.add_argument("--dry-run", action="store_true", help="plan and review as usual (this still spends the planner and reviewer sessions), show the plan, and build nothing; build it later with: weld resume RUN-ID")
    s = sub.add_parser("resume", parents=[agentish]); s.add_argument("run_id"); s.add_argument("path", nargs="?", default="."); s.set_defaults(fn=cmd_resume)
    s = sub.add_parser("improve", parents=[common, agentish]); s.add_argument("--propose", action="store_true", help="ask the planner instead of taking the backlog's next item"); s.set_defaults(fn=cmd_improve)
    g = s.add_mutually_exclusive_group()
    g.add_argument("-n", type=int, default=1, help="run N rounds, then stop (default 1)")
    g.add_argument("--forever", action="store_true", help="run rounds until .weld/STOP, tests failing on main after a merge, or three rounds in a row without a merge")
    s = sub.add_parser("start", parents=[common], help="run the loop forever in the background"); s.set_defaults(fn=cmd_start)
    s.add_argument("--at-login", action="store_true", help="install a launchd agent (macOS) that runs the loop now and at every login")
    s = sub.add_parser("stop", parents=[common], help="stop the background loop after its current round"); s.set_defaults(fn=cmd_stop)
    s.add_argument("--at-login", action="store_true", help="also remove the launchd agent weld start --at-login installed")
    s = sub.add_parser("pause", parents=[common], help="pause the run at its next safe point, inside the round")
    s.set_defaults(fn=cmd_pause)
    s = sub.add_parser("status", parents=[common]); s.set_defaults(fn=cmd_status)
    s = sub.add_parser("report"); s.add_argument("run_id"); s.add_argument("path", nargs="?", default="."); s.set_defaults(fn=cmd_report)
    s = sub.add_parser("tokens", help="tokens per role for one run, or two runs side by side")
    s.add_argument("run_a"); s.add_argument("run_b", nargs="?"); s.add_argument("path", nargs="?", default=".")
    s.set_defaults(fn=cmd_tokens)
    s = sub.add_parser("memory", help="what the factory remembers of the runs that ended")
    s.add_argument("path", nargs="?", default=None, help="the project (default .); a run id alone is taken as RUN-ID")
    s.add_argument("run_id", nargs="?", default=None, metavar="RUN-ID", help="show this run's entry in full")
    s.add_argument("--n", type=int, default=10, help="list the newest N entries (default 10)")
    s.add_argument("--rebuild", action="store_true", help="write the entries of runs that ended before the memory "
                   "existed (one summariser session each, logged as a job)")
    s.add_argument("--worker", choices=["claude", "fake"], default="claude")
    s.add_argument("--script", help="with --worker fake: a JSON file of scripted summariser answers")
    s.add_argument("--model", help="the summariser's model (default: weld.toml's, else the shared one)")
    s.set_defaults(fn=cmd_memory)
    s = sub.add_parser("map", help="rebuild and print the short project map in .weld/map.md")
    s.add_argument("path", nargs="?", default="."); s.set_defaults(fn=cmd_map)
    s = sub.add_parser("watch", parents=[common]); s.add_argument("--port", type=int, default=8765); s.set_defaults(fn=cmd_watch)
    s = sub.add_parser("exam", parents=[common], help="test the judge on merged features with known defects seeded in")
    s.add_argument("--features", type=int, default=None, metavar="N",
                   help="examine the last N merged features (default 3), or [exam] features")
    s.add_argument("--id", metavar="EXAM_ID", help="the exam's id, YYYYMMDD-HHMMSS-xxxx (default: a new one)")
    s.add_argument("--trigger", choices=["manual", "auto", "gate-before", "gate-after"], default="manual",
                   help="why this exam runs (default manual)")
    s.add_argument("--max-tokens", type=int, default=None, metavar="N",
                   help="stop after the case that takes the exam past N tokens; 0 is no cap (default: [exam] max_tokens, else 2000000)")
    s.add_argument("--worker", choices=["claude", "fake"], default="claude")
    s.add_argument("--script", help="with --worker fake: a JSON file of scripted answers")
    s.add_argument("--model")
    s.add_argument("--budget", type=float, help="today's spending limit in dollars (overrides weld.toml)")
    s.add_argument("--dry-run", action="store_true", help="prepare and list the cases, judge nothing; exam.json is kept with status dry-run")
    s.set_defaults(fn=cmd_exam)
    s = sub.add_parser("design", parents=[common], help="three design concepts for one screen, as standalone HTML mock-ups")
    s.add_argument("screen", help="what the screen is for, in a sentence")
    s.add_argument("--worker", choices=["claude", "fake"], default="claude")
    s.add_argument("--script", help="with --worker fake: a JSON file of scripted answers")
    s.add_argument("--model", help="the designer's model (default: the planner's)")
    s.add_argument("--again", action="store_true", help="redo all three concepts, not only the missing or broken ones, and judge them again "
                        "even if docs/design/decision.md exists")
    s.set_defaults(fn=cmd_design)
    s = sub.add_parser("jury", help="three fresh judges compare two screenshots, blind, and report the majority")
    s.add_argument("a", metavar="A", help="the first screenshot (an existing image file)")
    s.add_argument("b", metavar="B", help="the second screenshot (an existing image file)")
    s.add_argument("path", nargs="?", default=".",
                   help="the project whose weld.toml gives [design] references and the model (default .)")
    s.add_argument("--question", required=True, help="what the judges decide, e.g. 'which better serves the dashboard?'")
    s.add_argument("--worker", choices=["claude", "fake"], default="claude")
    s.add_argument("--script", help="with --worker fake: a JSON file of scripted judge answers")
    s.add_argument("--model", help="the judges' model (default: the project's evaluator model)")
    s.set_defaults(fn=cmd_jury)
    s = sub.add_parser("demo"); s.set_defaults(fn=cmd_demo)
    s = sub.add_parser("token", help="save a Claude sign-in for unattended work (from `claude setup-token`) in ~/.weld/env")
    s.add_argument("--clear", action="store_true", help="remove the saved sign-in")
    s.add_argument("--check", action="store_true", help="say whether one is saved, without showing it")
    s.set_defaults(fn=cmd_token)
    s = sub.add_parser("view", parents=[common], help="the factory in this terminal: watch it, give it work, start and stop the loop (also what `factory` alone opens inside a project)")
    s.add_argument("--once", action="store_true", help="print one frame and exit (the default when the output is not a terminal)")
    s.add_argument("--tab", choices=tui.TABS, default=tui.TABS[0])
    s.add_argument("--width", type=int, help="with --once: columns to draw (default: the terminal's)")
    s.add_argument("--height", type=int, help="with --once: rows to draw (default: the terminal's)")
    s.add_argument("--no-color", action="store_true")
    s.set_defaults(fn=cmd_view)
    argv = sys.argv[1:] if argv is None else list(argv)
    if not argv:
        argv = ["view"]                    # the command alone: this repo, or Home
    elif argv[0] not in sub.choices and not argv[0].startswith("-") and Path(argv[0]).expanduser().is_dir():
        argv = ["view", str(Path(argv[0]).expanduser())] + argv[1:]      # `weld ~/code/app`: open that folder
    args = ap.parse_args(argv)
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
