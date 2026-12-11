"""Where the hosted-remote client keeps its files, and how it writes them.

One directory (``~/.shapa``, or ``$SHAPA_REMOTE_DIR``) holds:

- ``remote.json`` - ``{url, device, device_id}``; no secret.
- ``remote.token`` - the device token, mode 0600, the only place it lives.
- ``sync/<sha1 of the resolved db path>.json`` - one wiki's sync state
  ``{version, key, url, cursor, base: {id: {rev, uid, updated, hash}}, retry, note_tags}``.
- ``sync/<sha1>.lock`` - the per-wiki lock two sessions queue on.

Every write is atomic (temp file + rename). A missing, truncated or corrupt
state file reads as "never synced": the next sync re-derives everything from
the server, so a damaged file costs a round trip, never data.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX: no cross-process lock
    fcntl = None

ENV_DIR = "SHAPA_REMOTE_DIR"
CONFIG_NAME = "remote.json"
TOKEN_NAME = "remote.token"
STATE_VERSION = 2
LOCK_POLL = 0.05
MAX_RETRY = 5000


def remote_dir() -> Path:
    env = os.environ.get(ENV_DIR)
    return Path(env).expanduser() if env else Path.home() / ".shapa"


@dataclass
class Credentials:
    url: str
    device: str
    device_id: str
    token: str = ""

    def __repr__(self) -> str:  # the token never reaches a log or a traceback
        return f"Credentials(url={self.url!r}, device={self.device!r}, device_id={self.device_id!r})"


def atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    """Write *text* to *path* via a temp file in the same directory, created
    with *mode* from the start (a token is never world-readable, not even
    briefly)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_credentials(creds: Credentials, rdir: Path | None = None) -> None:
    rdir = rdir or remote_dir()
    rdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write(rdir / TOKEN_NAME, creds.token + "\n", 0o600)
    atomic_write(rdir / CONFIG_NAME, json.dumps(
        {"url": creds.url, "device": creds.device, "device_id": creds.device_id}, indent=2) + "\n")


@dataclass(frozen=True)
class Login:
    """What can be told about the stored login. ``state`` is ``ok`` (the token reads), ``unreadable`` (a login is
    stored and its token file is there, but empty or denied: an agent sandbox hides it by design) or ``out`` (no
    login, an unusable config, or no token file). ``creds`` only when ``ok``; the rest comes from remote.json."""

    state: str
    creds: Credentials | None = None
    url: str | None = None
    device: str | None = None
    device_id: str | None = None


def login_state(rdir: Path | None = None) -> Login:
    rdir = rdir or remote_dir()
    try:
        cfg = json.loads((rdir / CONFIG_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Login("out")
    if not isinstance(cfg, dict):
        return Login("out")
    url, device, device_id = cfg.get("url"), cfg.get("device"), cfg.get("device_id")
    if not all(isinstance(v, str) and v for v in (url, device, device_id)):
        return Login("out")
    if not os.path.lexists(rdir / TOKEN_NAME):
        return Login("out")
    try:
        token = (rdir / TOKEN_NAME).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        token = ""
    if not token:
        return Login("unreadable", None, url, device, device_id)
    return Login("ok", Credentials(url, device, device_id, token), url, device, device_id)


def load_credentials(rdir: Path | None = None) -> Credentials | None:
    """The stored login, or ``None`` when absent, unreadable or incomplete
    (including a missing token file)."""
    return login_state(rdir).creds


HOOK_NAME = "last-hook.json"
#: A hook result older than this (seconds) is not the sync that ran just before this session start.
HOOK_FRESH = 120


def write_hook_record(line: str, rdir: Path | None = None) -> None:
    """Keep the outcome of the last ``shapa remote sync --hook`` run ("" when it moved nothing and failed at nothing),
    so a session start and ``shapa remote status`` can say what a hook that prints into a discarded stream did.
    Best effort: a hook never fails for it. Holds counts and an already cleaned line, never a token."""
    try:
        rdir = rdir or remote_dir()
        rdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(rdir / HOOK_NAME, json.dumps({"at": int(time.time()), "line": str(line)[:300]}) + "\n")
    except Exception:
        pass


def read_hook_record(rdir: Path | None = None, fresh: float | None = None) -> tuple[str, int] | None:
    """``(line, age in seconds)`` of the last hook run, or None when there is none, it is unreadable, or it is
    older than *fresh* seconds."""
    try:
        data = json.loads(((rdir or remote_dir()) / HOOK_NAME).read_text(encoding="utf-8")[:2000])
        line, at = data["line"], int(data["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    age = max(0, int(time.time()) - at)
    if not isinstance(line, str) or (fresh is not None and age > fresh):
        return None
    return line, age


def clear_credentials(rdir: Path | None = None) -> bool:
    rdir = rdir or remote_dir()
    gone = False
    for name in (CONFIG_NAME, TOKEN_NAME):
        try:
            (rdir / name).unlink()
            gone = True
        except OSError:
            pass
    return gone


# --- per-wiki sync state ----------------------------------------------------------------

def state_path(rdir: Path, db_file) -> Path:
    digest = hashlib.sha1(str(Path(db_file).resolve()).encode("utf-8")).hexdigest()
    return rdir / "sync" / f"{digest}.json"


def _valid_base(base) -> bool:
    if not isinstance(base, dict):
        return False
    for key, ent in base.items():
        if not (isinstance(key, str) and isinstance(ent, dict)):
            return False
        if not (isinstance(ent.get("rev"), int) and not isinstance(ent.get("rev"), bool)):
            return False
        if not all(isinstance(ent.get(f), str) for f in ("uid", "updated", "hash")):
            return False
    return True


def fresh_state(key: str, url: str) -> dict:
    return {"version": STATE_VERSION, "key": key, "url": url, "cursor": 0, "base": {},
            "last_sync": "", "retry": [], "refused": {}, "token": None,
            "named": False, "note_tags": {}}


def load_state(path: Path, key: str, url: str) -> dict:
    """The stored state when it is intact and belongs to this wiki key and
    server; otherwise a fresh one."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fresh_state(key, url)
    if (not isinstance(data, dict) or data.get("version") != STATE_VERSION
            or data.get("key") != key or data.get("url") != url
            or not isinstance(data.get("cursor"), int) or isinstance(data.get("cursor"), bool)
            or data["cursor"] < 0 or not _valid_base(data.get("base"))):
        return fresh_state(key, url)
    data.setdefault("last_sync", "")
    retry = data.get("retry")
    data["retry"] = ([r for r in retry if isinstance(r, str)][:MAX_RETRY]
                     if isinstance(retry, list) else [])
    refused = data.get("refused")
    data["refused"] = ({k: v for k, v in refused.items() if isinstance(k, str) and isinstance(v, str)}
                       if isinstance(refused, dict) else {})
    if not isinstance(data.get("token"), str):
        data["token"] = None
    data["named"] = data.get("named") is True
    # a note is a file with no tags of its own: the server's (the access marker `stage:0`, its project)
    # are kept here so a local edit pushes them back unchanged
    held = data.get("note_tags")
    # (never the access marker on a note under research/: a state written before that rule may still hold it)
    data["note_tags"] = ({k: kept for k, v in held.items()
                          if isinstance(k, str) and isinstance(v, list)
                          and (kept := [t for t in v if isinstance(t, str)
                                        and not (t == "stage:0" and k.startswith("research/"))][:100])}
                         if isinstance(held, dict) else {})
    return data


def named_key(path: Path) -> str | None:
    """The wiki key the user passed once with ``--key`` (kept in the state), else None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    key = data.get("key") if isinstance(data, dict) else None
    return key if data.get("named") is True and isinstance(key, str) else None


def save_state(path: Path, state: dict) -> None:
    atomic_write(path, json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n")


@contextmanager
def wiki_lock(path: Path, wait: float):
    """Hold the wiki's lock, polling up to *wait* seconds; yields whether it
    was obtained. Without ``fcntl`` it always yields True."""
    if fcntl is None:
        yield True
        return
    lock_file = path.with_suffix(".lock")
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_file, "a")
    got = False
    try:
        end = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.monotonic() >= end:
                    break
                time.sleep(LOCK_POLL)
        yield got
    finally:
        if got:
            fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
