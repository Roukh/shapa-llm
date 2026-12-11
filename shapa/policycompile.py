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
would reach the shapa device token or a credential folder, with a note. One exception: a credential folder whose own
CLI runs inside the sandbox (``sandbox_open`` in the pack: ``~/.config/gh``) is denied to the harness's file tools only
and is readable to sandboxed commands, because gh as an excluded command would run outside the sandbox's network and
write limits (and its aliases and extensions are programs), where the guard alone would hold it. The files in it that
gh runs programs from or keeps its token in (``sandbox_readonly``: config.yml, hosts.yml) are never writable, by the
sandbox or the Edit tool; the guard keeps every program but gh from naming the folder and gh from changing its login or
config (``secrets.toml``, ``cli.toml``).

The lists of secret files, credential folders, the device token and the policy and harness settings files come from
the public pack ``protect`` (``shapa/assets/policy/protect.toml``); this module names none of them. Those files are
protected twice in Claude Code: ``Edit`` deny rules (its own edit tools) and ``sandbox.filesystem.denyWrite`` (a shell
inside the sandbox); the other harnesses have no equivalent but the OpenCode plugin's edit-tool check, and say so.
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

from shapa import config
from shapa import policy as policymod
from shapa import policypacks, scope

MAX_SETTINGS = 1024 * 1024
BACKUP_SUFFIX = ".shapa-bak"
HOOK_PREFIX = "shapa hook pretool"
#: The other shapa hooks a Claude compile owns beside the guard's: (event, matcher, command). The scope hook adds the
#: records tagged for the action, service or folder a call makes active and decides nothing, so it comes after the
#: guard in the same event, and it is installed whenever the policy installs hooks at all.
CONTEXT_HOOKS = (("PreToolUse", scope.HOOK_TOOLS, scope.HOOK_COMMAND), ("UserPromptSubmit", "", scope.HOOK_COMMAND))
HOOK_TIMEOUT = 30
#: The session gates a Claude compile owns (``shapa/gates``): (event, matcher, command, the ``[gates]`` keys that want it).
#: One is installed while any of its keys is on and removed when none is; none of them is the guard (they fail soft).
#: Each sits on the one event it answers: a subagent gate never on ``Stop``, the turn's gates never on ``SubagentStop``.
#: The notice tells the parent, in the result of its Agent tool call, what a subagent's gate left for it.
GATE_HOOKS = (
    ("SubagentStart", "", "shapa hook subagent-start --harness claude", ("gates.skills",)),
    ("SubagentStop", "", "shapa hook subagent-stop --harness claude", ("gates.skills",)),
    ("PostToolUse", "Agent|Task", "shapa hook subagent-notice --harness claude", ("gates.skills",)),
    ("Stop", "", "shapa hook stop --harness claude", ("gates.learn", "gates.reply")),
)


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
    root: str                           # the repo root the roots are relative to
    deny_read: tuple[str, ...]          # sandbox: globs and paths hidden from commands
    secret_globs: tuple[str, ...]       # workspace globs
    credential_homes: tuple[str, ...]   # home folders and files
    open_homes: tuple[str, ...]         # those a sandboxed command may still read and write (the tools are denied)
    token_homes: tuple[str, ...]        # the device token
    settings_files: tuple[str, ...]     # the policy's and the harnesses' own files, relative
    own_paths: tuple[str, ...]          # the files below as harness path rules (Edit)
    git_files: tuple[str, ...]          # inside a checkout: .git/config
    git_dirs: tuple[str, ...]           # inside a checkout: .git/hooks
    own_files: tuple[str, ...]          # absolute: the global policy file, the wiki pointer, per-user harness settings
    own_dirs: tuple[str, ...]           # absolute: the private pack folder
    excluded: tuple[str, ...]
    mcp_allow: tuple[str, ...]
    mcp_unlisted: str
    deny_tools: tuple[str, ...]
    protect: bool                       # the pack's lists apply (a policy that is off asks for nothing)
    notes: list

    @property
    def hidden_homes(self) -> tuple[str, ...]:
        """The credential homes a sandboxed command can neither read nor be given a write allow to."""
        return tuple(h for h in self.credential_homes if h not in self.open_homes)


def _home_form(path: str, home_prefix: str) -> str:
    home = os.path.abspath(os.path.expanduser("~"))
    under = path == home or path.startswith(home + os.sep)
    return "~/" + os.path.relpath(path, home) if under else home_prefix + path


def _edit_path(path: str) -> str:
    """A path as a Claude permission rule spells it: ``~/rel`` under the home folder, else ``//abs``."""
    return _home_form(path, "/")


def _fs_path(path: str) -> str:
    """A path as the sandbox's filesystem lists spell it: ``~/rel`` under the home folder, else the absolute path."""
    return _home_form(path, "")


def _absolute(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _own(tables: dict) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The files and folders of shapa's and the harnesses' own that no write may touch, absolute: the global
    wiki's policy file, the pointer to the global wiki, the per-user harness settings (and the Claude config
    folder's, which ``$CLAUDE_CONFIG_DIR`` moves), and the private pack folder. A sandbox is usually let write to
    the global wiki, so an agent could reach them."""
    files = [os.path.join(_absolute(str(config.global_root())), "shapa.toml"), _absolute(str(config.CONFIG_FILE))]
    for table in ("shapa_home", "home_settings"):
        files += [_absolute(f) for f in tables.get(table, {}).get("files", ())]
    # files inside a folder the sandbox leaves open to its own CLI (gh): readable there, never writable
    creds = tables.get("credential_dirs", {})
    opened = [_absolute(h) for h in creds.get("sandbox_open", ())]
    files += [a for a in (_absolute(f) for f in creds.get("sandbox_readonly", ()))
              if any(a.startswith(o + os.sep) for o in opened)]
    claude_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if claude_dir:
        files += [os.path.join(_absolute(claude_dir), n) for n in ("settings.json", "settings.local.json")]
    return tuple(dict.fromkeys(files)), (_absolute(str(policypacks.private_dir())),)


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
        opened = tuple(h for h in tables["credential_dirs"].get("sandbox_open", ()) if h in creds)
        token = tuple(tables["device_token"]["home"])
        files = tuple(tables["harness_settings"]["files"])
        own_files, own_dirs = _own(tables)
        git_files = tuple(tables.get("git_files", {}).get("files", ()))
        git_dirs = tuple(tables.get("git_files", {}).get("dirs", ()))
    except (policypacks.PackError, KeyError, TypeError) as exc:
        raise CompileError(f"the public pack 'protect' cannot be read: {exc}") from None
    guard = bool(policy.get("hooks.pretool")) and mode != "off"
    sandbox = bool(policy.get("sandbox.enabled"))
    return Plan(
        guard=guard, fail_closed=policy.get("hooks.fail") == "closed", sandbox=sandbox,
        required=bool(policy.get("sandbox.required")), network=policy.get("sandbox.network"),
        roots=policy.get("sandbox.allow_write"), root=policy.root or os.getcwd(), deny_read=policy.get("sandbox.deny_read"),
        secret_globs=secret, credential_homes=creds, open_homes=opened, token_homes=token, settings_files=files,
        own_paths=(*(_edit_path(f) for f in own_files), *(_edit_path(d) + "/**" for d in own_dirs)),
        own_files=own_files, own_dirs=own_dirs, git_files=git_files, git_dirs=git_dirs,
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


GLOB = "*?["


def _static(path: str) -> str:
    """The part of a path before its first glob character."""
    cut = min((path.find(c) for c in GLOB if c in path), default=-1)
    return path if cut < 0 else path[:cut]


def _canonical(entry: str) -> str | None:
    """An allow entry with ``~``, ``//``, ``./``, ``..`` folded and the symlinks of what exists resolved (a glob
    only has its text folded); a relative entry stays relative, ``None`` when it climbs out of its folder."""
    expanded = os.path.expanduser(entry)
    if not os.path.isabs(expanded):
        return None if ".." in expanded.split("/") else os.path.normpath(expanded)
    return os.path.normpath(expanded) if _static(expanded) != expanded else os.path.realpath(expanded)


def _ancestors(path: str) -> list[str]:
    out, cur = [], path
    while cur not in ("", "/"):
        out.append(cur)
        cur = os.path.dirname(cur)
    return [*out, "/"]


def _reaches(entry: str, protected: tuple[str, ...], root: str = "") -> bool:
    """Does a sandbox write allow *entry* reach one of the protected paths? It does when it is the path, a folder
    holding it, something inside it, or a glob that names any of those, however it is spelled (``~``, ``//``,
    ``..``, a symlink, a wildcard). A relative entry that climbs out of its folder is taken to reach."""
    e = _canonical(entry)
    if e is None:
        return True
    if not os.path.isabs(e):
        # a relative entry is the project's: resolved against the repo root, so a link in it to the home folder
        # is judged by where it leads
        if not root:
            return False
        e = os.path.realpath(os.path.join(root, e))
    inside = _static(e)
    for pattern in protected:
        p = os.path.normpath(os.path.expanduser(pattern))
        static = _static(p)
        chain = _ancestors(static.rstrip("/") or "/")
        if any(c == e or fnmatch.fnmatchcase(c, e) for c in chain):
            return True
        if static != p:  # a glob such as remote.token*: anything that starts like it
            if inside.startswith(static):
                return True
        elif inside == p or inside.startswith(p.rstrip("/") + "/"):
            return True
    return False


def write_denies(p: "Plan") -> list[str]:
    """What the sandbox must not let a shell write: the policy files and wiki markers wherever they are in a
    workspace (``**/name``), the same under the home folder, and the global wiki's own files and folders. The
    ``Edit`` rules in the permissions bind the harness's own edit tool; this binds ``echo > shapa.toml``."""
    out = []
    for name in p.settings_files:
        out.append(f"**/{name}")
        if name.startswith((".claude/", ".codex/", ".gemini/")):
            out.append(f"~/{name}")
    out += [f"**/{name}" for name in p.git_files]
    for name in p.git_dirs:
        out += [f"**/{name}", f"**/{name}/**"]
    out += [_fs_path(f) for f in p.own_files]
    out += [_fs_path(d) for d in p.own_dirs]
    return list(dict.fromkeys(out))


def _resolved_roots(p: "Plan") -> list[str]:
    """The policy's write roots as absolute folders (the loader has refused links and escapes): a harness and the
    check then see the same folder whatever its own idea of "relative" is."""
    return [os.path.realpath(os.path.join(p.root, r)) for r in p.roots if r != "."]


#: The one command a sandbox that hides the secret files must still let run: it reads them, outside the sandbox,
#: for the programs it starts (an allowlist of runners) and filters their output. Compiler-owned, not a policy key.
ENV_RUN = ("shapa env run", "shapa env run *")


def _excluded(sb: dict, p: "Plan", notes: list) -> None:
    """``sandbox.excludedCommands``. With a required sandbox the list is exactly the policy's (and ``shapa env
    run`` when the secret files are hidden): an entry already in the settings that is not ours, such as ``bash *``,
    would put a whole shell outside the sandbox, so it is dropped and said. Without it the operator's entries
    stay and the policy's are added (a policy that names commands replaces the list)."""
    ours = [x for c in p.excluded for x in (c, f"{c} *")]
    owned = list(ENV_RUN) if p.protect else []
    have = sb.get("excludedCommands", [])
    if not isinstance(have, list):
        raise CompileError("the settings key sandbox.excludedCommands is not a list")
    if p.required:
        for entry in have:
            if entry not in ours and entry not in owned:
                notes.append(f"dropped the excludedCommands entry {entry!r}: it runs outside the required sandbox "
                             "and the policy does not list it (sandbox.excluded_commands)")
        new = [*ours, *owned]
    else:
        new = [*ours, *owned] if p.excluded else [*have, *(e for e in owned if e not in have)]
    if owned:
        notes.append("`shapa env run` runs outside the sandbox: it must read the .env files the sandbox hides, "
                     "starts only allowlisted runners and filters their output")
    if new:
        sb["excludedCommands"] = list(dict.fromkeys(new))
    else:
        sb.pop("excludedCommands", None)


def _hooks(settings: dict, groups: list[dict], event: str = "PreToolUse", prefix: str = HOOK_PREFIX) -> None:
    """Replace every hook of ours (a command starting with *prefix*) in ``hooks.<event>`` by *groups* (none: remove ours)."""
    hooks = _section(settings, "hooks")
    existing = hooks.get(event, [])
    if not isinstance(existing, list):
        raise CompileError(f"the settings key hooks.{event} is not a list")
    kept = []
    for group in existing:
        if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
            raise CompileError(f"a hooks.{event} entry is not a hook group")
        original = group.get("hooks", [])
        rest = [h for h in original
                if not (isinstance(h, dict) and str(h.get("command", "")).startswith(prefix))]
        if len(rest) == len(original):
            kept.append(group)
        elif rest:
            kept.append({**group, "hooks": rest})
    kept += groups
    if kept:
        hooks[event] = kept
    else:
        hooks.pop(event, None)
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
    for event, matcher, command in CONTEXT_HOOKS:
        entry = {"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]}
        if policy.get("hooks.pretool"):
            _hooks(settings, [entry], event, command)
        elif "hooks" in settings:
            _hooks(settings, [], event, command)
    for event, matcher, command, keys in GATE_HOOKS:
        if any(policy.values.get(key) == "on" for key in keys):
            group = {"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]}
            _hooks(settings, [{"matcher": matcher, **group} if matcher else group], event, command)
        elif "hooks" in settings:
            _hooks(settings, [], event, command)

    permissions: dict = {}
    deny: list[str] = []
    if p.protect:
        deny += [_read_rule(g) for g in p.secret_globs]
        for home in (*p.credential_homes, *p.token_homes):
            deny += [f"Read({home})", f"Read({home.rstrip('/')}/**)"] if home in p.credential_homes else [f"Read({home})"]
        for name in p.settings_files:
            deny += _edit_rules(name)
        deny += [f"Edit({rule})" for rule in p.own_paths]
        deny += [f"Edit(**/{name})" for name in p.git_files] + [f"Edit(**/{name}/**)" for name in p.git_dirs]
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
        _excluded(sb, p, notes)
        fs = sb.setdefault("filesystem", {})
        if not isinstance(fs, dict):
            raise CompileError("the settings key sandbox.filesystem is not an object")
        read = [*p.deny_read, *(p.secret_globs if p.protect else ()), *p.hidden_homes, *p.token_homes]
        denied = _list(fs, "denyRead", "sandbox.filesystem")
        _add(denied, read)
        for home in p.open_homes if p.protect else ():
            # an entry an earlier compile wrote for a folder that is open now: it would hide the folder from its own CLI
            stale = [e for e in denied if isinstance(e, str) and e.rstrip("/") in (home, f"{home}/**")]
            for entry in stale:
                denied.remove(entry)
                notes.append(f"lifted the sandbox denyRead {entry!r}: the CLI that owns {home} runs in the sandbox "
                             "and the Read tool is still denied it")
        if p.protect:
            _add(_list(fs, "allowRead", "sandbox.filesystem"), p.open_homes)
        if p.protect:
            _add(_list(fs, "denyWrite", "sandbox.filesystem"), write_denies(p))
        extra = _resolved_roots(p)
        if extra:
            _add(_list(fs, "allowWrite", "sandbox.filesystem"), extra)
        if p.protect:  # the CLI rewrites its own files (`gh auth switch`); the tools are denied above
            _add(_list(fs, "allowWrite", "sandbox.filesystem"), p.open_homes)
        if "." not in p.roots:
            notes.append("sandbox.allow_write narrower than the workspace is added as write allows only: the "
                         "sandbox cannot take away the workspace, the guard holds the narrowing")
        protected = (*p.token_homes, *p.hidden_homes)
        allows = _list(fs, "allowWrite", "sandbox.filesystem")
        for item in [a for a in allows if isinstance(a, str) and _reaches(a, protected, p.root)]:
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
            for key in ("allowUnixSockets", "allowAllUnixSockets"):
                if net.pop(key, None) is not None:
                    notes.append(f"dropped network.{key}: network = none leaves no unix socket (a docker socket "
                                 "is a way out of the sandbox)")
            notes.append("strictAllowlist is honoured in the user's and the local settings only: Claude Code "
                         "ignores it in a project's .claude/settings.json, so compile network = none into the "
                         "user file (--out ~/.claude/settings.json)")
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
    return write_text(path, json.dumps(settings, indent=2) + "\n")


def _existing_text(path: Path) -> bytes | None:
    """The bytes of the file at *path*, ``None`` when there is none; a link, a FIFO or any other kind of file is
    an error, and nothing is opened that could block."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CompileError(f"{path} cannot be read ({type(exc).__name__}); it was not changed") from None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise CompileError(f"{path} is not a regular file; it was not changed")
        return fh.read(MAX_SETTINGS + 1)


def write_text(path, text: str) -> bool:
    """Write *text* to *path*: a first write over an existing file is kept as ``<file>.shapa-bak`` (once), the
    new text goes through a temp file in the same folder, and a symlink is never written through, neither the
    file nor a folder on the way (a repo can ship ``.claude`` as a link into the user's real settings folder; name
    the real path instead). Returns whether the file changed."""
    path = Path(path)
    if path.is_symlink():
        raise CompileError(f"{path} is a symbolic link, which is not followed")
    parent = os.path.abspath(path.parent)
    real = os.path.realpath(parent)
    if real != parent:
        raise CompileError(f"{path.parent} is reached through a symbolic link ({parent} is {real}): name the real "
                           "path, nothing is written through a link")
    mode = 0o600
    old = _existing_text(path)
    if old is not None:
        if len(old) > MAX_SETTINGS:
            raise CompileError(f"{path} is larger than {MAX_SETTINGS // 1024} KB; it was not changed")
        if old.decode("utf-8", "replace") == text:
            return False
        mode = stat.S_IMODE(path.stat().st_mode)
        _backup(path.with_name(path.name + BACKUP_SUFFIX), old, mode)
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


def _backup(backup: Path, data: bytes, mode: int) -> None:
    """The first backup, created exclusively and never through a link (an existing one stays)."""
    try:
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    except FileExistsError:
        return
    except OSError as exc:
        raise CompileError(f"{backup} cannot be written ({type(exc).__name__}); nothing was changed") from None
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


# --- Codex, Gemini CLI, OpenCode --------------------------------------------------------------------------------

def _hook_table(policy: policymod.Policy, base, device: str, event: str, command: str, entry: dict,
                fail_note: str | None) -> tuple[dict, Plan]:
    """The settings with our one hook under *event* (or none when the guard is off); the operator's stay."""
    p = plan(policy, device)
    settings = _object(base)
    if p.guard and p.fail_closed and fail_note:
        p.notes.append(fail_note)
    group = [{"hooks": [{"type": "command", "command": command, **entry}]}] if p.guard else []
    if group or "hooks" in settings:
        _hooks(settings, group, event)
    return settings, p


#: The shell commands that change the policy; a harness that can refuse a command by its prefix refuses these.
POLICY_COMMANDS = ("shapa policy set", "python3 -m shapa policy set", "python -m shapa policy set")


def _unprotected(p: "Plan", harness: str, where: str, native: str) -> str:
    return (f"the policy files (shapa.toml, .shapa.toml, the wiki marker, the harness settings) are not write-protected "
            f"on {harness}: {where} has no per-path write deny. Native: {native}. What remains: the pre-tool guard "
            "(rule core.protected-path, which should read the `protect` pack's tables) is the one check on a write "
            "to them (`shapa policy check` lists this)")


def codex(policy: policymod.Policy, base=None, device: str = "codex",
          hook: str = "shapa hook pretool --harness codex") -> tuple[dict, list[str]]:
    """Codex ``hooks.json`` (``$CODEX_HOME/hooks.json`` or a trusted project's ``.codex/hooks.json``). The
    sandbox lives in ``config.toml``, see :func:`codex_toml`."""
    probe = plan(policy, device)
    entry = {"timeout": HOOK_TIMEOUT, **({"onFailure": "block"} if probe.fail_closed else {})}
    settings, p = _hook_table(policy, base, device, "PreToolUse", hook, entry, None)
    if p.guard:
        p.notes.append("Codex runs a hook only after it is trusted: review it in /hooks (trust is bound to the "
                       "hook's hash, so a changed command is skipped until trusted again)")
        p.notes.append("Codex does not support ask: a rule that would ask is denied by the hook")
    if p.protect:
        p.notes.append(_unprotected(p, "Codex", "hooks.json", "workspace-write keeps .git and .codex read-only by "
                                    "itself, nothing else is denied by path"))
    return settings, p.notes


def codex_toml(policy: policymod.Policy, device: str = "codex") -> tuple[str, list[str]]:
    """The ``config.toml`` lines for the sandbox, to merge by hand (shapa does not rewrite the operator's
    config.toml). Nothing is asked for when the policy has no sandbox."""
    from shapa.hierarchy import _text
    p = plan(policy, device)
    notes = list(p.notes)
    if not p.sandbox:
        return "# the policy asks for no sandbox\n", notes
    lines = ['sandbox_mode = "workspace-write"', "", "[sandbox_workspace_write]"]
    extra = _resolved_roots(p)
    if extra:
        lines.append("writable_roots = [" + ", ".join(_text(r) for r in extra) + "]")
    lines.append(f"network_access = {'true' if p.network == 'open' else 'false'}")
    if p.network == "filtered":
        notes.append("sandbox.network = filtered cannot be expressed: network_access = false turns the network off")
    if p.required:
        notes.append("Codex documents no switch that fails closed when the sandbox cannot start: it may run "
                     "commands unsandboxed")
    notes.append(_unprotected(p, "Codex", "config.toml", "workspace-write keeps .git and .codex read-only by itself, "
                              "nothing else is denied by path"))
    notes.append("reading secret files and credential folders cannot be denied in config.toml: that is "
                 "[permissions.filesystem] deny_read in a managed requirements.toml (sandbox.deny_read of the policy "
                 "is not compiled for Codex)")
    return "\n".join(lines) + "\n", notes


def gemini(policy: policymod.Policy, base=None, device: str = "gemini",
           hook: str = "shapa hook pretool --harness gemini") -> tuple[dict, list[str]]:
    """Gemini CLI ``settings.json`` (``~/.gemini`` or a project's ``.gemini``): a BeforeTool hook, and the sandbox
    when the policy requires it (a Gemini sandbox that is asked for fails closed, so it cannot be best effort)."""
    entry = {"name": "shapa-guard", "timeout": HOOK_TIMEOUT * 1000}
    settings, p = _hook_table(policy, base, device, "BeforeTool", hook, entry,
                              "Gemini hooks fail open (a crash, a timeout or non-JSON output lets the call run): "
                              "hooks.fail = closed cannot be honoured here")
    if p.guard:
        _section(settings, "hooksConfig")["enabled"] = True
    if p.sandbox and p.required:
        tools = _section(settings, "tools")
        tools["sandbox"] = True
        if p.network != "filtered":
            tools["sandboxNetworkAccess"] = p.network == "open"
        else:
            p.notes.append("sandbox.network = filtered cannot be expressed: Gemini's sandbox network access stays "
                           "at its default (off)")
        extra = _resolved_roots(p)
        if extra:
            _add(_list(tools, "sandboxAllowedPaths", "tools"), extra)
    elif p.sandbox:
        p.notes.append("the Gemini sandbox is left off: one that is asked for fails closed, so it is set only "
                       "when the policy requires it")
    if p.protect:
        _add(_list(_section(settings, "tools"), "exclude", "tools"), [f"run_shell_command({c})" for c in POLICY_COMMANDS])
        p.notes.append(_unprotected(p, "Gemini CLI", "settings.json", "tools.exclude refuses the shell commands that "
                                    "change the policy (a command prefix: a spelling that does not start with one "
                                    "of them, and write_file and replace, are not covered)"))
    p.notes.append("secret files and credential folders cannot be denied in settings.json: Gemini's policy "
                   "engine files (~/.gemini/policies/*.toml) are not compiled yet")
    return settings, p.notes


_SHIM = '''// Generated by `shapa policy compile opencode`. Do not edit: compile again.
// Asks `shapa hook pretool --harness opencode` before every tool call and blocks unless it allows.
import { spawnSync } from "node:child_process";
import { realpathSync } from "node:fs";
import { basename, dirname, join, resolve, sep } from "node:path";

const COMMAND = "shapa";
const ARGS = ["hook", "pretool", "--harness", "opencode"];
const LIMIT_MS = 30000;
const REASON_MAX = 1000;
// The policy files and harness settings (from the `protect` pack and the global wiki): an edit tool never
// reaches them, whatever the guard says. A shell command that writes one is not seen here.
const NAMES = __NAMES__;
const FILES = __FILES__;
const DIRS = __DIRS__;
const DIRNAMES = __DIRNAMES__;
const EDIT_TOOLS = new Set(["edit", "write", "patch", "multiedit", "apply_patch"]);
const PATH_KEYS = ["filePath", "file_path", "filepath", "path", "file"];

function real(path) {
  try {
    return realpathSync(path);
  } catch {}
  try {
    return join(realpathSync(dirname(path)), basename(path));
  } catch {}
  return path;
}

function isProtected(directory, raw) {
  const abs = real(resolve(directory || ".", raw));
  return (
    FILES.some((f) => abs === real(f)) ||
    DIRS.some((d) => abs === real(d) || abs.startsWith(real(d) + sep)) ||
    NAMES.some((n) => abs === n || abs.endsWith("/" + n)) ||
    DIRNAMES.some((n) => abs.endsWith("/" + n) || abs.includes("/" + n + "/"))
  );
}

function timeoutMs() {
  const asked = Number(process.env.SHAPA_GUARD_TIMEOUT_MS);
  return Number.isFinite(asked) && asked > 0 ? Math.min(asked, LIMIT_MS) : LIMIT_MS;
}

function clean(text) {
  return String(text ?? "").replace(/[^\\x20-\\x7e\\u00a0-\\uffff]+/g, " ").trim().slice(0, REASON_MAX);
}

function refuse(reason) {
  throw new Error(`shapa guard refused the call: ${clean(reason) || "no reason given"}`);
}

export const ShapaGuard = async ({ directory }) => ({
  "tool.execute.before": async (input, output) => {
    if (EDIT_TOOLS.has(String(input.tool).toLowerCase())) {
      for (const key of PATH_KEYS) {
        const target = (output.args ?? {})[key];
        if (typeof target === "string" && isProtected(directory, target)) {
          refuse(`${target} is a policy file or a harness setting: only the operator changes it (shapa policy set)`);
        }
      }
    }
    const call =JSON.stringify({ tool: input.tool, args: output.args ?? {}, cwd: directory, session: input.sessionID });
    const run = spawnSync(COMMAND, ARGS, { input: call, encoding: "utf8", timeout: timeoutMs(), maxBuffer: 1 << 20 });
    if (run.error || run.signal) refuse(`the guard did not answer (${run.error?.code ?? run.signal}), so the call is refused`);
    if (run.status === 0) return;
    let reason = run.stderr;
    try {
      reason = JSON.parse(run.stdout).reason || reason;
    } catch {}
    refuse(reason || `the guard exited with ${run.status}`);
  },
});
'''


def opencode(policy: policymod.Policy, base=None, device: str = "opencode") -> tuple[str, list[str]]:
    """The OpenCode plugin source: it asks the guard before every tool call and throws unless it allows. OpenCode
    has no sandbox and no settings that deny; the plugin is the one enforcement point."""
    p = plan(policy, device)
    if not p.guard:
        raise CompileError("the policy has the guard off (guard.mode or hooks.pretool): there is no plugin to write")
    p.notes.append("name the file shapa-guard.js and put it in .opencode/plugin/ (the project) or "
                   "~/.config/opencode/plugin/ (those names are write-protected); OpenCode does "
                   "not document what a plugin crash does to the call: the plugin blocks on every failure it can see")
    p.notes.append("OpenCode has no sandbox: sandbox.* of the policy is not compiled for it")
    p.notes.append("the plugin refuses OpenCode's edit tools (edit, write, patch, multiedit) on the policy files, the "
                   "harness settings, .git/hooks, .git/config and the plugin file itself; a shell command that writes "
                   "them is not seen by it. What remains: the pre-tool guard (core.protected-path) for a shell write; "
                   "`shapa policy compile opencode --permissions` prints the opencode.json permission entries that "
                   "deny the same paths and the policy commands natively")
    shim = (_SHIM.replace("__NAMES__", json.dumps([*p.settings_files, *p.git_files]))
            .replace("__FILES__", json.dumps(list(p.own_files))).replace("__DIRS__", json.dumps(list(p.own_dirs)))
            .replace("__DIRNAMES__", json.dumps(list(p.git_dirs))))
    return shim, p.notes


def opencode_permissions(policy: policymod.Policy, device: str = "opencode") -> tuple[str, list[str]]:
    """The ``permission`` entries of ``opencode.json`` that deny the edit tools on the policy files and the shell
    commands that change the policy, as JSON to merge by hand (shapa does not rewrite opencode.json). OpenCode
    reads a pattern map with the last matching entry winning: keep your own catch-all entry first."""
    p = plan(policy, device)
    if not p.protect:
        raise CompileError("the policy asks for no protection: there are no permission entries to write")
    edit = {f"**/{name}": "deny" for name in (*p.settings_files, *p.git_files)}
    edit.update({f"**/{name}/**": "deny" for name in p.git_dirs})
    edit.update({_fs_path(f): "deny" for f in p.own_files})
    edit.update({_fs_path(d) + "/**": "deny" for d in p.own_dirs})
    bash = {"shapa policy set*": "deny", "python* -m shapa policy set*": "deny"}
    p.notes.append("merge into opencode.json; put your own `\"*\"` entries before these, the last match wins")
    p.notes.append("what remains: a shell command is matched by its text, so another spelling of the same command or "
                   "a shell write to a policy file is not covered; the pre-tool guard is the check on those")
    return json.dumps({"permission": {"edit": edit, "bash": bash}}, indent=2) + "\n", p.notes


COMPILERS = {"claude": claude, "codex": codex, "gemini": gemini, "opencode": opencode}
TEXT_HARNESSES = ("opencode",)
