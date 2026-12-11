"""Where a call may write, and which files no write may touch.

There is one policy (``shapa/policy.py``: ``shapa.toml`` of the global wiki, the repo wiki and a service folder, merged
tighten-only) and no second file for the guard. The write roots are its ``sandbox.allow_write`` entries, resolved against
the repo root and never wider than the directory the session was launched in, plus the global wiki. The files no write
may touch are the global policy file, shapa's per-user files and the tables of the ``protect`` pack
(``harness_settings``, ``home_settings``, ``shapa_home``, ``git_files``), the same list the policy compilers turn into
the sandbox's deny rules, so the sandbox and the pre-tool hook share one list.
"""

from __future__ import annotations

import os
from pathlib import Path

#: Marks a protected entry that holds in any folder: ``**/shapa.toml``, ``**/.git/hooks/`` (a trailing separator is a directory).
ANYWHERE = "**/"


def home() -> Path:
    return Path(os.path.expanduser("~")).resolve()


def global_wiki() -> str | None:
    from shapa import config
    try:
        return str(Path(config.global_root()).resolve())
    except (OSError, RuntimeError):
        return None


def _too_wide(path: Path) -> bool:
    here = home()
    return path == Path(path.anchor) or path == here or path in here.parents


def write_roots(launch_roots: tuple[str, ...], policy) -> tuple[str, ...]:
    """The directories a write may land in: each ``sandbox.allow_write`` root of *policy* that meets a launch
    directory (the launch directory itself when the root holds it, the root when it lies inside it), and the global
    wiki. The filesystem root, the home directory and the directories above it are never a root."""
    roots: list[str] = []
    base = Path(policy.root).resolve() if policy.root else None
    for launched in launch_roots:
        launch = Path(launched).resolve()
        if _too_wide(launch):
            continue
        for rel in policy.get("sandbox.allow_write"):
            allowed = (base / rel).resolve() if base is not None else launch
            if allowed == launch or allowed in launch.parents:
                chosen = launch
            elif launch in allowed.parents:
                chosen = allowed
            else:
                continue
            if str(chosen) not in roots and not _too_wide(chosen):
                roots.append(str(chosen))
    wiki = global_wiki()
    if wiki and wiki not in roots:
        roots.append(wiki)
    return tuple(roots)


PACKS_ENV = "SHAPA_GUARD_PACKS"


def private_pack_dir() -> Path | None:
    """Where the operator's own policy packs live: ``policy/`` in the global wiki (``$SHAPA_GUARD_PACKS``
    overrides it). The directory is protected from every write by the agent."""
    from shapa import policypacks
    return policypacks.private_dir()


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
    """Files and directories no write may touch even inside a root: the global wiki's ``shapa.toml`` (the policy's
    base layer), the pointer to the global wiki, the private pack directory, and what the operator owns in shapa's
    per-user directory (a trailing separator marks a directory: everything below it). A repo's or a service
    folder's policy file is protected by name in any folder (:func:`table_protected`), not listed here: a path
    listed here also protects every directory above it from a recursive command, and a checkout must stay
    committable."""
    from shapa import config
    paths = [Path(config.global_root()) / "shapa.toml", Path(config.CONFIG_FILE), home() / ".shapa" / "config.json"]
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


def table_protected(tables: dict) -> tuple[str, ...]:
    """The protected entries the ``protect`` pack's tables name: ``harness_settings`` and ``git_files`` are relative
    to any workspace (an entry that holds in any folder, ``**/NAME``), ``home_settings`` and ``shapa_home`` are
    ``~`` paths. A table the pack does not have names nothing."""
    found: list[str] = []
    for name in tables.get("harness_settings", {}).get("files", ()):
        found.append(ANYWHERE + name)
    for table in ("home_settings", "shapa_home"):
        for name in tables.get(table, {}).get("files", ()):
            found.append(str(Path(os.path.expanduser(name)).resolve()))
    found += [ANYWHERE + name for name in tables.get("git_files", {}).get("files", ())]
    found += [ANYWHERE + name + os.sep for name in tables.get("git_files", {}).get("dirs", ())]
    return tuple(dict.fromkeys(found))


def is_protected(path: str, protected: tuple[str, ...], *, ancestors: bool = False) -> bool:
    """``path`` is a protected file; with ``ancestors`` also a directory holding one (a recursive delete or a
    move of a directory takes the file with it)."""
    path = path.casefold()
    for target in protected:
        target = target.casefold()
        if target.startswith(ANYWHERE):
            suffix = target[len(ANYWHERE):]
            # A directory entry holds for the folder and everything below it; a file entry for that name alone.
            # Which folders hold such a file below a directory is not known from the path, so ``ancestors`` does not
            # widen these (the exact entries above do).
            if suffix.endswith(os.sep):
                folder = suffix.rstrip(os.sep)
                if path.endswith(os.sep + folder) or (os.sep + suffix) in path:
                    return True
            elif path == suffix or path.endswith(os.sep + suffix):
                return True
            continue
        if target.endswith(os.sep):
            if path.startswith(target) or path == target.rstrip(os.sep):
                return True
        elif path == target:
            return True
        if ancestors and target.startswith(path.rstrip(os.sep) + os.sep):
            return True
    return False
