"""A project the factory works on, described by its `weld.toml`.

The factory does not know what a project is made of. The project says how to install, test and
run itself, where its holdout scenarios live, and what it will let the agents do. That is the whole
contract: any repository with a `weld.toml` can be built by the factory.
"""
from __future__ import annotations

import fnmatch
import hashlib
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_NAME = "weld.toml"
LEGACY_CONFIG = "factory.toml"  # what the config file was called before the product was named Weld


def config_path(root: Path) -> Path:
    """A project's config file: `weld.toml`, or the `factory.toml` a project from before the rename still has."""
    root = Path(root)
    legacy = root / LEGACY_CONFIG
    return legacy if legacy.is_file() and not (root / CONFIG_NAME).is_file() else root / CONFIG_NAME


def is_set_up(root: Path) -> bool:
    return config_path(root).is_file()
ROLES = ("planner", "reviewer", "builder", "evaluator")
PLANNER_LIKE = ("proposer", "researcher", "design_reviewer", "product_manager")   # use the planner's model and turn limit
# Files whose change makes a feature worth screenshotting even when the plan does not mark it visual.
DEFAULT_VISUAL_PATHS = ["weld/watch.py", "weld/line.py", "scripts/screenshot.py"]


def matches_protected(path: str, patterns: list[str]) -> bool:
    """Whether a repository path matches a protected pattern: by fnmatch, or `dir/**` for any path under dir."""
    for pat in patterns:
        if fnmatch.fnmatch(path, pat) or (pat.endswith("/**") and path.startswith(pat[:-3] + "/")):
            return True
    return False


def parse_checks(text: str) -> list[str]:
    """Shell commands from the ```check fenced blocks of a scenario. Nothing is executed here.

    A block opens at a line that is exactly "```check" and closes at "```"; each non-empty line that
    does not start with `#` is one command. Blocks are concatenated in order, an unclosed block is
    ignored, and any other fence (```python, a bare ```) is skipped whole, so a "```check" inside it
    does not count.
    """
    cmds: list[str] = []
    block: list[str] | None = None     # lines of the open check block
    other = False                      # inside a fence that is not a check block
    for line in text.splitlines():
        s = line.rstrip()
        if block is not None:
            if s == "```":
                cmds += block
                block = None
            elif s.strip() and not s.lstrip().startswith("#"):
                block.append(s.strip())
        elif other:
            other = s != "```"
        elif s == "```check":
            block = []
        elif s.startswith("```"):
            other = True
    return cmds


DELIVER_MODES = ("merge", "pr")


def _deliver(path: Path, value) -> str:
    if value not in DELIVER_MODES:
        raise ValueError(f'{path}: [project] deliver must be "merge" or "pr", got {value!r}')
    return value


def _provider(path: Path, value) -> str:
    known = ("claude",)                    # weld/providers.py has the table; kept in step by a test
    if value not in known:
        raise ValueError(f'{path}: [agents] provider must be one of {", ".join(known)}, got {value!r}')
    return value


def set_model(root: Path, model: str) -> Path:
    """Write `model = "<model>"` under [agents] in the project's config, or take the line out for the default model.
    Nothing else in the file changes."""
    model = (model or "").strip()
    if any(c in model for c in '"\n\\') or len(model) > 80:
        raise ValueError(f"not a model name: {model!r}")
    path = config_path(root)
    text = path.read_text()
    line = f'model = "{model}"'
    has = re.search(r"^model\s*=[^\n]*$", text, re.M)
    if not model:
        text = re.sub(r"^model\s*=[^\n]*\n?", "", text, count=1, flags=re.M) if has else text
    elif has:
        tail = re.search(r"^model\s*=\s*(\"[^\"]*\"|'[^']*')(.*)$", text, re.M)
        text = text[:has.start()] + line + (tail.group(2) if tail else "") + text[has.end():]
    elif re.search(r"^\[agents\][^\n]*\n", text, re.M):
        text = re.sub(r"^(\[agents\][^\n]*\n)", lambda m: m.group(1) + line + "\n", text, count=1, flags=re.M)
    else:
        text = text.rstrip("\n") + "\n\n[agents]\n" + line + "\n"
    path.write_text(text)
    return path


def set_test(root: Path, command: str) -> Path:
    """Write `test = "<command>"` under [commands] in the project's config. Nothing else in the file changes."""
    command = " ".join((command or "").split())
    if not command:
        raise ValueError("the test command cannot be empty")
    import json
    path = config_path(root)
    text = path.read_text()
    line = "test = " + json.dumps(command)          # a JSON string is a valid TOML basic string
    has = re.search(r"^test\s*=[^\n]*$", text, re.M)
    if has:
        text = text[:has.start()] + line + text[has.end():]
    elif re.search(r"^\[commands\][^\n]*\n", text, re.M):
        text = re.sub(r"^(\[commands\][^\n]*\n)", lambda m: m.group(1) + line + "\n", text, count=1, flags=re.M)
    else:
        text = text.rstrip("\n") + "\n\n[commands]\n" + line + "\n"
    path.write_text(text)
    return path


def set_deliver(root: Path, mode: str) -> Path:
    """Write `deliver = "<mode>"` under [project] in the project's config, changing nothing else in the file."""
    if mode not in DELIVER_MODES:
        raise ValueError(f'deliver must be "merge" or "pr", got {mode!r}')
    path = config_path(root)
    text = path.read_text()
    line = f'deliver = "{mode}"'
    if re.search(r"^deliver\s*=.*$", text, re.M):
        text = re.sub(r"^deliver\s*=[^#\n]*", line + " ", text, count=1, flags=re.M).replace(line + " \n", line + "\n")
    elif re.search(r"^\[project\][^\n]*\n", text, re.M):
        text = re.sub(r"^(\[project\][^\n]*\n)", r"\1" + line + "\n", text, count=1, flags=re.M)
    else:
        text = "[project]\n" + line + "\n\n" + text
    path.write_text(text)
    return path


def first_open_item(path: Path | None) -> str | None:
    """The text of the first unticked `- [ ]` item in a markdown backlog, or None."""
    if path is None or not path.exists():
        return None
    for line in path.read_text().splitlines():
        s = line.strip()
        if s.startswith("- [ ]"):
            return s[5:].strip()
    return None


def open_items(path: Path | None) -> list[str]:
    """The text of every unticked `- [ ]` item in a markdown backlog, in order; [] when there is no file.

    The dashboard's "next" list reads this; `first_open_item` stays for the loop, which only needs one.
    """
    if path is None or not path.exists():
        return []
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    return [s[5:].strip() for s in (line.strip() for line in lines) if s.startswith("- [ ]")]


@dataclass
class Project:
    root: Path
    name: str
    install: str | None            # shell command, run once per worktree
    test: str                      # shell command, must exit 0 for a build to count
    check: list[str]               # further commands the evaluator may run (lint, typecheck, benchmarks)
    scenarios: Path                # folder of holdout scenarios (markdown), never edited by the builder
    backlog: Path | None           # a markdown list the self-improvement loop draws from
    protected: list[str]           # paths the builder must not change (globs, relative to root)
    max_turns: int                 # per agent run
    max_attempts: int              # builder-evaluator rounds per feature
    daily_budget_usd: float        # the factory stops when a day's spend reaches this
    model: str | None              # worker model name, or the worker's default
    role_models: dict[str, str] = field(default_factory=dict)      # per-role model, overrides `model`
    role_max_turns: dict[str, int] = field(default_factory=dict)   # per-role turn limit, overrides `max_turns`
    screenshot: str | None = None  # optional shell command given an output directory; writes PNGs there for the judge
    parallel_builders: int = 1     # how many independent features of one run are built at the same time; 1 is one after another
    planners: int = 1              # candidate plans written at the same time, each with its own reviewer; the best approved one is used
    review_lenses_over: int = 8    # a plan with more features than this is reviewed by three reviewers at once, one concern each; 0 turns it off
    area_planners: int = 0         # above 1: a lead planner splits the item into up to this many areas, each planned at the same time
    plan_ahead: bool = False       # while a backlog item is being built, plan and review the next one
    design_references: list[Path] = field(default_factory=list)   # screenshots the design jury compares against; may not exist yet
    project_map: bool = True       # every planning, building and judging session is given a short map of the project
    spec_slices: bool = True       # builder and evaluator get their feature's part of the spec plus a summary of the rest
    trust_tests: bool = True       # the evaluator is told the factory's own test run is authoritative
    test_one: str | None = None    # command prefix that runs one test module (`<test_one> tests.test_x`); None when unknown
    visual_paths: list[str] = field(default_factory=lambda: list(DEFAULT_VISUAL_PATHS))   # globs; a diff touching one of them is screenshotted
    pool_share: float = 0.6        # the share of each usage window (the plan's 5-hour allowance) the factory may use
    exam_features: int = 3         # `weld exam` judges the last N merged features
    exam_max_tokens: int = 2000000   # an exam stops after the case that takes it past this many tokens; 0 is no cap
    builder_may_run: list[str] = field(default_factory=list)   # extra command prefixes a builder may run (e.g. "node --import tsx --test", "mkdir -p")
    provider: str = "claude"       # the program that does the agents' work; see weld/providers.py
    deliver: str = "merge"         # what happens to work that passed: "merge" into your branch, or "pr" (push the branch, open a pull request)
    product_review_every: int = 0   # with --propose: a researcher, a design reviewer and a product manager rewrite the roadmap every N runs; 0 is off

    @classmethod
    def load(cls, root: Path) -> "Project":
        root = root.resolve()
        path = config_path(root)
        if not path.exists():
            raise FileNotFoundError(f"{path} not found: run `weld init {root}` to write one")
        data = tomllib.loads(path.read_text())
        p = data.get("project", {})
        cmds = data.get("commands", {})
        agents = data.get("agents", {})
        if "test" not in cmds:
            raise ValueError(f"{path}: [commands] needs a `test` command")
        role_models: dict[str, str] = {}
        role_max_turns: dict[str, int] = {}
        for role in ROLES:
            if f"{role}_model" in agents:
                role_models[role] = str(agents[f"{role}_model"])
            key = f"{role}_max_turns"
            if key in agents:
                v = agents[key]
                if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                    raise ValueError(f"{path}: [agents] {key} must be an integer of at least 1, got {v!r}")
                role_max_turns[role] = v
        flags: dict[str, bool] = {}
        for key in ("project_map", "spec_slices", "trust_tests"):
            v = agents.get(key, True)
            if not isinstance(v, bool):
                raise ValueError(f"{path}: [agents] {key} must be true or false, got {v!r}")
            flags[key] = v
        design = data.get("design", {})
        refs = design.get("references", []) if isinstance(design, dict) else None
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            raise ValueError(f"{path}: [design] references must be a list of file paths (strings) relative to the "
                             f"project root, e.g. [\"docs/design/references/example.png\"]; got {refs!r}")
        test_one = cmds.get("test_one")
        if test_one is None:    # a Python test command is nearly always unittest-compatible; anything else we cannot guess
            test_one = "python3 -m unittest" if str(cmds["test"]).strip().startswith("python") else None
        elif not isinstance(test_one, str):
            raise ValueError(f"{path}: [commands] test_one must be a command prefix (a string), got {test_one!r}")
        vpaths = cmds.get("visual_paths", list(DEFAULT_VISUAL_PATHS))
        if not isinstance(vpaths, list) or not all(isinstance(v, str) for v in vpaths):
            raise ValueError(f"{path}: [commands] visual_paths must be a list of file paths or globs (strings) relative "
                             f"to the project root, e.g. [\"src/ui/**\", \"app.css\"]; got {vpaths!r}")
        may_run = cmds.get("builder_may_run", [])
        if not isinstance(may_run, list) or not all(isinstance(c, str) and c.strip() for c in may_run):
            raise ValueError(f"{path}: [commands] builder_may_run must be a list of command prefixes (strings), "
                             f"e.g. [\"npx tsc --noEmit\", \"mkdir -p\"]; got {may_run!r}")
        share = agents.get("pool_share", 0.6)
        if isinstance(share, bool) or not isinstance(share, (int, float)) or not 0 < share <= 1:
            raise ValueError(f"{path}: [agents] pool_share must be a number above 0 and at most 1, got {share!r}")
        exam_table = data.get("exam", {})
        if not isinstance(exam_table, dict):
            raise ValueError(f"{path}: [exam] must be a table, got {exam_table!r}")
        exam_vals: dict[str, int] = {}
        for key, default, low in (("features", 3, 1), ("max_tokens", 2000000, 0)):
            v = exam_table.get(key, default)
            if isinstance(v, bool) or not isinstance(v, int) or v < low:
                raise ValueError(f"{path}: [exam] {key} must be an integer of at least {low}, got {v!r}")
            exam_vals[key] = v
        product = data.get("product", {})
        if not isinstance(product, dict):
            raise ValueError(f"{path}: [product] must be a table, got {product!r}")
        every = product.get("review_every", 0)
        if isinstance(every, bool) or not isinstance(every, int) or every < 0:
            raise ValueError(f"{path}: [product] review_every must be a whole number of runs (0 is off), got {every!r}")
        return cls(
            root=root,
            product_review_every=every,
            exam_features=exam_vals["features"],
            exam_max_tokens=exam_vals["max_tokens"],
            pool_share=float(share),
            builder_may_run=[c.strip() for c in may_run],
            visual_paths=list(vpaths),
            test_one=(test_one.strip() or None) if test_one else None,
            name=p.get("name", root.name),
            install=cmds.get("install"),
            test=cmds["test"],
            check=list(cmds.get("check", [])),
            scenarios=root / p.get("scenarios", "scenarios"),
            backlog=(root / p["backlog"]) if p.get("backlog") else None,
            protected=list(p.get("protected", [])),
            deliver=_deliver(path, p.get("deliver", "merge")),
            provider=_provider(path, agents.get("provider", "claude")),
            max_turns=int(agents.get("max_turns", 60)),
            max_attempts=int(agents.get("max_attempts", 3)),
            daily_budget_usd=float(agents.get("daily_budget_usd", 20.0)),
            model=agents.get("model"),
            role_models=role_models,
            role_max_turns=role_max_turns,
            screenshot=cmds.get("screenshot"),
            parallel_builders=max(1, int(agents.get("parallel_builders", 1))),
            planners=max(1, int(agents.get("planners", 1))),
            review_lenses_over=max(0, int(agents.get("review_lenses_over", 8))),
            area_planners=max(0, int(agents.get("area_planners", 0))),
            plan_ahead=bool(agents.get("plan_ahead", False)),
            design_references=[root / r for r in refs],
            **flags,
        )

    def model_for(self, role: str) -> str | None:
        """The model a role uses: its own, else the shared one, else None (the worker's default)."""
        role = "planner" if role in PLANNER_LIKE else role
        return self.role_models.get(role) or self.model

    def max_turns_for(self, role: str) -> int:
        """The turn limit a role uses: its own, else the shared `max_turns`."""
        role = "planner" if role in PLANNER_LIKE else role
        return self.role_max_turns.get(role, self.max_turns)

    def scenario_files(self) -> list[Path]:
        if not self.scenarios.exists():
            return []
        return sorted(p for p in self.scenarios.rglob("*.md") if p.is_file())

    def scenario_checks(self) -> list[tuple[str, list[str]]]:
        """(path relative to the scenarios folder, commands) for each scenario with a ```check block, sorted."""
        out = []
        for f in self.scenario_files():
            try:
                cmds = parse_checks(f.read_text())
            except (OSError, UnicodeDecodeError):
                continue
            if cmds:
                out.append((f.relative_to(self.scenarios).as_posix(), cmds))
        return out

    def match_scenario(self, name: str) -> str | None:
        """Resolve a name an agent wrote (a path, a base name or a title) to a scenario file name, or None."""
        if not isinstance(name, str):
            return None
        n = name.strip().strip("`'\"").lstrip("# ").strip().replace("\\", "/")
        if n.startswith("./"):
            n = n[2:]
        n = n.casefold()
        prefix = self.scenarios.name.casefold() + "/"
        if n.startswith(prefix):
            n = n[len(prefix):]
        if not n:
            return None
        try:
            files = [(f.relative_to(self.scenarios).as_posix(), f) for f in self.scenario_files()]
        except (OSError, ValueError):
            return None

        def stem(s: str) -> str:
            s = s.casefold()
            return s[:-3] if s.endswith(".md") else s

        def title(f: Path) -> str | None:
            try:
                lines = f.read_text().splitlines()
            except (OSError, UnicodeDecodeError):
                return None
            return next((line[2:].strip().casefold() for line in lines if line.startswith("# ")), None)

        rules = (lambda rel, f: stem(rel) == stem(n),                      # the relative path
                 lambda rel, f: stem(rel.rsplit("/", 1)[-1]) == stem(n),   # the base name
                 lambda rel, f: title(f) == n)                             # the first `# ` heading
        for rule in rules:
            hits = [rel for rel, f in files if rule(rel, f)]
            if len(hits) == 1:      # more than one is ambiguous: no match by this rule
                return hits[0]
        return None

    def scenarios_digest(self) -> str:
        """A fingerprint of the holdout scenarios, so any change to them during a build is caught."""
        h = hashlib.sha256()
        for p in self.scenario_files():
            h.update(p.relative_to(self.scenarios).as_posix().encode())
            h.update(p.read_bytes())
        return h.hexdigest()[:16]

    def protected_paths(self) -> list[str]:
        rel_scenarios = self.scenarios.relative_to(self.root).as_posix() if self.scenarios.is_relative_to(self.root) else None
        out = list(self.protected)
        if rel_scenarios:
            out.append(f"{rel_scenarios}/**")
        out.append(config_path(self.root).name)      # the config file this project really has
        return out


TEMPLATE = """# The factory's contract with this project. See the software-factory README.
[project]
name = "{name}"
scenarios = "scenarios"        # holdout scenarios the evaluator grades against; the builder may not touch them
# backlog = "BACKLOG.md"       # a list of improvements the self-improvement loop draws from
protected = []                 # globs the builder must leave alone, besides the scenarios and this file
# deliver = "pr"               # open a pull request for work that passed, instead of merging it (needs the gh CLI)

[commands]
# install = "npm ci"
test = "{test}"
check = []                     # e.g. ["npm run lint", "npx tsc --noEmit"]
# builder_may_run = ["mkdir -p"]   # optional: further command prefixes a builder may run (a single-test runner, a typecheck)
# test_one = "python3 -m unittest"   # optional: runs one test module (`<test_one> tests.test_x`); the evaluator may use it when trust_tests is on
# screenshot = "python3 scripts/screenshot.py"   # optional: takes an output directory, writes PNGs there for the judge to look at
# visual_paths = ["src/ui/**", "app.css"]   # optional: screenshots are taken only for features marked visual or whose diff touches one of these globs (default: the factory's dashboard files)

[agents]
# provider = "claude"          # the program that does the agents' work; Claude Code is the one there is today
max_turns = 60                 # per agent run
max_attempts = 3               # builder and evaluator rounds per feature
daily_budget_usd = 20.0        # the factory stops for the day at this spend
# pool_share = 0.6   # the share of each usage window (the plan's 5-hour allowance) the factory may use; the rest is left for you
model = "sonnet"               # shared by every role that has no model of its own; remove the line to use your plan's default model
# Per-role overrides, each optional; a role without one uses `model` / `max_turns` above.
# planner_model = "opus"       # a role's own model; falls back to `model`
# reviewer_model = "sonnet"
# builder_model = "sonnet"
# evaluator_model = "opus"
# planner_max_turns = 40       # a role's own turn limit; falls back to `max_turns`
# reviewer_max_turns = 40
# builder_max_turns = 80
# evaluator_max_turns = 60
# Three ways the factory spends fewer tokens; each is on unless set to false here.
# project_map = true           # a short map of the project (.weld/map.md) saves every session from exploring; `--without map` turns it off for one run
# spec_slices = true           # builder and evaluator get their feature's part of the spec, not all of it; `--without slices` turns it off for one run
# trust_tests = true           # the evaluator relies on the factory's own test run instead of repeating it; `--without trust` turns it off for one run

# [design]
# Screenshots the design jury (`weld jury`, `weld design`) is shown as the standard of craft to
# compare against; paths are relative to this file. Missing files are skipped with a warning.
# references = ["docs/design/references/example.png"]   # screenshots the design jury compares against, as the standard
"""


def write_template(root: Path, test: str = "echo 'no tests yet' && exit 1") -> Path:
    path = config_path(root)
    if path.exists():
        raise FileExistsError(f"{path} already exists")
    path.write_text(TEMPLATE.format(name=root.name, test=test))
    (root / "scenarios").mkdir(exist_ok=True)
    return path
