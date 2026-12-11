"""What the guard can learn about a git checkout by reading its files, never by running git.

Running ``git status`` from a hook would run whatever the checkout's own configuration names (a clean filter, a
file system monitor), outside the sandbox the agent works in. So the branch and the default branch are read from
``HEAD`` and ``refs/remotes/*/HEAD``, and "has uncommitted tracked changes" is answered from the index: a tracked
file whose size or modification time differs from its index entry, or that is gone, counts as changed. That is
conservative (a touched file counts), and anything this reader does not understand (an index version, a split or
sparse index, a conflict) is "unknown", never "clean".
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from pathlib import Path

MAX_ENTRIES = 100000
GITLINK = 0o160000
SKIP_FLAGS = 0x8000        # assume-unchanged
EXTENDED = 0x4000
SKIP_WORKTREE = 0x4000     # in the extended flags
INTENT_TO_ADD = 0x2000     # in the extended flags


@dataclass(frozen=True)
class Checkout:
    gitdir: Path          # where HEAD and the index are
    common: Path          # where refs are (the main repository of a linked worktree)
    worktree: Path | None


def _read(path: Path, limit: int = 4096) -> str | None:
    try:
        with open(path, "rb") as handle:
            return handle.read(limit).decode("utf-8", "replace").strip()
    except OSError:
        return None


def find(start, git_dir=None, work_tree=None) -> Checkout | None:
    """The checkout that contains ``start`` (or the one an explicit ``--git-dir`` / ``--work-tree`` names)."""
    if git_dir is not None:
        gitdir = Path(git_dir)
        top = Path(work_tree) if work_tree else Path(start)
    else:
        top = None
        for candidate in (Path(start), *Path(start).parents):
            marker = candidate / ".git"
            if marker.is_dir():
                gitdir, top = marker, candidate
                break
            if marker.is_file():
                pointer = _read(marker) or ""
                if not pointer.startswith("gitdir:"):
                    return None
                target = Path(pointer[7:].strip())
                gitdir = target if target.is_absolute() else candidate / target
                top = candidate
                break
        else:
            return None
    if work_tree:
        top = Path(work_tree)
    common = gitdir
    pointer = _read(gitdir / "commondir")
    if pointer:
        common = Path(pointer) if os.path.isabs(pointer) else gitdir / pointer
    try:
        return Checkout(gitdir.resolve(), common.resolve(), top.resolve() if top else None)
    except (OSError, RuntimeError):
        return None


def current_branch(checkout: Checkout) -> str | None:
    """The branch HEAD points at, or None (detached, unreadable)."""
    head = _read(checkout.gitdir / "HEAD")
    if head and head.startswith("ref: refs/heads/"):
        return head[len("ref: refs/heads/"):]
    return None


def remote_defaults(checkout: Checkout) -> set:
    """The branch every remote's ``HEAD`` names (``refs/remotes/origin/HEAD`` -> ``main``)."""
    names = set()
    try:
        for head in (checkout.common / "refs" / "remotes").glob("*/HEAD"):
            text = _read(head) or ""
            marker = f"ref: refs/remotes/{head.parent.name}/"
            if text.startswith(marker):
                names.add(text[len(marker):])
    except OSError:
        pass
    return names


def _varint(data: bytes, pos: int):
    byte = data[pos]
    pos += 1
    value = byte & 127
    while byte & 128:
        byte = data[pos]
        pos += 1
        value = ((value + 1) << 7) | (byte & 127)
    return value, pos


def dirty(checkout: Checkout, budget, prefixes=None, tracked: set | None = None) -> str:
    """``clean``, ``dirty`` or ``unknown`` for the tracked files of the checkout (with ``prefixes``, only those
    paths or directories). ``tracked``, when given, is filled with every tracked path."""
    if checkout.worktree is None:
        return "unknown"
    try:
        data = (checkout.gitdir / "index").read_bytes()
    except FileNotFoundError:
        return "clean"  # no index: nothing is tracked yet
    except OSError:
        return "unknown"
    if len(data) < 32 or data[:4] != b"DIRC":
        return "unknown"
    version, count = struct.unpack(">II", data[4:12])
    if version not in (2, 3, 4) or count > MAX_ENTRIES:
        return "unknown"
    pos, previous, end = 12, b"", len(data) - 20
    entries = []
    for _ in range(count):
        budget.check()
        if pos + 62 > end:
            return "unknown"
        (_cs, _cn, mtime_s, mtime_n, _dev, _ino, mode, _uid, _gid, size) = struct.unpack(">10I", data[pos:pos + 40])
        flags = struct.unpack(">H", data[pos + 60:pos + 62])[0]
        start = pos + 62
        extended = 0
        if version >= 3 and flags & EXTENDED:
            extended = struct.unpack(">H", data[start:start + 2])[0]
            start += 2
        if version == 4:
            strip, start = _varint(data, start)
            stop = data.find(b"\0", start)
            if stop < 0 or strip > len(previous):
                return "unknown"
            name = previous[:len(previous) - strip] + data[start:stop]
            pos = stop + 1
        else:
            stop = data.find(b"\0", start)
            if stop < 0:
                return "unknown"
            name = data[start:stop]
            pos = _pad(pos, start, len(name))
        previous = name
        entries.append((name, mode, flags, extended, size, mtime_s, mtime_n))
    while pos + 8 <= end:                       # extensions: a split index lists its entries elsewhere
        signature = data[pos:pos + 4]
        length = struct.unpack(">I", data[pos + 4:pos + 8])[0]
        if signature in (b"link", b"sdir"):
            return "unknown"
        pos += 8 + length
    if tracked is not None:
        tracked.update(os.fsdecode(entry[0]) for entry in entries)
    for name, mode, flags, extended, size, mtime_s, mtime_n in entries:
        budget.check()
        if prefixes is not None:
            text = os.fsdecode(name)
            if not any(text == p or text.startswith(p + "/") for p in prefixes):
                continue
        if (flags >> 12) & 3:
            return "dirty"                      # a conflict is an unfinished change
        if mode == 0o040000:
            return "unknown"                    # a sparse index entry: the directory is not listed
        if flags & SKIP_FLAGS or extended & (SKIP_WORKTREE | INTENT_TO_ADD) or mode == GITLINK:
            continue
        try:
            info = os.lstat(checkout.worktree / os.fsdecode(name))
        except (OSError, ValueError):
            return "dirty"                      # the file is gone or cannot be read
        if (info.st_size & 0xFFFFFFFF) != size or info.st_mtime_ns // 1_000_000_000 != mtime_s \
                or info.st_mtime_ns % 1_000_000_000 != mtime_n:
            return "dirty"
    return "clean"


def untracked(checkout: Checkout, budget, prefixes) -> bool:
    """A file under one of ``prefixes`` that the index does not list (ignore rules are not consulted: an ignored
    file under an installer path counts too). An index this reader cannot read counts as untracked files."""
    names: set = set()
    if dirty(checkout, budget, prefixes=(), tracked=names) == "unknown":
        return True
    top = checkout.worktree
    for prefix in prefixes:
        base = top / prefix
        if base.is_file():
            if prefix not in names:
                return True
        elif base.is_dir():
            for current, dirs, files in os.walk(base):
                budget.check()
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for file in files:
                    if os.path.relpath(os.path.join(current, file), top) not in names:
                        return True
    return False


def _pad(entry_start: int, path_start: int, path_len: int) -> int:
    """Where the next entry of a version 2 or 3 index starts: entries are padded to a multiple of eight bytes
    with at least one NUL after the path."""
    return entry_start + ((path_start - entry_start + path_len + 8) & ~7)
