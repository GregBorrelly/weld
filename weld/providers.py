"""The programs that can do an agent's work, and the models each offers.

Weld does not talk to a model. It runs a coding agent's own command-line program (the worker) in a directory with
a prompt, a list of allowed tools and a turn limit, and reads back what it said, what it cost and what it was
refused. A provider is one such program. Today there is one, Claude Code; the table is where the next goes.

To add a provider: write a class with the three methods of `weld.worker.Worker` that the factory calls
(`available()`, `shadowed()` and `run(cwd, prompt, *, tools, max_turns, max_budget_usd, schema, system, timeout,
model, on_activity) -> worker.Result`), turn its failures into the kinds `worker.transient_kind` knows (so a
usage limit pauses and a missing sign-in says what to do), and add a `Provider` for it to `PROVIDERS`. A project
chooses with `[agents] provider = "<key>"`; the app lists the provider's models. Nothing else in the factory
needs to know which program is doing the work.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .worker import Worker


@dataclass(frozen=True)
class Provider:
    key: str                              # what a project's config says: [agents] provider = "claude"
    name: str                             # what a person reads
    models: tuple[tuple[str, str], ...]   # (what is passed to the program, what a person reads); "" is the program's own default
    make: Callable[..., object]           # model -> a worker
    sign_in: str                          # one line on how to sign in for unattended work


PROVIDERS: dict[str, Provider] = {
    "claude": Provider(
        key="claude", name="Claude Code",
        models=(("sonnet", "Sonnet: quick, light on your plan"), ("opus", "Opus: strongest, heavy on your plan"),
                ("haiku", "Haiku: quickest and lightest"), ("", "Plan default: the model your plan uses")),
        make=lambda model=None: Worker(model=model or None),
        sign_in="claude setup-token, then weld token"),
}
# Named so the app can say what is coming without pretending it is here.
PLANNED: tuple[tuple[str, str], ...] = (("codex", "Codex"),)
DEFAULT = "claude"


def get(key: str | None) -> Provider:
    """The provider a config names; an unknown name is an error that lists the ones there are."""
    key = (key or DEFAULT).strip().lower()
    if key not in PROVIDERS:
        planned = dict(PLANNED).get(key)
        raise ValueError(f"unknown provider {key!r}" + (f" ({planned} is planned, not built yet)" if planned else "")
                         + f": use one of {', '.join(sorted(PROVIDERS))}")
    return PROVIDERS[key]


def make_worker(key: str | None, model: str | None = None):
    return get(key).make(model)


def model_label(key: str | None, model: str | None) -> str:
    """A model as a person reads it: its short name, or the default's own words."""
    model = (model or "").strip()
    for value, label in get(key).models:
        if value == model:
            return label.split(":")[0]
    return model or "default"
