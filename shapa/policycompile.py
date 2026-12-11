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

from shapa import config
from shapa import policy as policymod
from shapa import policypacks

MAX_SETTINGS = 1024 * 1024
BACKUP_SUFFIX = ".shapa-bak"
HOOK_PREFIX = "shapa hook pretool"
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
    root: str                           # the repo root the roots are relative to
    deny_read: tuple[str, ...]          # sandbox: globs and paths hidden from commands
    secret_globs: tuple[str, ...]       # workspace globs
    credential_homes: tuple[str, ...]   # home folders and files
    token_homes: tuple[str, ...]        # the device token
    settings_files: tuple[str, ...]     # the policy's and the harnesses' own files, relative
    own_paths: tuple[str, ...]          # the global policy file and private packs, as harness path rules
    excluded: tuple[str, ...]
    mcp_allow: tuple[str, ...]
    mcp_unlisted: str
    deny_tools: tuple[str, ...]
    protect: bool                       # the pack's lists apply (a policy that is off asks for nothing)
    notes: list


def _own_paths() -> tuple[str, ...]:
    """The global wiki's policy file and private pack folder as path rules for a harness, with ``~/`` when it is
    under the home folder. A sandbox is usually let write to the global wiki, so an agent could reach them."""
    root = os.path.abspath(os.path.expanduser(str(config.global_root())))
    home = os.path.abspath(os.path.expanduser("~"))
    under = root == home or root.startswith(home + os.sep)
    base = "~/" + os.path.relpath(root, home) if under else "/" + root
    return (f"{base}/shapa.toml", f"{base}/policy/**")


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
        roots=policy.get("sandbox.allow_write"), root=policy.root or os.getcwd(), deny_read=policy.get("sandbox.deny_read"),
        secret_globs=secret, credential_homes=creds, token_homes=token, settings_files=files, own_paths=_own_paths(),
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


def _resolved_roots(p: "Plan") -> list[str]:
    """The policy's write roots as absolute folders (the loader has refused links and escapes): a harness and the
    check then see the same folder whatever its own idea of "relative" is."""
    return [os.path.realpath(os.path.join(p.root, r)) for r in p.roots if r != "."]


def _hooks(settings: dict, groups: list[dict], event: str = "PreToolUse") -> None:
    """Replace every hook of ours in ``hooks.<event>`` by *groups* (none: remove ours)."""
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
                if not (isinstance(h, dict) and str(h.get("command", "")).startswith(HOOK_PREFIX))]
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

    permissions: dict = {}
    deny: list[str] = []
    if p.protect:
        deny += [_read_rule(g) for g in p.secret_globs]
        for home in (*p.credential_homes, *p.token_homes):
            deny += [f"Read({home})", f"Read({home.rstrip('/')}/**)"] if home in p.credential_homes else [f"Read({home})"]
        for name in p.settings_files:
            deny += _edit_rules(name)
        deny += [f"Edit({rule})" for rule in p.own_paths]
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
        extra = _resolved_roots(p)
        if extra:
            _add(_list(fs, "allowWrite", "sandbox.filesystem"), extra)
        if "." not in p.roots:
            notes.append("sandbox.allow_write narrower than the workspace is added as write allows only: the "
                         "sandbox cannot take away the workspace, the guard holds the narrowing")
        protected = (*p.token_homes, *p.credential_homes)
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


def write_text(path, text: str) -> bool:
    """Write *text* to *path*: a first write over an existing file is kept as ``<file>.shapa-bak`` (once), the
    new text goes through a temp file in the same folder, and a symlink is never written through. Returns
    whether the file changed."""
    path = Path(path)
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
    p.notes.append("secret files and credential folders cannot be denied in settings.json: Gemini's policy "
                   "engine files (~/.gemini/policies/*.toml) are not compiled yet")
    return settings, p.notes


_SHIM = '''// Generated by `shapa policy compile opencode`. Do not edit: compile again.
// Asks `shapa hook pretool --harness opencode` before every tool call and blocks unless it allows.
import { spawnSync } from "node:child_process";

const COMMAND = "shapa";
const ARGS = ["hook", "pretool", "--harness", "opencode"];
const LIMIT_MS = 30000;
const REASON_MAX = 1000;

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
    const call = JSON.stringify({ tool: input.tool, args: output.args ?? {}, cwd: directory, session: input.sessionID });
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
    p.notes.append("put the file in .opencode/plugin/ (the project) or ~/.config/opencode/plugin/; OpenCode does "
                   "not document what a plugin crash does to the call: the plugin blocks on every failure it can see")
    p.notes.append("OpenCode has no sandbox: sandbox.* of the policy is not compiled for it")
    return _SHIM, p.notes


COMPILERS = {"claude": claude, "codex": codex, "gemini": gemini, "opencode": opencode}
TEXT_HARNESSES = ("opencode",)
