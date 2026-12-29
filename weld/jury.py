"""A blind jury: choose between two designs by comparing them, never by scoring one picture alone.

Each judge is a fresh session (a new `claude -p` process) that sees two screenshots in a temporary folder of its own,
named only `first` and `second`, in an order drawn at random for that judge. It never learns the original file names,
their folder, or which picture is A and which is B. It says which picture better answers the question and gives one
reason. The factory maps the answer back to A or B. Reference screenshots, when given, are copied in beside the two
pictures as `reference-1`, `reference-2` and so on, as the standard of craft to compare both against.

`compare` asks several judges and reports the majority. A judge whose session fails or whose answer cannot be read
casts no vote; it never stops the jury. Without a strict majority of all the sessions asked, there is no winner.

Given a `jobs.Job`, `compare` logs a `job.progress` "judge" n of `sessions` before each judge, and each judge session
goes through `jobs.run_session` (agent.start/activity/done with its cost). The blind folder and prompt are the same.
"""
from __future__ import annotations

import random
import shutil
import tempfile
from pathlib import Path

from . import jobs, roles

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "choice": {"type": "string", "enum": ["first", "second"],
                   "description": "The picture that better answers the question."},
        "reason": {"type": "string", "description": "One concrete reason, grounded in what is visible."},
    },
    "required": ["choice", "reason"],
}

JUDGE_TURNS = 6   # open two pictures, perhaps a few references, then answer


def _check_exists(paths) -> None:
    for path in paths:
        if not Path(path).is_file():
            raise FileNotFoundError(f"{path} does not exist; check the path, or take the screenshot first, "
                                    f"then run the jury again.")


def judge_prompt(question: str, pictures: list[str], references: list[str]) -> str:
    """The prompt for one judge: only neutral file names, never where the pictures came from."""
    pics = "\n".join(f"- {name}" for name in pictures)
    if references:
        refs = ("These reference pictures are the standard of craft to compare both against:\n"
                + "\n".join(f"- {name}" for name in references))
    else:
        refs = "There are no reference pictures for this question; compare the two pictures with each other only."
    return roles.prompt("judge", question=question, pictures=pics, references=refs)


def judge_once(worker, a, b, question: str, references=(), rng: random.Random | None = None,
               model: str | None = None, max_turns: int = JUDGE_TURNS, job=None) -> dict:
    """One fresh judge session on pictures A and B. Never raises: a failure is a dict with vote None and an error."""
    rng = rng or random.Random()
    a, b = Path(a), Path(b)
    order = ["A", "B"] if rng.random() < 0.5 else ["B", "A"]
    source = {"A": a, "B": b}
    out = {"vote": None, "reason": "", "order": order, "error": None}
    tmp = Path(tempfile.mkdtemp(prefix="factory-judge-"))
    try:
        pictures = []
        for slot, side in zip(("first", "second"), order):
            name = slot + source[side].suffix.lower()
            shutil.copyfile(source[side], tmp / name)
            pictures.append(name)
        refs = []
        for i, ref in enumerate(references, 1):
            name = f"reference-{i}{Path(ref).suffix.lower()}"
            shutil.copyfile(ref, tmp / name)
            refs.append(name)
        prompt = judge_prompt(question, pictures, refs)
        kw = dict(tools=["Read"], max_turns=max_turns, model=model, schema=JUDGE_SCHEMA)
        if job is None:
            res = worker.run(tmp, prompt, **kw)
        else:
            res = jobs.run_session(job, worker, tmp, prompt, role="judge", **kw)
        if not res.ok:
            out["error"] = f"the judge session failed: {res.error or 'no reason given'}"
            return out
        answer = res.json()
        choice = (answer or {}).get("choice")
        reason = (answer or {}).get("reason")
        if choice not in ("first", "second") or not isinstance(reason, str) or not reason.strip():
            out["error"] = "the judge's answer could not be read (expected JSON with choice first|second and a reason)"
            return out
        out["vote"] = order[0] if choice == "first" else order[1]
        out["reason"] = reason.strip()
        return out
    except Exception as e:   # a judge never stops the jury
        out["error"] = f"the judge could not run: {e}"
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def compare(worker, a, b, question: str, references=(), sessions: int = 3, rng: random.Random | None = None,
            model: str | None = None, job=None) -> dict:
    """Ask `sessions` fresh judges which of A and B better answers the question; the winner needs a strict majority."""
    references = [Path(r) for r in references]
    _check_exists([Path(a), Path(b), *references])
    rng = rng or random.Random()
    judges = []
    for n in range(1, sessions + 1):
        if job is not None:
            job.progress("judge", n, sessions)
        judges.append(judge_once(worker, a, b, question, references, rng=rng, model=model, job=job))
    votes = {"A": sum(j["vote"] == "A" for j in judges), "B": sum(j["vote"] == "B" for j in judges)}
    winner = next((side for side, n in votes.items() if n * 2 > sessions), None)
    return {"winner": winner, "votes": votes, "judges": judges}
