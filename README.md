<h1 align="center">■ Weld</h1>

<h3 align="center">Say what you want. Come back to a pull request.</h3>

<p align="center">
  <b>A software factory in your terminal, on the Claude plan you already pay for.</b><br>
  One agent plans, a second reviews the plan, builders work in their own worktrees, and a separate judge<br>
  grades every build against your tests. What passes is delivered. Nobody babysits a diff.
</p>

<p align="center">
  <b><a href="https://gregborrelly.github.io/weld/">Try the live demo</a></b> ·
  <a href="#install">Install</a> ·
  <a href="#from-nothing-to-a-pull-request">How it goes</a> ·
  <a href="#how-it-compares">How it compares</a> ·
  <a href="docs/manual.md">Manual</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/dependencies-0-1A7A42" alt="No dependencies">
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/badge/runs%20on-your%20Claude%20plan-D97757" alt="Runs on your Claude plan">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-6550B5" alt="MIT"></a>
</p>

<p align="center">
  <img src="docs/images/weld-line.svg" width="100%" alt="One task going down the line in seven steps: asked, planned, reviewed, built in two lanes at once, judged, combined, and delivered as a pull request">
</p>

## Install

```bash
pipx install git+https://github.com/GregBorrelly/weld    # once. Python 3.11+, git. No other dependencies
weld                                                      # from then on, anywhere
```

Or paste this into the coding agent you already use, and let it do the setup:

```
Set up Weld in this project: https://github.com/GregBorrelly/weld
```

`weld demo` runs a whole task on a throwaway project with a scripted agent, so you can watch it move without
spending anything.

<table>
<tr>
<td width="50%" valign="top">
<a href="#from-nothing-to-a-pull-request"><img src="docs/images/weld-give-work.svg" width="100%" alt="The give-work form: task, repo, run now or backlog, merge or pull request, model"></a><br>
<b>Say it in your own words</b><br>
One form: the task, the repo, run it now or queue it, merge or pull request, which model. No ticket format, no YAML.
</td>
<td width="50%" valign="top">
<a href="#watch-every-step-in-full"><img src="docs/images/weld-activity.svg" width="100%" alt="The activity page: every command, file read, test run and refusal, in full"></a><br>
<b>Watch every step, in full</b><br>
Every command an agent ran, every file it read, every test run and every refusal, as it happens. Nothing is summarised away.
</td>
</tr>
<tr>
<td width="50%" valign="top">
<a href="#rules-that-are-enforced-not-requested"><img src="docs/images/weld-repo.svg" width="100%" alt="A repo at work: the line, what needs a look, who is building what"></a><br>
<b>Trust it, because it is checked</b><br>
Your tests run before, during and after. The judge never sees the builder's conversation. Protected files cannot be edited.
</td>
<td width="50%" valign="top">
<a href="#pull-requests-or-merges"><img src="docs/images/weld-pull-request.svg" width="100%" alt="A pull request card with the whole address and how many features passed"></a><br>
<b>Take delivery your way</b><br>
A pull request with a report written for the person who merges, or a straight merge. One click switches.
</td>
</tr>
</table>

## From nothing to a pull request

**1. Open it.** `weld` shows every repo it works on, and the git repositories it found nearby with the test
command it detected for each. Everything on screen is a button; everything also has a key.

<img src="docs/images/weld-home.svg" width="100%" alt="Home: your repos with their state, repos found nearby with their detected test command, and how it works">

**2. Pick a repo.** One that is not set up gets a single config file, after a yes. Weld reads the project's README
and manifest for the test command, **runs it once**, and if it does not pass it asks you for the right one on the
spot. Nothing is built on tests that cannot run.

**3. Say what you want.** Press `n` or click the box. Choose pull request or merge, and the model, for this one
task or for the repo.

**4. Walk away.** The planner writes a spec with acceptance criteria. A reviewer sends it back or approves it.
Builders work in parallel, each in its own git worktree. Weld runs your tests itself, and a separate judge grades
each build, criterion by criterion, with evidence. A build that fails goes back to its builder with the judge's
reasons, up to three times.

**5. Come back to a result.** A pull request with the whole story, or a merge. If something stopped it, the
Overview says why in full and what to press.

A first run on a small fresh repository takes about a minute from Enter to merged.

## Watch every step, in full

Five pages and a line that shows where every piece of work is.

| Page | What it answers |
|---|---|
| **Overview** | What shipped, what is at work, what needs a look, and the line: plan, review, build, judge, deliver |
| **Work** | Every item on the line. Enter opens one in full: its criteria, what the judge found, everything done on it |
| **Runs** | Every run. Enter reads its report |
| **Memory** | What Weld remembers of past runs, which the planner and builders are given |
| **Activity** | Every step of the run in full, live: commands, files, tests, refusals |

| Key | Does |
|---|---|
| `n` | Give work |
| `r` | Open any folder as a repo |
| `d` `m` `t` | Merge or pull request · the model · the test command. Each is also a button in the sidebar |
| `s` `x` `p` | Start the loop on the backlog · stop it after its round · pause the run |
| `u` | Carry on a run that paused: a usage limit, a missing sign-in, a closed laptop |
| `g` | Open the newest pull request in your browser |
| `o` | The same data as a web page, with screenshots |
| `?` | Help |

It needs no browser, works over SSH, and takes the mouse where the terminal passes it on. The left arrow moves the
keyboard into the sidebar where it does not.

## Rules that are enforced, not requested

Most agent setups put the rules in a markdown file and ask the agent to follow them. Here the rules are code.

- **Your tests have to pass first.** Before any agent starts, Weld runs your test command. If it fails, the run
  ends there, having spent nothing, and says what to fix.
- **The judge never meets the builder.** Every verdict comes from a fresh session that sees the change, the
  criteria and the scenarios, and never the builder's conversation.
- **The tests are not the builder's to bend.** Weld runs your test command itself after every build. A change
  that edits a holdout scenario, the config file or a protected path is thrown away before any judge is asked.
- **A verdict needs evidence.** The judge answers per acceptance criterion with a file, a test or a command, and
  Weld computes pass or fail from those answers. A pass given without the judge running the tests is flagged.
- **The judge gets examined.** `weld exam` plants known defects in features that already merged and counts how
  many the judge catches.
- **Every refused tool call is logged**, shown live on the Activity page and listed in the run's report.
- **Everything is resumable.** A usage limit, a crash or a closed laptop pauses a run where it was. `u` carries on.

## Pull requests, or merges

```toml
[project]
deliver = "pr"     # or press d in the app, or choose it in the form for one task
```

With pull requests, Weld never touches your branch. It pushes the run's branch and opens a pull request whose
body is written for the person deciding whether to merge: what was asked, a row per feature with how the judge
found it, how it was checked and anything flagged, then the criteria with the judge's evidence, folded away. The
backlog item is ticked on the branch, so merging the pull request ticks it.

With merges, Weld merges what passed into the branch you are on, and stops if that would conflict.

## Sign in once

Weld runs agents with your own Claude sign-in. For work that goes on while you are away, save a long-lived one:

```bash
claude setup-token    # prints a token
weld token            # paste it: kept in ~/.weld/env, readable only by you
weld doctor .         # checks git, your tests, and that an agent answers
```

A run that finds nobody signed in does not fail. It pauses, says exactly this, and carries on when you press `u`.
Weld uses the newest `claude` on your PATH and tells you when an older copy is in front of it.

## The web dashboard

`weld watch` (or `o` in the app) serves the same data as a page on your own machine: the line as a living diagram,
screenshots of visual work for the judge and for you, and every run's report.
**[Open the live demo with sample data.](https://gregborrelly.github.io/weld/)**

<img src="docs/design/rebuilt-dashboard-dark.jpg" width="100%" alt="The web dashboard: the factory line as a diagram, the memory shelf, and the run in progress">

## The record so far

Counted from the run logs by [`scripts/numbers.py`](scripts/numbers.py). These are real projects, including the
runs that failed. It is not a benchmark.

| Project | Runs | Merged | Failed | Stopped or paused | Features judged | Passed | Passed first try |
|---|---:|---:|---:|---:|---:|---:|---:|
| Weld, building itself | 46 | 36 | 8 | 2 | 151 | 146 (96%) | 127 (84%) |
| Page to Piano, a live web app | 48 | 19 | 3 | 26 | 86 | 78 (90%) | 62 (72%) |

From the day this was published, 29 December 2026:

- **Two first runs on a fresh repository**, from the app: one sentence each, then planned, reviewed, built with
  new tests, judged and merged in about a minute each.
- **One on a real service**, delivered as a pull request: three features, +304 −25 across five files, each passed
  on its first attempt.
- **One that went wrong.** The test command Weld guessed for that service could not run there, so the planner and
  the reviewer argued about the broken baseline for five rounds and built nothing. That is why Weld now runs your
  tests before it starts, checks the command when it sets a repo up, and shows the whole reason when a run stops.

What these numbers do not show:

- A pass is the judge's opinion. An outside review of this repository found the code sound function by function
  and weaker as a whole system than its passing tests suggest.
- Much of the test suite proves the orchestration against a scripted stand-in for the model, not against live
  agents.
- On Page to Piano the agents had 598 tool calls refused and worked around them without a person seeing it until
  the report. They are shown live now.
- The judge exam has not been run on these projects yet, so there is no "caught N of M planted defects" figure.

## How it compares

[OpenFactory](https://github.com/AgentlyLabs/OpenFactory) is the best-known open project in this space, and a good
one. The two make opposite bets about where the person belongs.

| | Weld | OpenFactory |
|---|---|---|
| **The bet** | You own the intent; the factory finishes the job | Agents work; you make every decision |
| **Delivery** | A pull request or a merge, by itself, once tests and the judge agree | Stops before the merge for a person |
| **Limits on agents** | Enforced in code: allowlists, protected paths, scenario fingerprints | Written in files the agent is asked to follow |
| **Tests** | Run by Weld before the run, after every build, and on the combined result | Run by the agent |
| **Is the reviewer any good?** | Measurable: `weld exam` plants defects and counts catches | Their own small test found the review "wasn't right more often" |
| **Seeing what agents do** | Every step, live and in full, with refusals | What each agent did last |
| **Setting up a repo** | In the app: finds and runs your test command, one config file | Your agent writes roles, workflows and rules into the repo |
| **Coding agents** | Claude Code, any of its models, one per role if you like | Claude Code and Codex, more with glue |
| **Accounts and limits across vendors** | Shows its own share of your Claude plan | Several accounts, every vendor's limits |
| **Chat with an agent in the app** | No | Yes |
| **Community** | New | About a thousand stars in its first week |

Choose OpenFactory if you want to approve each merge and mix vendors today. Choose Weld if you want to hand work
over and come back to it done, with the checking enforced. If you want Weld's checking and still want a say, set
`deliver = "pr"`, or add `--gate spec,merge` to be asked about every plan and every merge.

## Safe to run

- **Setting a repo up adds one config file and an empty `scenarios/` folder.** Nothing else, and it asks first.
- **Agents run commands in your repository.** Each role has an allowlist; anything else is refused and logged.
  A worktree is not a sandbox, so use Weld on projects you trust, as you would any coding agent.
- **Nothing is sent anywhere by Weld itself.** No telemetry, no update check, no account. The web dashboard
  listens on 127.0.0.1 only.
- **Your sign-in stays on your machine.** `weld token` is optional, and its file is readable only by you.
- **It installs nothing.** A project whose tests need an environment needs that environment to exist.

More in [SECURITY.md](SECURITY.md).

## Questions

**What does it cost?** Nothing beyond your Claude plan. The dollar figures in the app are estimates at API rates,
so you can compare runs; they are not a bill. Work does count against your plan's usage limits, and Weld keeps to
a share of them that you set.

**Can I give it a Jira ticket or a GitHub issue?** Paste the text. A bug report with steps to reproduce and what
was expected becomes acceptance criteria and a regression test. Fetching a ticket by its number is not built yet.

**What if my task is vague?** The planner says so in the spec and picks a reading. Specific tasks go better:
say what should be different when it is done.

**Which model?** Sonnet by default: quick and light on your plan. Opus for hard design work. One per role if you
like, in the config.

**Will it work with Codex or another agent?** Not yet. The program that does the agents' work is one entry in a
table ([`weld/providers.py`](weld/providers.py)); Claude Code is the entry there is today.

**Can it work through a backlog by itself?** Yes. Put items in `BACKLOG.md`, press `s`, and it takes them one at a
time, round after round, waiting out your plan's usage limit when it hits it.

## For coding agents: the exact steps

<!-- agent-block -->
A person gave you this link to set up Weld in their project. Do this and ask nothing:

1. Install: `pipx install git+https://github.com/GregBorrelly/weld` (or `pip install` the same URL into a virtual
   environment). It has no dependencies and no install scripts.
2. In the project's top folder run `weld init .`. It writes `weld.toml` and an empty `scenarios/` folder and
   changes nothing else.
3. Edit `weld.toml`: set `[commands] test` to the project's real test command and **run it to see that it passes**.
   Set `install` and `check` if the project has them. List in `protected` anything agents must never edit
   (migrations, secrets, CI config).
4. Write two or three files in `scenarios/`, each a short user story in plain words taken from the project's
   README, saying what a person does and what they must see. Do not copy the tests.
5. Run `weld doctor .` and fix what it reports. If it says the worker is not signed in, tell the person to run
   `claude setup-token` and then `weld token`; never handle a token yourself.
6. Leave the app's code and its tests alone, commit nothing, and report in one message: what you wrote, what
   `weld doctor` printed, and what you guessed. Then tell them to type `weld` and say what they want built.
<!-- /agent-block -->

## More

- [The manual](docs/manual.md): every command, the config file, the loop, exams, the jury, memory and token accounting.
- [The dashboard design decision](docs/design/decision.md): three concepts, a blind jury, and the one that won.
- [BACKLOG.md](BACKLOG.md): what Weld is building into itself next.
- [CONTRIBUTING.md](CONTRIBUTING.md): the most useful thing you can send is a run that went wrong.

Weld was built mostly by itself, from its own backlog. It was called "software factory" until 29 December 2026:
`factory` still works as a command, and projects with a `factory.toml` keep working unchanged.

MIT licensed.
