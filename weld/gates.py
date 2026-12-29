"""Human gates: the places a person may insist on saying yes before the factory goes on.

By default there are none: the person manages intent (the brief, the backlog, the scenarios) and the
agents manage the rest, with a second agent reviewing every spec and a separate judge grading every
build. A gate can be required with `--gate spec`, `--gate merge` or `--gate spec,merge`, for a
project where a person wants to read the plan or the diff; the event log records every answer.
"""
from __future__ import annotations

import sys
from typing import Callable

GATES = ("spec", "merge")


class Gates:
    def __init__(self, required: set[str] | None = None, ask: Callable[[str], str] | None = None):
        self.required = set(required or ())
        self.ask = ask or self._prompt

    @staticmethod
    def _prompt(question: str) -> str:
        if not sys.stdin.isatty():
            return "wait"
        return input(question).strip().lower()

    def passes(self, gate: str, summary: str) -> str:
        """'yes' to go on, 'no' to stop the run, 'wait' to leave the run for a later resume."""
        if gate not in self.required:
            return "yes"
        print(summary)
        answer = self.ask(f"\nApprove the {gate}? [y]es / [n]o / [w]ait for later: ")
        if answer in ("y", "yes"):
            return "yes"
        if answer in ("n", "no"):
            return "no"
        return "wait"
