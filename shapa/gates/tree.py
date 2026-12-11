"""What changed in a repository between two moments, read from git and the files themselves.

The skill gate needs the OUTCOME of a subagent's run: did the code change. A transcript only shows the
tool calls an agent made, and a script it ran can write any file without a trace there, so the repository is
measured: a snapshot at SubagentStart against one at SubagentStop. The snapshot covers the checkout of the
payload's directory (HEAD and a digest of every dirty path), every branch tip, and every other checkout of the
repository: each linked worktree (``git worktree list``) and each full clone under the repo's ``.worktrees/``.
A build done in ``.worktrees/F<n>`` or committed to a side branch is therefore as visible as an edit in the
session's own tree. A change is a path whose digest differs, a commit made in between, or a branch that moved.

Code is a changed file inside the checkout that is not a note (``.md``, ``.mdx``, ``.txt``, ``.rst``) and is
not under ``.shapa/`` or ``.local/``. Every call is bounded (git timeout, file count, bytes hashed) and
failure is an empty answer, never an exception.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from pathlib import Path

GIT_TIMEOUT_S = 3
MAX_PATHS = 2000
MAX_CHECKOUTS = 24  # worktrees and clones measured; the rest of a very large repo is left out
SNAPSHOT_BUDGET_S = 8.0  # wall time of one snapshot; past it no further checkout is read (the hook limit is 30 s)
WORKTREE_DIR = ".worktrees"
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


def _dirty(root: Path) -> dict[str, str]:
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
    return files


def _tips(root: Path) -> dict[str, str]:
    """``{branch ref: commit}`` of the repository at *root*. Remote-tracking refs are left out: a fetch by anyone is no build."""
    out = git_out(root, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads") or ""
    tips = {}
    for line in out.splitlines()[:MAX_PATHS]:
        name, _, sha = line.rpartition(" ")
        if name and sha:
            tips[name] = sha
    return tips


def _others(root: Path, cwd) -> list[Path]:
    """The other checkouts of the repository: linked worktrees, and full clones sitting under ``.worktrees/``."""
    found: list[Path] = []
    listing = git_out(cwd, "worktree", "list", "--porcelain") or ""
    for line in listing.splitlines():
        if line.startswith("worktree "):
            found.append(Path(line[9:]))
    folder = root / WORKTREE_DIR
    try:
        if folder.is_dir() and not folder.is_symlink():
            for child in sorted(folder.iterdir()):
                if (child / ".git").exists() and not child.is_symlink():
                    found.append(child)
    except OSError:
        pass
    seen = {os.path.realpath(root)}
    others = []
    for path in found:
        real = os.path.realpath(path)
        if real not in seen and os.path.isdir(real):
            seen.add(real)
            others.append(Path(real))
    return others[:MAX_CHECKOUTS]


def snapshot(cwd) -> dict | None:
    """``{"root", "head", "files": {relative path: digest}, "tips", "others": {root: {"head", "files", "tips"}}}``:
    the checkout of *cwd*, its branch tips, and every other checkout of the repository; None outside a checkout."""
    root = top_level(cwd)
    if root is None:
        return None
    began = time.monotonic()
    head = (git_out(root, "rev-parse", "HEAD") or "").strip()
    snap = {"root": str(root), "head": head, "files": _dirty(root), "tips": _tips(root), "others": {}}
    for other in _others(root, cwd):
        if time.monotonic() - began > SNAPSHOT_BUDGET_S:
            break
        own = top_level(other)
        if own is None:
            continue
        snap["others"][str(own)] = {"head": (git_out(own, "rev-parse", "HEAD") or "").strip(), "files": _dirty(own),
                                    # a linked worktree shares the main tips; only a separate repository has its own
                                    "tips": _tips(own) if not _shares_tips(root, own) else {}}
    return snap


def _shares_tips(root: Path, other: Path) -> bool:
    common = git_out(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    theirs = git_out(other, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return bool(common and theirs and common.strip() == theirs.strip())


def _names(root, old: str, new: str) -> set[str]:
    out = git_out(root, "diff", "--name-only", "-z", f"{old}..{new}") or ""
    return {n for n in out.split("\0") if n}


def _base(root, start: str, tip: str) -> str:
    return (git_out(root, "merge-base", start, tip) or "").strip()


def _moved(root: str, old_tips: dict, new_tips: dict, start_head: str) -> set[str]:
    """Paths of the commits a branch tip gained: the old tip to the new one; for a new branch, from where it left *start_head*."""
    found: set[str] = set()
    for ref, tip in new_tips.items():
        was = old_tips.get(ref)
        if was == tip:
            continue
        base = was or (_base(root, start_head, tip) if start_head else "")
        if base and base != tip:
            found |= _names(root, base, tip)
    return found


def _prefixed(root: str, rel: str, main: str) -> str:
    try:
        return str(Path(root).relative_to(main) / rel)
    except ValueError:
        return str(Path(Path(root).name) / rel)


def _file_changes(before: dict, after: dict) -> set[str]:
    return {rel for rel in {*before["files"], *after["files"]} if before["files"].get(rel, "=") != after["files"].get(rel, "=")}


def changed(before: dict | None, after: dict | None) -> list[str]:
    """Code paths whose state differs between two snapshots: dirty paths, commits made in a checkout, branches that
    moved or were created, and every one of those in the other checkouts. Paths of another checkout carry its
    folder (``.worktrees/F1/app.py``)."""
    if not before or not after or before.get("root") != after.get("root"):
        return []
    main = after["root"]
    found = _file_changes(before, after)
    if before.get("head") and after.get("head") and before["head"] != after["head"]:
        found |= _names(main, before["head"], after["head"])
    found |= _moved(main, before.get("tips") or {}, after.get("tips") or {}, before.get("head") or "")
    old_others = before.get("others") or {}
    for root, now in (after.get("others") or {}).items():
        was = old_others.get(root)
        if was is None:  # a checkout made since: its dirty files, and any commit it holds beyond where the agent began
            found |= {_prefixed(root, r, main) for r in now["files"]}
            base = _base(root, before.get("head") or "", now["head"]) if now.get("head") and before.get("head") else ""
            if base and base != now["head"]:
                found |= {_prefixed(root, r, main) for r in _names(root, base, now["head"])}
            continue
        found |= {_prefixed(root, r, main) for r in _file_changes(was, now)}
        if was.get("head") and now.get("head") and was["head"] != now["head"]:
            found |= {_prefixed(root, r, main) for r in _names(root, was["head"], now["head"])}
        found |= {_prefixed(root, r, main) for r in _moved(root, was.get("tips") or {}, now.get("tips") or {}, was.get("head") or "")}
    return sorted(rel for rel in found if is_code(rel))[:MAX_PATHS]
