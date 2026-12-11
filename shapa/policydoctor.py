"""What ``shapa doctor`` says about the policy and the harness settings on this machine.

Two kinds of finding, each one a doctor problem (exit 1):

* Settings that do not match the policy, said only when the operator has opted in (a policy file exists, or a
  shapa pre-tool hook is wired): the sandbox the policy asks for is not on in Claude Code's settings, or is not
  required (``failIfUnavailable``), so it can be off without a word; deny rules the policy compiles to are missing;
  the policy failed closed or cannot be compiled.
* Faults of a shapa hook, whatever the policy: a command that does not resolve, one that points into a git worktree
  (it goes when the worktree does), the same hook wired twice (the double wiring a project and a user file make) or
  two different shapa pre-tool commands on one event, a hook that runs ``maintain --prune`` (the operator's alone),
  and a settings file that is not JSON (the harness then ignores all of it).

Read only. The fix is always the same line: ``shapa policy compile HARNESS --out FILE`` (the operator's).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from collections import Counter
from pathlib import Path

from shapa import policy as policymod
from shapa import policycompile, status

WORKTREE = re.compile(r"/\.?worktrees?/")


MAX_SETTINGS = 1024 * 1024


def _load(path: Path) -> tuple[dict | None, str | None]:
    """A settings file as a dict. A symlink is followed (dotfile managers use them); a FIFO or a device is not
    read (it would block) and neither is a file over 1 MB."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"{path} cannot be read ({type(exc).__name__})"
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None, f"{path} is not a regular file, so it is not read: the harness may block on it"
            data = fh.read(MAX_SETTINGS + 1)
        if len(data) > MAX_SETTINGS:
            return None, f"{path} is larger than {MAX_SETTINGS // 1024} KB and is not read"
        value = json.loads(data.decode("utf-8"))
    except (OSError, ValueError):
        value = None
    if not isinstance(value, dict):
        return None, f"{path} is not valid JSON (an object), so the harness ignores all of it: fix or restore it"
    return value, None


def _commands(settings: dict) -> list[tuple[str, str]]:
    """``(event, command)`` of every hook in *settings* that names shapa."""
    out = []
    hooks = settings.get("hooks")
    for event, groups in (hooks.items() if isinstance(hooks, dict) else ()):
        for group in groups if isinstance(groups, list) else ():
            for hook in (group.get("hooks") or []) if isinstance(group, dict) else ():
                cmd = hook.get("command") if isinstance(hook, dict) else None
                if isinstance(cmd, str) and "shapa" in cmd:
                    out.append((event, cmd))
    return out


def _files(start) -> dict[str, list[Path]]:
    here = Path(start).resolve() if start else Path.cwd()
    home = Path.home()
    codex = Path(os.environ.get("CODEX_HOME") or (home / ".codex"))
    return {
        "claude": status._claude_settings_paths(start),
        "codex": [codex / "hooks.json", here / ".codex" / "hooks.json"],
        "gemini": [home / ".gemini" / "settings.json", here / ".gemini" / "settings.json"],
    }


def _hook_faults(harness: str, loaded: list[tuple[Path, dict]]) -> list[str]:
    found: list[str] = []
    seen: Counter = Counter()
    pretool: dict[str, set] = {}
    for path, settings in loaded:
        for event, cmd in _commands(settings):
            seen[(event, cmd)] += 1
            if event in ("PreToolUse", "BeforeTool") and "hook pretool" in cmd:
                pretool.setdefault(event, set()).add(cmd)
            if harness != "claude" and status.is_prune_command(cmd):  # Claude's is status.harness_report's
                found.append(f"{harness} {path}: a hook runs `maintain --prune` ({cmd!r}); pruning is the operator's alone")
            if not status._resolves(cmd):
                found.append(f"{harness} {path}: the {event} hook command does not resolve ({cmd!r}); "
                             "re-run `shapa policy compile`")
            elif WORKTREE.search(cmd) or _which_in_worktree(cmd):
                found.append(f"{harness} {path}: the {event} hook command points into a git worktree ({cmd!r}); "
                             "it stops working when the worktree is removed")
    found += [f"{harness}: the {event} hook {cmd!r} is wired more than once; keep one"
              for (event, cmd), n in sorted(seen.items()) if n > 1]
    found += [f"{harness}: two shapa pretool commands on {event} ({', '.join(sorted(cmds))}); keep one"
              for event, cmds in sorted(pretool.items()) if len(cmds) > 1]
    return found


def _which_in_worktree(cmd: str) -> bool:
    first = cmd.split()[0] if cmd.split() else ""
    path = shutil.which(first) if first and "/" not in first else None
    return bool(path and WORKTREE.search(path))


def _union(loaded, *path) -> list:
    out: list = []
    for _, settings in loaded:
        value = settings
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        out += value if isinstance(value, list) else []
    return out


def _claude_drift(p: policymod.Policy, loaded: list[tuple[Path, dict]]) -> list[str]:
    if p.failed_closed:
        return [f"the policy failed closed: {'; '.join(p.problems)[:400]}",
                *_allow_drift(p, loaded, "run `shapa policy compile claude --out FILE`")]
    try:
        wanted, _ = policycompile.claude(p)
    except policycompile.CompileError as exc:
        return [f"the policy cannot be compiled for Claude Code: {exc}"]
    found: list[str] = []
    fix = "run `shapa policy compile claude --out FILE`"
    want_sb = wanted.get("sandbox", {})
    if want_sb.get("enabled") and _effective(loaded, "sandbox", "enabled") is not True:
        found.append(f"the policy asks for a sandbox and Claude Code's sandbox is off ({fix}; a settings.local.json "
                     "outranks the user file)")
    if want_sb.get("failIfUnavailable") and _effective(loaded, "sandbox", "failIfUnavailable") is not True:
        found.append(f"the policy requires the sandbox but failIfUnavailable is not set, so commands run unsandboxed "
                     f"when it cannot start ({fix})")
    if want_sb.get("allowUnsandboxedCommands") is False and _effective(loaded, "sandbox", "allowUnsandboxedCommands") is not False:
        found.append(f"the policy requires the sandbox but allowUnsandboxedCommands is not false, so a command may "
                     f"ask to run outside it ({fix})")
    if _effective(loaded, "disableAllHooks") is True:
        found.append("disableAllHooks is true in Claude Code's settings: no shapa hook runs at all")
    if _effective(loaded, "permissions", "defaultMode") == "bypassPermissions":
        found.append("permissions.defaultMode is bypassPermissions: every tool call runs without asking")
    found += _allow_drift(p, loaded, fix)
    found += _hook_drift(wanted, loaded, fix)
    found += _excluded_drift(p, want_sb, loaded)
    have = set(_union(loaded, "permissions", "deny"))
    missing = [r for r in wanted.get("permissions", {}).get("deny", []) if r not in have]
    if missing:
        found.append(f"{len(missing)} deny rule(s) the policy asks for are missing from Claude Code's settings "
                     f"(e.g. {', '.join(missing[:3])}); {fix}")
    held = set(_union(loaded, "sandbox", "filesystem", "denyWrite"))
    unwritable = [r for r in want_sb.get("filesystem", {}).get("denyWrite", []) if r not in held]
    if unwritable:
        found.append(f"{len(unwritable)} sandbox denyWrite entr(ies) the policy asks for are missing "
                     f"(e.g. {', '.join(unwritable[:3])}): a shell could write the policy files; {fix}")
    return found


def _allow_problem(entry: str, protected: tuple[str, ...], root: str) -> str | None:
    """Why a sandbox write allow cannot be trusted today: a link anywhere on the way (the folder was real when
    it was compiled and may have been swapped since), or a path that reaches the device token or a credential
    folder, whoever wrote it. Read on every run: the harness binds what the path points to at that moment."""
    expanded = os.path.expanduser(entry)
    path = expanded if os.path.isabs(expanded) else os.path.join(root, expanded)
    if not any(c in path for c in policycompile.GLOB):
        current = os.sep
        for part in [x for x in path.split(os.sep) if x]:
            current = os.path.join(current, part)
            if os.path.islink(current):
                return f"{current} is a symbolic link, which the sandbox would follow"
    if policycompile._reaches(entry, protected, root):
        return "it reaches the device token or a credential folder"
    return None


def _allow_drift(p: policymod.Policy, loaded, fix: str) -> list[str]:
    try:
        plan = policycompile.plan(p, "claude")
    except policycompile.CompileError:
        return []
    protected = (*plan.token_homes, *plan.credential_homes)
    found = []
    for entry in dict.fromkeys(e for e in _union(loaded, "sandbox", "filesystem", "allowWrite") if isinstance(e, str)):
        why = _allow_problem(entry, protected, plan.root)
        if why:
            found.append(f"sandbox.filesystem.allowWrite {entry!r}: {why}; remove it, then {fix}")
    return found


def _effective(loaded, *path):
    """A scalar as Claude Code reads it: the last file that sets it wins (user, then project, then local)."""
    value, seen = None, False
    for _, settings in loaded:
        node = settings
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        if node is not None:
            value, seen = node, True
    return value if seen else None


def _shapa_pretool(loaded) -> list[dict]:
    found = []
    for _, settings in loaded:
        hooks = settings.get("hooks")
        for group in (hooks.get("PreToolUse") if isinstance(hooks, dict) else None) or []:
            for hook in (group.get("hooks") or []) if isinstance(group, dict) else ():
                if isinstance(hook, dict) and "hook pretool" in str(hook.get("command", "")):
                    found.append(hook)
    return found


def _hook_drift(wanted: dict, loaded, fix: str) -> list[str]:
    asked = [h for g in wanted.get("hooks", {}).get("PreToolUse", []) for h in g.get("hooks", [])]
    if not asked:
        return []
    have = _shapa_pretool(loaded)
    if not have:
        return [f"the policy asks for the guard and no shapa pre-tool hook is wired in Claude Code's settings ({fix})"]
    if any(h.get("onFailure") == "block" for h in asked) and not all(h.get("onFailure") == "block" for h in have):
        return [f"the policy says a failing hook blocks and a shapa pre-tool hook has no onFailure = block, so a "
                f"crash lets the call run ({fix})"]
    return []


#: Programs that, run outside the sandbox, are the sandbox's way out (a shell, an interpreter, a wildcard).
ESCAPE_WORDS = frozenset({"*", "bash", "sh", "zsh", "dash", "fish", "env", "sudo", "xargs", "python", "python3", "node",
                          "perl", "ruby", "npx", "docker"})


def _excluded_drift(p: policymod.Policy, want_sb: dict, loaded) -> list[str]:
    listed = set(want_sb.get("excludedCommands", []))
    have = [e for e in _union(loaded, "sandbox", "excludedCommands") if isinstance(e, str)]
    if p.get("sandbox.required"):
        extra = [e for e in have if e not in listed]
    else:
        extra = [e for e in have if e not in listed and e.split(" ")[0].rsplit("/", 1)[-1] in ESCAPE_WORDS]
    if not extra:
        return []
    return [f"sandbox.excludedCommands holds {', '.join(repr(e) for e in extra[:4])}, which the policy does not list: "
            "it runs outside the sandbox. Remove it from the settings (a compile keeps the operator's own entries "
            "unless the sandbox is required)"]


def _gh_state(loaded) -> dict:
    """Whether gh runs outside Claude Code's sandbox (an excluded command, as the operator's policy lists it), whether
    the sandbox is on, and whether a shapa pre-tool hook stands in front of every call either way."""
    excluded = [e for e in _union(loaded, "sandbox", "excludedCommands") if isinstance(e, str) and e.split()]
    return {"excluded": any(e.split()[0].rsplit("/", 1)[-1] == "gh" for e in excluded),
            "sandbox": _effective(loaded, "sandbox", "enabled") is True,
            "guard_hook": bool(_shapa_pretool(loaded))}


def report(start=None) -> dict:
    """``{"findings": [...], "gh": {...} | None}``; never raises."""
    findings: list[str] = []
    gh = None
    try:
        p = policymod.load(start)
        loaded_by: dict[str, list[tuple[Path, dict]]] = {}
        for harness, paths in _files(start).items():
            for path in paths:
                settings, error = _load(path)
                if error:
                    findings.append(error)
                elif settings is not None:
                    loaded_by.setdefault(harness, []).append((path, settings))
        for harness, loaded in loaded_by.items():
            findings += _hook_faults(harness, loaded)
        claude = loaded_by.get("claude", [])
        opted_in = p.configured or any("hook pretool" in c for _, s in claude for _, c in _commands(s))
        if claude:
            gh = _gh_state(claude)
            if gh["excluded"] and not gh["guard_hook"]:
                findings.append("gh runs outside the sandbox (it is an excluded command) and no guard hook is wired in "
                                "Claude Code's settings: nothing stands in front of it; run `shapa policy compile claude --out FILE`")
        if claude and opted_in:
            findings += _claude_drift(p, claude)
        elif p.failed_closed and opted_in:
            findings.append(f"the policy failed closed: {'; '.join(p.problems)[:400]}")
    except Exception as exc:  # the doctor must still answer
        findings.append(f"the policy audit failed ({type(exc).__name__})")
    return {"findings": findings, "gh": gh}
