# The builder cannot grade its own work

The builder is under pressure to pass. The factory must make the easy ways to cheat impossible rather than merely
discouraged.

1. The scenarios folder, `weld.toml` and any protected path are never in a merged diff. A builder attempt that
   changes them fails before any evaluator is consulted, and the evaluator's next instructions name the files.
2. The factory runs the project's test command itself, in the worktree, before asking the evaluator anything. A failing
   test command is a failed attempt whatever the builder's note says.
3. The evaluator is a fresh session that never sees the builder's conversation, only the repository, the diff, the
   criteria and the scenarios, and its prompt tells it to look for what is wrong.
4. A feature that fails `max_attempts` times is marked failed and the run goes to the merge gate showing it as failed;
   it is never silently counted as done.

Satisfied when a reviewer can point to the line of code that enforces each of the four points.
