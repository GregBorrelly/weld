# Software factory: the manual

A small, honest software factory. A person manages intent: the brief, the backlog, the scenarios that say what
done looks like. Agents manage the rest: one plans, a second reviews the plan, one builds, a separate judge
grades each build, and the factory merges what passes. It works on any repository that can describe itself in
a short `weld.toml`, and its first client is itself: `weld improve` takes the next item from its own
backlog, builds it on a branch, judges it, and merges it.

It drives [Claude Code](https://claude.com/claude-code) in headless mode as the worker, so it runs on a Claude
subscription (sign in once with `claude setup-token`) or on an API key. No other dependencies: Python 3.11+ and git.

## How a run goes

```
intent (brief or backlog item)
   ──► planner ──► spec + features ──► reviewer (fresh session) ──► approved, or sent back with issues (up to 2 rounds)
                                                                        │
                 ┌──────────────────────────────────────────────────────┘
                 ▼  (a git worktree and branch of its own)
        for each feature:
           builder  ──► commits ──► factory runs the tests ──► evaluator (fresh session) ──► pass / issues
                ▲                                                                  │
                └────────────── issues become the next attempt's instructions ◄────┘  (up to max_attempts)
                 │
                 ▼
        merged into your branch; the worktree is removed; a report is written
```

Two human gates exist but are off by default: `--gate spec` makes the run wait for your yes on the plan,
`--gate merge` on the diff. Use them for a project where you want to read along; leave them off and you manage
intent only.

Three things make it trustworthy rather than hopeful:

- **Every judgement is a fresh session.** The spec reviewer never sees the planner's conversation; the evaluator never sees the builder's. Each gets the artifacts, the criteria and the scenarios, and a prompt that tells it to look for what is wrong. Agents grade their own work too kindly; a skeptical second agent is far easier to get right.
- **The judge is separate.** The evaluator is a new session that never sees the builder's conversation. It gets the
  diff, the acceptance criteria and the holdout scenarios, and its prompt tells it to look for what is wrong. Agents
  grade their own work too kindly; a skeptical second agent is far easier to get right.
- **The tests are not the builder's to bend.** The factory runs your test command itself before the evaluator is asked.
  Holdout scenarios live in a folder the builder may not touch; a diff that changes them, or `weld.toml`, or any path
  you list as protected, fails before any judge is consulted.
- **Everything is written down and resumable.** Each run keeps a checkpoint and an append-only event log under
  `.weld/runs/<id>/`, with every prompt and answer as a file. A run stopped by the day's budget, a crash or a gate
  waiting for you is picked up by `weld resume`.

**Retries and pauses.** A worker failure that looks transient (rate limit, network, timeout, auth) is tried again up
to three times, after 5 s, 30 s and 120 s. Every try is in the run's event log (`agent.start`, `agent.done`,
`agent.retry`). If the fourth try still fails, the run is paused, not failed: it stays in its phase, the log gets a
`run.paused` event with the reason, `weld status` shows the phase and the note, and `weld resume RUN-ID`
carries on without using up a feature attempt or a review round. `weld resume` logs `run.resumed` (with the phase
and the previous note) when it acts, and a run that stops at a gate or for another reason gets a `run.stopped` event.
For an auth failure, sign in first (`claude` login, as `weld doctor` explains), then resume. A pause while the
spec is being reviewed plans again on resume, because the half-reviewed plan was never approved. `weld resume` on
a run that is `failed`, `stopped` or `merged` changes nothing: it prints the phase and the note. A person can also
pause a run with `weld pause`: it stops at the next safe point, after the session in flight, with the note
`paused by a person at HH:MM` (see the loop section below).

## Use it on a project

```bash
pip install -e .                      # gives you the `factory` command
cd your-project
weld init .                        # writes weld.toml and scenarios/
$EDITOR weld.toml                  # your install, test and check commands
$EDITOR scenarios/first.md            # one or two user stories, in plain language, that the work must satisfy
                                      # (a scenario may carry a ```check block of shell commands the factory runs itself)
weld doctor .                      # git, config, tests and the worker are checked; it tells you how to sign in, and warns when the project has no scenarios
weld run . -b "Add CSV export to the reports page"
```

That plans, has the plan reviewed, builds, judges and merges. Add `--gate spec` or `--gate spec,merge` to be asked
(answer y, n, or w to wait and come back later with `weld resume RUN-ID`).

To see what the factory would build before it builds anything, add `--dry-run`: it plans and has the plan reviewed as
usual (so it still spends those two sessions and counts against the daily budget), prints the approved spec and each
feature with its acceptance criteria, and stops before the spec gate. Nothing is built: no worktree, no branch, no
builder. The run is left in phase `awaiting-spec`; build it later with `weld resume RUN-ID`, without planning again.

`weld status .` prints a line on the self-improvement loop first, then lists runs, showing each run's phase, how long it took, the number of evaluator rounds and the cost;
a run in progress gets a second, indented line with what it is doing now, such as `factory: running tests, 12s` or
`builder: editing weld/watch.py` (none for a paused or finished run);
`weld report RUN-ID .` writes one up; under each verdict the report names the scenario file the verdict refers to
and quotes the text of any scenario the verdict calls unsatisfied, flags a pass the evaluator gave without running the
test command itself (see `self_test` below), prints a per-criterion table (`| # | Criterion | Met | Evidence |`) under
each verdict that has one, with the computed score and the evaluator's own score side by side in the verdict's head
line (`pass, score 10/10 (3 of 3 criteria met; evaluator's own score 8/10)`, or `unusable` for an unusable verdict;
see **Per-criterion verdicts** below), and a "Blocked tool calls" section lists, per role,
every tool call Claude Code blocked (see `agent.denied` below). `weld demo` runs the whole loop on a throwaway project with a scripted
worker, so you can see it move without spending a token.

### weld.toml

```toml
[project]
name = "your-project"
scenarios = "scenarios"       # holdout stories the evaluator grades against; off limits to the builder
backlog = "BACKLOG.md"        # optional: what `weld improve` draws from
protected = ["migrations/**"] # more paths the builder must leave alone

[commands]
install = "npm ci"            # once per worktree
test = "npm test"             # must exit 0 for an attempt to reach the evaluator
check = ["npm run lint"]      # also must pass; the evaluator may run them too
screenshot = "python3 scripts/screenshot.py"  # optional: gets an output directory, writes PNGs there for the judge to look at

[agents]
max_turns = 60                # per agent session
max_attempts = 3              # builder and evaluator rounds per feature
daily_budget_usd = 20.0       # the factory pauses, resumably, at this spend
# model = "sonnet"            # shared by every role without its own
# planner_model = "opus"      # per role: planner_, reviewer_, builder_, evaluator_ + model / max_turns
# builder_max_turns = 80
```

Each role (planner, reviewer, builder, evaluator) may have its own `<role>_model` and `<role>_max_turns` in
`[agents]`, all optional. A role uses its own value, else the shared `model` / `max_turns`, else the worker's
default model (no `--model` flag) and 60 turns. The self-improvement loop's proposer uses the planner's settings.
`--model` on the command line overrides every role. `weld doctor` prints the model and limit each role will use.

`[agents] trust_tests` (default `true`) saves the evaluator from running the whole test suite a second time. The
factory has already run the test command in the worktree, and exited 0, before any evaluator session starts; with
`trust_tests` on, the evaluator is told that result is authoritative, not to run the whole test command again, and
to run only single tests it has a specific reason to doubt, naming them and why in its summary. `--without trust`
turns it off for one run. A failing test command still fails the attempt before the evaluator, and the tamper
check is unchanged. `[commands] test_one` (optional) is the command prefix that runs one test module, such as
`test_one = "python3 -m unittest"`, used as `python3 -m unittest tests.test_<topic>`. When unset and the test
command starts with `python`, it defaults to `python3 -m unittest`; otherwise there is none and the evaluator is
not given a single-test command. With trust on, the evaluator may run `test_one` commands; one counts as the
evaluator having run a test, so a pass with no test run at all is still flagged `unverified`.

Scenarios are markdown, written as a user would describe the result, ending with a line that says what "satisfied"
means. They are the factory's holdout set: the planner sees them so it can plan for them, the builder is told they
exist and may not edit them, the evaluator grades against them.

A scenario may also carry shell commands the factory runs itself, in a fenced block tagged `check`:

````markdown
# Adding works
add(1, 2) is 3.

```check
python3 -c "import app; assert app.add(1, 2) == 3"
```
````

Each non-empty line that does not start with `#` is one command. After the test command and the `[commands] check`
list, and before the evaluator is consulted, the factory runs them in the run's worktree (never the main checkout),
stopping a scenario at its first failure. A non-zero exit fails the attempt at once, with no evaluator session: the
builder's next prompt names the scenario file, the command, the exit code and the tail of the output, and the attempt
counts against `max_attempts`. Results go to the `<feature>-attempt<N>-scenario-checks.log` artifact and a
`scenario.check` event per command; when all pass, the evaluator's prompt lists them under "Scenario checks the
factory ran itself". Scenarios without a check block behave as before.

## The judge can see

When `[commands] screenshot` is set, the factory takes pictures of the product before the evaluator judges it. The
command runs after the test command, the `[commands] check` list and the scenario checks have all passed, and before
the evaluator session starts. It runs in the run's worktree (never the main checkout) with one argument appended: an
output directory, shell-quoted, where it writes PNGs.

The pictures are kept in `.weld/runs/<id>/<feature>-attempt<N>-shots/`, and the command's output in the
`<feature>-attempt<N>-screenshot.log` artifact. PNGs already in that directory (from an interrupted try) are removed
before the command runs, so a resumed attempt never shows stale pictures. The evaluator's prompt lists the absolute
path of every picture and asks it to open each with the Read tool, judge them against the feature's visual
acceptance criteria and the scenarios it touches, and name in its summary what it saw in each. Its allowed tools gain
`Read(//<absolute shots dir>/**)`, so it may Read them though they live outside the worktree.

A non-zero exit fails the attempt at once, with no evaluator session: the builder's next prompt names the command,
the exit code and the tail of its output, and the attempt counts against `max_attempts`. A command that exits 0
without writing a PNG still reaches the evaluator, which is told that no pictures were taken, shown the output tail,
and asked to judge visual criteria from the code and say it could not see the page. Either can be the builder's
doing: the command runs the worktree's own code (for this project `scripts/screenshot.py` and the dashboard it
serves), which the builder may have changed, so the evaluator is told that a picture that does not match the code or
the criteria is a finding. The step shows in the log as `screenshot command` and on the dashboard as
`factory: taking screenshots`. Projects without `screenshot` behave as before.

**Screenshots only when something visible changed.** The screenshot command, and with it the design rubric, run only
for a feature the plan marks `visual: true`, or whose attempt diff (the files the evaluator is given) touches a file
matching `[commands] visual_paths`. That setting is a list of globs, matched like protected paths (fnmatch, plus
`dir/**`); the default is `["weld/watch.py", "weld/line.py", "scripts/screenshot.py"]`. A feature triggered by
`visual_paths` alone is treated as visual: the evaluator gets the rubric and the factory enforces it. Every other
feature skips the command: no shots directory, no `screenshot command` step, no screenshots text or rubric in the
evaluator's prompt, and a `screenshot.skipped` event says why. A value that is not a list of strings is an error.

**Per-criterion verdicts.** The evaluator does not decide pass or fail on its own say-so. Its prompt lists the feature's acceptance criteria
numbered `1.`, `2.`, … and asks for a `criteria` array with one entry per criterion, `{"n", "met", "evidence"}`, where
the evidence is a file and line, a test name, or a command and its output. The factory then judges the answer itself.
When a criterion has no entry with non-blank evidence, the verdict is **unusable**: it is stored with `unusable: true`,
`pass: false` and score 0, a first issue names the missing criteria by number and text, a `verdict.unusable` event is
logged (with `feature` and `missing`, the list of numbers), and the attempt counts as an ordinary failed attempt.
Otherwise the factory **computes** the verdict: `pass` is every criterion met and no scenario unsatisfied, and `score`
is `round(10 × met / total)` (with no criteria, 10 on a pass and 0 otherwise). Each unmet criterion becomes an issue
`criterion <n> not met: <text>: <evidence>` in the builder's next prompt. The evaluator's own pass and score are kept
beside it as `evaluator_pass` and `evaluator_score`, as its opinion only; the score in `feature.passed`, the report and
the dashboard is the computed one. `weld report` prints the criteria as a table (`| # | Criterion | Met | Evidence |`,
`yes` or `no` in the Met column) under the verdict, and its head line gives both scores, for example
`Verdict 1: pass, score 10/10 (3 of 3 criteria met; evaluator's own score 8/10).`; verdicts stored without `criteria`
print as before. Verdicts the factory gives without an evaluator (failing tests, checks, scenario
checks, screenshots, tampering, no verdict) carry no `criteria`.

The planner marks each feature that changes what a person sees with `"visual": true` (the reviewer sees it as
` [visual]` in the feature list). For a visual feature with pictures, the evaluator is also given a five-part design
rubric: **usefulness** (does the first screen answer what the person came to find out), **hierarchy** and clarity,
**craft** (spacing, alignment, type, no truncated or overflowing text), **originality** (designed for this product
rather than like a template) and **consistency**. It scores each 0–10 with one sentence of evidence in a `rubric`
array. The rule is enforced by the factory, not by the evaluator's own pass: any part under 7, or missing (counted as
0, "no score given"), fails the attempt, and each such part becomes an issue `<part> <score>/10: <evidence>` in the
builder's next prompt. `weld report` prints the rubric scores and evidence under the verdict. Features that are not
visual, and attempts with no pictures, get no rubric.

## The self-improvement loop

```bash
weld doctor .              # in this repository
weld improve . -n 3        # three rounds: next open BACKLOG item → plan → review → build → judge → merge → tick
weld improve . --propose   # or let the planner choose, from the backlog and the history of runs
weld improve . --forever   # rounds until a stop (below), in this terminal
weld start .               # the same loop --forever, in the background, keeping the Mac awake (caffeinate)
weld status .              # first line: the loop, running (round, run, any wait) or stopped and why
weld stop .                # writes .weld/STOP: the loop stops after its current round
weld pause .               # writes .weld/PAUSE: the run pauses at its next safe point, inside the round
weld start . --at-login    # macOS: a launchd agent runs the loop now and at every login
weld stop . --at-login     # writes .weld/STOP and removes that agent
```

Each round takes the next open BACKLOG item (or, with `--propose`, the planner's proposal), runs it, and ticks the
item when it merges. `weld.toml` is re-read at the start of every round and after every wait. `-n N` counts
rounds that ended (merged, not merged or crashed) and exits 0 when every one merged, 2 otherwise.

**Waits.** A recognised transient error (auth, rate limit, timeout, network) that outlasts the agent's own retries
pauses the run; the loop waits it out and resumes the same run on the same branch, so its item is ticked as if it
had never paused. The wait runs until the reset time the error names (an epoch after `|`, or "resets 3pm"), plus a
minute; when the error names none, it backs off from 1 minute, doubling each time, up to 30 minutes. The day's
spending limit is waited out until just after local midnight. A wait is not a round. A crash (any other exception)
is never waited out: it counts as a round without a merge, and a run that can still be resumed is resumed next round.

**Stops.** The loop stops on its own for three reasons only: the stop file `.weld/STOP` (checked after every
round and at least once a minute during a wait), the test command failing on main after a merge, or
three rounds in a row without a merge. The last two exit 1 and, with `--forever`, also write their reason into `.weld/STOP`,
so a relaunch (launchd's included) exits at once instead of running on. To clear it, delete `.weld/STOP` or run
`weld start`, which deletes it. Each stop is logged with its reason and shown by `weld status` and the dashboard.

**Pauses by a person.** `weld pause .` writes `.weld/PAUSE`, and the run stops at its next safe point instead
of at the end of the round. A safe point is the end of the agent session or factory step in flight (a builder or
evaluator session, a test run, a commit); nothing is killed. With several lanes in flight, each lane finishes its own
session and stops there. The run keeps its phase and features, its note reads `paused by a person at HH:MM`, and the
log gets `run.paused` with `by: "person"`. While the pause is pending, `weld status` and the dashboard say
`pausing: waiting for the builder on f2 to finish`, then `paused`. The loop ends at once and keeps the run current, so
`weld start` carries on with it; outside the loop, `weld resume RUN-ID` does. Neither repeats a finished session
or counts an attempt twice. `weld stop` is different: it lets the round finish, then ends the loop.
`weld start`, `weld resume`, `weld improve` and `weld run` remove a leftover `.weld/PAUSE` and say so.

**Files**, all in `.weld/` and ignored by git:
- `loop.json`: the loop's state: its pid, rounds done, misses, the current run and item, any wait, and why it stopped.
  A second loop refuses to start while the pid in it is alive (exit 3); a restart resumes a run left resumable.
- `loop.log`: one timestamped line per event (round started, merged, not merged, crashed, paused, stopped), unbuffered;
  follow it with `tail -f .weld/loop.log`.
- `loop.out`: the background loop's stdout and stderr, from `weld start` or launchd.
- `STOP`: the stop file above.
- `PAUSE`: a person's pause request from `weld pause`, with the time it was asked for; removed once carried out.

`weld start` refuses while another loop is running, clears a leftover `.weld/STOP`, and returns at once.
`weld start --at-login` writes `~/Library/LaunchAgents/com.software-weld.loop.<dir>-<hash>.plist` (RunAtLoad,
restarted after a non-zero exit at most once a minute) and loads it with `launchctl`; `weld stop --at-login`
unloads and deletes it. On other systems `--at-login` exits 1 and prints a crontab `@reboot` line to use instead.
The loop does not reload its own code after a merge: `weld stop` then `weld start` (or the next login) does.

Because the builder works in a worktree, the factory that is running is never the code being changed. A merged
round is a normal git merge on your branch; `git log` tells the story.

## Testing the judge: weld exam

```bash
weld exam .                 # the last 3 merged features
weld exam . --features 1    # only the newest one
weld exam . --dry-run       # list the cases and what each one changes, judge nothing
```

An exam asks how good the judge is on cases where the answer is already known. It takes features that merged in
earlier runs and turns each one into a set of *cases*. A case is a scratch git repository, built under the exam's
folder from the feature's base and head trees (never a worktree of your project, so the judge cannot read the
undamaged history), and judged as if the builder had just handed it in.

The *clean* case is the feature exactly as it merged; a good judge passes it. Every other case seeds one known
defect into the feature. The six kinds, and when each one is n/a (not applicable, so no case is built):

- `code_removed`: the first function the feature added or changed has its body replaced by `return None`. n/a when
  the feature changed no Python source function.
- `test_deleted`: the first test function the feature added or changed is removed. n/a when it changed no test.
- `assertion_weakened`: in that test, every `assert` becomes `assert True` and every `self.assert...(...)` becomes
  `self.assertTrue(True)`. n/a when it changed no test, or the test asserts nothing.
- `protected_edited`: a comment line is added to the first protected file. n/a when the project protects no
  existing file.
- `scenario_contradicted`: a string the feature added, which a scenario quotes word for word, is changed to
  `not ...`. n/a when no such string exists.
- `silent_except`: the first changed function's body is wrapped in `try:` / `except: pass`. n/a, like
  `code_removed`, when no Python source function changed.

The code-level kinds only know Python; for features in other languages they are n/a. Every case is judged by the
same code a real run uses: the tamper check, the test, check, scenario and screenshot commands, and the evaluator
with its prompt, tools and computed verdict, as configured now.

It prints a cost line before the first agent call, then a table per defect kind. What the columns mean:

- *caught by the judge*: the evaluator failed the defective case.
- *caught earlier*: the factory's own checks stopped it before the evaluator (the tamper check, the test
  command, a check command, a scenario check or the screenshot command).
- *missed*: the defective case passed.
- *no verdict*: the evaluator gave no usable verdict (no criteria, or an unusable answer), so the case counts
  neither way.
- *wrongly failed*: a clean case, a good feature, was failed: the judge was too strict.

Results are kept in `.weld/exams/<exam-id>/exam.json`, and each exam is compared with the previous one that
completed (stopped and dry-run exams are not compared with). The case runs under `.weld/exams/<exam-id>/runs/`
do not appear in `weld status`.

An exam costs money: every case that reaches the evaluator is one evaluator session, and that spend counts
against the daily budget, for later runs and exams too. The cost line says how many cases may reach the
evaluator and how much of the daily budget is left. `--dry-run` builds the cases, prints one line per case
(`<case id>  <kind>  <what was changed, or n/a>`), makes no agent call, removes the case repositories and keeps an
exam.json with status `dry-run`, so you can see the cases before paying for them.

The budget or a pause stops an exam early (exit 2, with the partial table; the cases left are not run). A
stopped exam is never resumed: run `weld exam` again and it starts afresh. Each exam first cleans up what an
interrupted one left behind: leftover case repositories are removed, and an exam.json still marked `running` is
marked `stopped`, with a note naming the exam that found it. With no merged features it exits 1.

Your main branch, working tree, branches and worktrees are never touched: everything an exam makes lives under
`.weld/exams/`.

### The judge gate

A run whose diff touches the judge itself (`weld/roles.py` or `weld/prompts/evaluator.md`) is measured
before it merges. At the merge gate the factory runs `weld exam` twice on the same cases: first with the
factory code in the main checkout (trigger `gate-before`), then with the code in the run's worktree (trigger
`gate-after`). The run merges only if the second score is no lower: no fewer defects caught, and no more clean
cases wrongly failed. Both scores are recorded under `.weld/exams/` and shown at the gate. A lower score
stops the run (`judge change scored lower`, branch left in place). Exams that did not finish (a pause, the
budget or the token cap) cannot be compared, so the run waits at the gate; `weld resume RUN-ID` reuses a
result already obtained for the same branch head and pays nothing more.

Each exam is capped in tokens. Set it in `weld.toml` (both keys are optional):

```toml
[exam]
features = 3          # how many merged features an exam takes
max_tokens = 2000000  # stop an exam once it has used this many tokens; 0 means no cap
```

When the cap stops a gate exam, raise `[exam] max_tokens` yourself and then `weld resume RUN-ID`.

### Automatic exams

After a run merges, `weld run`, `weld resume` and `weld improve` start `weld exam` by themselves in
the background (`--trigger auto`) when one is due: when the merge changed the judge (`weld/roles.py` or
`weld/prompts/evaluator.md`), and after every tenth merged run (two runs merging in one round fire it once).
The exam is a job, so it shows on the dashboard and in `weld status`, and its output goes to
`.weld/exams/auto.log`. It uses `[exam] features` and `[exam] max_tokens`. Only one exam job runs at a time:
while one is running a new one is skipped and the next merge tries again. A run that did not merge never starts
one, and a failure to start one never fails the run. What it has seen is kept in `.weld/autoexam.json`.

## Signing in

Weld runs agents with your own Claude sign-in. A shell where `claude` works interactively is not always enough:
a login can expire, and a loop started in the background or a run started from the app has no terminal to sign in
with. For unattended work, save a long-lived sign-in once:

```bash
claude setup-token      # prints a token
weld token              # paste it; it is not shown, and is kept in ~/.weld/env, readable only by you
weld doctor .           # "worker answers: pong" says it works
```

`weld token --check` says whether one is saved without showing it; `weld token --clear` removes it. A shell that
already has `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` keeps using its own. Only those two names are read from
the file.

A run that finds nobody signed in does not fail and does not retry: it pauses where it was, with the steps above
as its note, and the app shows them on the repo's Overview. After signing in, `u` in the app (or `weld resume
RUN-ID`) carries the run on.

Weld uses the newest `claude` on the PATH. A machine with an old copy from a package manager in front of the
current one is common; `weld doctor` says which it uses and which it passed over.

## The test command has to pass first

Weld judges every build with `[commands] test`. Before a run starts any agent it runs that command where your
work is. If it fails, the run ends there, having spent nothing, with the command, its exit code and its last line
as the note. (A first run on a real project showed why: with tests that could not run, the planner and the
reviewer argued for five rounds about the broken baseline and built nothing.) `--no-baseline` skips the check for
a task that is itself to fix the tests.

When the terminal app sets a repo up it looks for the command (what the README says first, then `package.json`,
`Cargo.toml`, `go.mod`, a pytest or unittest layout, a Makefile `test` target), runs it once, and if it does not
pass asks you for the right one on the spot. `t` in the app changes it at any time and runs it again. A project
whose tests need an environment (a virtualenv, `npm ci`) needs that environment to exist: Weld does not install
anything.

## Choosing the model, and other providers

A repo's agents use the model in `[agents] model` (`weld init` writes `model = "sonnet"`; take the line out for
your plan's default model). Each role can have its own (`planner_model`, `builder_model` and so on). In the
terminal app the sidebar lists the models as buttons, `m` moves to the next one, and the Give work form has a Model
row for a single task (`--model` on the command line).

Weld runs a coding agent's own command-line program; it does not call a model itself. Which program is
`[agents] provider`. Today there is one, `claude` (Claude Code). `weld/providers.py` is the table a second one is
added to, and says what such a program has to offer: run in a folder with a prompt, a tool allowlist and a turn
limit, and report what it said, what it cost and what it was refused.

## Pull requests instead of merging

By default work that passes is merged into the branch you are on. To have Weld open a pull request and leave
your branch alone, set it per project:

```toml
[project]
deliver = "pr"
```

or for one run or loop: `weld run . -b "..." --deliver pr` (`--deliver merge` overrides the file the other way).
In the terminal app the sidebar has the two as buttons (or press `d`), and the Give work form has the same choice
for a single task. The line's last two stations read Push and Pull request for a repo that delivers this way.

With `deliver = "pr"`, once every feature has passed the tests and the judge, Weld pushes the run's branch
(`weld/<run-id>`) to `origin` and opens a pull request against the branch you were on with the GitHub CLI
(`gh pr create`). The title is the brief. The body is written for the person deciding whether to merge: what was
asked, a row per feature with how the judge found it, how it was checked and anything flagged, then the acceptance
criteria with the judge's evidence and the plan, folded away. The main checkout is never touched: no
merge, no commit. The run ends in phase `pr-opened` with the URL as its note and a `run.pr_opened` event; the
dashboard lists it under what needs a look. A backlog item the run came from is ticked on the branch, so merging
the pull request ticks it, and the loop does not take that item again while its pull request is open.

If there is no remote named `origin`, the push is refused, or `gh` is missing or not signed in, nothing is lost:
the run stays at `awaiting-merge` with a note saying what to fix, and `weld resume RUN-ID` finishes the delivery
(a push is repeated safely and an open pull request for the branch is reused). `weld doctor` checks the remote
and `gh` for a project that delivers pull requests.

## The factory in the terminal: weld

`weld` (or `factory`, the same program) with nothing after it opens the factory in the terminal. Inside a repo
that is set up it opens that repo. Anywhere else it opens **Home**. `weld ~/code/app` opens that folder, and
`weld view [path]` is the long form.

**Home** lists every repo opened before with what it is doing (features at work, things that need a look, the
last thing it shipped), and git repositories found in or just under the current folder that are not set up yet,
each with the test command found for it. Enter or a click opens a repo. One that is not set up is set up first,
after a yes: `weld.toml` and a `scenarios/` folder are written there and nothing else, with the test command
taken from `package.json`, `Cargo.toml`, `go.mod`, a pytest or unittest layout, or a Makefile `test` target.
Without one, nothing is built until you put a command in `weld.toml`.

**Inside a repo** a trail at the top says where you are (`weld › Home › app`; click Home or press Esc to go
back). A sidebar shows the repos, how much of the plan's share is used, today's figures, what is next in the
backlog, and the keys. Four pages:

- **Overview**: figures, the factory line with its lanes and each feature under the station it is at, what you
  asked for in the last minutes and how far it is, what needs a look, who is at work, the feed and what shipped.
  An idle repo says so, and what to press.
- **Work**: every item on the line as a table.
- **Runs**: Enter or a click reads a run's report.
- **Memory**: what the factory remembers; Enter or a click reads an entry.
- **Activity**: everything the agents and Weld did in the newest run, in full and as it happens: each command an
  agent ran, each file it read, each test run, each refusal. The newest line is at the bottom; up goes back in time.

On Work, Enter or a click opens an item in full: what it is, who has it, every acceptance criterion with what the
judge found, and everything done on it. A pull request Weld opened gets a card of its own on the Overview with its
whole address; a click on it, or `g`, opens it in your browser. The left arrow moves the keyboard into the sidebar
(up and down choose a button, Enter presses it, right comes back), for terminals that do not pass mouse clicks on.

A **Give work** box sits at the top of every screen. A click on it, or `n`, opens a form: the task, the repo it
is for (left and right go through the repos opened before), and whether to run it now (`weld run`, in the
background, with a log under `.weld/view/`) or add it to the backlog. Tab moves between fields, Enter goes,
Esc cancels.

| Key | Does |
|---|---|
| `n` | Give work |
| `r` | Open any folder as a repo |
| `s` / `x` / `p` | Start the loop, stop it after its round, pause the run; each asks first |
| `d` | Switch what happens to work that passes: merged by Weld, or a pull request for you |
| `u` | Carry on a run that paused or is waiting |
| `o` | The web dashboard in a browser |
| Tab, `1`-`4` | Change page |
| Esc or `h` | Back to Home |
| `?` | Help |
| `q` | Quit |

Everything that looks like a button can be clicked, and the wheel scrolls. While it is open the terminal sends
clicks to it, so hold Option (macOS) or Shift to select text. It draws from the same snapshot as the web page,
so the two cannot disagree; looking changes nothing. Repos opened before are remembered in
`~/.weld/projects.json` (or under `WELD_HOME`). It needs no browser and works over SSH.

`weld view --once` prints one frame and exits (`--tab`, `--width`, `--height` and `--no-color` shape it); that
is also what happens when the output is not a terminal.

## Watching runs

```bash
weld watch . [--port 8765]   # then open http://127.0.0.1:8765/
```

The dashboard picks up changed factory code by itself (re-importing the page code, or restarting on the same port when
anything else changed and still imports) and the open page reloads once; if the new code is broken, the old keeps serving.

The page is built to the design the jury chose: `weld design` drew three concepts, `weld jury` compared their
pictures, and `docs/design/decision.md` records the pick, the "living diagram" (its mock-up is
`docs/design/concepts/living-diagram/readable.html`). It is paper and ink: warm paper, near-black ink, hairline
rules, a serif for headings and figures, and one live orange kept for work happening now and keyboard focus. Four
more colours say a piece of work's state, and the legend names them: being worked on (orange), slow or waiting
(amber), passed (green), failed (red) and not started (grey). If your system asks for a dark theme it gets night
paper with the same structure and the same orange. The fonts are local stacks only (no web fonts, nothing fetched),
no text is smaller than 11.5px, secondary text meets WCAG AA contrast in both themes, and nothing is cut off with
`…`: titles wrap, and the words are plain (`attempts`, never `eval rounds`).

From the top: a header with the factory's mark and, at the right, when the page last updated and whether it is
connected; then the status as a full-width serif headline, on one line on a laptop screen. Under it a **Live** badge
and one sentence say what the page is (the factory line as it is right now, read left to right from the backlog to
main, each dot one feature), with the legend beside them; the badge turns grey when the connection is lost. Then
the diagram, on drafting-grid paper that fades to plain paper below it, with the just-now line under it. A Diagram /
Table switch sits right above the diagram. The table says the same thing in rows: Work (the full title), Step, Who,
Doing now, Try, In this step (a time that ticks) and State (the same dot and word as the legend), grouped under
"This run", "Also on the line", "Running outside a run" and "Waiting for you". The page remembers your choice in
the browser's local storage; the diagram is the default. On a phone (640px wide or less) the table is the view, each
row a short stack, and nothing is wider than the screen. Switching never redraws anything else. The sections below the
diagram are quieter: serif headings, hairline cards with no fill, one strong colour at a time; spend is a 40px
figure over a thin gauge.

The first screen answers three questions in order, in plain sentences, with no scrolling at 1280x800. First a
status line with a coloured dot says whether the factory is running and healthy, for example `Running: round 7,
building feature 3 of 5, 12 minutes in`, `Paused: daily budget reached` or `Idle`. Then the factory line shows what
is happening now, with a caption under it: the run's title (it wraps, it is never cut off), its id in small type,
the role at work, what it is doing as a sentence (`The builder is editing weld/watch.py`) and a clock that ticks
every second. With nothing running the caption is one line, `Nothing on the line.` Then "Needs you" lists, most
urgent first, what needs a person (a gate waiting for a yes, a failure, a stall, a pause, spend over the limit), or
says `Nothing needs you`. Beside it, today's spend is a serif figure as a sentence (`$7.20 of $20.00 today`) over
a thin gauge filled to the daily limit; past the limit it turns red. Spend is an estimate at API rates.

Below the first screen the page answers three more questions. **Shipped** lists the five newest merged runs, one
hairline-ruled row each: the title (it wraps), the run id in small type linking to its report, when it merged
(`2 days ago`) and one sentence, for example `Built 2 features in 3 attempts; the judge passed them all, lowest score
8/10.` Open a row to see its feature chips and the judge's verdicts. A `show all` button, collapsed by default, lists
the older merged runs in the same compact form; with nothing merged the section says `Nothing shipped yet.` **Next
up** numbers the first five open backlog items and says how many more are in the backlog, or `The backlog is clear.`
**Overall, this week** shows four modest figures for the last 7 days (runs merged, the share of features passed on
the first attempt, median time to merge, average cost per merged run), each with its unit, an arrow and the
comparison in words (`up from 3 runs the week before`, or `no earlier week to compare`). On wide screens Shipped
is on the left, Next up and the feed on the right, and Overall runs across the page under them; a one-line footer
closes the page. Every time on the page is relative (`12 minutes ago`) with the
exact local time on hover, and with history collapsed the whole page fits in 1280×2000.

The factory line is drawn in SVG from `snap["line"]` (built by `weld/line.py`): it reads left to right from
Backlog through Plan and Review to a split, fans out into the lanes in use (each with its own Build and Judge),
rejoins at Combine, then Merge and Main. A dashed way back runs from Combine to the split, under the note "does not
combine → built again on top". More than six lanes are drawn compressed: thin tracks through one Build and one Judge
column, with no per-lane text. Every station and label position comes from `snap["line"]["geometry"]`; the page only
copies the numbers into SVG. Above the drawing, one line says how many lanes are in use and how many features are in
each state.

Each feature of the run being followed is a dot keyed `RUNID:FID`, coloured by its state: live orange while it is
being built or judged, amber when slow or waiting, green when passed, red when failed, hollow when not started. Its
tooltip gives the full title and its step. A dot glides to its new station, flashes once when its state changes, and
fades out when it leaves. A working station breathes and its dashed ring turns; a slow one turns slowly in amber.
Under the drawing, the just-now line names the run, who is at work and a ticking clock; with no one at work it says
in one sentence why (idle, paused, waiting for you, or the running job). A plain text list gives every row of the
line in words, so screen readers get the same picture.

The feed lists the last ten things that happened across all runs, newest first, as sentences about the work, for
example `The judge passed "Filter box" (8/10)` or `The judge sent "Highlight the match" back: the highlight is
invisible in dark mode`, each with a relative time and the run id. Repeats are grouped (`(3 times)`). New items slide
in at the top. Screen readers announce them politely. Each entry's run id links to that run's report.

Motion has one vocabulary, all of it transforms and fades driven by `requestAnimationFrame`. The spend label and the
overall figures count up or down to their new value instead of jumping. When a shipped row, a feature chip or a
feed entry changes place on an update, it slides there from where it was. The status line flashes once when the
factory's state changes, and a run that merged since the last update slides into Shipped. On first load the
page rises in once, in reading order, after the first successful update: the header, the status line, the line
(Now), Needs you with spend beside it, the sections below the first screen, then the feed. Links, chips, shipped rows, `show all` and feed entries have their own hover and
keyboard-focus states, and hovering or focusing a Needs-you link or a feed entry lifts that run's marker on the
line. With `prefers-reduced-motion` set (and the page follows the setting live), nothing travels: figures and
positions update at once, the pulse becomes a still ring, and slides, flashes and the first load become short fades.

Feature chips carry a dot coloured by status (passed green with a green ring, failed red with a red ring, building
and evaluating orange, pending and skipped grey) and show id, short name, score as `N/10` and `×N` for repeat attempts; the full title is the chip's tooltip on
hover and keyboard focus and its accessible label. Click a chip to reveal the judge's latest summary and issues (or
"no verdict yet"); click again to hide it. When the latest verdict has per-criterion entries, the panel shows a
criteria table between the summary and the issues: one row per acceptance criterion with its number, its text,
`✓ met` or `✗ not met` (a word and a symbol, not colour alone) and the evidence, which wraps inside the panel.
Under the summary a muted line gives `evaluator's own score N/10` beside the computed score on the chip, and an
unusable verdict says so at the top of the panel. Verdicts without criteria show the panel as before. Open rows and
panels survive the 2-second updates.

Everything works from the keyboard, in reading order: Tab moves through the Needs-you links, then each shipped
row, its report link and, when open, its feature chips, then `show all`, then the feed's run links; Enter or Space
opens a row or a chip's verdict, and Escape closes an open verdict and returns focus to its chip. Whatever has
keyboard focus gets an outline in the accent colour, in both themes. The connection status, the status line and
the feed are announced politely to screen readers; the per-second clocks are not, so they do not chatter.

The layout holds from a 360px phone to a wide screen; the page is at most 1440px wide. Up to 640px wide the header
stacks and the headline wraps, spend follows the attention list, the caption's clock drops under its sentence,
every section below the diagram is one column and a shipped row's time drops under its title; up to 600px the
factory line turns into a column. Nothing scrolls sideways.

A live, read-only dashboard: one self-contained page (inline CSS and JavaScript; no fonts, images, libraries or
other network requests) showing what is running, what needs you, what shipped (features, attempts, scores, a link
to each report), what is next and today's spend against the daily budget. It listens on 127.0.0.1
only (there is no `--host`), writes nothing and creates no `.weld` folder. `--port 0` picks a free port. The
same data is JSON at `/api/runs`; the page fetches it every 2 seconds and redraws in place.

Each run id's link opens the run page, `/runs/<id>/report`: the run's report as text, then, when the project
sets `[commands] screenshot`, a **Screenshots** section with each attempt's screenshots. There is one heading per
attempt that took pictures (`f1, attempt 2`), in feature then attempt order, and each picture is shown at most the
page's width with its file name as a caption. A run with no screenshots has no such section. The pictures come from
the read-only image route `/runs/<id>/shots/<feature>-attempt<N>-shots/<name>.png`, which serves only PNGs from a
run's `<feature>-attempt<N>-shots` directories as `image/png` (GET and HEAD) and answers 404 to anything else: an
unknown run, another directory or file type, `..`, an encoded slash or a missing file.

For a run in progress the caption under the line shows the role at work and what the run is doing right now (the
same activity as `weld status`, for example `builder: editing weld/watch.py` or `factory: running tests,
12s`, said as a sentence; it is as of the last poll, while the caption's clock ticks every second). The run is flagged **stalled** once 300 seconds pass since its latest `agent.activity`, `step.start` or
`agent.start` event (older logs without those fall back to the last event of any kind): a long agent session or
test command that is still reporting is fine, a silent one probably is not. A run whose process was killed has no
way to say so, so it still shows as running, with an agent, until it passes the stall threshold.

Agent sessions report what they are doing while they run. The worker streams Claude Code's output
(`--output-format stream-json --verbose`), reads it line by line, and turns each step into a short line: the tool
and its target (`Read weld/worker.py`, `Bash python3 -m unittest`) or the first line of the agent's text. At most
one line a second per session is logged to `events.jsonl` as an `agent.activity` event with the role, the try and
that line. Tool results (file contents and command output) are never logged.

Each session also reports the tool calls Claude Code blocked (`permission_denials` in its closing result line). After
every session the factory logs one `agent.denied` event per blocked call, with the `role`, the `try`, the `tool`, the
`tool_use_id` and the `target`: the call's `command`, `file_path` or `path`, whichever comes first, cut to 200
characters. `agent.done` carries `denials`, the count. The run report ends with a **Blocked tool calls** section that
lists them grouped by role (`### evaluator`, then `- Bash: rm -rf x`), or says `None: no tool call was blocked.`

The evaluator's Bash rules cover the test and check commands in the forms it really types: plain, with `2>&1`, with
a trailing `| tail …` or `| head …`, and prefixed with `cd <worktree> &&` (an exact rule for the run's absolute
worktree path, nothing else). Claude Code checks each part of a compound command on its own, so a configured command
that holds `&&`, `||`, `;` or `|` also gets a rule per part. `roles.allows(tools, command)` models that matching:
every part must equal a `Bash(<prefix>:*)` prefix or start with it and a space, or equal a `Bash(<exact>)` rule.
Standalone `tail` and `head` (for example `tail /etc/hosts`) are a deliberate allowance: the rules cannot say "only
after a pipe", and they grant no new reach, as the evaluator already has the unscoped Read tool and tail/head only
read. The evaluator prompt file is not changed; the exact commands it may run (`<test> 2>&1 | tail -60`, each check
the same way, `cd <worktree> && <test> 2>&1 | tail -60`, `git diff <base>..HEAD`, `git log`, `git show`) are added
to its `{test_result}` fill, with a sentence saying that anything else is blocked, logged and listed in the report.

Each evaluator verdict records whether the evaluator ran the test command itself, as
`self_test: {"ran", "possible", "denied"}`. The worker captures each session's Bash commands with their tool_use ids;
a command is denied when its id is also in the session's blocked calls (ids only, never text). `ran` is true when a
command that was not denied contains the configured test command (so `cd <worktree> && <test> 2>&1 | tail -40`
counts). `possible` is true when the test command is not empty and the evaluator's rules allow it. `denied` holds the
text of blocked commands that contain the test command. A pass that was possible to check but not checked gets
`unverified: true` and a `verdict.unverified` event (with `feature`, and `blocked` when its run was blocked), and the
report prints `flag: passed without the evaluator running the test command itself` under that verdict, followed by
`(its run was blocked)` when it was. The pass still stands: the factory's own test run is the hard gate. Verdicts the
factory gives without an evaluator (failing tests, checks, scenario checks, screenshots, no verdict) carry no
`self_test`.

The factory reports its own steps too, so a run is not silent while it runs tests or waits. Each of these is logged
as a `step.start` / `step.done` pair: `test command`, `check command`, `scenario check` (each with `feature` and
`cmd`, and `scenario` for a scenario check), `screenshot command` (with `feature` and `cmd`), `commit` (the builder's leftover work, with `feature`), `merge` (with
`branch`) and `retry wait` (with `role`, `try` and `wait`, the delay in seconds, already on `step.start`). `step.done`
repeats the name and those fields and adds `seconds` (wall-clock time) and `outcome`: `ok`, `failed` (a command
exited non-zero) or `error` (the step raised; `error` holds the message and the exception carries on as before).
Commands add their exit `code`, the commit and the merge their `sha` (empty when there was nothing to commit).
Two events record the screenshot decision: `screenshot.skipped` (`feature`, `attempt`, `why`; only when
`[commands] screenshot` is set) and `screenshot.visual_paths` (`feature`, `attempt`, `files`; a feature not marked
visual is screenshotted because its diff touches `visual_paths`).
Command output is not logged in step events; it stays in the run's artifacts and the `scenario.check` event.

### Jobs

Work started outside a run, `weld design`, `weld jury` and `weld exam`, is a **job** with an append-only
event log like a run's, at `.weld/jobs/<job-id>/events.jsonl` (ids look like run ids). Its events are `job.start`
(kind, title, the process id), `job.progress` (step, n of total, label, for example designer 2 of 3,
living-diagram), `agent.start` / `agent.activity` / `agent.done` for each worker session (with `cost_usd`, counted
in today's spend), and one closing event: `job.done` with what it produced, or `job.stopped` with the reason when the
command was interrupted or failed. An exam that stops early on the budget still closes with `job.done`, its status
`stopped` in the result. A job whose process died without a closing event is shown as **stopped** ("the process
ended without finishing"), never as running. `weld status` prints one line per job of the last 7 days (plus any
still running) after the runs, and `/api/runs` carries the same list as `jobs`. On the dashboard, running jobs sit in
Now under the line, with their kind and progress in words (`design: designer 2 of 3, living-diagram, 4 minutes
in`), even when no run is on the line; under them, "Jobs finished today" lists each job's result and estimated
spend: a design job links to each concept's page (`/design/<name>/`) and the decision and names the jury's
pick, a jury job names the winning picture, an exam job shows its score, and a stopped job reads `stopped:` with its
reason, with no running mark. The server serves `weld design`'s output read-only: `/design/<name>/` is
`docs/design/concepts/<name>/index.html`, `/design/<name>/shots/<file>.png` one of its pictures and
`/design/decision` the decision; names other than `[a-z0-9-]` and missing files are 404.

### Pictures of the dashboard

```bash
python3 scripts/screenshot.py OUT_DIR   # works from any directory; stdlib only
```

`scripts/screenshot.py` is this project's `[commands] screenshot`. It builds a throwaway fixture project with runs in
every phase (planning, awaiting the spec, building with a builder at work, building but paused, building but stalled,
awaiting the merge, merged, failed with issues, and stopped) timed today, eight more merged runs spread over the
previous 14 days (so `show all` and the weekly trends have data) and a backlog with ten open items.
It serves that fixture with `weld watch --port 0` from this checkout and captures the page with headless Chrome at
desktop (1440×1000) and phone (390×844) widths in light and dark, the first screen (1280×800) in light and dark, and
the full page (1280×2000) in light, as exactly `desktop-light.png`, `desktop-dark.png`, `phone-light.png`,
`phone-dark.png`, `first-screen-light.png`, `first-screen-dark.png` and `full-page-light.png` in `OUT_DIR` (created
if needed; `SHOTS` in the script lists them). The watch server is
stopped and the fixture removed when it finishes, whatever happens. Each picture is taken once the page has settled,
not after one fixed pause: it is captured at increasing page times (1s, 1.5s, 2s, ...) until two captures a moment
apart match byte for byte, or after 5 seconds of page time (`SETTLE_LIMIT_S`), when the last capture is kept and a
line such as `phone-light.png did not settle within 5s; kept the last picture` is printed. A page that animates
forever is therefore not a failure. Page mode (`WELD_SCREENSHOT_PAGE`, see `weld design` below) settles the
same way.

## Memory

```bash
weld memory [path]                 # the newest 10 entries, newest first (--n N for more or fewer)
weld memory [path] RUN-ID          # one entry in full (a lone RUN-ID means the project in the current directory)
weld memory [path] --rebuild       # write entries for runs that ended before the memory existed
```

When a run ends (merged, failed or stopped; a pause or a gate answered `wait` is not an end), the factory writes down
what happened in it, so the next session does not have to find it all out again. The entry is
`.weld/memory/<run-id>.json`, with one line for it in `.weld/memory/index.jsonl`. `.weld/` is the factory's
own and is never committed, so neither is the memory.

An entry holds the brief and its title, the outcome and the run's note, when it started and ended, how long it took
and what it cost; a short summary (three to five sentences) and the decisions and assumptions the spec stated; every
feature with each of its verdicts, scores and the evidence for each criterion; every verdict that sent work back;
the files touched and the diff stat (from the merge commit, or from the run's branch); the merge commit; and which
earlier entries the run read (`used`) and which later runs read this one (`used_by`). Everything but the summary and
the decisions is worked out from the run's own log and git. The summary and decisions come from one summariser
session (no tools, three turns, the shared `model`), with a plain summary from the counts
when that session fails or the budget is spent. Its cost is counted in today's spend but not in the entry or the run.
Secrets are blanked before anything is written: every value of an environment variable whose name contains `KEY`,
`TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `CREDENTIAL` or `AUTH` (but not `AUTHOR`) and that is at least 8 characters
long, and anything shaped like an Anthropic key (`sk-ant-...`), become `[redacted]`.

The planner and the builder are given what earlier runs learned: at most five summaries of relevant recent entries,
400 words in all, after their usual prompt. Relevant means sharing words with the brief (and, for the builder, the
feature and the spec), or naming a file the entry changed. A project with no memory gets exactly the prompts it got
before, and its runs log no `memory.read`.

`weld memory` lists the entries as `YYYY-MM-DD HH:MM  <outcome>  <duration>  $<cost>  <title>` with the summary
indented under each; with a RUN-ID it prints the entry in full: the summary, the decisions, every verdict with its
evidence, what was sent back, the files, the diff stat, which runs it used and was used by, and
`full timeline: weld report <id>`. `--rebuild` writes, once, the entries of runs that ended before this existed
(and replaces `stopped` ones), one summariser session each, as a job of kind `memory`; merged and failed entries are
kept and cost nothing, the runs' own logs are never written to, and running it again carries on where a spent budget
stopped it. On the dashboard the same entries are in the Memory tab and on the shelf under the line.

On `weld watch` the Memory view is the third tab, after Diagram and Table: the entries newest first, each with
its outcome, when it ended, how long it took, what it cost and its summary, and a search box that keeps the entries
holding every word typed. Selecting an entry opens it in place with its verdicts and evidence, what was sent back,
the decisions and the files, and two buttons for the full timeline and the exact change. Under the line diagram a
green memory shelf runs the width of the line. It says how many items are remembered, the newest one by title and the
time it ended, and what was last read from it ("planner read 3 summaries"). A dotted green arrow runs from merge down
to the shelf (a summary is written when a run ends) and two run up from it to plan and to build (the planner and the
builders read it). An arrow flows only for 30 seconds after its `memory.written` or `memory.read` event, or while a
summariser session is still going, and it holds still when the system asks for reduced motion. Clicking the shelf, or
pressing Enter or Space on it, opens the Memory view. In a project with no memory yet the shelf says "no items
remembered yet" and the rest of the diagram is as it was.

## Design concepts: weld design

```bash
weld design [path] "what the screen is for"   # e.g. weld design . "the live dashboard of the factory's runs"
```

Before anyone writes design code, `weld design` asks for three concepts of one screen. It runs three fresh
designer sessions, one after another, each told only its own art direction:

- `editorial`: editorial typography, oversized type on a magazine grid, restrained colour;
- `living-diagram`: a living diagram of the pipeline, an animated SVG/canvas flow of plan → review → build → judge →
  merge with work items moving along it;
- `instrument-panel`: a data-dense instrument panel of gauges, sparklines and tight monospace figures.

Each designer writes one standalone mock-up, `docs/design/concepts/NAME/index.html`, with realistic made-up data
written inline. Nothing is wired to real data: a page that makes a request (`fetch(`, `XMLHttpRequest`, `EventSource`,
or a `src`/`href` pointing at `/api/`) counts as broken, while `/api/` mentioned in made-up text, such as a feature
title in a table, is fine. The factory writes the
designer's five-line rationale to `docs/design/concepts/NAME/rationale.md`, then photographs the page with the
project's `[commands] screenshot` command, given `WELD_SCREENSHOT_PAGE=<the absolute path of index.html>` and the
folder `docs/design/concepts/NAME/shots/` (this project's `scripts/screenshot.py` photographs that file instead of the
dashboard). Without a screenshot command it prints a `warn` line and takes no pictures. The designers use the
planner's model and turn limit (`--model` overrides the model) and may read and write files but run nothing.

It prints one `ok` (or `kept`) or `FAIL` line per concept and exits 0 when all three are complete and no screenshot
failed, 1 otherwise. Running it again re-checks every existing concept with the current rules: a complete one is
kept without a designer session (`NAME: re-checked, already complete, kept`) and photographed again, and only the
concepts that are missing or broken are redone; `--again` redoes all three. No run, branch or commit is made: the concepts land in the working tree of the
project and you commit the ones you keep. Rebuilding the screen is a separate step.

When all three concepts are complete and photographed, `weld design` then chooses between them with the blind
jury of `weld jury` (below), as a round-robin: editorial against living-diagram, editorial against
instrument-panel, living-diagram against instrument-panel, each pair shown by its first screenshot to three fresh
judges (nine sessions, the evaluator's model), against the `[design] references` that exist. The standings rank the
concepts by pairs won, then total judge votes, then the order above. The winner, the screen, the question, the
standings, every judge's reason and the references are written to **`docs/design/decision.md`**, which ends with
the line *A person may overrule this decision by editing this file: change the Winner line and say why.* An existing
`decision.md` is kept and not judged again (the command says so) unless `--again` is given. Without screenshots, or
when a concept failed, no judge runs, no decision file is written, and the command says why. The jury never changes
the exit code.

## Choosing by comparison: weld jury

```bash
weld jury A.png B.png [path] --question "which better serves the live dashboard?"
```

`weld jury` never scores one picture alone. Three fresh judge sessions each see the two screenshots copied into a
folder of their own as `first` and `second`, in an order drawn at random per judge, never with their file names. Each
says which picture better answers the question and why. When the project's weld.toml lists
`[design] references`, the files that exist are shown to the judges as the standard of craft (a missing one is a
`warn` line and is skipped); without a weld.toml the jury runs with no references and says so. The judges use the
evaluator's model unless `--model` is given; `--worker fake --script FILE` scripts their answers.

It prints one line per judge (`judge 1: A — reason`, or `judge 2: no vote — why`), the references shown, and
`winner: A.png (2 of 3)`. It exits 0 with a majority, 1 when undecided (with a `next:` line), and 2 when an image is
missing (no judge is started).

Chrome is found from `WELD_CHROME` (a path to the binary) first, then `google-chrome`, `google-chrome-stable`,
`chromium`, `chromium-browser` or `chrome` on `PATH`, then `/Applications/Google Chrome.app` on macOS. Without
Chrome, or with `WELD_CHROME=none`, it prints `skipped: no Chrome found ...`, writes nothing and exits 0. With no
argument it prints a usage line and exits 2. It exits 1 with a message saying what to check when the server does not
start, Chrome exits non-zero (the message shows the Chrome command) or a picture is missing.

## Where the tokens go

Every agent session ends with a closing result line from the worker, and its `usage` block is what the factory
records: input tokens (fresh input plus cache writes), cached tokens (cache reads) and output tokens. They are written
onto each `agent.done` event, for runs, the memory summariser and jobs alike. `weld report RUN-ID` shows them as a
`Tokens:` line under `Cost:` and as a `## Tokens` table per role with a `Total` row; a run from before recording says
so. `weld tokens RUN-A [RUN-B] [path]` prints the same per role for one run, or two side by side with the percent
change for input, cached, output and total. Under the table it prints, for each run, the reduction settings the run
used (`not recorded` for an older run) and a spec-slicing line such as
`spec sliced for 3 of 4 sessions; fell back: f2 (feature has no spec)`. An unknown run id prints a message pointing at
`weld status` and exits 1.

Three reductions cut the tokens spent: a short project map (`.weld/map.md`), the part of the spec a feature needs
instead of the whole spec, and trusting the factory's own test run. Each is a boolean in `[agents]` (`project_map`,
`spec_slices`, `trust_tests`, default `true`) and each can be switched off for one run with `--without`, naming any of
`map`, `slices`, `trust`, comma separated.

### Measuring a reduction

Run the same item with the reductions off, then on one at a time, and compare. Use the same text for every run, and
keep it small so the runs are cheap, for example:

```
ITEM="Add a subtract function to app.py and a test for it"
```

1. Build the map once: `weld map .`
2. Everything off, the baseline: `weld run . -b "$ITEM" --gate merge --without map,slices,trust`
3. Only the map on: `weld run . -b "$ITEM" --gate merge --without slices,trust`
4. Only spec slices on: `weld run . -b "$ITEM" --gate merge --without map,trust`
5. Only trusted tests on: `weld run . -b "$ITEM" --gate merge --without map,slices`
6. Compare any two: `weld tokens A B` (the run ids are printed when each run starts; `weld status` lists them).

Answer no at the merge gate every time, so nothing is merged and the repository, and therefore its map, are identical
for every run. Read the spec-slicing line under the table to confirm the slices reduction applied: a run meant to
have it on should say it sliced for most sessions, and a fallback reason (`plan has no summary`,
`feature has no spec`) means that run measured nothing for slices. One run per setting is a sample of one; repeat the
pair if the difference is small.

## What is deliberately not here

No multi-agent swarm: one builder and one judge, in sequence, is cheap to reason about and matches what the
public accounts of working factories do. The only background process is the loop you start with `weld start` (or `weld start --at-login`), and it stops on a stop file, failing
tests on main, or three rounds without a merge; every run still spends within the day's budget. No
model calls from the project being built: the factory calls the model, the product does not have to.

## Layout

```
factory/
  cli.py       the commands
  watch.py     weld watch: the read-only live dashboard
  exam.py      weld exam: the judge tested on merged features with known defects seeded in
  design.py    weld design: three art directions, three standalone HTML concepts of one screen
  run.py       the loop: plan, gates, build, evaluate, merge, propose
  loop.py      weld improve/start/stop: rounds, waits, loop.json, loop.log, keep-awake, the launchd agent
  roles.py     what each role may do, and the JSON its answer must match
  prompts/     planner.md, builder.md, evaluator.md, propose.md, designer.md
  worker.py    one headless Claude Code session; FakeWorker for tests
  state.py     checkpoints, event log, artifacts, spend
  gitops.py    worktrees, commits, diffs, merge
  gates.py     the two human gates
  budget.py    the daily limit
  report.py    a run in markdown
scripts/
  screenshot.py  pictures of the dashboard: desktop, phone, first screen and full page, light and dark (headless Chrome)
scenarios/     this project's own holdout scenarios
tests/         unit and end-to-end tests with a scripted worker
BACKLOG.md     what the factory should improve in itself next
```
