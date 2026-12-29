"""Reading the factory's memory: which earlier runs are worth telling a new session about, and how to tell it.

`relevant()` picks entries from `.weld/memory/index.jsonl` that share words or file paths with a piece of text
(a brief, or a feature with its spec), best first, and keeps their whole summaries within a word budget. `block()`
turns them into the short text given to the planner and the builder. There is no fuzzy search: relevance is
shared words and shared file paths only. With no memory at all, nothing is picked and the block is empty, so the
prompts stay exactly as they were before the memory existed.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import memory

_WORD = re.compile(r"[a-z0-9_]{4,}")
_PATH = re.compile(r"[\w./-]+\.\w+")
PATH_WEIGHT = 3                               # a shared file path counts as much as three shared words

# Common words that say nothing about what a run was about.
STOPWORDS = frozenset("""
    about above after again also another because been before being both does doing done each even every from
    have having here into just like made make many more most much must need only other over same should some
    such than that their them then there these they this those through under until upon very want were what
    when where which while will with within without would your yours
""".split())

HEAD = "What earlier runs learned (from the factory's memory):"


def words(text: str) -> set[str]:
    """The lower-cased words of four characters or more in a text, without the stopwords."""
    return {w for w in _WORD.findall((text or "").lower()) if w not in STOPWORDS}


def paths(text: str) -> set[str]:
    """The things in a text that look like file paths: a name with an extension, maybe with folders."""
    return set(_PATH.findall(text or ""))


def score(line: dict, text_words: set[str], text_paths: set[str]) -> int:
    """How much an index line has in common with a text: shared words, plus three for each shared file path."""
    mine = words(f"{line.get('title') or ''} {line.get('summary') or ''}")
    files = {str(f) for f in line.get("files") or []}
    return len(text_words & mine) + PATH_WEIGHT * len(text_paths & files)


def relevant(root: Path, text: str, exclude: str = "", limit: int = 5, max_words: int = 400) -> list[dict]:
    """The index lines of up to `limit` earlier runs that share something with `text`, best first.

    Entries sharing nothing are never returned, nor the `exclude` run (the current one). They are ordered by score,
    then newest first. Whole summaries are taken while their words add up to no more than `max_words`; a summary
    that would go over is skipped, never cut. No memory at all gives an empty list.
    """
    text_words, text_paths = words(text), paths(text)
    scored = []
    for line in memory.index(root):           # newest first, so a stable sort keeps newest first on ties
        if line.get("id") == exclude:
            continue
        s = score(line, text_words, text_paths)
        if s > 0:
            scored.append((s, line))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    out, total = [], 0
    for _, line in scored:
        if len(out) >= limit:
            break
        n = len(str(line.get("summary") or "").split())
        if total + n > max_words:
            continue
        out.append(line)
        total += n
    return out


def _date(ended) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(ended)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown date"


def block(entries: list[dict]) -> str:
    """The text given to a session about earlier runs: a heading and one line per entry, or "" for none."""
    if not entries:
        return ""
    lines = [HEAD]
    for e in entries:
        lines.append(f"- {e.get('title') or e.get('id')} ({e.get('outcome')}, {_date(e.get('ended'))}): {e.get('summary') or ''}")
    return "\n".join(lines)
