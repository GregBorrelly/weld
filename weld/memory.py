"""The factory's memory: what happened in each run that ended, written down so later sessions and people can read it.

When a run ends (merged, failed or stopped) the factory writes one entry under `.weld/memory/<run-id>.json` and
one line for it in `.weld/memory/index.jsonl`. Everything in an entry is worked out from the run's own records
by `facts()`, except two fields: the short `summary` and the list of `decisions`, which a summariser session writes
(`summarise()`), with a plain fallback when that session gives nothing usable. Secrets from the environment are
blanked (`redact()`) before anything reaches the disk. `.weld/` is never committed, so neither is the memory.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from . import roles
from .state import state_dir, RunState

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "Three to five plain sentences on what changed in the run and why."},
        "decisions": {"type": "array", "items": {"type": "string"},
                      "description": "The decisions and assumptions the spec states, one per item."},
    },
    "required": ["summary", "decisions"],
}

ENDED = ("merged", "pr-opened", "failed", "stopped")      # the phases in which a run has ended and gets an entry
REDACTED = "[redacted]"
_SECRET_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH")
_ANTHROPIC_KEY = re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}")
INDEX_FIELDS = ("id", "title", "outcome", "ended", "duration_s", "cost_usd", "summary", "files")


def memory_dir(root: Path) -> Path:
    return state_dir(Path(root)) / "memory"


def title_of(brief: str) -> str:
    """The first line of a brief, its whitespace collapsed, cut at 80 characters (cut plainly, with no ellipsis)."""
    first = next((line for line in (brief or "").splitlines() if line.strip()), "")
    return " ".join(first.split())[:80]


# ---- facts: everything but the summary, from the run's own records ----

def _counted(events: list[dict]) -> list[dict]:
    """The events an entry is computed from: the memory's own events and the summariser's sessions are left out,
    so an entry is the same whether it was written live or rebuilt later."""
    return [e for e in events if isinstance(e, dict)
            and not str(e.get("event", "")).startswith("memory.") and e.get("role") != "summariser"]


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip())
    return proc.stdout.strip()


def _changes(root: Path, run_id: str, sha: str) -> tuple[list[str], str]:
    """The files a run changed and their diff stat: the merge commit's when it merged, else its branch's since it
    left HEAD, else nothing. A git failure of any kind gives nothing too; this never raises."""
    try:
        if sha:
            span = [f"{sha}^1", sha]
        else:
            branch = f"weld/{run_id}"
            if subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=root,
                              capture_output=True).returncode != 0:
                return [], ""
            span = [_git(root, "merge-base", "HEAD", branch), branch]
        files = [line for line in _git(root, "diff", "--name-only", *span).splitlines() if line]
        return files, _git(root, "diff", "--stat", *span)
    except Exception:
        return [], ""


def _verdict(v: dict) -> dict:
    criteria = [{"n": c.get("n"), "criterion": c.get("criterion", ""), "met": c.get("met") is True, "evidence": c.get("evidence", "")}
                for c in v.get("criteria") or [] if isinstance(c, dict)]
    return {"pass": bool(v.get("pass")), "score": v.get("score"), "summary": v.get("summary", ""),
            "issues": list(v.get("issues") or []), "criteria": criteria}


def facts(root: Path, state: RunState, events: list[dict]) -> dict:
    """An entry for a run with everything filled in but `summary` and `decisions`, which are left empty.

    Deterministic: the same state, log and git history always give the same facts (apart from `written`, which
    `write` sets). `ended`, `duration_s` and `cost_usd` come from the log without the memory's own events and
    without the summariser's sessions, so the summariser's cost is never part of an entry.
    """
    counted = _counted(events)
    ended = counted[-1].get("t", state.created) if counted else state.created
    cost = sum(float(e.get("cost_usd") or 0) for e in counted if e.get("event") == "agent.done")
    sha = next((str(e.get("sha") or "") for e in reversed(counted) if e.get("event") == "run.merged"), "")
    used = sorted({str(i) for e in events if isinstance(e, dict) and e.get("event") == "memory.read" for i in e.get("ids") or []})
    features, sent_back = [], []
    for f in state.features:
        verdicts = [_verdict(v) for v in f.verdicts if isinstance(v, dict)]
        features.append({"id": f.id, "title": f.title, "status": f.status, "attempts": f.attempts, "verdicts": verdicts})
        for n, v in enumerate(verdicts, 1):           # one verdict per attempt, so its place is the attempt's number
            if not v["pass"]:
                sent_back.append({"feature": f.id, "attempt": n, "summary": v["summary"], "issues": v["issues"]})
    files, stat = _changes(Path(root), state.id, sha)
    return {"id": state.id, "item": state.brief, "title": title_of(state.brief), "outcome": state.phase, "note": state.note,
            "started": state.created, "ended": ended, "duration_s": round(max(0.0, ended - state.created), 1),
            "cost_usd": round(cost, 4), "summary": "", "decisions": [],
            "plan_rounds": sum(1 for e in counted if e.get("event") == "spec.reviewed"),
            "features": features, "sent_back": sent_back, "files": files, "diff_stat": stat,
            "merge_sha": sha if state.phase == "merged" else "", "used": used, "used_by": [], "written": 0.0}


# ---- the summary ----

def fallback(facts: dict) -> dict:
    """The summary when no session gave one: plain counts, and the run's note when it has one."""
    features = facts.get("features") or []
    passed = sum(1 for f in features if f.get("status") == "passed")
    text = (f"{facts.get('title', '')}: {facts.get('outcome', '')}. {passed} of {len(features)} features passed. "
            f"{len(facts.get('files') or [])} files changed.")
    note = str(facts.get("note") or "").strip()
    if note:
        text += " " + note + ("" if note.endswith(".") else ".")
    return {"summary": text, "decisions": []}


def _features_text(facts: dict) -> str:
    lines = []
    for f in facts.get("features") or []:
        lines.append(f"- {f['id']}: {f['title']} ({f['status']}, {f['attempts']} attempts)")
        for n, v in enumerate(f.get("verdicts") or [], 1):
            lines.append(f"  - attempt {n}: {'pass' if v['pass'] else 'fail'}, score {v['score']}: {v['summary']}")
            for c in v.get("criteria") or []:
                lines.append(f"    - criterion {c['n']} {'met' if c['met'] else 'not met'}: {c['evidence']}")
    return "\n".join(lines) or "(no features)"


def _sent_back_text(facts: dict) -> str:
    lines = [f"- {s['feature']} attempt {s['attempt']}: {s['summary']}" + "".join(f"\n  - {i}" for i in s["issues"])
             for s in facts.get("sent_back") or []]
    return "\n".join(lines) or "(nothing was sent back)"


def prompt(facts: dict, spec: str) -> str:
    """The summariser's prompt: `prompts/summariser.md` filled with the spec, the verdicts, what was sent back,
    the outcome and the diff stat."""
    return roles.prompt("summariser", title=facts.get("title", ""), outcome=facts.get("outcome", ""),
                        note=facts.get("note") or "(none)", spec=spec or "(no spec was written)",
                        features=_features_text(facts), sent_back=_sent_back_text(facts),
                        diff_stat=facts.get("diff_stat") or "(no changes recorded)")


def summarise(call: Callable[[str], Any], facts: dict, spec: str) -> dict:
    """`{"summary", "decisions"}` for an entry, from one summariser session reached through `call(prompt) -> Result`.

    One try, no retries. If the call raises (the budget is spent, say), its result is not ok, or its JSON has no
    usable summary, the deterministic `fallback` is used instead. This never raises.
    """
    try:
        r = call(prompt(facts, spec))
        data = r.json() if r is not None and r.ok else None
        summary = data.get("summary") if isinstance(data, dict) else None
        decisions = data.get("decisions", []) if isinstance(data, dict) else None
        if isinstance(summary, str) and summary.strip() and isinstance(decisions, list):
            return {"summary": " ".join(summary.split()), "decisions": [str(d).strip() for d in decisions if str(d).strip()]}
    except Exception:
        pass
    return fallback(facts)


# ---- redaction ----

def secrets(env=None) -> list[str]:
    """The values to blank: those of environment variables whose name says secret (and is not an AUTHOR one)
    and that are at least 8 characters long, longest first so a secret inside another is blanked whole."""
    env = os.environ if env is None else env
    found = set()
    for name, value in env.items():
        upper = str(name).upper()
        if "AUTHOR" in upper or not any(w in upper for w in _SECRET_WORDS):
            continue
        if isinstance(value, str) and len(value) >= 8:
            found.add(value)
    return sorted(found, key=len, reverse=True)


def redact(obj, env=None):
    """A copy of `obj` with every secret value, and anything shaped like an Anthropic key, replaced by `[redacted]`
    in every string, however deep. Dict keys are left as they are. Matching is plain substring matching, so a
    secret inside a longer word or a URL is blanked too."""
    values = secrets(env)

    def clean(o):
        if isinstance(o, str):
            for v in values:
                o = o.replace(v, REDACTED)
            return _ANTHROPIC_KEY.sub(REDACTED, o)
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [clean(v) for v in o]
        return o

    return clean(obj)


# ---- writing and reading ----

def _atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)                         # a crash never leaves a half-written file


def index_line(entry: dict) -> dict:
    return {k: entry.get(k) for k in INDEX_FIELDS}


def _lines(root: Path) -> list[dict]:
    """The index's lines in file order; unreadable lines are skipped."""
    path = memory_dir(root) / "index.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and isinstance(d.get("id"), str):
            out.append(d)
    return out


def write_index(root: Path, lines: list[dict]) -> None:
    """Replace the whole index at once with these lines."""
    _atomic(memory_dir(root) / "index.jsonl", "".join(json.dumps(redact(l)) + "\n" for l in lines))


def write(root: Path, entry: dict) -> bool:
    """Write an entry and its index line; True when written, False when an entry that cannot change was there.

    A new id is written and gets one index line. An existing entry whose outcome is `stopped` is replaced (its
    `used_by` kept, joined with the new one) and the index is rewritten with that id's line replaced. An existing
    merged or failed entry is final: nothing changes. The entry is redacted before it reaches the disk.
    """
    entry = redact(dict(entry))
    entry["written"] = time.time()
    path = memory_dir(root) / f"{entry['id']}.json"
    old = load(root, entry["id"])
    if old is not None and old.get("outcome") != "stopped":
        return False
    if old is not None:
        entry["used_by"] = sorted(set(old.get("used_by") or []) | set(entry.get("used_by") or []))
    _atomic(path, json.dumps(entry, indent=2))
    if old is None:
        with (memory_dir(root) / "index.jsonl").open("a") as f:
            f.write(json.dumps(index_line(entry)) + "\n")
    else:
        write_index(root, [l for l in _lines(root) if l["id"] != entry["id"]] + [index_line(entry)])
    return True


def mark_used(root: Path, ids: list[str], by: str) -> None:
    """Add run `by` to the `used_by` of each entry in `ids`, rewriting each file at once; a missing entry is skipped."""
    for i in ids:
        old = load(root, i)
        if old is None:
            continue
        old["used_by"] = sorted(set(old.get("used_by") or []) | {by})
        _atomic(memory_dir(root) / f"{i}.json", json.dumps(old, indent=2))


def index(root: Path) -> list[dict]:
    """The index lines, newest `ended` first; the last line for an id wins and bad lines are skipped."""
    last: dict[str, dict] = {}
    for line in _lines(root):
        last[line["id"]] = line
    return sorted(last.values(), key=lambda l: float(l.get("ended") or 0), reverse=True)


def load(root: Path, run_id: str) -> dict | None:
    """The entry for a run, or None when there is none or it cannot be read."""
    path = memory_dir(root) / f"{run_id}.json"
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


# ---- rebuilding from the runs' logs ----

def _all_entries(root: Path) -> list[dict]:
    """Every readable entry, in id order."""
    d = memory_dir(root)
    if not d.is_dir():
        return []
    out = []
    for path in sorted(d.glob("*.json")):
        e = load(root, path.stem)
        if e is not None and isinstance(e.get("id"), str):
            out.append(e)
    return out


def _settle(root: Path, entries: list[dict]) -> None:
    """Work `used_by` out again for every entry from all entries' `used`, rewrite the entries whose list changed,
    and rewrite the index from the entries: one line per id, in id order."""
    users: dict[str, set[str]] = {}
    for e in entries:
        for i in e.get("used") or []:
            users.setdefault(str(i), set()).add(e["id"])
    for e in entries:
        used_by = sorted(users.get(e["id"], set()))
        if e.get("used_by") != used_by:
            e["used_by"] = used_by
            _atomic(memory_dir(root) / f"{e['id']}.json", json.dumps(redact(e), indent=2))
    write_index(root, [index_line(e) for e in entries])


def rebuild(root: Path, worker, job, model: str | None = None) -> dict:
    """Write the entries of runs that ended before the memory existed, from their own records.

    Every run in `.weld/runs` whose phase has ended and that has no entry, or only a `stopped` one, gets its
    facts from its logs and a summary from one summariser session logged to `job`, in id order. The session's cost
    is in the job's log, so it counts against the day's budget; no run's own log is ever written to. Merged and
    failed entries are kept and get no session. Then every entry's `used_by` is worked out again from all entries'
    `used`, and the index is rewritten from the entries.

    The day's budget is checked before each session. When it is spent the rebuild stops there and keeps what it
    wrote; the result then also holds `stopped` with the reason, and running it again carries on.
    Returns `{"written": n, "kept": m}`.
    """
    from .budget import Budget, BudgetExceeded   # late: kept out of the module's import for the readers' sake
    from .jobs import run_session
    from .project import Project
    from .state import Store

    root = Path(root)
    store = Store(root, create=False)
    try:
        project = Project.load(root)
        limit, model = project.daily_budget_usd, model or project.model_for("summariser")
    except Exception:                       # no readable weld.toml: no daily limit and the worker's own model
        limit = 0.0
    written = kept = 0
    stopped = ""
    run_dirs = sorted(d for d in store.runs.iterdir() if (d / "state.json").exists()) if store.runs.is_dir() else []
    for d in run_dirs:
        try:
            state = store.load(d.name)
        except Exception:                   # a broken checkpoint: there is nothing to remember from it
            continue
        if state.phase not in ENDED:
            continue
        old = load(root, state.id)
        if old is not None and old.get("outcome") != "stopped":
            kept += 1
            continue
        budget = Budget(limit, store.spent_today())
        try:
            budget.check()
        except BudgetExceeded as e:
            stopped = str(e)
            break

        def call(text: str, budget=budget):
            return run_session(job, worker, root, text, role="summariser", tools=[], max_turns=3, model=model,
                               max_budget_usd=budget.cap_for_one_run(), schema=SUMMARY_SCHEMA)

        entry = facts(root, state, store.events(state.id))
        entry.update(summarise(call, entry, state.spec))
        if write(root, redact(entry)):
            written += 1
    _settle(root, _all_entries(root))
    result: dict[str, Any] = {"written": written, "kept": kept}
    if stopped:
        result["stopped"] = stopped
    return result
