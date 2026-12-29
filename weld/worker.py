"""The worker: one headless run of a coding agent, given a role prompt and a set of permitted tools.

The factory drives Claude Code in print mode (`claude -p`). Each call is one session with no memory
of the others: whatever an agent needs to know is in the prompt and the files it is pointed at. The
session's output is streamed (`--output-format stream-json`) and read line by line while it runs, so
the factory can say what the agent is doing, one short line at most once a second, instead of waiting
blind for up to an hour. The closing result line carries the agent's final text, the number of turns
and the cost, which the factory records. A `FakeWorker` stands in for tests and dry runs.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


@dataclass
class Result:
    text: str
    cost_usd: float
    turns: int
    ok: bool
    error: str = ""
    session_id: str = ""
    commands: list[dict] = field(default_factory=list)   # {"id", "command"} for each Bash call the agent made
    denials: list[dict] = field(default_factory=list)    # {"id", "tool", "input"} for each tool call that was blocked
    input_tokens: int = 0     # fresh input: plain input plus tokens written to the cache
    cached_tokens: int = 0    # input served from the cache
    output_tokens: int = 0

    def json(self) -> dict | None:
        """The structured answer, if the agent gave one: the last JSON object in its text, or the whole text."""
        text = self.text.strip()
        for candidate in (text, _between(text, "```json", "```"), _between(text, "{", "}", last=True)):
            if not candidate:
                continue
            try:
                v = json.loads(candidate)
                if isinstance(v, dict):
                    return v
            except json.JSONDecodeError:
                pass
        return None


def _between(text: str, start: str, end: str, last: bool = False) -> str | None:
    i = text.find(start)
    if i < 0:
        return None
    j = text.rfind(end) if last else text.find(end, i + len(start))
    if j < 0 or j <= i:
        return None
    inner = text[i + len(start):j] if not last else text[i:j + 1]
    return inner.strip()


# Worker errors worth trying again, in order of precedence: the first kind with a match wins.
# Words match as substrings, whatever the case; status codes match only as whole numbers.
_TRANSIENT = (
    # Not signed in at all: no retry helps until the person signs in, so it is checked first and never retried.
    ("sign-in", ("failed to authenticate", "cannot be renewed", "auth login", "claude setup-token"), ()),
    # The plan's own allowance ran out ("You've hit your 5-hour limit · resets 11:50pm"): trying again at once is no use.
    ("usage limit", ("hit your", "-hour limit", "hour limit", "weekly limit", "usage limit", "limit reached", "limit will reset"), ()),
    ("auth", ("unauthorized", "authentication", "invalid api key", "invalid x-api-key", "not logged in", "/login",
              "oauth token"), ("401",)),
    ("rate limit", ("rate limit", "rate_limit", "rate-limit", "too many requests", "overloaded"),
     ("429", "529")),
    ("timeout", ("timed out", "timeout", "etimedout", "deadline exceeded"), ("504",)),
    ("network", ("network", "connection", "econnreset", "econnrefused", "enotfound", "eai_again", "socket hang up",
                 "fetch failed", "service unavailable", "bad gateway"), ("500", "502", "503")),
)


def transient_kind(error: str) -> str | None:
    """The kind of transient failure an error text describes: usage limit, auth, rate limit, timeout or network; else None.

    It reads the text only, so a lasting failure that happens to use one of these words is taken for transient.
    """
    text = (error or "").lower()
    for kind, words, codes in _TRANSIENT:
        if any(w in text for w in words) or any(re.search(rf"\b{c}\b", text) for c in codes):
            return kind
    return None


# Input keys that name what a tool acts on, in order of preference.
_TARGET_KEYS = ("file_path", "notebook_path", "path", "command", "pattern", "url", "query")
_ACTIVITY_WIDTH = 400      # enough to read a whole command; the views cut it to fit and show it in full on request


def _one_line(text: str) -> str:
    """The first non-blank line of a text, stripped and cut to the activity width."""
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:_ACTIVITY_WIDTH]
    return ""


def describe_activity(event: dict) -> list[str]:
    """Short descriptions of what one streamed line shows the agent doing: `Read a/b.py`, or its first line of text.

    Only assistant lines are read. Tool results (user lines) carry file contents and command output, so they
    are never described. Malformed input gives an empty list; this never raises.
    """
    try:
        if not isinstance(event, dict) or event.get("type") != "assistant":
            return []
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return []
        out: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use" and isinstance(item.get("name"), str):
                inp = item.get("input") if isinstance(item.get("input"), dict) else {}
                target = next((inp[k] for k in _TARGET_KEYS if isinstance(inp.get(k), str) and inp[k].strip()), "")
                desc = _one_line(f"{item['name']} {_one_line(target)}" if target else item["name"])
            elif item.get("type") == "text" and isinstance(item.get("text"), str):
                desc = _one_line(item["text"])
            else:
                continue
            if desc:
                out.append(desc)
        return out
    except Exception:
        return []


def bash_commands(event: dict) -> list[dict]:
    """The Bash commands one streamed line shows the agent running: `{"id", "command"}` for each.

    Only assistant lines are read, and only `tool_use` items named Bash with a text command and a text id
    (the id is what a permission denial points back to). Malformed input gives an empty list; this never raises.
    """
    try:
        if not isinstance(event, dict) or event.get("type") != "assistant":
            return []
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return []
        out: list[dict] = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "tool_use" or item.get("name") != "Bash":
                continue
            inp = item.get("input")
            if isinstance(inp, dict) and isinstance(inp.get("command"), str) and isinstance(item.get("id"), str):
                out.append({"id": item["id"], "command": inp["command"]})
        return out
    except Exception:
        return []


def permission_denials(data: dict) -> list[dict]:
    """The tool calls Claude Code blocked, from a session's closing result line: `{"id", "tool", "input"}` for each.

    Missing keys give empty values, items that are not objects are skipped, and a missing or malformed list
    gives an empty list; this never raises.
    """
    try:
        items = data.get("permission_denials") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        out: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            inp = item.get("tool_input")
            out.append({"id": item.get("tool_use_id") if isinstance(item.get("tool_use_id"), str) else "",
                        "tool": item.get("tool_name") if isinstance(item.get("tool_name"), str) else "",
                        "input": inp if isinstance(inp, dict) else {}})
        return out
    except Exception:
        return []


class Throttle:
    """Lets an event through at most once every `min_interval` seconds; the rest are dropped, not queued."""

    def __init__(self, min_interval: float = 1.0, clock=None):
        self.min_interval = min_interval
        self.clock = clock if clock is not None else time.monotonic
        self.last: float | None = None

    def ready(self) -> bool:
        now = self.clock()
        if self.last is None or now - self.last >= self.min_interval:
            self.last = now
            return True
        return False


def _result_line(stdout: str) -> dict | None:
    """The closing `{"type": "result", ...}` line of a streamed session: the last one, if several.

    Empty output gives `{}`, as it always has. Output with no result line gives None, the parse-failure signal.
    """
    if not stdout.strip():
        return {}
    found = None
    for line in stdout.splitlines():
        try:
            v = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(v, dict) and v.get("type") == "result":
            found = v
    return found


def _count(usage: dict, key: str) -> int:
    """A token count from the usage block; missing or non-numeric is 0, since accounting must never fail a run."""
    v = usage.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0
    return max(int(v), 0)


def _to_result(data: dict, returncode: int, stderr: str, commands: list[dict] | None = None) -> Result:
    """The session's `Result` from its closing result line, the process's return code, its stderr and the Bash
    commands seen while it ran. The blocked tool calls come from the result line itself."""
    text = data.get("result") or ""
    if data.get("structured_output") is not None:
        text = json.dumps(data["structured_output"])
    ok = not data.get("is_error") and returncode == 0
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return Result(input_tokens=_count(usage, "input_tokens") + _count(usage, "cache_creation_input_tokens"),
                  cached_tokens=_count(usage, "cache_read_input_tokens"), output_tokens=_count(usage, "output_tokens"),
                  text=text, cost_usd=float(data.get("total_cost_usd") or 0), turns=int(data.get("num_turns") or 0), ok=ok,
                  error="" if ok else (text or stderr)[-2000:], session_id=data.get("session_id", ""),
                  commands=list(commands or []), denials=permission_denials(data))


ENV_KEYS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")     # the only names read from the saved sign-in file
SIGN_IN = ("Claude is not signed in for unattended work. In a terminal run `claude setup-token`, then `weld token` "
           "and paste what it printed (it is kept in ~/.weld/env, readable only by you).")


def env_file() -> Path:
    return Path(os.environ.get("WELD_HOME") or Path.home() / ".weld") / "env"


def saved_env() -> dict[str, str]:
    """The sign-in a person saved with `weld token`: KEY=VALUE lines for the names in ENV_KEYS, nothing else."""
    out: dict[str, str] = {}
    try:
        lines = env_file().read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and key in ENV_KEYS and value.strip():
            out[key] = value.strip().strip('"').strip("'")
    return out


def save_token(token: str, key: str = "CLAUDE_CODE_OAUTH_TOKEN") -> Path:
    """Write the sign-in file with one name in it, readable by its owner only."""
    token = token.strip()
    if not token or any(c.isspace() for c in token):
        raise ValueError("that does not look like a token: it is one long word with no spaces")
    path = env_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(f"{key}={token}\n")
    os.chmod(path, 0o600)
    return path


_BEST: dict[tuple[str, str], tuple[str | None, list[tuple[str, tuple[int, ...]]]]] = {}


def installs(name: str = "claude") -> tuple[str | None, list[tuple[str, tuple[int, ...]]]]:
    """Every `name` on the PATH with its version, and the one to use: the newest.

    A machine often has two (a package manager's old copy in front of the current one), and the first on the PATH
    may not know the options the factory passes. With one install, or none, nothing is run to find out. The
    answer is kept for the PATH it was worked out for."""
    path = os.environ.get("PATH", "")
    key = (name, path)
    if key in _BEST:
        return _BEST[key]
    found: list[str] = []
    for d in path.split(os.pathsep):
        exe = os.path.join(d or ".", name)
        if os.path.isfile(exe) and os.access(exe, os.X_OK) and os.path.realpath(exe) not in [os.path.realpath(f) for f in found]:
            found.append(exe)
    versions: list[tuple[str, tuple[int, ...]]] = []
    if len(found) > 1:
        for exe in found:
            try:
                out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20).stdout
            except (OSError, subprocess.TimeoutExpired):
                out = ""
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
            versions.append((exe, tuple(int(x) for x in m.groups()) if m else (0,)))
    else:
        versions = [(exe, (0,)) for exe in found]
    best = max(versions, key=lambda v: v[1])[0] if versions else None      # max keeps the first of equals: PATH order
    _BEST[key] = (best, versions)
    return _BEST[key]


class Worker:
    """Runs `claude -p` in a directory with a role's tools."""

    def __init__(self, model: str | None = None, binary: str = "claude", clock=None):
        self.model = model
        self.binary = binary
        self.clock = clock          # for the activity throttle; None means the monotonic clock

    def available(self) -> str | None:
        """The program that will be run: a path given as `binary`, else the newest install of that name on the PATH."""
        if os.sep in self.binary:
            return self.binary if os.access(self.binary, os.X_OK) else None
        return installs(self.binary)[0]

    def shadowed(self) -> list[str]:
        """Older installs of the same name that come earlier on the PATH and are passed over, as `path (version)`."""
        if os.sep in self.binary:
            return []
        best, versions = installs(self.binary)
        return [f"{exe} ({'.'.join(map(str, v))})" for exe, v in versions if exe != best and v < dict(versions).get(best, (0,))]

    def run(self, cwd: Path, prompt: str, *, tools: list[str], max_turns: int, max_budget_usd: float | None = None,
            schema: dict | None = None, system: str | None = None, timeout: int = 3600,
            model: str | None = None, on_activity: Callable[[str], None] | None = None) -> Result:
        cmd = [self.available() or self.binary, "-p", "--output-format", "stream-json", "--verbose", "--max-turns", str(max_turns),
               "--permission-mode", "acceptEdits"]
        cmd += ["--allowedTools", *tools] if tools else ["--tools", ""]      # no tools at all: a plain answer
        if model or self.model:
            cmd += ["--model", model or self.model]
        if max_budget_usd:
            cmd += ["--max-budget-usd", f"{max_budget_usd:.2f}"]
        if schema:
            cmd += ["--json-schema", json.dumps(schema)]
        if system:
            cmd += ["--append-system-prompt", system]
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}   # a factory may run inside a Claude session
        for key, value in saved_env().items():      # a sign-in saved with `weld token`, unless this shell already has one
            env.setdefault(key, value)
        lines: list[str] = []
        commands: list[dict] = []                   # every Bash call, with or without an activity callback
        throttle = Throttle(clock=self.clock)       # fresh for each session, so the limit is per session
        r, w = os.pipe()

        def read() -> None:
            # Drains stdout while subprocess.run feeds stdin and collects stderr; every line is kept.
            with os.fdopen(r, encoding="utf-8", errors="replace") as f:
                for line in f:
                    lines.append(line)
                    try:
                        event = json.loads(line)
                    except Exception:           # a bad line must not stop the reader
                        continue
                    if not isinstance(event, dict):
                        continue
                    commands.extend(bash_commands(event))
                    if on_activity is None:
                        continue
                    try:
                        for desc in describe_activity(event):
                            if throttle.ready():
                                on_activity(desc)
                    except Exception:           # a failing callback must not stop the reader
                        pass

        reader = threading.Thread(target=read, name="worker-stdout", daemon=True)
        reader.start()
        try:
            proc = subprocess.run(cmd, cwd=cwd, input=prompt, stdout=w, stderr=subprocess.PIPE, text=True,
                                  timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return Result(text="", cost_usd=0, turns=0, ok=False, error=f"timed out after {timeout}s")
        except FileNotFoundError:
            return Result(text="", cost_usd=0, turns=0, ok=False, error=f"{self.binary} not found on PATH")
        finally:
            os.close(w)                     # with the child gone too, the reader sees end of file
            reader.join(timeout=10)         # before any Result is built, so the collected stdout is complete
        stdout = "".join(lines)
        data = _result_line(stdout)
        if data is None:                    # no closing result line: the session died, or printed only noise
            return Result(text=stdout, cost_usd=0, turns=0, ok=False, error=(proc.stderr or stdout)[-2000:])
        return _to_result(data, proc.returncode, proc.stderr or "", commands)


class FakeWorker:
    """A worker that answers from a script, for tests and dry runs: each call pops the next answer.

    An answer may be a string, a dict (returned as JSON), or a callable taking (cwd, prompt) that
    may also edit files to act like a builder. An answer that is a `Result`, or a callable that
    returns one, is handed back unchanged: that is how a test scripts a failed run.
    """

    def __init__(self, answers: list):
        self.answers = list(answers)
        self.calls: list[dict] = []

    def available(self) -> str | None:
        return "fake"

    def run(self, cwd: Path, prompt: str, *, tools: list[str], max_turns: int, **kw) -> Result:
        self.calls.append({"cwd": str(cwd), "prompt": prompt, "tools": tools,
                           "model": kw.get("model"), "max_turns": max_turns, "schema": kw.get("schema")})
        if not self.answers:
            return Result(text="", cost_usd=0, turns=0, ok=False, error="the fake worker has no answer left")
        a = self.answers.pop(0)
        if callable(a):
            a = a(cwd, prompt)
        if isinstance(a, Result):
            return a
        if isinstance(a, dict):
            a = json.dumps(a)
        return Result(text=str(a), cost_usd=0.01, turns=1, ok=True)
