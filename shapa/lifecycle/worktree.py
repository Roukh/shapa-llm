"""``shapa lifecycle worktree-create``: the WorktreeCreate hook.

Claude Code's WorktreeCreate hook REPLACES default worktree creation: it receives JSON on stdin (``worktree_name``
or ``name``, and ``parent_worktree_path`` or ``cwd``), must create the worktree itself, and must print its absolute
path as the first line of stdout. A non-zero exit fails the creation, so this is the one lifecycle command that
does not fail soft: every failure exits non-zero with the reason on stderr and prints no path.

The worktree goes to ``<primary checkout>/.worktrees/<name>`` (also when called from inside a linked worktree). A
free existing branch of that name is reused; when the path or the branch is taken (a second worktree of the same
name, a branch checked out elsewhere) the next free ``<name>-<n>`` is used instead of failing or taking a branch
over. The name is cleaned to ``[A-Za-z0-9._-]`` without ``..``, leading or trailing dots and dashes or a ``.lock``
ending, so it can neither leave ``.worktrees`` nor be read as a git option; ``.worktrees`` itself must be a real
directory inside the checkout, never a symlink.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

GIT_TIMEOUT = 30
ADD_TIMEOUT = 120


class Failed(Exception):
    """A reason for a non-zero exit."""


def git(parent: Path, *args, timeout=GIT_TIMEOUT) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(parent), *args], capture_output=True, text=True, timeout=timeout)


def clean_name(raw) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw or ""))
    name = re.sub(r"\.{2,}", ".", name).strip("-.")
    name = re.sub(r"\.lock$", "", name)[:80].strip("-.")
    return name or "worktree"


def primary_checkout(start: Path) -> Path:
    """The primary checkout of the repository `start` belongs to (a linked worktree resolves to it)."""
    if not start.is_dir():
        raise Failed(f"not a directory: {start}")
    common = git(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode == 0 and common.stdout.strip():
        found = Path(common.stdout.strip())
        if found.name == ".git":
            return found.parent.resolve()
    top = git(start, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        raise Failed(f"{start} is not inside a git repository: {top.stderr.strip()}")
    return Path(top.stdout.strip()).resolve()


def checked_out(repo: Path) -> set[str]:
    listing = git(repo, "worktree", "list", "--porcelain")
    return {line[len("branch refs/heads/"):] for line in listing.stdout.splitlines()
            if line.startswith("branch refs/heads/")}


def branch_exists(repo: Path, name: str) -> bool:
    return git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0


def valid_branch(repo: Path, name: str) -> bool:
    return git(repo, "check-ref-format", "--branch", name).returncode == 0


def worktrees_dir(repo: Path) -> Path:
    base = repo / ".worktrees"
    if base.is_symlink():
        raise Failed(f"{base} is a symlink; refusing to place a worktree through it")
    if base.exists() and not base.is_dir():
        raise Failed(f"{base} exists and is not a directory")
    base.mkdir(exist_ok=True)
    if base.resolve().parent != repo:
        raise Failed(f"{base} does not resolve inside {repo}")
    return base


def create(payload: dict) -> Path:
    start = Path(payload.get("parent_worktree_path") or payload.get("cwd") or ".").expanduser()
    repo = primary_checkout(start)
    name = clean_name(payload.get("worktree_name") or payload.get("name"))
    if not valid_branch(repo, name):
        name = "worktree"
    base = worktrees_dir(repo)
    taken = checked_out(repo)
    for n in range(1, 1000):
        label = name if n == 1 else f"{name}-{n}"
        path = base / label
        if path.exists() or path.is_symlink() or label in taken or not valid_branch(repo, label):
            continue
        cmd = (["worktree", "add", str(path), label] if branch_exists(repo, label)
               else ["worktree", "add", "-b", label, str(path)])
        result = git(repo, *cmd, timeout=ADD_TIMEOUT)
        if result.returncode != 0:
            raise Failed(result.stderr.strip() or f"git worktree add failed ({result.returncode})")
        return path
    raise Failed(f"no free worktree name starting with {name}")


def main(argv: list[str]) -> int:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise ValueError("payload is not a JSON object")
        path = create(payload)
    except (Failed, ValueError, OSError, subprocess.SubprocessError) as why:
        print(f"shapa lifecycle worktree-create: {why}", file=sys.stderr)
        return 1
    print(path)
    return 0
