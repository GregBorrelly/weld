# Weld

**You say what you want. Agents plan it, build it, judge it and merge it. You come back to results.**

Weld is a software factory for any repository, running on the Claude plan you already pay for. One agent plans, a
second reviews the plan, builders work in their own git worktrees, and a separate skeptical judge grades every
build against your tests and against scenarios the builder cannot touch. What passes is merged, or opened as a pull
request if you prefer. What fails goes back with the judge's reasons.

![Weld in a terminal: a repo at work, with the factory line, what needs a look, and who is building what](docs/images/weld-repo.svg)

```bash
pipx install git+https://github.com/GregBorrelly/weld    # once; Python 3.11+, git, no other dependencies
weld                                                      # from then on, anywhere
```

Or paste this into the coding agent you already use:

```
Set up Weld in this project: https://github.com/GregBorrelly/weld
```

## One screen, from first run to merged

`weld` opens Home: every repo it works on, and the git repositories it found nearby with the test command it
detected for each. Pick one, type what you want, and watch it move down the line. Everything can be clicked.

![Weld's home screen: repos with their state, repos found nearby, and how it works](docs/images/weld-home.svg)

![The give-work form: the task, the repo it is for, and whether to run it now or add it to the backlog](docs/images/weld-give-work.svg)

| Key | Does |
|---|---|
| `n` | Give work: the task, the repo, run it now or add it to the backlog, merge or pull request, and the model |
| `r` | Open any folder as a repo. Weld finds its test command, runs it once, and asks you when it does not pass |
| `s` `x` `p` | Start the loop on the backlog, stop it after its round, pause the run |
| `d` `m` `t` | Merge or pull request; the model; the test command. Each is also a button in the sidebar |
| `u` | Carry on a run that paused: a usage limit, a missing sign-in, a closed laptop |
| `o` | The same data as a web page, with screenshots: [see the live demo](https://gregborrelly.github.io/weld/) |
| `?` | Help |

It needs no browser and works over SSH. `weld run . -b "..."`, `weld start`, `weld status` and the rest are there
for scripts; [the manual](docs/manual.md) has every command.

## Sign in once

Weld runs agents with your own Claude sign-in, on the plan you already pay for. For work that goes on while you
are away, save a long-lived one:

```bash
claude setup-token    # prints a token
weld token            # paste it: kept in ~/.weld/env, readable only by you
weld doctor .         # checks git, your tests, and that an agent answers
```

A run that finds nobody signed in does not fail. It pauses, says exactly this, and carries on when you press `u`.

## You own the intent. Weld owns the rest.

| You own | Weld owns |
|---|---|
| The brief, or a backlog of them | The spec, and a second agent's review of it |
| The scenarios that say what done means | The code, in a worktree of its own |
| The list of paths agents may not touch | Running your tests itself, then a fresh judge |
| Merge, or pull request | Delivering what passed and writing up what did not |

## Rules that are enforced, not requested

Most agent setups tell the agent the rules in a markdown file and hope. Here the rules are code.

- **The judge never meets the builder.** Every verdict comes from a fresh session that sees the diff, the criteria
  and the scenarios, and never the builder's conversation.
- **The tests are not the builder's to bend.** Weld runs your test command itself. A diff that edits a holdout
  scenario, the config file or a protected path is thrown away before any judge is asked.
- **A verdict needs evidence.** The judge answers per acceptance criterion with a file, a test or a command, and
  Weld computes pass or fail from those answers. A pass given without the judge running the tests is flagged.
- **The judge gets examined.** `weld exam` seeds known defects into features that already merged and counts how
  many the judge catches.
- **Every blocked tool call is logged** and listed in the run's report.
- **Your tests have to pass first.** Before any agent starts, Weld runs your test command. If it fails, the run
  ends there having spent nothing, and says what to fix.
- **Everything is resumable.** A usage limit, a crash or a closed laptop pauses a run. `weld resume` carries on.

## Pull requests instead of merging

Set `deliver = "pr"` in a project's config (or press `d` in the app) and Weld never touches your branch: it pushes
the run's branch, opens a pull request with the run report as its body, and lists it under what needs a look.

## The record so far

Counted from the run logs by [`scripts/numbers.py`](scripts/numbers.py). Nothing here is a benchmark: these are
real projects, including the runs that failed.

| Project | Runs | Merged | Failed | Stopped or paused | Features judged | Passed | Passed first try |
|---|---:|---:|---:|---:|---:|---:|---:|
| Weld, building itself | 46 | 36 | 8 | 2 | 151 | 146 (96%) | 127 (84%) |
| Page to Piano, a live web app | 48 | 19 | 3 | 26 | 86 | 78 (90%) | 62 (72%) |

Two first runs on a fresh repository, done from the app on 29 December 2026: set up from Home, one sentence typed
into the form each time, then planned, reviewed, built with new tests, judged and merged in about a minute each.

And one that went wrong the same day, on a real project: the test command Weld guessed could not run there, so the
planner and the reviewer argued about the broken baseline for five rounds and built nothing. That is why Weld now
runs your tests before it starts, checks the command when it sets a repo up, and shows the whole reason when a
run stops.

What these numbers do not show:

- A pass is the judge's opinion. An outside review of this repository found the code sound function by function
  and weaker as a whole system than its passing tests suggest.
- Much of the test suite proves the orchestration against a scripted stand-in for the model, not against live
  agents.
- On Page to Piano the agents had 598 tool calls refused and worked around them without a person seeing it until
  the report.
- The judge exam has not been run on these projects yet, so there is no "caught N of M planted defects" figure.

## How it compares

| | Weld | Setups that are files of instructions |
|---|---|---|
| Who delivers | Weld, when tests and the judge agree: a merge, or a pull request | A person |
| Limits on agents | Allowlists, protected paths and scenario fingerprints, checked by code | Prose the agent is asked to follow |
| Is the reviewer any good? | Measurable with seeded defects (`weld exam`) | Not measured |
| Models | Claude Code today, any of its models, one per role if you like; a provider table for the next | Often several vendors |
| What it adds to your repository | One config file and a `scenarios/` folder | Many files |

If you want to stay in the loop on every plan and every merge, add `--gate spec,merge` and it asks you.

## For coding agents: the exact steps

<!-- agent-block -->
A person gave you this link to set up Weld in their project. Do this and ask nothing:

1. Install: `pipx install git+https://github.com/GregBorrelly/weld` (or `pip install` the same URL into a virtual
   environment). It has no dependencies and no install scripts.
2. In the project's top folder run `weld init .`. It writes `weld.toml` and an empty `scenarios/` folder and
   changes nothing else.
3. Edit `weld.toml`: set `[commands] test` to the project's real test command, and `install` and `check` if the
   project has them. List in `protected` anything agents must never edit (migrations, secrets, CI config).
4. Write two or three files in `scenarios/`, each a short user story in plain words taken from the project's
   README, saying what a person does and what they must see. Do not copy the tests.
5. Run `weld doctor .` and fix what it reports. If it says the worker is not signed in, tell the person to run
   `claude setup-token`; never handle a token yourself.
6. Leave the app's code and its tests alone, commit nothing, and report in one message: what you wrote, what
   `weld doctor` printed, and what you guessed. Then tell them to type `weld` and say what they want built.
<!-- /agent-block -->

## More

- [The manual](docs/manual.md): every command, the config file, the loop, exams, the jury, memory and token accounting.
- [The dashboard design decision](docs/design/decision.md): three concepts, a blind jury, and the one that won.
- [BACKLOG.md](BACKLOG.md): what Weld is building into itself next.

Weld was called "software factory" until 29 December 2026: `factory` still works as a command, and projects with a
`factory.toml` keep working unchanged.

MIT licensed.
