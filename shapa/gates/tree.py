"""What changed in a checkout between two moments, read from git and the files themselves.

The skill gate needs the OUTCOME of a subagent's run: did the code tree change. A transcript only shows the
tool calls an agent made, and a script it ran can write any file without a trace there, so the tree is
measured: a snapshot at SubagentStart (HEAD and a digest of every dirty path) against one at SubagentStop. A
change is a path whose digest differs, or a commit made in between.

Code is a changed file inside the checkout that is not a note (``.md``, ``.mdx``, ``.txt``, ``.rst``) and is
not under ``.shapa/`` or ``.local/``. Every call is bounded (git timeout, file count, bytes hashed) and
failure is an empty answer, never an exception.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

GIT_TIMEOUT_S = 3
MAX_PATHS = 2000
HASH_BYTES = 1024 * 1024
NOT_CODE_DIRS = frozenset({".shapa", ".local", ".git"})
NOT_CODE_SUFFIXES = frozenset({".md", ".mdx", ".txt", ".rst"})
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec|specs)/|(^|/)test_[^/]+\.py$|(^|/)conftest\.py$"
                       r"|_test\.(py|go|rs)$|\.(test|spec)\.[cm]?[jt]sx?$", re.I)


def git_out(cwd: str | os.PathLike, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                              stdin=subprocess.DEVNULL, errors="replace")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def top_level(cwd) -> Path | None:
    """The checkout *cwd* is in (a linked worktree is its own checkout), or None."""
    if not cwd or not os.path.isdir(cwd):
        return None
    out = git_out(cwd, "rev-parse", "--show-toplevel")
    return Path(out.strip()) if out and out.strip() else None


def repo_key(cwd) -> str:
    """Identity of the repository *cwd* belongs to, the same for its linked worktrees; "" outside one."""
    out = git_out(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir") if cwd and os.path.isdir(cwd) else None
    return hashlib.sha1(out.strip().encode()).hexdigest()[:12] if out and out.strip() else ""


def is_code(rel: str) -> bool:
    parts = Path(rel).parts
    return bool(parts) and not NOT_CODE_DIRS.intersection(parts) and Path(rel).suffix.lower() not in NOT_CODE_SUFFIXES


def is_test(rel: str) -> bool:
    return bool(TEST_PATH.search(rel))


def _digest(path: Path) -> str:
    """A digest of the file's content ("-" when it is gone, "?" when it cannot be read, a symlink by its target)."""
    try:
        if path.is_symlink():
            return "l:" + os.readlink(path)
        if not path.is_file():
            return "-"
        sha = hashlib.sha1()
        with path.open("rb") as handle:
            sha.update(handle.read(HASH_BYTES))
        info = path.stat()  # size and mtime also see an edit past the first HASH_BYTES of a big file
        return f"{info.st_size}:{info.st_mtime_ns}:{sha.hexdigest()}"
    except (OSError, ValueError):
        return "?"


def snapshot(cwd) -> dict | None:
    """``{"root", "head", "files": {relative path: digest}}`` of the dirty paths, or None outside a checkout."""
    root = top_level(cwd)
    if root is None:
        return None
    head = (git_out(root, "rev-parse", "HEAD") or "").strip()
    status = git_out(root, "status", "--porcelain=v1", "-z", "--untracked-files=all") or ""
    files: dict[str, str] = {}
    fields = status.split("\0")
    i = 0
    while i < len(fields) and len(files) < MAX_PATHS:
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        code, rel = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            i += 1  # the original name follows as a field of its own
        if is_code(rel):
            files[rel] = _digest(root / rel)
    return {"root": str(root), "head": head, "files": files}


def changed(before: dict | None, after: dict | None) -> list[str]:
    """Code paths whose state differs between two snapshots, plus the code paths of commits made between them."""
    if not before or not after or before.get("root") != after.get("root"):
        return []
    found = {rel for rel in {*before["files"], *after["files"]}
             if before["files"].get(rel, "=") != after["files"].get(rel, "=")}
    if before.get("head") and after.get("head") and before["head"] != after["head"]:
        names = git_out(after["root"], "diff", "--name-only", "-z", f"{before['head']}..{after['head']}") or ""
        found.update(n for n in names.split("\0") if n)
    return sorted(rel for rel in found if is_code(rel))[:MAX_PATHS]
