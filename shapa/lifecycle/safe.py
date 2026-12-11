"""The guard every lifecycle delete goes through.

Lifecycle commands run as hooks on every session: they must never remove anything outside the root they
own, never follow a symlink out of it, and never touch a wiki. A removal is a MOVE into a trash directory
inside the same root (recoverable until the trash is purged); only the trash purge unlinks for good, and only
what this module moved there. A target is a direct child of a base directory, checked with ``lstat`` and
``realpath`` first; nothing is deleted by a glob or an unresolved variable.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from pathlib import Path

TRASH_TTL = 48 * 3600
#: Names that mark a wiki: a directory holding one is never moved or deleted by a lifecycle command.
WIKI_MARKS = ("shapa.db", ".shapa")
_WIKI_SCAN_LIMIT = 20000  # entries looked at per candidate before it is treated as holding a wiki
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class Refused(Exception):
    """A target the guard will not touch; the message says why."""


def real(path) -> Path:
    return Path(os.path.realpath(path))


def home() -> Path:
    return real(Path.home())


def check_root(root: Path) -> Path:
    """The resolved launch root, or Refused when it is `/`, the home directory or any ancestor of it."""
    resolved = real(root)
    h = home()
    if resolved == Path(resolved.anchor) or resolved == h or resolved in h.parents:
        raise Refused(f"refusing {resolved}: a filesystem root, the home directory or one of its parents")
    return resolved


def newest_mtime(path: Path) -> float:
    newest = path.lstat().st_mtime
    if path.is_dir() and not path.is_symlink():
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            for name in dirnames + filenames:
                try:
                    newest = max(newest, os.lstat(os.path.join(dirpath, name)).st_mtime)
                except OSError:
                    pass
    return newest


def size_of(path: Path) -> int:
    if path.is_symlink() or not path.is_dir():
        return path.lstat().st_size
    total = 0
    for dirpath, _, filenames in os.walk(path, followlinks=False):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def holds_wiki(path: Path) -> bool:
    """True when `path` is, or holds, a wiki database or wiki directory (bounded walk, no symlink followed).
    A tree too large to scan counts as holding one: it stays."""
    if path.name in WIKI_MARKS:
        return True
    if path.is_symlink() or not path.is_dir():
        return False
    seen = 0
    for _, dirnames, filenames in os.walk(path, followlinks=False):
        if any(n in WIKI_MARKS for n in dirnames + filenames):
            return True
        seen += len(dirnames) + len(filenames)
        if seen > _WIKI_SCAN_LIMIT:
            return True
    return False


def clean_chain(root: Path, path: Path) -> None:
    """Refuse when `path` is outside `root` or any component from `root` down to its parent is a symlink."""
    try:
        rel = path.parent.relative_to(root)
    except ValueError:
        raise Refused(f"{path} is not inside {root}") from None
    walk = root
    for part in rel.parts:
        walk = walk / part
        if walk.is_symlink():
            raise Refused(f"{walk} is a symlink")


def guard(entry: Path, base: Path, root: Path, scan_wiki: bool = True) -> None:
    """Raise Refused unless `entry` is a direct child of `base`, `base` lies inside `root` through no symlink,
    a symlink entry points back inside `root`, and nothing in `entry` is a wiki (`scan_wiki` False checks the
    entry's own name only: for rebuildable trees too large to scan)."""
    if entry.name in ("", ".", "..") or os.sep in entry.name:
        raise Refused(f"bad name {entry.name!r}")
    if entry.parent != base:
        raise Refused(f"{entry} is not directly inside {base}")
    if base != root and root not in base.parents:
        raise Refused(f"{base} is outside {root}")
    clean_chain(root, base / "x")
    if base.is_symlink() or real(base) != base:
        raise Refused(f"{base} is a symlink or resolves elsewhere")
    if entry == root or entry == home() or entry == Path(entry.anchor):
        raise Refused(f"refusing {entry}")
    if entry.is_symlink():
        target = real(entry)
        if target != root and root not in target.parents:
            raise Refused(f"{entry} is a symlink leaving {root}")
    elif entry.name in WIKI_MARKS or (scan_wiki and holds_wiki(entry)):
        raise Refused(f"{entry} holds a wiki")


def remove(entry: Path, base: Path, root: Path) -> None:
    """Delete `entry` for good (a file, a symlink as a link, or a tree without following links) after
    :func:`guard`. For disk sweeps, where moving to a trash would free nothing; the trees it removes are
    rebuildable caches and transcripts, so only the entry's own name is checked for a wiki mark."""
    guard(entry, base, root, scan_wiki=False)
    if entry.is_symlink() or not entry.is_dir():
        entry.unlink()
    else:
        shutil.rmtree(entry)


def trash_dir(root: Path) -> Path:
    return root / ".local" / "trash"


def to_trash(entry: Path, base: Path, root: Path) -> Path:
    """Move `entry` (a direct child of `base`) into a fresh batch dir of the root's trash and return the new
    path. Refuses through :func:`guard`; a move across filesystems fails, it is never copied and deleted."""
    guard(entry, base, root)
    trash = trash_dir(root)
    if trash.parent.is_symlink() or trash.is_symlink():
        raise Refused(f"{trash} is a symlink")
    trash.mkdir(parents=True, exist_ok=True, mode=0o700)
    if real(trash) != trash:
        raise Refused(f"{trash} does not resolve to itself")
    batch = Path(tempfile.mkdtemp(prefix="t-", dir=trash))
    try:
        os.rename(entry, batch / entry.name)
    except OSError:
        try:
            batch.rmdir()
        except OSError:
            pass
        raise
    return batch / entry.name


def purge_trash(root: Path, now: float | None = None, ttl: int = TRASH_TTL) -> int:
    """Delete batch dirs of the root's trash last written more than `ttl` ago. The only place a lifecycle
    command unlinks content for good; it never leaves the trash directory."""
    trash = trash_dir(root)
    now = time.time() if now is None else now
    if trash.parent.is_symlink() or trash.is_symlink() or not trash.is_dir() or real(trash) != trash:
        return 0
    gone = 0
    for batch in trash.iterdir():
        try:
            if batch.is_symlink() or not batch.is_dir() or now - batch.lstat().st_mtime <= ttl:
                continue
            shutil.rmtree(batch)  # rmtree never follows a symlink inside the batch
            gone += 1
        except OSError:
            continue
    return gone
