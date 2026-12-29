"""The factory's loop: plan, gate, build and evaluate feature by feature, gate, merge.

Every step checkpoints the run, so `resume` can carry on from wherever it stopped: a gate that waited
for a person, the day's budget, a crash. The project under construction is never the checkout the
factory runs from: each run gets a git worktree and a branch of its own.
"""
from __future__ import annotations

import contextlib
import json
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path

from . import gitops, judgegate, memory, pause, pool, product, recall, roles, testguard
from .budget import Budget, BudgetExceeded
from .gates import Gates
from .pause import PausedByPerson
from .project import Project, config_path, first_open_item, matches_protected, open_items
from .report import pr_body
from .state import state_dir, Feature, RunState, Store, safe_feature_id
from .worker import SIGN_IN, Result, transient_kind

RETRY_DELAYS = (5, 30, 120)   # seconds to wait before retries 1, 2 and 3 of a transient worker failure: four tries in all


RESUMABLE = ("planning", "awaiting-spec", "building", "awaiting-merge")   # the phases `resume` acts on


def denial_target(tool_input) -> str:
    """What a blocked tool call aimed at: its command, file path or path, whichever comes first, cut to 200 characters."""
    if not isinstance(tool_input, dict):
        return ""
    for key in ("command", "file_path", "path"):
        if key in tool_input:
            return str(tool_input[key])[:200]
    return ""


def tamper_verdict(files: list[str]) -> dict:
    """The verdict on an attempt that changed protected paths: a fail, whatever else it did."""
    return {"pass": False, "score": 0, "issues": [f"Protected paths were changed: {', '.join(files)}. Revert them; they are off limits."],
            "summary": "tampered with protected paths"}


_AHEAD: dict[tuple[str, str], threading.Thread] = {}   # (project root, backlog item) -> the thread planning it ahead


class Stop(Exception):
    """The run cannot go on right now; the state says why and resume will pick it up."""


class Pause(Stop):
    """A transient worker failure outlasted the retries: the run stays in its phase and resume tries again.

    It keeps the worker's raw error and its kind, so a loop can read a reset time from it and say what it waits for.
    """

    def __init__(self, message: str, error: str = "", kind: str = ""):
        super().__init__(message)
        self.error, self.kind = error, kind


class Factory:
    def __init__(self, project: Project, worker, gates: Gates, budget: Budget | None = None, say=print,
                 sleep=time.sleep, model_override: str | None = None, store: Store | None = None, summariser=None, without=(),
                 clock=time.time, usage=None, exam_process=None, deliver: str | None = None, check_baseline: bool = False):
        self.check_baseline = check_baseline   # run the test command on the person's branch before any agent is started
        self.deliver = deliver  # "merge" or "pr" for this factory's runs; None means what the project says
        self.base = project    # the settings as configured; never narrowed
        self.p = project       # the settings in effect: replaced whole, never changed in place, when the pool narrows them
        self.without = frozenset(without or ())   # the CLI `--without`: reductions off for runs this factory starts
        # The worker that writes the summary of a run that ended, for its memory entry. The CLI gives the real worker;
        # without one (a scripted run, whose answers are listed in order) the plain deterministic summary is used.
        self.summariser = summariser
        self.store = store or Store(project.root)   # an exam passes its own, so case runs stay apart from real runs
        self.clock = clock
        self.usage = usage or pool.UsageLog(self.store.root).records   # now -> the usage records of the window
        self._pool_lock = threading.Lock()
        self._pool_marks: dict[str, set[str]] = {}   # run id -> the settings logged as narrowed for it
        self.exam_process = exam_process or judgegate.run_exam_process   # injectable, so tests need no subprocess
        self.worker = worker
        self.gates = gates
        self.budget = budget or Budget(project.daily_budget_usd, self.store.spent_today())
        self.say = say
        self.sleep = sleep
        self.model_override = model_override   # the CLI `--model`: beats every per-role model
        self.paused = None     # the Pause or BudgetExceeded that paused the last start/resume, so a loop knows to wait
        self.last_run = None   # the run the last start/resume worked on, known even when it raised
        self.ahead = False     # True for the second factory that plans the next item while this one builds

    # ---- the factory's own steps ----

    @contextlib.contextmanager
    def _step(self, state: RunState, name: str, **context):
        """Log `step.start`, run the body, then always log `step.done` with how long it took and how it went.

        The body fills the yielded dict with `outcome` ("ok" unless set) and result fields such as `code`.
        Without this the log goes quiet while the factory runs tests, checks, commits or waits. An exception
        still gets its `step.done` (outcome "error") and then propagates unchanged, so Stop/Pause behave as before.
        """
        self.store.log(state, "step.start", name=name, **context)
        result: dict = {"outcome": "ok"}
        t0 = time.monotonic()
        try:
            yield result
        except BaseException as e:
            result["outcome"] = "error"
            result["error"] = str(e)[:300]
            raise
        finally:
            seconds = round(max(0.0, time.monotonic() - t0), 3)
            self.store.log(state, "step.done", name=name, seconds=seconds, **context, **result)

    def _sh_step(self, state: RunState, name: str, wt: Path, cmd: str, **context) -> tuple[int, str]:
        """A shell command as a step: its exit code is logged, its output is not (that stays in the artifacts)."""
        with self._step(state, name, **context, cmd=cmd) as step:
            code, out = self._sh(wt, cmd, 1800)
            step["code"] = code
            step["outcome"] = "ok" if code == 0 else "failed"
        return code, out

    # ---- agent runs ----

    def agent(self, state: RunState, role: str, cwd: Path, prompt: str, tools: list[str], schema: dict | None = None,
              feature: str | None = None) -> Result:
        """One agent run. A transient failure (rate limit, network, timeout, auth) is tried again after a wait.

        With `feature`, the session's events name the feature it works on, so status can say "the builder on f2".
        """
        on = {} if feature is None else {"feature": feature}
        n = 1
        while True:
            self._pool_check(state)
            self.budget.check()
            self.store.log(state, "agent.start", role=role, cwd=str(cwd), **on, **{"try": n})
            self.store.artifact(state, f"{role}-{int(time.time())}.prompt.md", prompt)
            def on_activity(what: str, n: int = n) -> None:     # what the session is doing, a short line, never its output
                self.store.log(state, "agent.activity", role=role, what=what, **on, **{"try": n})

            r = self.worker.run(cwd, prompt, tools=tools, max_turns=self.p.max_turns_for(role),
                                 model=self.model_override or self.p.model_for(role),
                                 max_budget_usd=self.budget.cap_for_one_run(), schema=schema, on_activity=on_activity)
            self.budget.charge(r.cost_usd)
            state.cost_usd += r.cost_usd
            state.turns += r.turns
            kind = "" if r.ok else (transient_kind(r.error) or "")
            for d in r.denials:      # each tool call Claude Code blocked, so the person can check the rules
                self.store.log(state, "agent.denied", role=role, tool=d.get("tool", ""), tool_use_id=d.get("id", ""),
                               target=denial_target(d.get("input")), **on, **{"try": n})
            self.store.log(state, "agent.done", role=role, ok=r.ok, cost_usd=r.cost_usd, turns=r.turns, error=r.error[:500],
                           input_tokens=r.input_tokens, cached_tokens=r.cached_tokens, output_tokens=r.output_tokens,
                           transient=kind, denials=len(r.denials), **on, **{"try": n})
            self.store.artifact(state, f"{role}-{int(time.time())}.answer.md", r.text)
            self.store.save(state)
            self.say(f"  {role}: {'ok' if r.ok else 'failed'}, {r.turns} turns, ${r.cost_usd:.2f}")
            if not kind:
                return r
            if kind == "sign-in":       # nobody is signed in: a retry cannot help, and the person must be told at once
                raise Pause(f"paused: {SIGN_IN} Then: weld resume {state.id}", error=r.error, kind=kind)
            if kind == "usage limit":   # no retry can help before the allowance resets; the loop waits for the stated time
                raise Pause(f"paused: the {role} hit the plan's usage limit ({r.error[:200]}); resume with: weld resume {state.id}",
                            error=r.error, kind=kind)
            if n > len(RETRY_DELAYS):
                raise Pause(f"paused: the {role} failed with a {kind} error after {n} tries ({r.error[:200]}); resume with: weld resume {state.id}",
                            error=r.error, kind=kind)
            delay = RETRY_DELAYS[n - 1]
            self.store.log(state, "agent.retry", role=role, kind=kind, delay=delay, **on, **{"try": n})
            self.say(f"  {role}: {kind}, try {n} of {len(RETRY_DELAYS) + 1}; trying again in {delay}s")
            with self._step(state, "retry wait", role=role, wait=delay, **{"try": n}):   # the log says how long before the wait
                left = delay
                while left > 0:      # in chunks, so a person's pause is seen within a minute
                    self._safe_point(state)
                    chunk = min(60, left)
                    self.sleep(chunk)
                    left -= chunk
            n += 1

    # ---- the usage window ----

    def _pool_marks_for(self, state: RunState) -> set[str]:
        """The settings logged as narrowed for this run. The first time, they are read back from the run's own log."""
        marks = self._pool_marks.get(state.id)
        if marks is None:
            marks = set()
            for e in self.store.events(state.id):
                if e.get("event") == "pool.narrowed":
                    marks.add(str(e.get("setting")))
                elif e.get("event") == "pool.restored":
                    marks.discard(str(e.get("setting")))
            self._pool_marks[state.id] = marks
        return marks

    def _pool_check(self, state: RunState) -> None:
        """Before every agent session: narrow the settings as the factory's share of the usage window fills, pause at the share."""
        error = None
        with self._pool_lock:
            now = self.clock()
            st = pool.status(self.usage(now), now, self.base.pool_share)
            lvl = st["level"]
            new = pool.narrowed(self.base, min(lvl, 3))
            if new != self.p:
                self.p = new                   # one assignment: a lane reading self.p sees the old settings or the new, never a mix
            marks = self._pool_marks_for(state)
            changes = dict(pool._changes(self.base, min(lvl, 3)))
            resets = time.strftime("%H:%M", time.localtime(st["resets_at"])) if st["resets_at"] else ""
            pct = round(st["fraction"] * 100)
            for setting, target in changes.items():
                if setting not in marks:
                    why = f"the factory has used {pct}% of its share of this usage window (resets {resets})"
                    self.store.log(state, "pool.narrowed", setting=setting, to=target, level=lvl, fraction=round(st["fraction"], 2),
                                   resets_at=st["resets_at"], why=why, **{"from": getattr(self.base, setting)})
                    marks.add(setting)
            for setting in sorted(marks - set(changes)):
                self.store.log(state, "pool.restored", setting=setting, why="the usage window reset")
                marks.discard(setting)
            share = self.base.pool_share
            if lvl >= 4:
                msg = (f"paused: the factory has used its share ({share:.0%}) of this usage window; it carries on when the window "
                       f"resets at {resets}; resume with: weld resume {state.id}")
            elif self.ahead and lvl >= 2:
                msg = (f"paused: plan-ahead is switched off at {pct}% of the factory's share of this usage window; "
                       f"the item is planned in its turn")
            else:
                msg = ""
            if msg:
                error = Pause(msg, error=f"pool share reached; resets |{int(st['resets_at'])}", kind="pool share")
        if error is not None:
            raise error

    # ---- a pause asked for by a person ----

    def _safe_point(self, state: RunState) -> None:
        """Stop here if a person asked for a pause. The caller has saved the step just finished.

        The plan-ahead factory never pauses. The request file is left in place, so every lane in flight
        also stops at its own safe point; the CLI removes it.
        """
        if self.ahead:
            return
        note = pause.requested(self.p.root)
        if note:
            raise PausedByPerson(note)

    def _paused_by_person(self, state: RunState, e: PausedByPerson) -> None:
        """Record a person's pause. The phase and the features stay as they are, so resume carries on from here."""
        self.paused = e
        state.note = e.note
        self.store.log(state, "run.paused", why=e.note, by="person")
        self.store.save(state)
        self.say(f"{e.note}; resume with: weld start (or weld resume {state.id})")

    # ---- phases ----

    def start(self, brief: str) -> RunState:
        self.paused = None
        if not gitops.is_repo(self.p.root):
            raise RuntimeError(f"{self.p.root} is not a git repository")
        ready = self._planned_ahead(brief)
        if ready is not None:
            return ready
        state = self.store.new_run(self.p.name, brief)
        self.last_run = state
        state.scenarios_digest = self.p.scenarios_digest()
        self._set_reductions(state)
        self.store.save(state)
        self.say(f"run {state.id}: {brief}")
        try:
            self._baseline(state)       # before a token is spent: work cannot be judged by tests that already fail
            try:
                self.plan(state)
            except PausedByPerson as e:
                self._paused_by_person(state, e)   # the plan is approved and saved: resume goes on to the spec gate
            except (BudgetExceeded, Pause) as e:
                self._pause(state, e)   # the phase is still planning: resume plans again
        finally:                        # a plan that failed ends the run; its Stop still goes on up unchanged
            if state.phase in memory.ENDED:
                self._remember(state)
        return state

    def _baseline(self, state: RunState) -> None:
        """Run the test command where the person's work is. If it fails, end the run now and say what to do.

        Every build is judged by this command. When it fails before anything was built, the agents can only argue
        about why (a first run did exactly that for five rounds of planning and review, and built nothing)."""
        if not self.check_baseline:
            return
        code, out = self._sh_step(state, "baseline tests", self.p.root, self.p.test)
        if code == 0:
            return
        last = next((l.strip() for l in reversed(out.splitlines()) if l.strip()), "no output")[:200]
        state.phase = "failed"
        state.note = (f"the tests do not pass yet, before any work: `{self.p.test}` exits {code} ({last}). Weld judges every build with this "
                      f"command, so it has to pass on your branch first. Put the command that runs this project's tests in "
                      f"{config_path(self.p.root).name} under [commands] test (in the app: t), or run with --no-baseline when the "
                      f"task itself is to fix the tests.")
        self.store.log(state, "baseline.failed", code=code, cmd=self.p.test, last=last)
        self.store.save(state)
        self.say(f"stopped: {state.note}")
        raise Stop(state.note)

    # ---- token reductions ----

    def _set_reductions(self, state: RunState) -> None:
        """Fix which reductions this run uses: the project's settings minus `--without`. Resume never calls this,
        so a run behaves the same all the way through, which is what makes two runs comparable."""
        settings = {"map": self.p.project_map, "slices": self.p.spec_slices, "trust": self.p.trust_tests}
        state.reductions = {k: v and k not in self.without for k, v in settings.items()}
        self.store.log(state, "run.reductions", **state.reductions, without=sorted(self.without))

    def _on(self, state: RunState, name: str) -> bool:
        """Whether a reduction is on for this run; a run from before reductions existed uses the project settings."""
        if name in state.reductions:
            return bool(state.reductions[name])
        return {"map": self.p.project_map, "slices": self.p.spec_slices, "trust": self.p.trust_tests}[name]

    def _map_block(self, state: RunState, role: str) -> str:
        """The project map to append to a prompt; filled in by the map feature."""
        return ""

    def _spec_for(self, state: RunState, f: Feature, role: str) -> str:
        """The spec a builder or evaluator is given for feature `f`: the plan's summary plus the feature's own part, which
        costs fewer tokens than the whole spec. Falls back per feature to the whole spec, and says why in `spec.sliced`
        so a person comparing runs can see how much was really sliced."""
        whole = state.spec
        if not self._on(state, "slices"):
            why = "off for this run"
        elif not state.spec_summary:
            why = "plan has no summary"
        elif not f.spec:
            why = "feature has no spec"
        else:
            why = ""
        text = whole if why else f"Summary of the whole spec:\n{state.spec_summary}\n\nThe part of the spec for this feature:\n{f.spec}"
        self.store.log(state, "spec.sliced", feature=f.id, role=role, sliced=not why, chars=len(text), whole_chars=len(whole), why=why)
        return text

    def _with_map(self, state: RunState, role: str, text: str) -> str:
        """Append the project map block, after the memory block, when there is one."""
        block = self._map_block(state, role)
        return text + "\n\n" + block if block else text

    # ---- the factory's memory ----

    def _summarise_call(self, state: RunState):
        """The summariser's one session, as the `call` that `memory.summarise` takes.

        It is logged to the run's log (role `summariser`) and charged to the day's budget, but not to the run's own
        cost: the entry's cost is what the run cost before it ended. A spent budget, or no summariser worker, raises,
        and `memory.summarise` falls back to the plain summary.
        """
        def call(prompt: str) -> Result:
            if self.summariser is None:
                raise RuntimeError("no summariser worker")
            self.budget.check()
            self.store.log(state, "agent.start", role="summariser", cwd=str(self.p.root), **{"try": 1})
            r = self.summariser.run(self.p.root, prompt, tools=[], max_turns=3,
                                model=self.model_override or self.p.model_for("summariser"),
                                max_budget_usd=self.budget.cap_for_one_run(), schema=memory.SUMMARY_SCHEMA)
            self.budget.charge(r.cost_usd)
            self.store.log(state, "agent.done", role="summariser", ok=r.ok, cost_usd=r.cost_usd, turns=r.turns,
                           error=r.error[:500], input_tokens=r.input_tokens, cached_tokens=r.cached_tokens,
                           output_tokens=r.output_tokens, **{"try": 1})
            return r
        return call

    def _remember(self, state: RunState) -> None:
        """Write the run's memory entry now that it has ended, and note in each entry it read that this run used it.

        Not for an exam's case runs. An entry that is already final (merged or failed) is left alone, so carrying on
        a run that ended costs no new session. This never raises and never changes the run's phase or note: any
        error is logged as `memory.failed`.
        """
        if self.store.runs != self.store.root / "runs":
            return
        try:
            old = memory.load(self.p.root, state.id)
            if old is not None and old.get("outcome") != "stopped":
                return
            entry = memory.facts(self.p.root, state, self.store.events(state.id))
            entry.update(memory.summarise(self._summarise_call(state), entry, state.spec))
            entry = memory.redact(entry)
            written = memory.write(self.p.root, entry)
            if written:
                memory.mark_used(self.p.root, entry["used"], state.id)
            self.store.log(state, "memory.written", id=state.id, outcome=entry["outcome"], replaced=old is not None)
        except Exception as e:
            try:
                self.store.log(state, "memory.failed", error=str(e)[:300])
            except Exception:
                pass

    def _memory_block(self, state: RunState, role: str, text: str, feature: str | None = None) -> str:
        """What earlier runs learned that bears on `text`, to append to a prompt, or "" (and nothing logged) for none."""
        try:
            entries = recall.relevant(self.p.root, text, exclude=state.id)
        except Exception:                                  # memory is a help, never a reason for a run to stop
            return ""
        got = recall.block(entries)
        if got:
            on = {} if feature is None else {"feature": feature}
            self.store.log(state, "memory.read", role=role, ids=[e.get("id") for e in entries], **on)
        return got

    # ---- planning the next item while this one builds ----

    def _ahead_file(self) -> Path:
        return self.store.root / "planned.json"

    def _ahead_read(self) -> dict:
        try:
            d = json.loads(self._ahead_file().read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _plan_ahead(self, state: RunState) -> None:
        """While this backlog item is built, plan and review the next one, so its approved plan is waiting."""
        if not self.p.plan_ahead or self.ahead or self.p.backlog is None:
            return
        items = open_items(self.p.backlog)
        if len(items) < 2 or items[0] != state.brief:      # only for the loop's own item, and only when another follows
            return
        nxt, key = items[1], (str(self.p.root), items[1])
        if (key in _AHEAD and _AHEAD[key].is_alive()) or nxt in self._ahead_read():
            return
        other = Factory(self.base, self.worker, Gates(), self.budget, say=lambda *_: None, sleep=self.sleep,
                        model_override=self.model_override, store=self.store, summariser=self.summariser,
                        clock=self.clock, usage=self.usage)
        other.ahead = True
        head = gitops.head(self.p.root)

        def work() -> None:
            s = None
            try:
                s = other.start(nxt)
            except Exception:                              # a refused plan, a crash: the item is simply planned in its turn
                s = other.last_run
            if s is None:
                return
            if s.phase == "awaiting-spec" and not s.note:
                with self.store._lock:
                    d = self._ahead_read(); d[nxt] = {"run": s.id, "head": head}
                    self._ahead_file().write_text(json.dumps(d, indent=2))
            elif s.phase in RESUMABLE:                     # paused or half done: not left looking like a live run
                s.phase, s.note = "stopped", "planned ahead but not finished; the item is planned again in its turn"
                self.store.save(s)

        th = threading.Thread(target=work, name="plan-ahead", daemon=True)
        _AHEAD[key] = th
        self.store.log(state, "plan.ahead", item=nxt[:160])
        self.say(f"  planning the next item ahead: {nxt[:70]}")
        th.start()

    def _planned_ahead(self, brief: str) -> RunState | None:
        """The run that already planned this item while the last one was built, if its plan still fits the code."""
        if self.ahead or not self.p.plan_ahead:
            return None
        th = _AHEAD.pop((str(self.p.root), brief), None)
        if th is not None and th.is_alive():
            self.say("  waiting for the plan that was started ahead")
            th.join()
        with self.store._lock:
            d = self._ahead_read(); ent = d.pop(brief, None)
            if ent is not None:
                self._ahead_file().write_text(json.dumps(d, indent=2))
        if not ent:
            return None
        try:
            state = self.store.load(ent["run"])
        except (OSError, ValueError, KeyError):
            return None
        if state.phase != "awaiting-spec":
            return None
        backlog = str(self.p.backlog.relative_to(self.p.root)) if self.p.backlog else ""
        stale = [c for c in gitops.changed_files(self.p.root, ent["head"]) if c != backlog and c in state.spec]
        if stale:                                          # the plan names files that have changed since: plan it fresh
            state.phase, state.note = "stopped", f"planned ahead, but these files changed before it was built: {', '.join(stale[:5])}"
            self.store.save(state)
            return None
        self.paused, self.last_run = None, state
        self._set_reductions(state)
        self.store.save(state)
        self.store.log(state, "plan.reused", planned_at=ent["head"][:12])
        self.say(f"run {state.id}: {brief[:80]} (planned ahead, {len(state.features)} features)")
        return state

    REVIEW_ROUNDS = 4   # how many times a rejected spec is planned again before the run gives up
    SHRINK_FROM = 2     # from this many refusals on, the planner is told to make the plan smaller, not just fix it

    # What each of several planners working at the same time is asked to lean towards, so the plans differ.
    SLANTS = ("",
              "\n\nOf the plans that would meet the brief, prefer the one with the most features that can be built at the same time.",
              "\n\nOf the plans that would meet the brief, prefer the one with the smallest features, each plainly finishable in one session.")
    # A large plan is read by three reviewers at once, each with one concern.
    LENSES = (("size", "Review this plan for ONE thing only: size. Can one builder session finish each feature and test it? Refuse if any feature is too big, and say how to split it."),
              ("checkable", "Review this plan for ONE thing only: whether a person who did not write the code could check every acceptance criterion. Refuse if any criterion is vague or cannot be verified."),
              ("independent", "Review this plan for ONE thing only: building at the same time. Every feature whose `after` list is empty or leaves another feature out is built without that feature's code. "
                              "Refuse if two such features edit the same file or the same test file, or if a feature uses code it does not list in `after`."))

    def _parallel(self, jobs: list) -> list:
        """Run the jobs at the same time and return their results in order; one job runs inline. A pause in any is raised."""
        if len(jobs) == 1:
            return [jobs[0]()]
        out: list = [None] * len(jobs)
        errors: list[BaseException] = []

        def work(i: int) -> None:
            try:
                out[i] = jobs[i]()
            except BaseException as e:
                errors.append(e)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(len(jobs))]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        if errors:
            raise self._first_error(errors)
        return out

    @staticmethod
    def _first_error(errors: list[BaseException]) -> BaseException:
        """The error to raise once every thread has joined: a person's pause, then a pause, then the first."""
        return next((e for e in errors if isinstance(e, PausedByPerson)),
                    next((e for e in errors if isinstance(e, (Pause, BudgetExceeded))), errors[0]))

    @staticmethod
    def _features_of(data: dict) -> list[Feature]:
        ids: dict[str, str] = {}   # planner's id -> clean unique id
        used: list[str] = []
        for f in data["features"]:
            base = clean = safe_feature_id(f["id"])
            n = 1
            while clean in used:   # two ids that clean to the same text stay apart
                n += 1
                clean = f"{base}-{n}"
            used.append(clean)
            ids.setdefault(str(f["id"]), clean)
        return [Feature(id=used[i], title=f["title"], acceptance=list(f.get("acceptance", [])), visual=bool(f.get("visual")),
                        after=[ids.get(str(a)) or safe_feature_id(a) for a in f["after"]] if isinstance(f.get("after"), list) else None,
                        spec=f["spec"] if isinstance(f.get("spec"), str) else "") for i, f in enumerate(data["features"])]

    def _planner_text(self, state: RunState) -> str:
        """The planner's prompt, with what earlier runs learned about this brief after it when the memory has any."""
        text = roles.prompt("planner", name=self.p.name, test=self.p.test, protected=", ".join(self.p.protected_paths()), brief=state.brief,
                            scenarios=roles.scenarios_text(self.p))
        learned = self._memory_block(state, "planner", state.brief)
        text = text + "\n\n" + learned if learned else text
        return self._with_map(state, "planner", text)

    def _draft(self, state: RunState, feedback: str, k: int, prev: dict | None = None) -> dict:
        """One plan: {"spec", "features"} or {"error"}. With area planners, a lead splits the item and the areas are planned at once.

        `prev` is the plan a reviewer just refused. The planner is then given that plan and asked to revise it, reading only
        what the reviewer's issues need, instead of exploring the project again and writing a new plan from nothing (on
        Page to Piano, 17 Dec 2026, three fresh re-plans of one item cost about $7.78 and none was approved)."""
        slant = self.SLANTS[k % len(self.SLANTS)]
        if prev is not None:
            feedback = self._revision_text(prev) + feedback
        area = self.p.area_planners
        if area > 1 and prev is None:
            two = self._draft_by_area(state, feedback + slant, area)
            if two is not None:
                return two
        r = self.agent(state, "planner", self.p.root, self._planner_text(state) + feedback + slant, roles.planner_tools(self.p), roles.PLAN_SCHEMA)
        data = r.json() if r.ok else None
        if not data or not data.get("features"):
            return {"error": r.error or r.text[:300]}
        summary = data.get("summary")
        return {"spec": data["spec"], "features": self._features_of(data), "summary": summary if isinstance(summary, str) else ""}

    @staticmethod
    def _revision_text(prev: dict) -> str:
        """The refused plan, as the planner is asked to revise it."""
        plan = {"spec": prev.get("spec", ""), "summary": prev.get("summary", ""),
                "features": [{"id": f.id, "title": f.title, "spec": f.spec, "acceptance": f.acceptance, "visual": f.visual,
                              "after": f.after if f.after is not None else []} for f in prev.get("features", [])]}
        return ("\n\nThis is a revision. Your previous plan for this brief is below, and a reviewer refused it for the reasons "
                "that follow. Revise that plan: keep what the reviewer did not object to, change what it did. You already read "
                "the project to write it, so read only the files the reviewer's issues point at, and answer with the whole "
                "revised plan in the same JSON shape.\n\nYour previous plan:\n```json\n" + json.dumps(plan, indent=1) + "\n```")

    def _draft_by_area(self, state: RunState, extra: str, area: int) -> dict | None:
        """Two levels: a lead planner names the areas, then one planner per area writes its features at the same time.

        None when the lead sees a single area (the item is planned the ordinary way) or gives nothing usable.
        """
        lead = (self._planner_text(state) + extra +
                f"\n\nThis time do NOT write features. You are the lead planner. Split the brief into at most {area} areas that can be planned "
                "and largely built at the same time by different people: each area owns its own files and its own test files. Shared groundwork that several "
                "areas need is an area of its own that the others list in `needs`. If the brief is one small piece of work, return a single area. "
                'Answer with JSON: {"spec": "...", "areas": [{"name", "scope", "must_not_touch", "needs": []}]}.')
        r = self.agent(state, "planner", self.p.root, lead, roles.planner_tools(self.p), roles.AREAS_SCHEMA)
        data = r.json() if r.ok else None
        areas = [a for a in (data or {}).get("areas", []) if isinstance(a, dict) and a.get("name") and a.get("scope")][:area]
        if len(areas) < 2:
            return None
        names = [re.sub(r"[^a-z0-9]", "", str(a["name"]).lower()) or f"area{i + 1}" for i, a in enumerate(areas)]
        self.store.log(state, "plan.areas", areas=names)
        self.say(f"  planning {len(areas)} areas at once: {', '.join(names)}")

        def area_job(i: int):
            a, others = areas[i], "\n".join(f"- {names[j]}: {b['scope']}" for j, b in enumerate(areas) if j != i)
            text = (self._planner_text(state) + extra +
                    f"\n\nYou are planning ONE AREA of this brief, called `{names[i]}`: {a['scope']}\n"
                    f"Do not plan or touch: {a.get('must_not_touch') or 'anything that belongs to the other areas'}.\n"
                    f"The other areas, planned by others at this moment:\n{others}\n"
                    f"The lead's overall spec:\n{data.get('spec', '')}\n"
                    f"Write the spec and the features for your area only. Every feature id starts with `{names[i]}-`. "
                    "`after` may name only features of your own area.")
            return lambda: self.agent(state, "planner", self.p.root, text, roles.planner_tools(self.p), roles.PLAN_SCHEMA)

        results = self._parallel([area_job(i) for i in range(len(areas))])
        spec, feats, by_area = [str(data.get("spec", ""))], [], {}
        for i, res in enumerate(results):
            d = res.json() if res.ok else None
            if not d or not d.get("features"):
                return {"error": f"the planner for area {names[i]} gave no usable plan: {res.error or res.text[:200]}"}
            fs = self._features_of(d)
            own = set()
            for n, f in enumerate(fs):
                if not f.id.startswith(names[i] + "-"):
                    f.id = f"{names[i]}-{f.id}"
                own.add(f.id)
            for n, f in enumerate(fs):                       # inside an area, an unstated order is the written order
                f.after = [x if x in own else f"{names[i]}-{x}" for x in f.after] if f.after is not None else [g.id for g in fs[:n]]
                f.after = [x for x in f.after if x in own and x != f.id]
            by_area[names[i]] = fs
            spec.append(f"## Area: {names[i]}\n\n{d.get('spec', '')}")
        for i, a in enumerate(areas):                        # an area that needs another waits for all of that area
            need = [re.sub(r"[^a-z0-9]", "", str(x).lower()) for x in (a.get("needs") or [])]
            first = [g.id for nm in need if nm in by_area and nm != names[i] for g in by_area[nm]]
            for f in by_area[names[i]]:
                f.after = first + f.after
            feats += by_area[names[i]]
        return {"spec": "\n\n".join(spec), "features": feats}

    def _candidate(self, state: RunState, feedback: str, k: int, n: int, prev: dict | None = None) -> dict:
        """A plan and its own review, so several can be written and read at the same time."""
        c = self._draft(state, feedback, k, prev)
        if "error" not in c:
            if n == 1:                     # one plan: on the record before its review, so a pause shows what was drafted
                state.spec, state.features, state.spec_summary = c["spec"], c["features"], c.get("summary", "")
                self.store.save(state)
            c["review"] = self._review_plan(state, c["spec"], c["features"])
        return c

    def plan(self, state: RunState) -> None:
        """Plan, then have a fresh session review the plan; plan again with its issues until it approves.

        With `planners` above 1, that many plans are written and reviewed at the same time and the best approved one is
        used, so a refusal costs no extra round. Re-entered from the start when a run paused while planning or
        reviewing: the plans are written again. A half-reviewed plan was never approved, so nothing depends on it.
        """
        state.phase = "planning"
        self.store.save(state)
        feedback, prev = "", None
        for round_ in range(self.REVIEW_ROUNDS + 1):
            n = self.p.planners
            cands = self._parallel([lambda k=k: self._candidate(state, feedback, k, n, prev) for k in range(n)])
            usable = [c for c in cands if "error" not in c]
            if not usable:
                state.phase, state.note = "failed", f"the planner gave no usable plan: {cands[0]['error']}"
                self.store.save(state)
                raise Stop(state.note)
            approved = [c for c in usable if c["review"].get("approve")]
            at_once = lambda c: sum(1 for f in c["features"] if f.after == [])     # how many could start together
            pick = max(approved, key=at_once) if approved else min(usable, key=lambda c: len(c["review"].get("issues", [])))
            if n > 1:
                self.store.log(state, "plan.candidates", written=len(cands), usable=len(usable), approved=len(approved))
            review = pick["review"]
            state.spec, state.features, state.spec_summary = pick["spec"], pick["features"], pick.get("summary", "")
            self.store.artifact(state, f"spec-round{round_ + 1}.md", state.spec)
            self.store.save(state)
            if review.get("approve"):
                break
            if round_ == self.REVIEW_ROUNDS:
                state.phase, state.note = "failed", f"the reviewer did not approve the spec after {round_ + 1} rounds: {review.get('summary', '')}"
                self.store.save(state)
                raise Stop(state.note)
            prev = pick
            feedback = "\n\nA reviewer rejected your previous plan. Fix every one of these before anything else:\n" + "\n".join(f"- {i}" for i in review.get("issues", [])) + f"\nReviewer's summary: {review.get('summary', '')}"
            if round_ + 1 >= self.SHRINK_FROM:    # refused more than once: the same plan patched again is what fails a run
                feedback += (f"\n\nThis plan has now been refused {round_ + 1} times. Do not patch it; make it smaller and plainer so that it is approved. "
                             "Split every feature the reviewer calls too big into features one session can finish. Name every interface, file and command "
                             "the reviewer found unclear, and settle every contradiction in the spec's own words. Anything the brief does not strictly need "
                             "goes under a heading 'Left for a later run' in the spec and out of the features.")
            self.say(f"  spec sent back: {review.get('summary', '')[:120]}")
        state.phase = "awaiting-spec"
        self.store.artifact(state, "spec.md", state.spec)
        self.store.save(state)
        self.store.log(state, "plan.slices", summary=bool(state.spec_summary),
                       with_spec=[f.id for f in state.features if f.spec], without_spec=[f.id for f in state.features if not f.spec])
        self.store.log(state, "plan.ready", features=len(state.features))
        self._safe_point(state)                            # planning is never cut in the middle, only once the plan is on the record

    def _review(self, state: RunState) -> dict:
        return self._review_plan(state, state.spec, state.features)

    def _review_plan(self, state: RunState, spec: str, features: list[Feature]) -> dict:
        text = roles.prompt("reviewer", name=self.p.name, test=self.p.test, brief=state.brief, scenarios=roles.scenarios_text(self.p), spec=spec,
                            features="\n".join(f"- {f.id}: {f.title}{' [visual]' if f.visual else ''}{'' if f.after is None else ' [after: ' + (', '.join(f.after) or 'nothing') + ']'}\n" +"\n".join(f"    - {a}" for a in f.acceptance) for f in features))
        text = self._with_map(state, "reviewer", text)
        none = {"approve": False, "issues": ["The reviewer gave no verdict; make the spec shorter and the criteria concrete."]}

        def one(extra: str = "") -> dict:
            r = self.agent(state, "reviewer", self.p.root, text + extra, roles.reviewer_tools(self.p), roles.REVIEW_SCHEMA)
            data = r.json() if r.ok else None
            return data if data and "approve" in data else dict(none, summary=f"no review: {r.error[:200]}")

        over = self.p.review_lenses_over
        if over and len(features) > over:                    # a large plan: three reviewers at once, one concern each
            got = self._parallel([lambda x=x: one("\n\n" + x[1]) for x in self.LENSES])
            data = {"approve": all(g.get("approve") for g in got),
                    "issues": [f"[{self.LENSES[i][0]}] {s}" for i, g in enumerate(got) if not g.get("approve") for s in g.get("issues", [])],
                    "summary": " ".join(f"{self.LENSES[i][0]}: {g.get('summary', '')}" for i, g in enumerate(got) if not g.get("approve")) or "all three reviewers approve"}
            self.store.log(state, "spec.reviewed", approve=data["approve"], issues=len(data["issues"]), lenses=[x[0] for x in self.LENSES])
            return data
        data = one()
        if data.get("summary", "").startswith("no review:"):
            return data
        self.store.log(state, "spec.reviewed", approve=bool(data.get("approve")), issues=len(data.get("issues", [])))
        return data

    def resume(self, state: RunState) -> RunState:
        """Carry the run on from its phase until it is merged, waits on a person, or stops."""
        self.paused, self.last_run = None, state
        if state.phase in RESUMABLE and state.note:
            state.note = ""   # a stale "paused: ..." must not outlive the pause; whatever stops the run next sets its own
            self.store.save(state)
        try:
            while True:
                if state.phase == "planning":
                    self.plan(state)
                elif state.phase == "awaiting-spec":
                    self._spec_gate(state)
                elif state.phase == "building":
                    self._build_all(state)
                elif state.phase == "awaiting-merge":
                    self._merge_gate(state)
                else:
                    break
        except PausedByPerson as e:
            self._paused_by_person(state, e)
        except (BudgetExceeded, Pause) as e:
            self._pause(state, e)
        except Stop as e:
            self.store.log(state, "run.stopped", why=str(e))
            self.say(f"stopped: {e}")
        if state.phase in memory.ENDED:   # merged, failed or stopped: the run has ended; a pause or a wait has not
            self._remember(state)
        return state

    def _pause(self, state: RunState, e: Exception) -> None:
        """Record why the run paused. The phase is left alone, so resume carries on from it."""
        self.paused = e
        state.note = str(e)
        kind = getattr(e, "kind", "")
        extra = {}
        if kind == "pool share":
            m = re.search(r"\|(\d+)", getattr(e, "error", ""))
            extra["resets_at"] = int(m.group(1)) if m else None
            if self._still_paused(state, extra["resets_at"]):
                self.store.log(state, "pool.still_paused", why=str(e), resets_at=extra["resets_at"])
                self.store.save(state)
                self.say(f"paused: {e}")
                return
        self.store.log(state, "run.paused", why=str(e), kind=kind, **extra)
        self.store.save(state)
        self.say(f"paused: {e}. Resume with: weld resume {state.id}")

    def _still_paused(self, state: RunState, resets_at) -> bool:
        """True when the run's last pause was for the same usage window and no session has started since."""
        last = None
        for e in self.store.events(state.id):
            if e.get("event") == "run.paused":
                last = e
            elif e.get("event") == "agent.start":
                last = None
        return last is not None and last.get("kind") == "pool share" and last.get("resets_at") == resets_at

    def dry_run(self, state: RunState) -> str:
        """Stop a planned run before the spec gate and return the plan as text; `resume` builds it later without planning again."""
        self.store.log(state, "run.stopped", why="dry run: stopped before the spec gate")
        self.store.save(state)   # the phase stays awaiting-spec and no note is set, so the report has nothing stale to show
        features = "\n".join(f"  {f.id}: {f.title}\n" + "".join(f"    - {a}\n" for a in f.acceptance) for f in state.features)
        return (f"\n--- plan for run {state.id} (dry run) ---\n{state.spec}\n\nFeatures:\n{features}\n"
                f"run {state.id}: {state.phase} (dry run; nothing was built). To build it: weld resume {state.id}")

    def _spec_gate(self, state: RunState) -> None:
        summary = f"\n--- spec for run {state.id} ---\n{state.spec}\n\nFeatures:\n" + "\n".join(f"  {f.id}: {f.title}" for f in state.features)
        answer = self.gates.passes("spec", summary)
        self.store.log(state, "gate.spec", answer=answer, asked="spec" in self.gates.required)
        if answer == "no":
            state.phase, state.note = "stopped", "spec rejected"
            self.store.save(state)
            raise Stop("spec rejected")
        if answer == "wait":
            self.store.save(state)
            raise Stop(f"waiting for the spec to be approved: weld resume {state.id}")
        self._open_worktree(state)
        state.phase = "building"
        self.store.save(state)
        self._plan_ahead(state)

    def _open_worktree(self, state: RunState) -> None:
        if state.worktree and Path(state.worktree).exists():
            return
        state.branch = f"weld/{state.id}"
        path = state_dir(self.p.root) / "worktrees" / state.id
        gitops.add_worktree(self.p.root, path, state.branch)
        state.worktree = str(path)
        self.store.log(state, "worktree.created", path=str(path), branch=state.branch)
        if self.p.install:
            self.say(f"  installing: {self.p.install}")
            out = self._sh(path, self.p.install, 1800)
            self.store.artifact(state, "install.log", out[1])
        self.store.save(state)

    def _build_all(self, state: RunState) -> None:
        if self.p.parallel_builders > 1:
            self._recover_batch(state)
            while (batch := self._ready(state)):
                self._safe_point(state)
                if len(batch) == 1 and not batch[0].worktree:   # a lane kept in its own worktree is judged and landed from there
                    self._feature(state, batch[0])
                else:
                    self._build_batch(state, batch)
        else:
            while (f := state.next_feature()) is not None:
                self._safe_point(state)
                self._feature(state, f)
        state.phase = "awaiting-merge"
        self.store.save(state)

    # ---- features built at the same time ----

    def _ready(self, state: RunState) -> list[Feature]:
        """The features to build next: several only when each said what it builds on and all of that is finished.

        A feature with `after` None waits for every earlier feature, as before. Lanes kept in their own worktrees after a
        person's pause come first, together, as they were. Any other interrupted attempt is carried on alone.
        """
        over = ("passed", "failed", "skipped")
        open_ = [f for f in state.features if f.status not in over]
        if not open_:
            return []
        kept = [f for f in open_ if f.worktree]
        if kept:
            return kept
        if open_[0].status != "pending":
            return [open_[0]]
        by_id = {f.id: f for f in state.features}
        ready = []
        for i, f in enumerate(state.features):
            if f.status != "pending":
                continue
            needs = state.features[:i] if f.after is None else [by_id[a] for a in f.after if a in by_id and a != f.id]
            if all(g.status in over for g in needs):
                ready.append(f)
        return ready[:self.p.parallel_builders] or [open_[0]]   # a cycle in `after` must not stall the run

    def _feature_place(self, state: RunState, f: Feature) -> tuple[Path, str]:
        name = f"{state.id}-{safe_feature_id(f.id)}"
        return state_dir(self.p.root) / "worktrees" / name, f"weld/{name}"

    def _drop_place(self, state: RunState, f: Feature) -> None:
        path, branch = self._feature_place(state, f)
        gitops.remove_worktree(self.p.root, path)
        gitops.git(self.p.root, "branch", "-D", branch, check=False)
        f.worktree = ""

    def _build_batch(self, state: RunState, batch: list[Feature]) -> None:
        """Build and judge several features at once, each in a worktree of its own cut from the run's branch, then combine them."""
        run_wt = Path(state.worktree)
        for f in batch:
            path, branch = self._feature_place(state, f)
            if f.worktree and Path(f.worktree).exists():  # a lane kept after a pause carries on in the worktree it has
                continue
            self._drop_place(state, f)                   # nothing stale from an interrupted batch
            gitops.add_worktree(run_wt, path, branch)      # from the run branch as it stands now
            f.worktree = str(path)
            if self.p.install:
                self._sh(path, self.p.install, 1800)
        self.store.log(state, "batch.start", features=[f.id for f in batch])
        self.store.save(state)
        self.say(f"building {len(batch)} features at once: {', '.join(f.id for f in batch)}")
        errors: list[BaseException] = []

        def work(f: Feature) -> None:
            try:
                self._feature(state, f, Path(f.worktree))
            except BaseException as e:                     # a pause or a stop in one must not kill the others mid-write
                errors.append(e)

        threads = [threading.Thread(target=work, args=(f,), name=f"builder-{f.id}") for f in batch]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if errors:                                         # the places stay; resume lands what passed and drops the rest
            raise self._first_error(errors)
        for f in batch:
            self._land(state, f)
        self.store.log(state, "batch.done", features={f.id: f.status for f in batch})

    def _land(self, state: RunState, f: Feature) -> None:
        """Bring a feature built in its own worktree onto the run's branch; if it does not combine, it is built again on top."""
        run_wt = Path(state.worktree)
        path, branch = self._feature_place(state, f)
        if f.status == "passed":
            before = gitops.head(run_wt)
            same_tree = gitops.git(run_wt, "merge-base", "HEAD", branch) == before   # nothing landed since it was cut
            why = ""
            try:
                gitops.merge(run_wt, branch, f"{f.id}: {f.title[:60]} (built in parallel)")
            except RuntimeError:
                gitops.git(run_wt, "merge", "--abort", check=False)
                why = "It edits the same lines as another feature that was built at the same time and has already been combined."
            if not why and not same_tree:                  # judged alone; now check it together with what landed before it
                code, out = self._sh_step(state, "test command", run_wt, self.p.test, feature=f.id, combined=True)
                if code != 0:
                    why = f"Combined with the features built at the same time, the test command `{self.p.test}` exits {code}:\n{out[-1500:]}"
            if why:
                gitops.reset_to(run_wt, before)
                f.status, f.after = "pending", None        # next time alone, on top of everything that landed
                f.attempts = max(0, f.attempts - 1)        # the builder did its job; this one is not held against it
                f.verdicts.append({"pass": False, "score": 0, "scenarios": [], "summary": "passed alone, did not combine",
                                   "issues": [why + " Build this feature again on the branch as it is now, which already contains those features."]})
                self.store.log(state, "feature.unlanded", feature=f.id, why=why[:300])
                self.say(f"{f.id} did not combine; it will be built again on top")
            else:
                self.store.log(state, "feature.landed", feature=f.id, head=gitops.head(run_wt))
        self._drop_place(state, f)
        self.store.save(state)

    def _recover_batch(self, state: RunState) -> None:
        """After an interruption: land what had passed in its own worktree, keep a lane that stopped at a safe point, and put
        the rest back to be built again.

        A lane in `evaluating` whose worktree still exists stopped after its builder or after a verdict. It keeps its
        worktree, branch, status, base and attempts. With a base it goes straight to judgement; without one it starts its
        next attempt in the same worktree.
        """
        for f in state.features:
            if not f.worktree:
                continue
            if f.status == "passed" and Path(f.worktree).exists():
                self._land(state, f)
                continue
            if f.status == "evaluating" and Path(f.worktree).exists():
                self.store.log(state, "feature.kept", feature=f.id, worktree=f.worktree, base=f.base)
                continue
            if f.status in ("building", "evaluating"):
                if f.base:
                    f.attempts = max(0, f.attempts - 1)    # the interrupted attempt is not counted
                f.status, f.base = "pending", ""
            self._drop_place(state, f)
            self.store.save(state)

    def _feature(self, state: RunState, f: Feature, wt: Path | None = None) -> None:
        wt = wt or Path(state.worktree)
        while f.status not in ("passed", "failed", "skipped"):
            if not f.base:
                # A new attempt. This is the only place where running out of attempts is decided.
                if f.attempts >= self.p.max_attempts:
                    f.status = "failed"
                    self.store.log(state, "feature.failed", feature=f.id, why="attempts exhausted")
                    self.store.save(state)
                    self.say(f"{f.id} failed after {f.attempts} attempts")
                    return
                f.attempts += 1
                f.base = gitops.head(wt)
                f.status = "building"
                self.store.save(state)                     # before the builder runs, so a crash during it leaves the base in state.json
                self.say(f"{f.id}: {f.title} (attempt {f.attempts})")
            else:
                # The attempt was interrupted (the budget, a crash): carry it on, do not count it again.
                self.store.log(state, "feature.continued", feature=f.id, attempt=f.attempts, status=f.status)
                self.say(f"{f.id}: {f.title} (attempt {f.attempts}, continued)")
            if f.status != "evaluating":                   # an attempt interrupted while being judged is not built again
                feedback = ""
                if f.verdicts:
                    last = f.verdicts[-1]
                    feedback = "The evaluator failed the last attempt. Fix these before anything else:\n" + "\n".join(f"- {i}" for i in last.get("issues", [])) + f"\n\nEvaluator's summary: {last.get('summary', '')}"
                text = roles.prompt("builder", name=self.p.name, test=self.p.test, checks="; ".join(self.p.check) or "none", protected=", ".join(self.p.protected_paths()),
                                    spec=self._spec_for(state, f, "builder"), feature_id=f.id, feature_title=f.title, acceptance="\n".join(f"- {a}" for a in f.acceptance), feedback=feedback)
                learned = self._memory_block(state, "builder", "\n".join([state.brief, f.title, *f.acceptance, state.spec]), feature=f.id)
                if learned:
                    text += "\n\n" + learned
                text = self._with_map(state, "builder", text)
                self.agent(state, "builder", wt, text, roles.builder_tools(self.p), feature=f.id)
                with self._step(state, "commit", feature=f.id) as step:
                    sha = gitops.commit_all(wt, f"{f.id}: builder's uncommitted work")   # whatever it left uncommitted still counts
                    step["sha"] = sha or ""                # "" means there was nothing to commit
                if sha:
                    self.store.log(state, "builder.autocommit", sha=sha)
                tampered = self._tampering(wt, f.base)     # everything since the attempt began, also what was committed before an interruption
                if tampered:
                    verdict = tamper_verdict(tampered)
                    self.store.log(state, "feature.tampered", feature=f.id, files=tampered)
                    gitops.reset_to(wt, f.base)            # the whole attempt is thrown away, not just the protected files
                    f.verdicts.append(verdict)
                    f.base = ""                            # the attempt ended with a verdict
                    self.store.save(state)
                    self._safe_point(state)
                    continue
                f.status = "evaluating"
                self.store.save(state)
                self._safe_point(state)                    # the builder's work is committed and checked; resume goes to judgement
            verdict = self._evaluate(state, f, f.base, wt)
            f.verdicts.append(verdict)
            base = f.base                                  # kept for feature.passed: the commits a merged feature spans
            f.base = ""                                    # the attempt ended with a verdict
            if verdict.get("pass"):
                f.status = "passed"
                self.store.log(state, "feature.passed", feature=f.id, score=verdict.get("score"), base=base, head=gitops.head(wt))
                self.say(f"{f.id} passed, score {verdict.get('score')}/10")
            else:
                self.say(f"{f.id} failed evaluation: {verdict.get('summary', '')[:120]}")
            self.store.save(state)
            self._safe_point(state)

    def _tampering(self, wt: Path, base: str) -> list[str]:
        changed = gitops.changed_files(wt, base)
        pats = self.p.protected_paths()
        return [path for path in changed if matches_protected(path, pats)]

    def _check_scenarios(self, state: RunState) -> None:
        """Stop the run if the main checkout's scenarios changed since it started."""
        now = self.p.scenarios_digest()
        if not state.scenarios_digest or state.scenarios_digest == now:   # older runs and exam cases have no digest
            return
        state.phase = "stopped"
        state.note = (f"the holdout scenarios changed during run {state.id}, so the work was judged against other scenarios. "
                      f"Start a new run with: weld run (branch {state.branch} is kept)")
        self.store.log(state, "scenarios.changed", old=state.scenarios_digest, new=now)
        self.store.save(state)
        raise Stop(state.note)

    def _evaluate(self, state: RunState, f: Feature, base: str, wt: Path | None = None) -> dict:
        self._check_scenarios(state)
        wt = wt or Path(state.worktree)
        code, out = self._sh_step(state, "test command", wt, self.p.test, feature=f.id)
        self.store.artifact(state, f"{f.id}-attempt{f.attempts}-test.log", out)
        test_result = f"exit code {code}" + ("" if code == 0 else f"; last lines:\n{out[-1500:]}")
        if code != 0:
            return {"pass": False, "score": 0, "issues": [f"The test command `{self.p.test}` exits {code}. Make it pass:\n{out[-1500:]}"], "scenarios": [], "summary": "tests fail"}
        for c in self.p.check:
            ccode, cout = self._sh_step(state, "check command", wt, c, feature=f.id)
            if ccode != 0:
                return {"pass": False, "score": 0, "issues": [f"The check `{c}` exits {ccode}:\n{cout[-1500:]}"], "scenarios": [], "summary": f"check failed: {c}"}
        results, report = self._scenario_checks(state, f, wt)
        bad = next((r for r in results if r["code"] != 0), None)
        if bad:
            names = list(dict.fromkeys(r["scenario"] for r in results if r["code"] != 0))
            issues = [f"The scenario check `{r['cmd']}` from scenarios/{r['scenario']} exits {r['code']}. The factory ran it in your worktree; make it exit 0. Last output:\n{r['output'][-1500:]}"
                      for r in results if r["code"] != 0]
            verdict = {"pass": False, "score": 0, "issues": issues,
                       "scenarios": [{"name": n, "satisfied": False, "note": "a check command of this scenario failed"} for n in names],
                       "summary": f"scenario check failed: {names[0]}"}
            return self._match_scenarios(verdict)
        changes = [c for c in testguard.changed_tests(wt, base)
                   if c["change"] == "deleted" or not testguard.only_appends_tests(wt, base, c["path"])]
        why_tests = testguard.reasons(wt, base) if changes else {}
        unexplained = [c for c in changes if c["path"] not in why_tests]
        if unexplained:
            issues = [f"The existing test {c['path']} was {c['change']}. Restore the test, or add a commit whose message has the line "
                      f"`Test-change: {c['path']}: <why>`." for c in unexplained]
            return {"pass": False, "score": 0, "issues": issues, "scenarios": [], "summary": "existing tests changed without a reason"}
        acceptance = list(f.acceptance)
        if changes:
            test_result += "\n\n" + testguard.judge_text(changes, why_tests)
            acceptance.append(testguard.CRITERION)
        if report:                                         # the evaluator prompt only says the test command ran, so this describes itself
            test_result += "\n\n" + report
        shots_dir = None
        shoot, why, touched = self._visual_reason(f, wt, base)
        visual = f.visual or bool(touched)
        if self.p.screenshot and shoot:
            if touched and not f.visual:
                self.store.log(state, "screenshot.visual_paths", feature=f.id, attempt=f.attempts, files=touched)
            scode, sout, paths = self._screenshots(state, f, wt)
            if scode != 0:
                return {"pass": False, "score": 0, "issues": [f"The screenshot command `{self.p.screenshot}` exits {scode} in your worktree. "
                                                              f"It runs the worktree's own code; make it exit 0:\n{sout[-1500:]}"],
                        "scenarios": [], "summary": "screenshot command failed"}
            test_result += "\n\n" + roles.screenshots_text(paths, sout, visual=visual)
            shots_dir = paths[0].parent if paths else None
        elif self.p.screenshot:
            self.store.log(state, "screenshot.skipped", feature=f.id, attempt=f.attempts, why=why)
        trust = self._on(state, "trust")
        if trust:
            test_result += "\n\n" + roles.trust_text(self.p)
        test_result += "\n\n" + roles.allowed_commands_text(self.p, wt, base[:12], trust=trust)   # the prompt file is protected
        test_result += "\n\n" + roles.criteria_text(acceptance)                   # so the JSON shape it names is corrected here
        text = roles.prompt("evaluator", name=self.p.name, test=self.p.test, checks="; ".join(self.p.check) or "none", test_result=test_result,
                            spec=self._spec_for(state, f, "evaluator"), feature_id=f.id, feature_title=f.title,
                            acceptance="\n".join(f"{i}. {a}" for i, a in enumerate(acceptance, 1)),
                            commits=gitops.log_oneline(wt, base) or "(none)", files="\n".join(gitops.changed_files(wt, base)) or "(none)",
                            scenarios=roles.scenarios_text(self.p), base=base[:12])
        text = self._with_map(state, "evaluator", text)
        tools = roles.evaluator_tools(self.p, shots_dir=shots_dir, worktree=wt, trust=trust)
        self._safe_point(state)                            # the factory's steps are done; on resume they run again, then the evaluator
        r = self.agent(state, "evaluator", wt, text, tools, roles.VERDICT_SCHEMA, feature=f.id)
        data = r.json() if r.ok else None
        if not data or "pass" not in data:
            return {"pass": False, "score": 0, "issues": ["The evaluator gave no verdict; build again and keep the change small and well described."], "scenarios": [], "summary": f"no verdict: {r.error[:200]}"}
        missing = roles.missing_criteria(data, acceptance)
        data = roles.judge_criteria(data, acceptance)   # the factory computes pass and score; the evaluator's are kept as its opinion
        if data.get("unusable"):                           # an ordinary failed attempt, like no verdict at all
            self.store.log(state, "verdict.unusable", feature=f.id, missing=missing)
        if visual and shots_dir is not None:            # the factory enforces the rubric, not the evaluator's own pass
            data = roles.enforce_rubric(data)
        self._self_test(state, f, data, r, tools, trusted=trust)
        return self._match_scenarios(data)

    def _visual_reason(self, f: Feature, wt: Path, base: str) -> tuple[bool, str, list[str]]:
        """Decide whether this attempt is screenshotted: the feature is marked visual, or its diff touches `[commands] visual_paths`.

        Returns (take screenshots?, why, the changed files that match visual_paths).
        """
        pats = self.p.visual_paths
        touched = [c for c in gitops.changed_files(wt, base) if matches_protected(c, pats)]
        if f.visual:
            return True, "marked visual", touched
        if touched:
            return True, "the diff touches [commands] visual_paths: " + ", ".join(touched), touched
        return False, ("not marked visual, and the diff touches none of [commands] visual_paths "
                       f"({', '.join(pats) or 'none'})"), []

    def _self_test(self, state: RunState, f: Feature, data: dict, r: Result, tools: list[str], trusted: bool = False) -> None:
        """Record in the verdict whether the evaluator ran the test command itself, and flag a pass given without that run.

        A denied command is an entry of r.commands whose id equals the id of an entry in r.denials (ids only, never text).
        `ran`: some command that was not denied contains `p.test` as a substring (so `cd <wt> && …`, `2>&1` and `| tail` count).
        `possible`: the test command is not blank and the evaluator's tools allow it (roles.allows).
        `denied`: the text of the denied commands that contain the test command.
        With trust on, a non-denied command containing `test_one` (a single test module) also counts as `ran`;
        `trusted` records that the evaluator was told the factory's run is authoritative.
        A pass with `possible` and not `ran` gets `unverified: True` and a `verdict.unverified` event. The pass still stands.
        """
        test = self.p.test
        denied_ids = {d.get("id") for d in r.denials if isinstance(d, dict)}
        commands = [c for c in r.commands if isinstance(c, dict) and isinstance(c.get("command"), str)]
        one = self.p.test_one if trusted else None
        ran = bool(test) and any(test in c["command"] or bool(one and one in c["command"])
                                 for c in commands if c.get("id") not in denied_ids)
        denied = [c["command"] for c in commands if c.get("id") in denied_ids and test and test in c["command"]]
        possible = bool(test.strip()) and roles.allows(tools, test)
        data["self_test"] = {"ran": ran, "possible": possible, "denied": denied, "trusted": trusted}
        if data.get("pass") and possible and not ran:
            data["unverified"] = True
            self.store.log(state, "verdict.unverified", feature=f.id, blocked=bool(denied))

    def _screenshots(self, state: RunState, f: Feature, wt: Path) -> tuple[int, str, list[Path]]:
        """Run `[commands] screenshot` in the worktree with the attempt's shots directory, so the judge can look at the product.

        Old PNGs are removed first: a resumed attempt must never show pictures of an earlier build.
        Returns the exit code, the output and the absolute paths of the PNGs written, sorted.
        """
        shots = (self.store.dir(state.id) / f"{f.id}-attempt{f.attempts}-shots").resolve()
        shots.mkdir(parents=True, exist_ok=True)
        for old in shots.glob("*.png"):
            old.unlink()
        code, out = self._sh_step(state, "screenshot command", wt, f"{self.p.screenshot} {shlex.quote(str(shots))}", feature=f.id)
        self.store.artifact(state, f"{f.id}-attempt{f.attempts}-screenshot.log", out)
        return code, out, sorted(shots.glob("*.png"))

    def _scenario_checks(self, state: RunState, f: Feature, wt: Path) -> tuple[list[dict], str]:
        """Run the ```check commands of the scenarios in the worktree; the first failure ends that scenario, not the rest.

        Returns the results (scenario, cmd, code, output) and a text report; both empty when no scenario has checks.
        Nothing is stored beyond the artifact and events, so a resumed attempt simply runs them again.
        """
        results: list[dict] = []
        for name, cmds in self.p.scenario_checks():
            for cmd in cmds:
                code, out = self._sh_step(state, "scenario check", wt, cmd, feature=f.id, scenario=name)
                results.append({"scenario": name, "cmd": cmd, "code": code, "output": out})
                self.store.log(state, "scenario.check", feature=f.id, scenario=name, cmd=cmd, code=code, output=out[-500:])
                if code != 0:
                    break
        if not results:
            return [], ""
        lines = ["Scenario checks the factory ran itself:"]
        for r in results:
            lines.append(f"- {r['scenario']}: `{r['cmd']}` exit code {r['code']}" + f"; output tail:\n{r['output'][-500:].rstrip() or '(no output)'}")
        report = "\n".join(lines)
        self.store.artifact(state, f"{f.id}-attempt{f.attempts}-scenario-checks.log",
                            "\n".join(f"$ {r['cmd']}  [{r['scenario']}]  exit {r['code']}\n{r['output']}" for r in results))
        return results, report

    def _match_scenarios(self, verdict: dict) -> dict:
        """Name the scenario file each entry means, and keep the text of an unsatisfied one as it was when judged."""
        scenarios = verdict.get("scenarios") or []
        for entry in scenarios if isinstance(scenarios, list) else []:
            if not isinstance(entry, dict):
                continue
            entry["file"] = self.p.match_scenario(entry.get("name"))
            if entry["file"] is not None and not entry.get("satisfied"):
                try:
                    entry["text"] = (self.p.scenarios / entry["file"]).read_text().strip()
                except (OSError, UnicodeDecodeError):
                    pass
        return verdict

    def _resolution_problem(self, wt: Path, main_sha: str) -> str:
        """Why the resolver's work in `wt` is not acceptable, or "" when it is. Commits what the resolver left uncommitted."""
        left = gitops.unmerged_files(wt)
        if left:
            return f"the resolver left conflicted files: {', '.join(left)}"
        gitops.commit_all(wt, "resolve merge of main: uncommitted work")   # also concludes a resolved but uncommitted merge
        if not gitops.is_ancestor(wt, main_sha):
            return f"the resolver did not merge {main_sha[:12]} into the branch"
        changed = gitops.git(wt, "diff", "--name-only", main_sha, "HEAD").splitlines()   # only what would land on main
        bad = [c for c in changed if c and matches_protected(c, self.p.protected_paths())]
        if bad:
            return f"the resolver changed protected paths: {', '.join(bad)}"
        return ""

    def _resolve_conflict(self, state: RunState, files: list[str]) -> None:
        """A fresh builder merges main into the run's branch and resolves the conflicts; the factory checks it and has it judged.

        Returns with `state.resolving` still set after a judged pass (the caller clears it). A failed or unjudged
        resolution is dropped and raises Stop; an exception that escapes leaves the marker set so the next resume drops the work.
        """
        wt = Path(state.worktree)
        main = gitops.current_branch(self.p.root)
        main_sha = gitops.head(self.p.root)
        before = gitops.head(wt)
        state.resolving = before
        self.store.log(state, "merge.resolve_start", files=files, before=before, main=main_sha)
        self.store.save(state)
        text = roles.prompt("resolver", name=self.p.name, test=self.p.test, checks="; ".join(self.p.check) or "none",
                            protected=", ".join(self.p.protected_paths()), branch=state.branch, main=main, main_sha=main_sha,
                            files=", ".join(files) or "(see git status)")
        r = self.agent(state, "resolver", wt, text, roles.resolver_tools(self.p))
        why = f"the resolver session failed: {r.error[:200]}" if not r.ok else self._resolution_problem(wt, main_sha)
        if not why:
            acceptance = [f"Every file that conflicted ({', '.join(files)}) keeps both the run's change and main's change, "
                          "and no conflict markers (<<<<<<<, =======, >>>>>>>) remain",
                          "Nothing main had is undone: the diff against main contains only the run's own work"]
            acceptance += [f"{f.id}: {a}" for f in state.features if f.status == "passed" for a in f.acceptance]
            feat = Feature(id="merge", title=f"Merge {main} into {state.branch} and resolve the conflicts", acceptance=acceptance,
                           attempts=1, status="evaluating",
                           spec=f"Main moved on while the run was built, so merging {state.branch} into {main} conflicted in {', '.join(files)}. "
                                f"A resolver merged {main_sha[:12]} into the branch. Judge that merge: the diff against {main_sha[:12]} is what would land on main.")
            verdict = self._evaluate(state, feat, main_sha, wt)
            if not verdict.get("pass"):
                why = "the evaluator failed the resolution: " + str(verdict.get("summary", ""))
        if not why:
            self.store.log(state, "merge.resolved", sha=gitops.head(wt), score=verdict.get("score"))
            return
        gitops.reset_to(wt, before)
        state.resolving = ""
        self.store.log(state, "merge.resolve_failed", files=files, why=why)
        state.note = (f"merging {state.branch} conflicted in {', '.join(files) or 'some files'}; the resolver's attempt failed ({why}) and was dropped; "
                      f"main is untouched. Reconcile the conflicting change on the main checkout, then: weld resume {state.id}")
        self.store.save(state)
        raise Stop(state.note)

    def _judge_exam(self, state: RunState, base: str) -> str:
        """For a run that touches the judge: the exam before and after, compared. Returns the summary line, or "".

        Stops the run when the scores are incomplete (resumable) or lower (stopped, branch left in place). A result
        already recorded for the same branch head is reused, so a `wait` and a resume cost nothing more.
        """
        files = gitops.git(self.p.root, "diff", "--name-only", f"{base}..{state.branch}").splitlines()
        if not judgegate.touches_judge(files):
            return ""
        head = gitops.git(self.p.root, "rev-parse", state.branch)
        last = next((e for e in reversed(self.store.events(state.id)) if e.get("event") == "judge.exam"), None)
        if last and last.get("head") == head and last.get("outcome") == "ok":
            return last.get("line", "")
        before = self.exam_process(self.p.root, self.p.root, "gate-before", self.p.exam_features, self.p.exam_max_tokens)
        after = self.exam_process(self.p.root, Path(state.worktree), "gate-after", self.p.exam_features, self.p.exam_max_tokens)
        outcome, line = judgegate.compare(before, after)
        self.store.log(state, "judge.exam", head=head, before=(before or {}).get("id", ""), after=(after or {}).get("id", ""),
                       before_score=judgegate.score(before) if before else None,
                       after_score=judgegate.score(after) if after else None, outcome=outcome, line=line)
        if outcome == "incomplete":
            state.note = judgegate.incomplete_note(before, after, line, state.id)
            self.store.save(state)
            raise Stop(state.note)
        if outcome == "lower":
            state.phase, state.note = "stopped", f"judge change scored lower: {line}; branch left in place"
            self.store.save(state)
            raise Stop(state.note)
        return line

    def _merge_gate(self, state: RunState) -> None:
        wt = Path(state.worktree)
        if state.resolving:   # a resolution that was never judged: drop it before anything else
            dropped = gitops.head(wt)
            gitops.reset_to(wt, state.resolving)
            self.store.log(state, "merge.resolve_dropped", before=state.resolving, dropped=dropped)
            state.resolving = ""
            self.store.save(state)
        base = gitops.git(self.p.root, "merge-base", "HEAD", state.branch)
        done = [f for f in state.features if f.status == "passed"]
        failed = [f for f in state.features if f.status == "failed"]
        summary = (f"\n--- run {state.id}: {len(done)} of {len(state.features)} features passed" + (f", failed: {', '.join(f.id for f in failed)}" if failed else "") +
                   f", ${state.cost_usd:.2f} ---\n{gitops.diff_stat(wt, base)}\n\n{gitops.log_oneline(wt, base)}\n\nBranch {state.branch} in {wt}")
        if not done:
            state.phase, state.note = "stopped", "nothing passed; branch left for inspection"
            self.store.save(state)
            raise Stop(state.note)
        exam_line = self._judge_exam(state, base)
        if exam_line:
            summary += f"\n\n{exam_line}"
        answer = self.gates.passes("merge", summary)
        self.store.log(state, "gate.merge", answer=answer, asked="merge" in self.gates.required)
        if answer == "no":
            state.phase, state.note = "stopped", "merge rejected; branch left in place"
            self.store.save(state)
            raise Stop(state.note)
        if answer == "wait":
            self.store.save(state)
            raise Stop(f"waiting for the merge to be approved: weld resume {state.id}")
        self._check_scenarios(state)   # before the clean check: an edited scenario would make main look dirty
        if (self.deliver or self.p.deliver) == "pr":
            return self._deliver_pr(state, wt)
        if not gitops.is_clean(self.p.root):
            raise Stop(f"{self.p.root} has uncommitted changes; commit or stash them, then: weld resume {state.id}")
        try:
            with self._step(state, "merge", branch=state.branch) as step:
                sha = gitops.merge(self.p.root, state.branch, f"weld run {state.id}: {state.brief[:72]}")
                step["sha"] = sha
        except gitops.MergeConflict as e:   # merge aborted, main is clean, the run stays at awaiting-merge
            state.note = (f"merging {state.branch} conflicted in {', '.join(e.files) or 'some files'}; the merge was aborted and main is untouched. "
                          f"Undo or reconcile the conflicting change on the main checkout, then: weld resume {state.id}")
            self.store.log(state, "merge.conflict", files=e.files)
            self.store.save(state)
            self._resolve_conflict(state, e.files)   # raises Stop when the resolution fails
            state.resolving = ""   # judged: from here the branch may land
            self.store.save(state)
            try:
                with self._step(state, "merge", branch=state.branch, retry=True) as step:
                    sha = gitops.merge(self.p.root, state.branch, f"weld run {state.id}: {state.brief[:72]}")
                    step["sha"] = sha
            except gitops.MergeConflict as e2:
                files = ", ".join(e2.files) or "some files"
                self.store.log(state, "merge.conflict", files=e2.files)
                state.note = (f"merging {state.branch} still conflicted in {files} after a judged resolution; the merge was aborted and main is untouched. "
                              f"Reconcile the conflicting change on the main checkout, then: weld resume {state.id}")
                self.store.save(state)
                raise Stop(state.note)
        gitops.remove_worktree(self.p.root, wt)
        state.phase = "merged"
        self.store.log(state, "run.merged", sha=sha)
        self.store.save(state)
        self.say(f"merged as {sha}")

    def _deliver_pr(self, state: RunState, wt: Path) -> None:
        """Push the run's branch and open a pull request for it, in place of merging. The main checkout is not touched.

        Anything that stops it (no remote, a refused push, no gh) leaves the run at awaiting-merge with a note that
        says what to do, so `weld resume` picks up where it stopped: a push is repeated safely and an open pull
        request for the branch is reused. The backlog item the run came from is ticked on the branch, so merging
        the pull request ticks it."""
        root = self.p.root

        def stop(note: str):
            state.note = note
            self.store.save(state)
            raise Stop(note)

        if not gitops.has_remote(root):
            stop(f'this project delivers pull requests, but the repository has no remote named origin: add one, then: weld resume {state.id} '
                 f'(or set deliver = "merge" in the config)')
        base = gitops.current_branch(root)
        if self.p.backlog and self.p.backlog.exists():
            try:
                in_wt = wt / self.p.backlog.resolve().relative_to(root.resolve())
                lines = in_wt.read_text().splitlines()
                for i, line in enumerate(lines):
                    if line.strip().startswith("- [ ]") and line.strip()[5:].strip() == state.brief.strip():
                        lines[i] = line.replace("- [ ]", "- [x]", 1)
                        in_wt.write_text("\n".join(lines) + "\n")
                        gitops.commit_paths(wt, [str(in_wt.relative_to(wt))], f"weld: done: {state.brief[:60]}")
                        break
            except (OSError, ValueError, RuntimeError):
                pass                       # the tick is a courtesy; the pull request matters
        try:
            with self._step(state, "push", branch=state.branch):
                gitops.push(root, state.branch)
        except RuntimeError as e:
            stop(f"pushing {state.branch} failed: {str(e).strip().splitlines()[-1][:200]}. Fix that, then: weld resume {state.id}")
        body = pr_body(self.store, state, self.p.test, self.model_override or self.p.model_for("builder") or "")
        title = " ".join(state.brief.split())[:72] or f"weld run {state.id}"
        try:
            with self._step(state, "pull request", branch=state.branch) as step:
                url = gitops.open_pr(root, state.branch, base, title, body)
                step["url"] = url
        except RuntimeError as e:
            stop(f"{state.branch} is pushed, but the pull request could not be opened: {str(e)[:200]}. "
                 f"Open it by hand, or fix that and: weld resume {state.id}")
        gitops.remove_worktree(root, wt)
        state.phase, state.note = "pr-opened", url
        self.store.log(state, "run.pr_opened", url=url, branch=state.branch, base=base)
        self.store.save(state)
        self.say(f"pull request opened: {url}")

    # ---- self-improvement ----

    def propose(self) -> dict:
        """Ask the planner what to do next, from the backlog and the history of runs."""
        backlog = self.p.backlog.read_text() if self.p.backlog and self.p.backlog.exists() else "(none)"
        if product.is_due(self.p, self.store):
            product.review(self)
        history = "\n".join(f"- {s.id}: {s.phase}, {s.summary()}, ${s.cost_usd:.2f}: {s.brief[:100]}" for s in self.store.list_runs()[-10:]) or "(no runs yet)"
        probe = self.store.new_run(self.p.name, "(proposal)")
        text = self._with_map(probe, "proposer", roles.prompt("propose", name=self.p.name, backlog=backlog, history=history,
                                                              roadmap=product.roadmap_block(self.store.root)))
        try:
            r = self.agent(probe, "proposer", self.p.root, text, roles.planner_tools(self.p), roles.PROPOSE_SCHEMA)
        finally:   # also when the agent pauses: a probe must never be listed as resumable
            probe.phase = "stopped"
            probe.note = "proposal probe"
            self.store.save(probe)
        data = r.json() if r.ok else None
        if not data or not data.get("brief"):
            raise Stop(f"no proposal: {r.error or r.text[:200]}")
        return data

    def next_backlog_item(self) -> str | None:
        """The first open backlog item that is not already waiting in an open pull request of an earlier run."""
        waiting = {s.brief.strip() for s in self.store.list_runs() if s.phase == "pr-opened"}
        return next((item for item in open_items(self.p.backlog) if item.strip() not in waiting), None)

    def tick_backlog(self, item: str) -> None:
        if not self.p.backlog or not self.p.backlog.exists():
            return
        lines = self.p.backlog.read_text().splitlines()
        for i, line in enumerate(lines):
            if line.strip().startswith("- [ ]") and line.strip()[5:].strip() == item:
                lines[i] = line.replace("- [ ]", "- [x]", 1)
                break
        self.p.backlog.write_text("\n".join(lines) + "\n")
        rel = self.p.backlog.resolve().relative_to(self.p.root.resolve())   # only the backlog goes in, not the person's other work
        gitops.commit_paths(self.p.root, [str(rel)], f"factory: done: {item[:60]}")

    # ---- helpers ----

    @staticmethod
    def _sh(cwd: Path, cmd: str, timeout: int) -> tuple[int, str]:
        try:
            proc = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {timeout}s"
        return proc.returncode, (proc.stdout + proc.stderr)
