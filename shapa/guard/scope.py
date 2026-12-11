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
    here = home()
    roots = [r for r in launch_roots
             if Path(r).resolve() != Path(Path(r).resolve().anchor) and Path(r).resolve() != here
             and Path(r).resolve() not in here.parents]
    for extra in (global_wiki(), *extra_roots()):
        if extra and extra not in roots:
            roots.append(extra)
    return tuple(roots)


PACKS_ENV = "SHAPA_GUARD_PACKS"


def private_pack_dir() -> Path | None:
    """Where the operator's own policy packs live: ``policy/`` in the global wiki (``$SHAPA_GUARD_PACKS``
    overrides it). A pack there adds rules (deny or ask only) and tables for the analyzers; its web tables may name the safe
    tools of the operator's own servers. The directory is protected from every write by the agent."""
    configured = os.environ.get(PACKS_ENV)
    if configured:
        return Path(configured).expanduser()
    wiki = global_wiki()
    return Path(wiki) / "policy" if wiki else None


#: What the operator owns inside shapa's per-user directory (and the directory ``$SHAPA_REMOTE_DIR`` moves the login
#: to): the hosted login (where the unsandboxed sync hook sends the device token, and the token itself), the wiki
#: registry, the harness state, the system prompts every session loads, and the guard's own state. An agent that could
#: write them would redirect the token, load its own prompt or forge the browser guard's tab state.
OPERATOR_FILES = ("remote.json", "remote.token", "wikis.json", "harness.json", "harness-watch.json", "harness.lock")
OPERATOR_DIRS = ("sync", "prompts", "guard")


def remote_dir() -> Path:
    configured = os.environ.get("SHAPA_REMOTE_DIR")
    return Path(configured).expanduser() if configured else home() / ".shapa"


def protected_paths() -> tuple[str, ...]:
    """Files and directories no write may touch even inside a root: the policy file, the pointer to the global
    wiki, the private pack directory, and what the operator owns in shapa's per-user directory (a trailing separator
    marks a directory: everything below it)."""
    from shapa import config
    paths = [policy_path(), Path(config.CONFIG_FILE), home() / ".shapa" / "config.json"]
    bases = tuple(dict.fromkeys((home() / ".shapa", remote_dir())))
    for base in bases:
        paths += [base / name for name in OPERATOR_FILES]
    found = [str(Path(p).expanduser().resolve()) for p in paths]
    for base in bases:
        found += [str(Path(base / name).expanduser().resolve()) + os.sep for name in OPERATOR_DIRS]
    packs = private_pack_dir()
    if packs is not None:
        found.append(str(packs.expanduser().resolve()) + os.sep)
    return tuple(dict.fromkeys(found))


def is_protected(path: str, protected: tuple[str, ...], *, ancestors: bool = False) -> bool:
    """``path`` is a protected file; with ``ancestors`` also a directory holding one (a recursive delete or a
    move of a directory takes the file with it)."""
    path = path.casefold()
    for target in protected:
        target = target.casefold()
        if target.endswith(os.sep):
            if path.startswith(target) or path == target.rstrip(os.sep):
                return True
        elif path == target:
            return True
        if ancestors and target.startswith(path.rstrip(os.sep) + os.sep):
            return True
    return False
