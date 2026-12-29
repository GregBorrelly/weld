"""Git operations the factory relies on: a worktree per run, so the agents never edit the checkout
that the factory itself is running from (which matters most when the project is the factory)."""
from __future__ import annotations

import subprocess
from pathlib import Path


class MergeConflict(RuntimeError):
    """A merge that failed and was aborted; `files` are the ones that conflicted."""

    def __init__(self, message: str, files: list[str]):
        super().__init__(message)
        self.files = files


def git(root: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {root}:\n{proc.stderr.strip()}")
    return proc.stdout.strip()


def is_repo(root: Path) -> bool:
    return subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=root, capture_output=True).returncode == 0


def is_clean(root: Path) -> bool:
    """No uncommitted changes to tracked files (untracked files, such as a project's own scratch, are not in the way of a merge)."""
    return git(root, "status", "--porcelain", "--untracked-files=no") == ""


def current_branch(root: Path) -> str:
    return git(root, "rev-parse", "--abbrev-ref", "HEAD")


def add_worktree(root: Path, path: Path, branch: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    git(root, "worktree", "add", "-b", branch, str(path), "HEAD")


def remove_worktree(root: Path, path: Path) -> None:
    if path.exists():
        git(root, "worktree", "remove", "--force", str(path), check=False)


def commit_all(root: Path, message: str) -> str | None:
    git(root, "add", "-A")
    if git(root, "status", "--porcelain") == "":
        return None
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "--short", "HEAD")


def commit_paths(root: Path, paths: list[str], message: str) -> str | None:
    """Commit only these paths, even if other files are staged; None when they have nothing to commit."""
    git(root, "add", "--", *paths)
    if subprocess.run(["git", "diff", "--cached", "--quiet", "--", *paths], cwd=root).returncode == 0:
        return None
    git(root, "commit", "-q", "-m", message, "--", *paths)
    return git(root, "rev-parse", "--short", "HEAD")


def changed_files(root: Path, since: str) -> list[str]:
    out = git(root, "diff", "--name-only", f"{since}..HEAD")
    return [l for l in out.splitlines() if l]


def diff_stat(root: Path, since: str) -> str:
    return git(root, "diff", "--stat", f"{since}..HEAD")


def reset_to(root: Path, sha: str) -> None:
    """Throw an attempt away: back to the commit it started from, working tree included."""
    git(root, "reset", "--hard", sha)
    git(root, "clean", "-fdq")


def has_remote(root: Path, name: str = "origin") -> bool:
    return bool(git(root, "remote", "get-url", name, check=False))


def push(root: Path, branch: str, remote: str = "origin") -> None:
    """Push one branch and set its upstream. Raises RuntimeError with git's own words when the remote refuses."""
    git(root, "push", "-u", remote, f"{branch}:{branch}")


def open_pr(root: Path, branch: str, base: str, title: str, body: str) -> str:
    """Open a pull request for a pushed branch with the GitHub CLI and return its URL; one already open is reused."""
    def gh(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(["gh", *args], cwd=root, capture_output=True, text=True, input=stdin, timeout=120)
        except FileNotFoundError:
            raise RuntimeError("the gh command is not installed (https://cli.github.com), so no pull request was opened") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError("gh did not answer within two minutes") from None
    seen = gh("pr", "view", branch, "--json", "url,state", "-q", '.url + " " + .state')
    if seen.returncode == 0 and seen.stdout.strip().endswith("OPEN"):
        return seen.stdout.split()[0]
    made = gh("pr", "create", "--head", branch, "--base", base, "--title", title, "--body-file", "-", stdin=body)
    if made.returncode != 0:
        raise RuntimeError((made.stderr or made.stdout).strip().splitlines()[-1] if (made.stderr or made.stdout).strip() else "gh pr create failed")
    return next((w for w in reversed(made.stdout.split()) if w.startswith("http")), made.stdout.strip())


def head(root: Path) -> str:
    return git(root, "rev-parse", "HEAD")


def merge(root: Path, branch: str, message: str) -> str:
    try:
        git(root, "merge", "--no-ff", "-m", message, branch)
    except RuntimeError as e:
        files = git(root, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()   # before the abort clears them
        git(root, "merge", "--abort", check=False)
        raise MergeConflict(f"merging {branch} conflicted in: {', '.join(files) or '(unknown files)'}", files) from e
    return git(root, "rev-parse", "--short", "HEAD")


def is_ancestor(root: Path, ancestor: str, descendant: str = "HEAD") -> bool:
    """Whether `ancestor` is reachable from `descendant`."""
    r = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant], cwd=root, capture_output=True)
    return r.returncode == 0


def unmerged_files(root: Path) -> list[str]:
    """The files still conflicted in a merge in progress; [] when none."""
    return git(root, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()


def log_oneline(root: Path, since: str) -> str:
    return git(root, "log", "--oneline", f"{since}..HEAD")
