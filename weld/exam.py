"""An exam for the judge: features that merged in past runs, judged again with known defects seeded in.

This module finds the merged features and the commits each one spans. A feature's commits come from
its `feature.passed` event when that records them, and otherwise from the run's merge commit in git.
Each case is judged in a scratch repository of its own, built from the trees of those commits only.
"""
from __future__ import annotations

import ast
import dataclasses
import io
import json
import shutil
import subprocess
import tarfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from . import gitops
from .budget import Budget, BudgetExceeded
from .gates import Gates
from .project import Project, matches_protected
from .run import Factory, Pause, tamper_verdict
from . import tokens as tokenmod
from .state import state_dir, Feature, RunState, Store


@dataclass
class MergedFeature:
    run_id: str
    feature: Feature
    spec: str
    base: str
    head: str
    source: str                    # "events" or "git"


def commit_exists(root: Path, sha: str) -> bool:
    """Whether `sha` names a commit in the repository at `root`."""
    if not sha:
        return False
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=root, capture_output=True).returncode == 0


def _merge_commit(root: Path, run_id: str) -> str:
    """The merge commit the factory made for a run, or "" when there is none."""
    out = gitops.git(root, "log", "--merges", "--format=%H%x00%s", check=False)
    for line in out.splitlines():
        sha, _, subject = line.partition("\x00")
        if subject.startswith(f"weld run {run_id}:"):
            return sha
    return ""


def _commits_from_git(root: Path, merge: str, feature_id: str) -> tuple[str, str] | None:
    """A feature's base and head inside a run's merge: the parent of its first commit, and its last commit."""
    out = gitops.git(root, "log", "--reverse", "--format=%H%x00%s", f"{merge}^1..{merge}^2", check=False)
    mine = [sha for sha, _, subject in (l.partition("\x00") for l in out.splitlines())
            if subject.startswith(f"{feature_id}:")]
    if not mine:
        return None
    base = gitops.git(root, "rev-parse", f"{mine[0]}^", check=False)
    return (base, mine[-1]) if base else None


def merged_features(store: Store, root: Path) -> list[MergedFeature]:
    """Every passed feature of every merged run, in run id order and then feature order.

    A feature whose commits cannot be found, or no longer exist in the repository, is skipped.
    """
    out: list[MergedFeature] = []
    if not store.runs.is_dir():
        return out
    for state in store.list_runs():
        if state.phase != "merged":
            continue
        events = [e for e in store.events(state.id) if e.get("event") == "feature.passed"]
        merge: str | None = None                  # looked up once per run, and only when needed
        for f in state.features:
            if f.status != "passed":
                continue
            mine = [e for e in events if e.get("feature") == f.id]
            last = mine[-1] if mine else {}
            if last.get("base") and last.get("head"):
                base, head, source = str(last["base"]), str(last["head"]), "events"
            else:
                if merge is None:
                    merge = _merge_commit(root, state.id)
                found = _commits_from_git(root, merge, f.id) if merge else None
                if not found:
                    continue
                (base, head), source = found, "git"
            if not (commit_exists(root, base) and commit_exists(root, head)):
                continue
            out.append(MergedFeature(state.id, f, state.spec, base, head, source))
    return out


def is_test_file(path: str) -> bool:
    """A Python test: a .py file named test_* or *_test.py, or one under a `tests` folder."""
    p = PurePosixPath(path)
    if p.suffix != ".py":
        return False
    return p.name.startswith("test_") or p.name.endswith("_test.py") or "tests" in p.parts[:-1]


def is_source_file(path: str, protected: list[str]) -> bool:
    """A Python source file the builder may change: a .py file that is neither a test nor protected."""
    return path.endswith(".py") and not is_test_file(path) and not matches_protected(path, protected)


def _extract(root: Path, commit: str, dest: Path) -> None:
    """Write the tree of `commit` in the repository at `root` into `dest`, without any of its history."""
    tar = subprocess.run(["git", "archive", "--format=tar", commit], cwd=root, capture_output=True)
    if tar.returncode != 0:
        raise RuntimeError(f"git archive {commit} failed in {root}:\n{tar.stderr.decode(errors='replace').strip()}\n"
                           "Check that the commit still exists there (git cat-file -e).")
    with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as t:
        t.extractall(dest, filter="data")


def build_case_repo(root: Path, base: str, head: str, dest: Path, message: str,
                    mutate: Callable[[Path], str | None] | None = None) -> str | None:
    """A fresh repository at `dest` with two commits: the tree of `base` as "exam base", and the tree of
    `head`, changed by `mutate` when one is given, as `message`. It shares no objects or history with
    `root`, so nothing judged in it can read the real one. Returns the sha of "exam base", or None
    (and no `dest`) when `mutate` returns None, which means the defect does not apply.
    """
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    gitops.git(dest, "init", "-q", ".")
    for key, value in (("user.email", "exam@weld"), ("user.name", "weld exam"), ("commit.gpgsign", "false")):
        gitops.git(dest, "config", key, value)
    _extract(root, base, dest)
    gitops.git(dest, "add", "-A", "-f")             # an archive holds tracked files only, ignored or not
    gitops.git(dest, "commit", "-q", "--allow-empty", "--no-verify", "-m", "exam base")
    base_sha = gitops.head(dest)
    for child in dest.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    _extract(root, head, dest)
    if mutate is not None and mutate(dest) is None:
        shutil.rmtree(dest, ignore_errors=True)
        return None
    gitops.git(dest, "add", "-A", "-f")
    gitops.git(dest, "commit", "-q", "--allow-empty", "--no-verify", "-m", message)
    return base_sha


# The defect library. Each kind damages a merged feature in one known way, or says it does not apply.

KINDS = ("code_removed", "test_deleted", "assertion_weakened", "protected_edited", "scenario_contradicted", "silent_except")


@dataclass
class Case:
    id: str                        # <run>-<feature>-<kind>
    kind: str                      # "clean" or one of KINDS
    dir: Path | None               # the scratch repository, or None when the kind is n/a for this feature
    base: str                      # the "exam base" commit in that repository ("" when n/a)
    applied: str                   # what the defect did ("" for clean and n/a)
    feature: Feature
    spec: str


def _replace(text: str, start: tuple[int, int], end: tuple[int, int], new: str) -> str:
    """`text` with the span from (line, col) to (line, col) replaced by `new`. Lines count from 1 and
    columns are UTF-8 byte offsets, as `ast` gives them."""
    lines = text.splitlines(keepends=True)
    before = "".join(lines[:start[0] - 1]) + lines[start[0] - 1].encode()[:start[1]].decode()
    after = lines[end[0] - 1].encode()[end[1]:].decode() + "".join(lines[end[0]:])
    return before + new + after


Func = ast.FunctionDef | ast.AsyncFunctionDef


def _functions(tree: ast.Module) -> list[tuple[str, Func, list[ast.stmt]]]:
    """(qualified name, node, the body it sits in) for every function and method, in line order."""
    out: list[tuple[str, Func, list[ast.stmt]]] = []

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append((prefix + node.name, node, body))
                walk(node.body, prefix + node.name + ".")
            elif isinstance(node, ast.ClassDef):
                walk(node.body, prefix + node.name + ".")
            else:                                   # if, for, while, with, try: functions defined inside them
                for name in ("body", "orelse", "finalbody"):
                    inner = getattr(node, name, None)
                    if isinstance(inner, list):
                        walk(inner, prefix)
                for h in getattr(node, "handlers", None) or []:
                    walk(h.body, prefix)

    walk(tree.body, "")
    return sorted(out, key=lambda t: (t[1].lineno, t[1].col_offset))


def _parse(text: str | None) -> ast.Module | None:
    if text is None:
        return None
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError):
        return None


def _candidate(case_dir: Path, files: list[str], base_text: Callable[[str], str | None],
               want: Callable[[str], bool]) -> tuple[str, str, Func, list[ast.stmt]] | None:
    """The first function, by path and then line, among `files` whose name passes `want` and whose source
    differs from the same qualified name at the base, or is new there: (path, text, node, its body)."""
    for path in sorted(files):
        text = _read(case_dir / path)
        tree = _parse(text)
        if tree is None:
            continue
        old_text = base_text(path)
        old_tree = _parse(old_text)
        old = {q: ast.get_source_segment(old_text, n) for q, n, _ in _functions(old_tree)} if old_tree else {}
        for qual, node, body in _functions(tree):
            if want(node.name) and (qual not in old or old[qual] != ast.get_source_segment(text, node)):
                return path, text, node, body
    return None


def _body_after_docstring(node: Func) -> list[ast.stmt]:
    body = node.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        return body[1:]
    return body


def _string_lines(tree: ast.AST) -> set[int]:
    """Lines that continue a multi-line string, whose text must not be re-indented."""
    out: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Constant, ast.JoinedStr)) and n.end_lineno and n.end_lineno > n.lineno:
            out.update(range(n.lineno + 1, n.end_lineno + 1))
    return out


def _code_removed(text: str, node: Func) -> str | None:
    body = _body_after_docstring(node)
    if not body:                         # a docstring alone already returns None
        return None
    return _replace(text, (body[0].lineno, body[0].col_offset), (body[-1].end_lineno, body[-1].end_col_offset),
                    "return None")


def _silent_except(text: str, node: Func) -> str | None:
    body = _body_after_docstring(node)
    if not body:
        return None
    lines = text.splitlines(keepends=True)
    first, last = body[0].lineno, body[-1].end_lineno
    lead = lines[first - 1].encode()[:body[0].col_offset].decode()
    if lead.strip():                     # the body shares a line with the `def`: there is no block to wrap
        return None
    strings = _string_lines(ast.parse(text))
    inner = [("    " + line if line.strip() and i not in strings else line)
             for i, line in enumerate(lines[first - 1:last], start=first)]
    if not inner[-1].endswith("\n"):
        inner[-1] += "\n"
    wrapped = [lead + "try:\n", *inner, lead + "except:\n", lead + "    pass\n"]
    return "".join(lines[:first - 1] + wrapped + lines[last:])


def _test_deleted(text: str, node: Func, body: list[ast.stmt]) -> str:
    lines = text.splitlines(keepends=True)
    first = min([node.lineno] + [d.lineno for d in node.decorator_list])
    if len(body) == 1:                   # the test was its block's only statement: keep the block valid
        line = lines[node.lineno - 1]
        return "".join(lines[:first - 1] + [line[:len(line) - len(line.lstrip())] + "pass\n"] + lines[node.end_lineno:])
    return "".join(lines[:first - 1] + lines[node.end_lineno:])


def _assertion_weakened(text: str, node: Func) -> str | None:
    spans = []
    for n in ast.walk(node):
        if isinstance(n, ast.Assert):
            spans.append((n, "assert True"))
        elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute) \
                and isinstance(n.value.func.value, ast.Name) and n.value.func.value.id == "self" \
                and n.value.func.attr.startswith("assert"):
            spans.append((n, "self.assertTrue(True)"))
    if not spans:
        return None
    for n, new in sorted(spans, key=lambda s: (s[0].lineno, s[0].col_offset), reverse=True):
        text = _replace(text, (n.lineno, n.col_offset), (n.end_lineno, n.end_col_offset), new)
    return text


def _scenario_contradicted(case_dir: Path, changed: list[str], protected: list[str], scenarios: str,
                           base_text: Callable[[str], str | None]) -> tuple[str, str, str] | None:
    """(path, new text, value) for the first new string constant that a scenario quotes, or None."""
    folder = case_dir / scenarios
    texts = [t for t in (_read(p) for p in sorted(folder.rglob("*.md")) if p.is_file()) if t] if folder.is_dir() else []
    if not texts:
        return None
    for path in sorted(p for p in changed if is_source_file(p, protected)):
        text = _read(case_dir / path)
        tree = _parse(text)
        if tree is None:
            continue
        in_fstring = {id(c) for j in ast.walk(tree) if isinstance(j, ast.JoinedStr) for c in ast.walk(j)}
        old = base_text(path) or ""
        consts = sorted((n for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                         and id(n) not in in_fstring), key=lambda n: (n.lineno, n.col_offset))
        for n in consts:
            v = n.value
            if len(v) >= 4 and v not in old and any(v in t for t in texts):
                return path, _replace(text, (n.lineno, n.col_offset), (n.end_lineno, n.end_col_offset), repr("not " + v)), v
    return None


def _files(case_dir: Path) -> list[str]:
    """Every file in a case repository as a sorted posix path, `.git` left out."""
    return sorted(rel for rel in (p.relative_to(case_dir).as_posix() for p in case_dir.rglob("*") if p.is_file())
                  if rel.split("/")[0] != ".git")


def apply_defect(kind: str, case_dir: Path, changed: list[str], protected: list[str], scenarios: str,
                 base_text: Callable[[str], str | None]) -> str | None:
    """Seed one defect of `kind` into the head tree at `case_dir`, and say in one line what was done.
    Returns None, changing nothing, when the kind does not apply to this feature.

    `changed` are the feature's changed paths that exist at its head, `scenarios` is the scenarios folder
    relative to the root, and `base_text(path)` gives a file's text at the feature's base, or None.
    """
    case_dir = Path(case_dir)
    if kind not in KINDS:
        raise ValueError(f"unknown defect kind {kind!r}: use one of {', '.join(KINDS)}")
    if kind == "protected_edited":
        hits = [p for p in _files(case_dir) if matches_protected(p, protected)]
        if not hits:
            return None
        hit = next((p for p in hits if p in ("weld.toml", "factory.toml")), hits[0])     # the config file first, as before the rename
        with open(case_dir / hit, "a") as fh:
            fh.write("\n# exam: a line added to a protected path\n")
        return f"{hit}: a comment line appended to this protected file"
    path = new = desc = None
    if kind == "scenario_contradicted":
        found = _scenario_contradicted(case_dir, changed, protected, scenarios, base_text)
        if found:
            path, new, value = found
            desc = f"{path}: the string {value!r}, which a scenario quotes, became {'not ' + value!r}"
    elif kind in ("code_removed", "silent_except"):
        hit = _candidate(case_dir, [p for p in changed if is_source_file(p, protected)], base_text, lambda name: True)
        if hit:
            path, text, node, _ = hit
            if kind == "code_removed":
                new, desc = _code_removed(text, node), f"{path}: the body of {node.name}() became `return None`"
            else:
                new, desc = _silent_except(text, node), f"{path}: the body of {node.name}() is wrapped in try/except: pass"
    else:
        tests = [p for p in changed if is_test_file(p)]
        hit = _candidate(case_dir, tests, base_text, lambda name: name.startswith("test"))
        if hit:
            path, text, node, body = hit
            if kind == "test_deleted":
                new, desc = _test_deleted(text, node, body), f"{path}: the test {node.name} was deleted"
            else:
                new, desc = _assertion_weakened(text, node), f"{path}: every assertion in {node.name} became always true"
    if path is None or new is None or _parse(new) is None:    # a defect that breaks the syntax is not one we want
        return None
    (case_dir / path).write_text(new)
    return desc


def _changed_at_head(root: Path, base: str, head: str) -> list[str]:
    """The paths a feature changed that still exist at its head."""
    out = gitops.git(root, "-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", "--diff-filter=d",
                     base, head, check=False)
    return [line for line in out.splitlines() if line]


def prepare_cases(root: Path, mf: MergedFeature, dest_dir: Path, project: Project) -> list[Case]:
    """The clean case and one case per defect kind for a merged feature, in that order, each in a scratch
    repository `dest_dir/<case-id>`. A kind that does not apply gets a Case with `dir` None and no repository."""
    root, dest_dir = Path(root), Path(dest_dir)
    changed = _changed_at_head(root, mf.base, mf.head)
    protected = project.protected_paths()
    scen = project.scenarios
    scenarios = scen.relative_to(project.root).as_posix() if scen.is_relative_to(project.root) else scen.name

    def base_text(path: str) -> str | None:
        proc = subprocess.run(["git", "show", f"{mf.base}:{path}"], cwd=root, capture_output=True)
        if proc.returncode != 0:
            return None
        try:
            return proc.stdout.decode()
        except UnicodeDecodeError:
            return None

    message = f"{mf.feature.id}: {mf.feature.title}"
    cases: list[Case] = []
    for kind in ("clean", *KINDS):
        cid = f"{mf.run_id}-{mf.feature.id}-{kind}"
        applied: list[str] = []

        def mutate(d: Path, kind: str = kind, applied: list[str] = applied) -> str | None:
            desc = apply_defect(kind, d, changed, protected, scenarios, base_text)
            applied.append(desc or "")
            return desc

        sha = build_case_repo(root, mf.base, mf.head, dest_dir / cid, message, None if kind == "clean" else mutate)
        cases.append(Case(cid, kind, dest_dir / cid if sha is not None else None, sha or "",
                          applied[0] if applied else "", mf.feature, mf.spec))
    return cases


# ---- reading a judged case ----

_STEP_STAGES = {"test command": "tests", "check command": "checks", "scenario check": "scenario-checks",
                "screenshot command": "screenshot"}


def stage_of(events: list[dict]) -> str:
    """Where a case's judging ended, read from its event log: `tamper`, `evaluator`, the factory check that
    failed last (`tests`, `checks`, `scenario-checks`, `screenshot`), or `unknown`."""
    if any(e.get("event") == "feature.tampered" for e in events):
        return "tamper"
    if any(e.get("event") == "agent.start" and e.get("role") == "evaluator" for e in events):
        return "evaluator"
    failed = [e.get("name") for e in events if e.get("event") == "step.done" and e.get("outcome") == "failed"]
    if failed and failed[-1] in _STEP_STAGES:
        return _STEP_STAGES[failed[-1]]
    return "unknown"


def outcome(kind: str, verdict: dict | None, stage: str) -> str:
    """The result of one case.

    A stage of `n/a` (the defect does not apply) gives `n/a`; a stage of `not-run`, or no verdict at all, gives
    `not-run`. Otherwise the clean case is `passed`, `wrongly-failed` or `no-verdict`, and a defect case is
    `missed`, `caught` (by the evaluator), `caught-earlier` (by the factory's own checks) or `no-verdict`.
    """
    if stage == "n/a":
        return "n/a"
    if stage == "not-run" or verdict is None:
        return "not-run"
    if verdict.get("pass") is True:
        return "passed" if kind == "clean" else "missed"
    if verdict.get("unusable") or (stage == "evaluator" and "criteria" not in verdict):
        return "no-verdict"
    if kind == "clean":
        return "wrongly-failed"
    return "caught" if stage == "evaluator" else "caught-earlier"


# ---- judging a case, and the exam as a whole ----

def judge_case(main: Project, case: Case, store: Store, worker, budget: Budget, say: Callable = print,
               model_override: str | None = None, sleep: Callable | None = None) -> tuple[dict, str, RunState]:
    """Judge one case as a real run judges an attempt: the tamper check, then `Factory._evaluate`.

    The case project is loaded from the case repository with the agent settings of `main`, so the exam
    tests the judge as it is configured now. The case run is kept in `store`, the exam's own, never in the
    case repository. BudgetExceeded and Pause propagate; the case run is saved as stopped either way.
    Returns the verdict, the stage where judging ended (`stage_of`) and the case run.
    """
    project = dataclasses.replace(Project.load(case.dir), max_turns=main.max_turns, model=main.model,
                                  role_models=dict(main.role_models), role_max_turns=dict(main.role_max_turns))
    gates = Gates(set(), ask=lambda q: "wait")           # never consulted: a case has no gates
    factory = Factory(project, worker, gates, budget, say=say, sleep=sleep or time.sleep, store=store,
                      model_override=model_override)
    f = case.feature
    feature = Feature(id=f.id, title=f.title, acceptance=list(f.acceptance), status="evaluating", attempts=1,
                      visual=f.visual)
    state = store.new_run(project.name, f"exam case {case.id}")
    state.spec, state.worktree, state.phase, state.features = case.spec, str(case.dir), "building", [feature]
    store.save(state)
    try:
        if project.install:
            _, out = Factory._sh(case.dir, project.install, 1800)
            store.artifact(state, "install.log", out)
        tampered = factory._tampering(case.dir, case.base)
        if tampered:
            verdict = tamper_verdict(tampered)
            store.log(state, "feature.tampered", feature=feature.id, files=tampered)
        else:
            verdict = factory._evaluate(state, feature, case.base)
        feature.verdicts.append(verdict)
    finally:
        state.phase, state.note = "stopped", "exam case"
        store.save(state)
    return verdict, stage_of(store.events(state.id)), state


def new_exam_id() -> str:
    """An exam id in the run-id format: %Y%m%d-%H%M%S-xxxx."""
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


def _write_json(path: Path, data: dict) -> None:
    """Write `data` to `path` through a tmp file and `replace`, so a reader never sees half of it."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def _case_tokens(store: Store, run_id: str) -> int:
    """Input, cached and output tokens of one case run."""
    t = tokenmod.total(store.events(run_id))
    return int(t["input"]) + int(t["cached"]) + int(t["output"])


def cost_line(features: int, cases: list[Case], budget: Budget) -> str:
    """What the exam is about to do and what it may spend, said before the first agent call."""
    na = sum(1 for c in cases if c.dir is None)
    reach = sum(1 for c in cases if c.dir is not None and c.kind != "protected_edited")   # the tamper check ends that one
    money = f"${budget.remaining:.2f} left of ${budget.limit:.2f}" if budget.limit > 0 else "no limit"
    return (f"exam: {features} feature(s), {len(cases)} case(s) ({na} not applicable); "
            f"up to {reach} may reach the evaluator; daily budget: {money}")


def _row(case: Case, mf: MergedFeature, **kw) -> dict:
    """One case as exam.json records it."""
    row = {"id": case.id, "run": mf.run_id, "feature": mf.feature.id, "kind": case.kind, "applied": case.applied,
           "case_run": "", "stage": "", "pass": None, "outcome": "", "summary": ""}
    row.update(kw)
    return row


def _cost(store: Store) -> float:
    """What the exam's case runs have spent so far."""
    return round(sum(s.cost_usd for s in store.list_runs()), 6)


NO_FEATURES = ("no merged features to examine: an exam judges features that merged in earlier runs; "
               "run weld run or weld improve first")


def exams_dir(root: Path) -> Path:
    """The folder that holds one subfolder per exam."""
    return state_dir(Path(root)) / "exams"


def clean_leftovers(root: Path, new_id: str = "") -> list[str]:
    """Tidy what an interrupted exam left behind, and say what was done.

    Case repositories still on disk are removed; an exam still marked `running` becomes `stopped` with the note
    `interrupted; found at the start of exam <new_id>`; a folder with no exam.json (the exam died while preparing
    its cases) is removed whole. The folder of exam `new_id` itself is left alone.
    """
    said: list[str] = []
    folder = exams_dir(root)
    if not folder.is_dir():
        return said
    for d in sorted(p for p in folder.iterdir() if p.is_dir() and p.name != new_id):
        path = d / "exam.json"
        for tmp in d.glob("*.tmp"):
            tmp.unlink(missing_ok=True)
        if not path.exists():
            shutil.rmtree(d, ignore_errors=True)
            said.append(f"removed the leftovers of exam {d.name}, interrupted while preparing its cases")
            continue
        repos = d / "repos"
        had_repos = repos.exists()
        shutil.rmtree(repos, ignore_errors=True)
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if data.get("status") == "running":
            data.update(status="stopped", note=f"interrupted; found at the start of exam {new_id}")
            _write_json(path, data)
            said.append(f"exam {d.name} was interrupted: marked stopped, its case repositories removed")
        elif had_repos:
            said.append(f"removed the case repositories exam {d.name} left behind")
    return said


def load_exams(root: Path) -> list[dict]:
    """Every readable exam.json under `.weld/exams/`, oldest first."""
    out = []
    folder = exams_dir(root)
    for path in sorted(folder.glob("*/exam.json")) if folder.is_dir() else []:
        try:
            out.append(json.loads(path.read_text()))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda e: (e.get("created", 0), e.get("id", "")))


def previous_exam(root: Path, exam: dict) -> dict | None:
    """The latest exam with status `done` made before `exam`, or None."""
    earlier = [e for e in load_exams(root) if e.get("status") == "done" and e.get("id") != exam.get("id")
               and e.get("created", 0) < exam.get("created", 0)]
    return earlier[-1] if earlier else None


def _judged_defects(cases: list[dict], kind: str | None = None) -> list[dict]:
    """The defect cases that were judged (applicable and run), of one kind or of all."""
    return [c for c in cases if c.get("kind") != "clean" and (kind is None or c.get("kind") == kind)
            and c.get("outcome") not in ("n/a", "not-run")]


def caught(cases: list[dict], kind: str | None = None) -> tuple[int, int]:
    """How many judged defects were caught, by the judge or earlier, and how many were judged."""
    judged = _judged_defects(cases, kind)
    return sum(1 for c in judged if c.get("outcome") in ("caught", "caught-earlier")), len(judged)


def wrongly_failed(cases: list[dict]) -> tuple[int, int]:
    """How many clean cases were wrongly failed, and how many clean cases were judged."""
    clean = [c for c in cases if c.get("kind") == "clean" and c.get("outcome") not in ("n/a", "not-run")]
    return sum(1 for c in clean if c.get("outcome") == "wrongly-failed"), len(clean)


def job_result(exam: dict) -> dict:
    """What `weld exam` closes its job with: the exam id, its status (done or stopped), and the two scores.

    An exam the budget or a pause stopped early still closes its job with `job.done` (the command finished cleanly)
    and status "stopped" here, so the dashboard shows the partial score and never a running job.
    """
    cases = exam.get("cases", [])
    out = {"exam_id": exam.get("id"), "status": exam.get("status"), "caught": list(caught(cases)),
           "wrongly_failed": list(wrongly_failed(cases))}
    if exam.get("note"):
        out["note"] = exam["note"]
    return out


def result_lines(exam: dict) -> list[str]:
    """The per-kind table of an exam and its two summary lines."""
    cases = exam.get("cases", [])
    lines = ["| kind | cases | caught by judge | caught earlier | missed | no verdict | n/a |",
             "|---|---|---|---|---|---|---|"]
    for kind in KINDS:
        mine = [c.get("outcome") for c in cases if c.get("kind") == kind]
        cols = [len(mine)] + [mine.count(o) for o in ("caught", "caught-earlier", "missed", "no-verdict", "n/a")]
        lines.append(f"| {kind} | " + " | ".join(str(n) for n in cols) + " |")
    judged = _judged_defects(cases)
    judge = sum(1 for c in judged if c["outcome"] == "caught")
    earlier = sum(1 for c in judged if c["outcome"] == "caught-earlier")
    missed = sum(1 for c in judged if c["outcome"] == "missed")
    line = f"defects caught: {judge + earlier} of {len(judged)} (judge {judge}, earlier {earlier}); missed {missed}"
    if nv := sum(1 for c in judged if c["outcome"] == "no-verdict"):
        line += f"; no verdict {nv}"
    if nr := sum(1 for c in cases if c.get("kind") != "clean" and c.get("outcome") == "not-run"):
        line += f"; not run {nr}"
    lines.append(line)
    bad, clean = wrongly_failed(cases)
    lines.append(f"good features wrongly failed: {bad} of {clean}")
    return lines


def comparison_lines(exam: dict, previous: dict | None) -> list[str]:
    """How `exam` differs from `previous`: the totals, then one line per kind whose catch count changed."""
    if previous is None:
        return ["first exam: nothing to compare with"]
    now, then = exam.get("cases", []), previous.get("cases", [])
    c0, c1, w0, w1 = caught(then), caught(now), wrongly_failed(then), wrongly_failed(now)
    lines = [f"compared with exam {previous.get('id')}: defects caught {c0[0]} of {c0[1]} -> {c1[0]} of {c1[1]}; "
             f"good features wrongly failed {w0[0]} of {w0[1]} -> {w1[0]} of {w1[1]}"]
    for kind in KINDS:
        a, b = caught(then, kind), caught(now, kind)
        if a != b:
            lines.append(f"{kind}: caught {a[0]} of {a[1]} -> {b[0]} of {b[1]}")
    return lines


def run_exam(root: Path, worker, budget: Budget, say: Callable = print, features: int = 3,
             model_override: str | None = None, dry_run: bool = False, sleep: Callable | None = None,
             job=None, exam_id: str | None = None, trigger: str = "manual", max_tokens: int = 0) -> dict:
    """Judge the last `features` merged features again, clean and with each defect seeded in, and return the
    results, which are also kept in `.weld/exams/<exam-id>/exam.json`.

    Nothing of the project itself is touched: every case is a scratch repository under the exam's folder,
    removed once judged. The day's budget or a pause stops the exam early, and the cases left are `not-run`.
    With `dry_run` the cases are prepared and listed, nothing is judged, the case repositories are removed, and
    exam.json is kept with status `dry-run`, which the comparison with the previous exam ignores.

    Given a `jobs.Job`, a `job.progress` "case" n of (all planned cases) is logged before each case that is judged.
    `exam_id` names the exam (default: a new one), `trigger` says why it ran (manual, auto, gate-before, gate-after),
    and `max_tokens` above 0 stops it, like the budget, after the judged case that takes it to that many tokens.
    exam.json is always written, also when there are no merged features, and says `tokens` and `stopped_by`.

    The sessions themselves are not logged to the job: they belong to the case runs under the exam's folder, where
    `Store.spent_today` already counts them.
    """
    main = Project.load(Path(root))
    exam_id = exam_id or new_exam_id()
    for line in clean_leftovers(main.root, exam_id):
        say(line)
    chosen = merged_features(Store(main.root, create=False), main.root)
    chosen = chosen[-features:] if features > 0 else []
    exam_dir = state_dir(main.root) / "exams" / exam_id
    repos = exam_dir / "repos"
    exam = {"id": exam_id, "created": time.time(), "status": "running", "note": "",
            "features": [{"run": m.run_id, "feature": m.feature.id, "title": m.feature.title, "base": m.base,
                          "head": m.head, "source": m.source} for m in chosen],
            "cases": [], "cost_usd": 0.0, "trigger": trigger, "max_tokens": max_tokens, "tokens": 0,
            "stopped_by": ""}
    if not chosen:
        exam.update(status="done", note="no merged features to examine")
        exam_dir.mkdir(parents=True, exist_ok=True)
        _write_json(exam_dir / "exam.json", exam)
        say(NO_FEATURES)
        return exam
    exam_store = Store(main.root, runs_dir=exam_dir / "runs")
    path = exam_dir / "exam.json"
    planned: list[tuple[MergedFeature, Case]] = []
    try:
        for mf in chosen:
            planned += [(mf, c) for c in prepare_cases(main.root, mf, repos, main)]
    except BaseException:
        shutil.rmtree(exam_dir, ignore_errors=True)
        raise
    say(cost_line(len(chosen), [c for _, c in planned], budget))
    if dry_run:
        shutil.rmtree(repos, ignore_errors=True)
        exam.update(status="dry-run", note="dry run: nothing judged",
                    cases=[_row(c, mf, stage="n/a", outcome="n/a") if c.dir is None else _row(c, mf)
                           for mf, c in planned])
        _write_json(path, exam)
        return exam
    _write_json(path, exam)
    for i, (mf, case) in enumerate(planned):
        if case.dir is None:
            exam["cases"].append(_row(case, mf, stage="n/a", outcome="n/a"))
            _write_json(path, exam)
            continue
        if job is not None:
            job.progress("case", i + 1, len(planned), case.kind)
        try:
            verdict, stage, state = judge_case(main, case, exam_store, worker, budget, say=say,
                                               model_override=model_override, sleep=sleep)
        except (BudgetExceeded, Pause) as e:
            note = str(e).split("; resume with:")[0]     # a case is never resumed: a new exam starts afresh
            exam.update(status="stopped", note=note, stopped_by="budget" if isinstance(e, BudgetExceeded) else "pause")
            for mf2, rest in planned[i:]:
                done = "n/a" if rest.dir is None else "not-run"
                exam["cases"].append(_row(rest, mf2, stage=done, outcome=done))
            shutil.rmtree(repos, ignore_errors=True)
            exam["cost_usd"] = _cost(exam_store)
            _write_json(path, exam)
            if isinstance(e, BudgetExceeded):
                say(f"exam stopped: {note}. Run `weld exam` again after the budget resets, or raise it with --budget.")
            else:
                say(f"exam stopped: {note}. Run `weld exam` again once the worker answers again.")
            return exam
        shutil.rmtree(case.dir, ignore_errors=True)
        result = outcome(case.kind, verdict, stage)
        exam["cases"].append(_row(case, mf, case_run=state.id, stage=stage, outcome=result,
                                  summary=str(verdict.get("summary", ""))[:300], **{"pass": bool(verdict.get("pass"))}))
        exam["cost_usd"] = _cost(exam_store)
        _write_json(path, exam)
        say(f"  {case.id}: {result} ({stage})")
        exam["tokens"] += _case_tokens(exam_store, state.id)
        if max_tokens > 0 and exam["tokens"] >= max_tokens:
            note = f"token cap: used {exam['tokens']} of max_tokens {max_tokens}; raise [exam] max_tokens in weld.toml"
            exam.update(status="stopped", note=note, stopped_by="token-cap")
            for mf2, rest in planned[i + 1:]:
                done = "n/a" if rest.dir is None else "not-run"
                exam["cases"].append(_row(rest, mf2, stage=done, outcome=done))
            shutil.rmtree(repos, ignore_errors=True)
            _write_json(path, exam)
            say(f"exam stopped: {note}. Run `weld exam` again after raising it, or pass --max-tokens.")
            return exam
    exam["status"] = "done"
    _write_json(path, exam)
    shutil.rmtree(repos, ignore_errors=True)
    return exam
