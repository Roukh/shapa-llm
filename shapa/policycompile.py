"""``shapa policy compile HARNESS``: the effective policy (``policy.load``) as the settings of one agent harness.

A compiler takes the policy and the settings the operator already has (``None`` for none) and returns the merged
settings with a list of notes (what the harness cannot express, what was dropped, why). It reads and writes
nothing itself; ``read_settings`` and ``write_settings`` do, for the command, and refuse what they cannot trust.

What is shapa's and what is the operator's. A compiler manages only what the policy says: its own hook (a
``command`` that starts with ``shapa hook``: every such entry is replaced, so a stale or doubled one cannot
survive), the sandbox switches the policy sets, and the entries it adds to the lists it owns (``permissions.deny``,
``permissions.allow``, ``sandbox.filesystem.denyRead``: the operator's entries stay first, ours are appended).
Everything else is left as it was. A compile only ever adds restrictions: an ``off`` policy removes shapa's hook
and touches nothing else. The one thing a compile takes away from the operator's file is a sandbox write allow that
would reach the shapa device token or a credential folder, with a note.

The lists of secret files, credential folders, the device token and the policy and harness settings files come from
the public pack ``protect`` (``shapa/assets/policy/protect.toml``); this module names none of them.
"""

from __future__ import annotations

import copy
import fnmatch
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from shapa import policy as policymod
from shapa import policypacks

MAX_SETTINGS = 1024 * 1024
BACKUP_SUFFIX = ".shapa-bak"
HOOK_PREFIX = "shapa hook "
HOOK_TIMEOUT = 30


class CompileError(ValueError):
    pass


# --- what the policy asks of a harness, in no harness's words ----------------------------------------------------

@dataclass
class Plan:
    guard: bool
    fail_closed: bool
    sandbox: bool
    required: bool
    network: str
    roots: tuple[str, ...]
    deny_read: tuple[str, ...]          # sandbox: globs and paths hidden from commands
    secret_globs: tuple[str, ...]       # workspace globs
    credential_homes: tuple[str, ...]   # home folders and files
    token_homes: tuple[str, ...]        # the device token
    settings_files: tuple[str, ...]     # the policy's and the harnesses' own files
    excluded: tuple[str, ...]
    mcp_allow: tuple[str, ...]
    mcp_unlisted: str
    deny_tools: tuple[str, ...]
    protect: bool                       # the pack's lists apply (a policy that is off asks for nothing)
    notes: list


def plan(policy: policymod.Policy, device: str) -> Plan:
    """The neutral plan for *device*. Raises :class:`CompileError` for what cannot be compiled."""
    notes: list[str] = []
    if policy.failed_closed:
        notes.append("the policy failed closed (" + "; ".join(policy.problems)[:300] + "): compiled from the strict preset")
    mine = policy.device(device)
    if mine.get("enabled") is False:
        raise CompileError(f"the device {device!r} is disabled by the policy: no settings are compiled for it")
    mode = policy.get("guard.mode")
    if mode == "warn":
        raise CompileError("guard.mode = warn cannot be compiled yet: use enforce or off")
    try:
        tables = policypacks.load(["protect"], strict=True).tables
        secret = tuple(tables["secret_files"]["globs"])
        creds = tuple(tables["credential_dirs"]["home"])
        token = tuple(tables["device_token"]["home"])
        files = tuple(tables["harness_settings"]["files"])
    except (policypacks.PackError, KeyError, TypeError) as exc:
        raise CompileError(f"the public pack 'protect' cannot be read: {exc}") from None
    guard = bool(policy.get("hooks.pretool")) and mode != "off"
    sandbox = bool(policy.get("sandbox.enabled"))
    return Plan(
        guard=guard, fail_closed=policy.get("hooks.fail") == "closed", sandbox=sandbox,
        required=bool(policy.get("sandbox.required")), network=policy.get("sandbox.network"),
        roots=policy.get("sandbox.allow_write"), deny_read=policy.get("sandbox.deny_read"),
        secret_globs=secret, credential_homes=creds, token_homes=token, settings_files=files,
        excluded=policy.get("sandbox.excluded_commands"), mcp_allow=policy.get("mcp.allow"),
        mcp_unlisted=policy.get("mcp.unlisted"),
        deny_tools=tuple(dict.fromkeys([*policy.get("mcp.deny_tools"), *mine.get("deny_tools", ())])),
        protect=guard or sandbox, notes=notes)


# --- merging into settings ------------------------------------------------------------------------------------

def _object(base) -> dict:
    if base is None:
        return {}
    if not isinstance(base, dict):
        raise CompileError("the settings are not a JSON object")
    return copy.deepcopy(base)


def _section(settings: dict, name: str) -> dict:
    value = settings.setdefault(name, {})
    if not isinstance(value, dict):
        raise CompileError(f"the settings key {name!r} is not an object")
    return value


def _list(table: dict, name: str, where: str) -> list:
    value = table.setdefault(name, [])
    if not isinstance(value, list):
        raise CompileError(f"the settings key {where}.{name} is not a list")
    return value


def _add(items: list, new) -> None:
    for entry in new:
        if entry not in items:
            items.append(entry)


def _expand(path: str) -> str:
    return os.path.expanduser(path).rstrip("/") or "/"


def _reaches(entry: str, protected: tuple[str, ...]) -> bool:
    """Does a sandbox write allow *entry* reach one of the protected paths: the path itself, a folder holding it,
    something inside it, or (for a glob) anything the glob names?"""
    e = _expand(entry)
    for pattern in protected:
        p = _expand(pattern)
        cut = min((p.find(c) for c in "*?[" if c in p), default=-1)
        if cut >= 0:
            prefix = p[:cut]
            if e.startswith(prefix) or fnmatch.fnmatch(e, p) or (prefix.startswith(e + "/") or prefix == e):
                return True
            if prefix.rstrip("/") != prefix and e == prefix.rstrip("/"):
                return True
        elif e == p or e.startswith(p + "/") or p.startswith(e + "/") or e == "/":
            return True
    return False


def _hooks(settings: dict, groups: list[dict]) -> None:
    """Replace every hook of ours in ``hooks.PreToolUse`` by *groups* (none: remove ours)."""
    hooks = _section(settings, "hooks")
    existing = hooks.get("PreToolUse", [])
    if not isinstance(existing, list):
        raise CompileError("the settings key hooks.PreToolUse is not a list")
    kept = []
    for group in existing:
        if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
            raise CompileError("a hooks.PreToolUse entry is not a hook group")
        original = group.get("hooks", [])
        rest = [h for h in original
                if not (isinstance(h, dict) and str(h.get("command", "")).startswith(HOOK_PREFIX))]
        if len(rest) == len(original):
            kept.append(group)
        elif rest:
            kept.append({**group, "hooks": rest})
    kept += groups
    if kept:
        hooks["PreToolUse"] = kept
    else:
        hooks.pop("PreToolUse", None)
    if not hooks:
        settings.pop("hooks")


# --- Claude Code ------------------------------------------------------------------------------------------------

def _read_rule(glob: str) -> str:
    if glob.startswith(("~/", "/", "./", "**", "*")):
        return f"Read({glob})"
    return f"Read(./{glob})"


def _edit_rules(name: str) -> list[str]:
    rules = [f"Edit(**/{name})"]
    if name.startswith((".claude/", ".codex/", ".gemini/")):
        rules.append(f"Edit(~/{name})")
    return rules


def claude(policy: policymod.Policy, base=None, device: str = "claude",
           hook: str = "shapa hook pretool --harness claude") -> tuple[dict, list[str]]:
    """Claude Code settings for *policy*, merged into *base* (a parsed ``settings.json`` or ``None``)."""
    p = plan(policy, device)
    settings = _object(base)
    notes = p.notes

    group = []
    if p.guard:
        entry = {"type": "command", "command": hook, "timeout": HOOK_TIMEOUT}
        if p.fail_closed:
            entry["onFailure"] = "block"
        group.append({"matcher": "*", "hooks": [entry]})
    if group or "hooks" in settings:
        _hooks(settings, group)

    permissions: dict = {}
    deny: list[str] = []
    if p.protect:
        deny += [_read_rule(g) for g in p.secret_globs]
        for home in (*p.credential_homes, *p.token_homes):
            deny += [f"Read({home})", f"Read({home.rstrip('/')}/**)"] if home in p.credential_homes else [f"Read({home})"]
        for name in p.settings_files:
            deny += _edit_rules(name)
    deny += list(p.deny_tools)
    allow = [f"mcp__{s}" for s in p.mcp_allow] if p.mcp_unlisted != "allow" else []
    if p.mcp_unlisted == "deny":
        notes.append("mcp.unlisted = deny cannot be expressed in the settings (a server nobody named still asks): "
                     "the guard enforces it")
    if deny or allow:
        permissions = _section(settings, "permissions")
        _add(_list(permissions, "deny", "permissions"), deny)
        if allow:
            _add(_list(permissions, "allow", "permissions"), allow)

    if p.sandbox:
        sb = _section(settings, "sandbox")
        sb["enabled"] = True
        if p.required:
            sb["failIfUnavailable"] = True
            sb["allowUnsandboxedCommands"] = False
        if p.excluded:
            sb["excludedCommands"] = [x for c in p.excluded for x in (c, f"{c} *")]
        fs = sb.setdefault("filesystem", {})
        if not isinstance(fs, dict):
            raise CompileError("the settings key sandbox.filesystem is not an object")
        read = [*p.deny_read, *(p.secret_globs if p.protect else ()), *p.credential_homes, *p.token_homes]
        _add(_list(fs, "denyRead", "sandbox.filesystem"), read)
        extra = [r for r in p.roots if r != "."]
        if extra:
            _add(_list(fs, "allowWrite", "sandbox.filesystem"), extra)
        if "." not in p.roots:
            notes.append("sandbox.allow_write narrower than the workspace is added as write allows only: the "
                         "sandbox cannot take away the workspace, the guard holds the narrowing")
        protected = (*p.token_homes, *p.credential_homes)
        allows = _list(fs, "allowWrite", "sandbox.filesystem")
        for item in [a for a in allows if isinstance(a, str) and _reaches(a, protected)]:
            allows.remove(item)
            notes.append(f"dropped the write allow {item!r}: it reaches the device token or a credential folder")
        if not allows:
            fs.pop("allowWrite")
        if not fs:
            sb.pop("filesystem")
        if p.network == "none":
            net = sb.setdefault("network", {})
            if not isinstance(net, dict):
                raise CompileError("the settings key sandbox.network is not an object")
            net["allowedDomains"], net["strictAllowlist"] = [], True
        elif p.network == "open":
            notes.append("sandbox.network = open cannot be expressed in the settings: the sandbox keeps its own "
                         "network rules")
    elif "sandbox" in settings and not isinstance(settings["sandbox"], dict):
        raise CompileError("the settings key sandbox is not an object")
    return settings, notes


# --- files ------------------------------------------------------------------------------------------------------

def read_settings(path) -> dict | None:
    """A settings file as a dict, ``None`` when it does not exist. A symlink, a file that is not a regular file,
    one over 1 MB, not UTF-8 or not a JSON object is an error that says how to recover: nothing is overwritten."""
    path = Path(path)
    where = f"{path}: fix or move the file, then run the command again; it was not changed"
    try:
        if path.is_symlink():
            raise CompileError(f"{path} is a symbolic link, which is not followed ({where})")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CompileError(f"{path} cannot be read ({type(exc).__name__}); {where}") from None
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise CompileError(f"{path} is not a regular file ({where})")
            data = fh.read(MAX_SETTINGS + 1)
        if len(data) > MAX_SETTINGS:
            raise CompileError(f"{path} is larger than {MAX_SETTINGS // 1024} KB ({where})")
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise CompileError(f"{path} is not valid JSON ({where})") from None
    if not isinstance(value, dict):
        raise CompileError(f"{path} is not a JSON object ({where})")
    return value


def write_settings(path, settings: dict) -> bool:
    """Write *settings* to *path*: a first write of an existing file is kept as ``<file>.shapa-bak`` (once), the
    new text goes through a temp file in the same folder, and a symlink is never written through. Returns
    whether the file changed."""
    path = Path(path)
    text = json.dumps(settings, indent=2) + "\n"
    if path.is_symlink():
        raise CompileError(f"{path} is a symbolic link, which is not followed")
    mode = 0o600
    if path.exists():
        if path.read_text(encoding="utf-8") == text:
            return False
        mode = stat.S_IMODE(path.stat().st_mode)
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        if not backup.exists() and not backup.is_symlink():
            backup.write_bytes(path.read_bytes())
            os.chmod(backup, mode)
    elif not path.parent.is_dir():
        raise CompileError(f"{path.parent} is not a folder")
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


COMPILERS = {"claude": claude}
