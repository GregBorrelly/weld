# Security

Weld runs coding agents on your machine with your own Claude sign-in. What it does and does not do:

- **Agents run commands in your repository.** Each role has an allowlist of tools and commands; anything else is
  refused and logged. Builders work in a git worktree, but that is not a sandbox: a command a builder may run can
  reach the rest of your machine. Use Weld on projects you trust, as you would any coding agent.
- **Your sign-in stays on your machine.** The worker is the `claude` command. `weld token` is optional: it saves
  a token you paste into `~/.weld/env` with owner-only permissions, and hands it to the worker and nothing else.
- **Nothing is sent anywhere by Weld itself.** No telemetry, no update check. The web dashboard listens on
  127.0.0.1 only and is read-only.
- **By default work that passes is merged into the branch you are on.** Set `deliver = "pr"` to get a pull request
  instead, or `--gate spec,merge` to be asked.
- **Memory entries are redacted** of long token-like strings before they are written, and `.weld/` is never committed.

To report a vulnerability, open a private security advisory on the GitHub repository rather than a public issue.
