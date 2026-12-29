# A new project can be taken on in five minutes

A developer has a repository with a test command and nothing else prepared for the factory.

1. They run `weld init .` and get a `weld.toml` with comments that tell them what each field is for, and an empty
   `scenarios/` folder.
2. They put their test command in, write one scenario in plain language, and run `weld doctor .`.
3. Doctor tells them, line by line, whether git, the config, the test command and the worker are ready, and what to do
   about any that is not (including how to sign in).
4. `weld run . -b "..."` then plans, has the plan reviewed by a second agent, builds on a branch, judges, and merges;
   with `--gate spec` it shows them the spec and waits for their yes before any file is touched.

Satisfied when every step needs no reading of the factory's source code, and every failure message says what to do next.
