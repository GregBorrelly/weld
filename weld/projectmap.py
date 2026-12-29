"""A short map of the project, `.weld/map.md`, so a session need not explore the tree to find its way.

The map lists tracked files with a one-line purpose each, then the conventions an agent must follow. It is small by
design: the whole point is fewer tokens, so `build` enforces `MAP_LIMIT` characters. When the text is too long it gives
up detail in three steps, always in this order: (1) drop purposes, in the directories with the most files first;
(2) collapse whole directories to one line, deepest first; (3) cut the file list at the last whole line that fits and say
how many files are not listed. Tests and images are always collapsed, since a list of them tells a session little.
"""
from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .state import state_dir

MAP_LIMIT = 8000
PURPOSE_LIMIT = 60
CONVENTIONS_NOTE_LIMIT = 1500
IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "pdf"}
TEST_DIRS = {"tests", "test"}
SKIP_DIRS = {".git", ".weld", ".factory", "__pycache__", "node_modules"}
READ_LIMIT = 65536


def _tracked(root: Path) -> list[str]:
    """Tracked files by `git ls-files`; a plain walk when root is not a repository."""
    try:
        out = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, timeout=30)
        if out.returncode == 0:
            return sorted(l for l in out.stdout.splitlines() if l and (root / l).is_file())
    except (OSError, subprocess.SubprocessError):
        pass
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                  if p.is_file() and not SKIP_DIRS & set(p.relative_to(root).parts))


def _cut(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= PURPOSE_LIMIT else text[:PURPOSE_LIMIT - 1].rstrip() + "…"


def purpose(path: Path) -> str:
    """The first line of what a file says it is for, or "" when it says nothing we can read."""
    try:
        text = path.read_text(errors="replace")[:READ_LIMIT]
    except OSError:
        return ""
    ext = path.suffix.lower()
    found = ""
    if ext == ".py":
        try:
            doc = ast.get_docstring(ast.parse(text)) or ""
        except (SyntaxError, ValueError):
            doc = ""
        found = doc.strip().splitlines()[0] if doc.strip() else ""
    elif ext in (".md", ".markdown"):
        m = re.search(r"^#{1,6}\s+(.+?)\s*$", text, re.M)
        found = m.group(1) if m else ""
    elif ext in (".html", ".htm"):
        m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
        found = m.group(1) if m else ""
    elif ext == ".toml":
        for line in text.splitlines():
            if line.strip().startswith("#"):
                found = line.strip().lstrip("#").strip()
                break
    return _cut(found) if found else ""


@dataclass
class _Dir:
    name: str                       # "" for the root
    files: list                     # (path, purpose) pairs
    plain: bool = True              # purposes shown
    collapsed: bool = False

    @property
    def depth(self) -> int:
        return self.name.count("/") + 1 if self.name else 0

    def lines(self) -> list:
        """(text, files this line stands for) pairs."""
        if not self.files:
            return []
        if self.collapsed:
            return [(f"- {self.name or '.'}/: {len(self.files)} files", len(self.files))]
        return [(f"- {p}: {pu}" if pu and self.plain else f"- {p}", 1) for p, pu in self.files]


def _collect(root: Path):
    """Directories with their listed files, the always-collapsed lines (tests, images), and whether tests follow test_<topic>.py."""
    dirs: dict = {}
    tests: dict = {}
    images: dict = {}
    for rel in _tracked(root):
        parts = rel.split("/")
        d = "/".join(parts[:-1])
        tdir = next((i for i, part in enumerate(parts[:-1]) if part in TEST_DIRS), None)
        if tdir is not None:
            tests.setdefault("/".join(parts[:tdir + 1]), []).append(rel)
        elif "." in parts[-1] and parts[-1].rsplit(".", 1)[-1].lower() in IMAGE_EXTS:
            images.setdefault(d, []).append(rel)
        else:
            dirs.setdefault(d, _Dir(d, [])).files.append((rel, purpose(root / rel)))
    extra = []
    follows = False
    for d, files in tests.items():
        topical = [f for f in files if re.fullmatch(r"test_\w+\.py", f.rsplit("/", 1)[-1])]
        follows = follows or len(topical) >= max(2, len(files) // 2)
        extra.append((d, f"- {d}/: {len(files)} files, test_<topic>.py", len(files)))
    for d, files in images.items():
        exts = sorted({f.rsplit(".", 1)[-1].lower() for f in files})
        extra.append((d, f"- {d or '.'}/: {len(files)} images ({', '.join(exts)})", len(files)))
    ordered = [(line, n) for _, line, n in sorted(extra)]
    return sorted(dirs.values(), key=lambda x: x.name), ordered, follows


def _conventions(root: Path, project, follows: bool) -> str:
    out = ["## Conventions", ""]
    if project is not None:
        out.append(f"- Test command: `{project.test}`")
        for c in project.check:
            out.append(f"- Check command: `{c}`")
        if project.protected:
            out.append("- Protected paths (do not edit): " + ", ".join(f"`{p}`" for p in project.protected))
    if follows:
        out.append("- tests/test_<topic>.py, one file per topic")
    for name in ("CLAUDE.md", "AGENTS.md"):
        f = root / name
        if f.is_file():
            note = f.read_text(errors="replace")[:CONVENTIONS_NOTE_LIMIT].strip()
            out += ["", f"From {name}:", "", note]
            break
    return "\n".join(out)


def _assemble(dirs, fixed, conventions: str, limit_lines=None, tail: str = "") -> str:
    lines = [t for d in dirs for t, _ in d.lines()] + [t for t, _ in fixed]
    if limit_lines is not None:
        lines = lines[:limit_lines]
    body = ["# Project map", "", "## Files", ""] + lines + ["", conventions]
    if tail:
        body += ["", tail]
    return "\n".join(body) + "\n"


def build_with_step(root: Path, project=None):
    """(map text, the last shrinking step applied: 0 for none, 1, 2 or 3). The text is never over MAP_LIMIT."""
    root = Path(root)
    dirs, fixed, follows = _collect(root)
    conventions = _conventions(root, project, follows)
    text = _assemble(dirs, fixed, conventions)
    step = 0
    if len(text) > MAP_LIMIT:
        step = 1
        for d in sorted(dirs, key=lambda x: (-len(x.files), x.name)):
            d.plain = False
            text = _assemble(dirs, fixed, conventions)
            if len(text) <= MAP_LIMIT:
                break
    if len(text) > MAP_LIMIT:
        step = 2
        for d in sorted(dirs, key=lambda x: (-x.depth, x.name)):
            if len(d.files) > 1:
                d.collapsed = True
                text = _assemble(dirs, fixed, conventions)
                if len(text) <= MAP_LIMIT:
                    break
    if len(text) > MAP_LIMIT:
        step = 3
        entries = [(t, n) for d in dirs for t, n in d.lines()] + fixed
        total = sum(n for _, n in entries)

        def tail(k: int) -> str:
            missing = total - sum(n for _, n in entries[:k])
            return f"(map cut at {MAP_LIMIT} characters: {missing} files not listed)"

        k = len(entries)
        while k > 0 and len(_assemble(dirs, fixed, conventions, k, tail(k))) > MAP_LIMIT:
            k -= 1
        text = _assemble(dirs, fixed, conventions, k, tail(k))
        if len(text) > MAP_LIMIT:      # the conventions alone are too long: keep the head, still say it was cut
            marker = tail(0)
            text = text[:MAP_LIMIT - len(marker) - 2].rstrip() + "\n" + marker
    return text, step


def build(root: Path, project=None) -> str:
    """The map text, never longer than MAP_LIMIT characters. See the module docstring for how it shrinks."""
    return build_with_step(root, project)[0]


def write(root: Path, project=None) -> Path:
    """Write `.weld/map.md` under root and return its path."""
    path = state_dir(root) / "map.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build(root, project))
    return path
