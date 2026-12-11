"""Where a call may write: the launch directory, the global wiki, and the roots the operator's policy file adds.

The policy file is ``~/.shapa/policy.toml`` (``$SHAPA_GUARD_POLICY`` overrides the path). It is outside every
root the guard grants by default, and the guard refuses any write to it (see :func:`protected_paths`), so an
agent cannot widen its own scope; only the operator edits it::

    [write]
    extra_roots = ["/srv/shared-scratch"]     # absolute, at most 20, never "/" or a directory holding the home

A policy file that cannot be trusted (bad TOML, an unknown key, a relative or too wide root, a symlink, a file
others can write) is not skipped: it raises, and the hook denies every call until it is fixed. Silently running
without the operator's roots would be safe; silently running with half-read ones would not be.
"""

from __future__ import annotations

import os
import stat
import tomllib
from pathlib import Path

POLICY_ENV = "SHAPA_GUARD_POLICY"
MAX_EXTRA_ROOTS = 20
MAX_POLICY_BYTES = 64 * 1024


class PolicyError(ValueError):
    pass


def home() -> Path:
    return Path(os.path.expanduser("~")).resolve()


def policy_path() -> Path:
    configured = os.environ.get(POLICY_ENV)
    return Path(configured).expanduser() if configured else home() / ".shapa" / "policy.toml"


def extra_roots() -> tuple[str, ...]:
    path = policy_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ()
    except OSError as error:
        raise PolicyError(f"policy file {path} cannot be read ({type(error).__name__})")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise PolicyError(f"policy file {path} must be a regular file, not a link")
    if info.st_mode & 0o022:
        raise PolicyError(f"policy file {path} is writable by others; fix its mode (0600)")
    if info.st_size > MAX_POLICY_BYTES:
        raise PolicyError(f"policy file {path} is larger than {MAX_POLICY_BYTES} bytes")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise PolicyError(f"policy file {path} cannot be read ({type(error).__name__})")
    unknown = set(data) - {"write"}
    if unknown:
        raise PolicyError(f"policy file {path}: unknown table {sorted(unknown)[0]!r}")
    table = data.get("write", {})
    if not isinstance(table, dict) or set(table) - {"extra_roots"}:
        raise PolicyError(f"policy file {path}: [write] holds only extra_roots")
    values = table.get("extra_roots", [])
    if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
        raise PolicyError(f"policy file {path}: extra_roots must be a list of paths")
    if len(values) > MAX_EXTRA_ROOTS:
        raise PolicyError(f"policy file {path}: more than {MAX_EXTRA_ROOTS} extra roots")
    roots = []
    here = home()
    for value in values:
        if not os.path.isabs(value):
            raise PolicyError(f"policy file {path}: extra root {value!r} is not an absolute path")
        resolved = Path(value).resolve()
        if resolved == Path(resolved.anchor) or resolved == here or resolved in here.parents:
            raise PolicyError(f"policy file {path}: extra root {value!r} is the filesystem root, the home "
                              "directory or a directory above it")
        roots.append(str(resolved))
    return tuple(roots)


def global_wiki() -> str | None:
    from shapa import config
    try:
        return str(Path(config.global_root()).resolve())
    except (OSError, RuntimeError):
        return None


def write_roots(launch_roots: tuple[str, ...]) -> tuple[str, ...]:
    roots = list(launch_roots)
    for extra in (global_wiki(), *extra_roots()):
        if extra and extra not in roots:
            roots.append(extra)
    return tuple(roots)


def protected_paths() -> tuple[str, ...]:
    """Files no write may touch even inside a root: the policy file and the pointer to the global wiki."""
    from shapa import config
    paths = [policy_path(), Path(config.CONFIG_FILE), home() / ".shapa" / "config.json"]
    return tuple(dict.fromkeys(str(Path(p).expanduser().resolve()) for p in paths))


def is_protected(path: str, protected: tuple[str, ...], *, ancestors: bool = False) -> bool:
    """``path`` is a protected file; with ``ancestors`` also a directory holding one (a recursive delete or a
    move of a directory takes the file with it)."""
    for target in protected:
        if path == target or (ancestors and target.startswith(path.rstrip(os.sep) + os.sep)):
            return True
    return False
