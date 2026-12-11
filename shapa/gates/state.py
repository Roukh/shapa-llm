"""The gates' per-device state: one small JSON file under ``$SHAPA_HOME/gates`` (default ``~/.shapa/gates``).

It lives outside every checkout on purpose: a session record kept inside the repo is a file the agent it
constrains can edit. Every read-change-write runs under an exclusive ``flock`` held for at most
:data:`LOCK_WAIT_S`, so parallel hooks cannot all be told they are first. A gate that cannot take the lock or
write the file does not act (``transact`` answers ``None``): a hook that cannot remember what it said would say
it again at every stop, and a stop gate that repeats is a loop.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Callable, TypeVar

LOCK_WAIT_S = 1.0
#: Records kept per table; the oldest go first.
KEEP = 400
T = TypeVar("T")


def state_dir() -> Path:
    env = os.environ.get("SHAPA_HOME")
    return (Path(env).expanduser() if env else Path.home() / ".shapa") / "gates"


def _trusted(path: Path) -> None:
    """Refuse a state directory or file somebody else could have put there: not a real directory of this user, or
    writable by group or others, or a state file that is a link or not a regular file. ``OSError`` means "do not use"."""
    directory = os.lstat(path.parent)
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o022:
        raise OSError("the gates state directory is not private to this user")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise OSError("the gates state file is not a regular file of this user")


@contextlib.contextmanager
def _locked(path: Path):
    """True when the lock beside *path* is held, False when it could not be taken in time."""
    fd = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _trusted(path)
        fd = os.open(str(path) + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    except OSError:
        if fd is not None:
            os.close(fd)
        yield False
        return
    try:
        yield True
    finally:
        os.close(fd)  # closing releases the flock


def _clean(data) -> dict:
    """The state in its one shape: a table of tables of JSON values. Anything else is dropped, so a file of the
    wrong shape (hand-edited, truncated, another version) reads as empty rather than crashing a gate."""
    if not isinstance(data, dict):
        return {}
    return {str(k): {str(i): v for i, v in t.items()} for k, t in data.items() if isinstance(t, dict)}


def _load(path: Path) -> dict:
    try:
        return _clean(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _save(path: Path, data: dict) -> bool:
    try:
        handle, name = tempfile.mkstemp(dir=path.parent, prefix=".gates-")
    except OSError:
        return False
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(data, out)
        os.replace(name, path)
        return True
    except (OSError, ValueError):
        with contextlib.suppress(OSError):
            os.unlink(name)
        return False


def transact(decide: Callable[[dict], T], name: str = "gates.json") -> tuple[bool, T | None]:
    """``(True, decide(state))`` under the lock, the state saved when it changed; ``(False, None)`` when the lock
    was not taken or the state could not be written (fail closed: nothing is said or blocked)."""
    path = state_dir() / name
    with _locked(path) as held:
        if not held:
            return False, None
        state = _load(path)
        before = json.dumps(state, sort_keys=True)
        out = decide(state)
        for table in state.values():  # the oldest records go; dicts keep insertion order
            for old in list(table)[:-KEEP]:
                del table[old]
        if json.dumps(state, sort_keys=True) != before and not _save(path, state):
            return False, None
        return True, out
