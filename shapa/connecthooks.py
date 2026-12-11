"""Which hook commands in a harness's settings are shapa's, and how to replace them without touching the rest.

``shapa connect`` owns every hook command that runs one of shapa's own hook subcommands (``shapa bootstrap``,
``shapa capture``, ``shapa hook pretool`` ...), in any spelling an earlier installer used: bare, an absolute path,
``python3 -m shapa``, an environment prefix, or wrapped in ``command -v shapa ... || true``. On every run each of
them is removed wherever it stands (so a doubled, stale or retargeted entry cannot survive) and the current table is
written once. A command that mixes a shapa call with a program that is not shapa's is the operator's or a third
party's and is kept, unless it matches a legacy marker the operator listed (``legacy_hooks`` in
``$SHAPA_HOME/connect.toml``) or runs ``shapa maintain --prune``, which no hook may. A script of the earlier runtime
(LEGACY_SCRIPTS below) goes only when the shapa hook that replaces it is written in the same run and the shapa the
hooks start has it; else it stays and the run says so. A hook of another kind (``http``, ``prompt``) is never touched.

Nothing here reads or writes a file: the functions take and return parsed settings.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import PurePath

from shapa import status

SPLIT = re.compile(r"&&|\|\||[;|&\n]")
#: A redirection that holds an ``&`` (``2>&1``, ``&>file``): not a command separator.
REDIRECT = re.compile(r"[0-9]*[<>]&[0-9-]*|&>>?")
#: A command or process substitution. The one shapa itself writes, ``in=$(cat)``, reads the hook payload and is no program.
SUBSTITUTION = re.compile(r"\$\(|`|<\(|>\(")
#: Programs that only carry data or glue between the commands of a chain; they are neither shapa's nor foreign.
#: ``command`` is here only as the query ``command -v``: ``command X`` and ``exec X`` run X (see ``_program``).
GLUE = frozenset({"printf", "cat", "true", "false", ":", "exit", "echo", "test", "[", "command", "read", "set"})
MAX_COMMAND = 4096


def _segments(command: str) -> list[str]:
    return SPLIT.split(REDIRECT.sub(" ", command[:MAX_COMMAND]))


def _substitutes(command: str) -> bool:
    """Whether *command* runs something inside a substitution, which no reading of its words sees."""
    return bool(SUBSTITUTION.search(command[:MAX_COMMAND].replace("$(cat)", "")))


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, comments=False, posix=True)
    except ValueError:
        return segment.split()


def _program(tokens: list[str]) -> tuple[str, list[str]] | None:
    """(the program, its arguments) of one simple command: leading ``VAR=value`` words and the wrappers that run the next
    word (``env``, ``exec``, ``command``, ``nohup``) are skipped. Any other wrapper (``nice``, ``timeout``, ``sh -c``)
    is itself the program, so what it runs is never taken for shapa's."""
    i = 0
    while i < len(tokens) and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", tokens[i]):
        i += 1
    while i < len(tokens) and tokens[i] in ("env", "exec", "command", "nohup") and not (
            tokens[i] == "command" and tokens[i + 1:i + 2] in (["-v"], ["-V"])):
        i += 1
        while i < len(tokens) and (tokens[i].startswith("-") or re.match(r"[A-Za-z_][A-Za-z0-9_]*=", tokens[i])):
            i += 1
    return (tokens[i], tokens[i + 1:]) if i < len(tokens) else None


#: Programs that count as shapa besides one named ``shapa``: the command a run writes into hooks and the one an earlier
#: run wrote (``--shapa /opt/tool/renamed``), so a changed command replaces the old entries instead of piling up.
EXTRA_PROGRAMS: set[str] = set()


def trust(*invocations) -> None:
    for inv in invocations:
        if isinstance(inv, str) and inv.strip():
            words = _tokens(inv.strip())
            if len(words) == 1:  # ``python -m shapa`` is recognised by its own rule
                EXTRA_PROGRAMS.add(words[0])


def _is_shapa(prog: str, args: list[str]) -> tuple[bool, list[str]]:
    name = PurePath(prog).name
    if name == "shapa" or prog in EXTRA_PROGRAMS:
        return True, args
    if re.fullmatch(r"python[0-9.]*", name) and args[:2] == ["-m", "shapa"]:
        return True, args[2:]
    return False, args


def _subcommand(args: list[str]) -> tuple[str, list[str]]:
    rest = [a for a in args]
    while rest and rest[0] in ("-P", "-I", "-B", "-E", "-s", "-S"):
        rest = rest[1:]
    return (rest[0], rest[1:]) if rest else ("", [])


#: (subcommand, a test on its arguments) of every hook command shapa writes. Anything else of shapa's (``shapa init``,
#: ``shapa serial set``) is not a hook and not ours to remove.
OWNED = (
    ("bootstrap", lambda a: True),
    ("fetch", lambda a: True),
    ("capture", lambda a: True),
    ("correction", lambda a: True),
    ("serial", lambda a: "--hook" in a),
    ("reload", lambda a: "--hook" in a),
    ("scope", lambda a: "--hook" in a),
    ("commit", lambda a: "--hook" in a),
    ("ledger", lambda a: a[:1] in (["hook-start"], ["hook-posttool"])),
    ("remote", lambda a: a[:1] == ["sync"] and "--hook" in a),
    ("hook", lambda a: a[:1] in (["pretool"], ["posttool"], ["stop"], ["subagent-start"], ["subagent-stop"], ["subagent-notice"],
                                 ["subagent-load"], ["subagent-end"], ["orchestrator-load"])),
    ("lifecycle", lambda a: a[:1] in (["prune"], ["reap"], ["sweep"], ["worktree-create"])),
)


def _owned(sub: str, args: list[str]) -> bool:
    return any(sub == name and test(args) for name, test in OWNED)


@dataclass
class Parsed:
    owned: int = 0        # shapa hook calls in the command
    foreign: int = 0      # programs that are not shapa's and not glue
    shapa_other: int = 0  # shapa calls that are not hooks (``shapa init``)
    prune: bool = False


def parse(command: str) -> Parsed:
    out = Parsed()
    if len(command) > MAX_COMMAND or _substitutes(command):  # a program past the cut or inside $(...) is not read, not ours
        out.foreign += 1
    for segment in _segments(command):
        tokens = _tokens(segment.strip())
        if not tokens:
            continue
        got = _program(tokens)
        if got is None:
            continue  # a bare assignment: in=$(cat)
        prog, args = got
        mine, rest = _is_shapa(prog, args)
        if mine:
            sub, subargs = _subcommand(rest)
            if sub == "maintain" and status.is_prune_command(segment):
                out.prune = True
            elif _owned(sub, subargs):
                out.owned += 1
            else:
                out.shapa_other += 1
        elif PurePath(prog).name in GLUE:
            continue
        else:
            out.foreign += 1
    return out


def programs(command: str) -> list[str]:
    """The program of each shapa hook call in *command* (a path, ``shapa``, ``python3``), for a check that they resolve.
    Read with shlex, so a path with a space in it stays one word."""
    out = []
    for segment in _segments(command):
        got = _program(_tokens(segment.strip()))
        if got is None:
            continue
        mine, rest = _is_shapa(*got)
        if mine and _owned(*_subcommand(rest)):
            out.append(got[0])
    return out


def is_prune(command: str) -> bool:
    return parse(command).prune or status.is_prune_command(command)


def is_managed(command: str) -> bool:
    """A command made only of shapa hook calls and shell glue: replaced on every run."""
    p = parse(command)
    return p.owned > 0 and p.foreign == 0 and p.shapa_other == 0


#: The hook scripts of the earlier, separate runtime (``<checkout>/scripts/runtime/NAME``), each with what shapa must
#: provide for it to be replaced: ``hook stop``, ``hook subagent-stop`` and ``hook subagent-start`` (the skill gate,
#: the audit queue, the learn directive and the reply check) and ``capture`` (the transcript). A script is removed only
#: when every replacement it needs is among the hooks the same run writes (:func:`provided`): with both wired every
#: agent would be blocked twice, and with the script removed and nothing in its place the gate is simply gone. Every
#: other script of that folder is a third party's here and stays.
LEGACY_SCRIPTS = {
    "build_rule.py": ("hook subagent-start", "hook subagent-stop"),
    "audit_queue.py": ("hook subagent-stop",),
    "learn.py": ("hook stop",),
    "learn_apply.py": ("hook stop",),
    "agent_transcript.py": ("capture",),
}


def provided(commands) -> frozenset[str]:
    """The shapa hook calls in *commands*, by the name :data:`LEGACY_SCRIPTS` uses (``capture``, ``hook stop``...)."""
    out = set()
    for command in commands:
        for segment in _segments(command):
            got = _program(_tokens(segment.strip()))
            mine, rest = _is_shapa(*got) if got else (False, [])
            if mine:
                sub, args = _subcommand(rest)
                out.add(f"{sub} {args[0]}" if sub == "hook" and args else sub)
    return frozenset(out)


def is_legacy_script(command: str) -> bool:
    return legacy_needs(command) is not None


def legacy_needs(command: str) -> frozenset[str] | None:
    """What shapa must provide for *command* to be replaced, or ``None`` when it is not a legacy script command: it
    runs only legacy runtime scripts (``python3 /x/scripts/runtime/learn.py 5``) and shell glue. A script is read by
    its path (a folder ``scripts/runtime``), so an unrelated ``learn.py`` is not one."""
    if len(command) > MAX_COMMAND or _substitutes(command):
        return None
    needs: set[str] = set()
    for segment in _segments(command):
        tokens = _tokens(segment.strip())
        if not tokens:
            continue
        got = _program(tokens)
        if got is None:
            continue
        prog, args = got
        if PurePath(prog).name in GLUE:
            continue
        script = next((a for a in args if not a.startswith("-")), "") if re.fullmatch(r"python[0-9.]*", PurePath(prog).name) else ""
        parts = PurePath(script).parts
        if len(parts) >= 3 and parts[-3:-1] == ("scripts", "runtime") and parts[-1] in LEGACY_SCRIPTS:
            needs.update(LEGACY_SCRIPTS[parts[-1]])
        else:
            return None
    return frozenset(needs) if needs else None


def is_legacy(command: str, markers) -> bool:
    return any(m and m in command for m in markers)


# --- the table of hooks ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Spec:
    event: str
    command: str            # one shell command; may chain several calls (see chain)
    matcher: str = ""
    timeout: int = 60
    extra: tuple = ()       # more keys of the hook entry, as (key, value) pairs
    name: str = ""          # what a report calls it


def chain(*calls: str) -> str:
    """One shell command that runs *calls* in order with the hook's stdin given to each: the harness runs the hooks
    of one event side by side, and the order of two (a sync, then the session start that reports it) holds only in
    one command."""
    if len(calls) == 1:
        return calls[0]
    parts = ["in=$(cat)"] + [f"printf '%s' \"$in\" | {c}" for c in calls]
    return "; ".join(parts)


@dataclass
class Change:
    removed_duplicates: int = 0
    removed_legacy: int = 0
    removed_prune: int = 0
    kept_legacy: int = 0
    kept_unmanaged: int = 0
    notes: list[str] = field(default_factory=list)

    def merge(self, other: "Change") -> None:
        for k in ("removed_duplicates", "removed_legacy", "removed_prune", "kept_legacy", "kept_unmanaged"):
            setattr(self, k, getattr(self, k) + getattr(other, k))
        self.notes += other.notes


class HooksError(ValueError):
    pass


def _walk(hooks: dict, drop) -> None:
    """Remove from *hooks* (``{event: [group...]}``) each command entry for which ``drop(event, command)`` is true. A
    group left with no hook goes; a group's own keys (its matcher) stay on what is left. Raises on a shape it cannot
    read; an entry that is not a command hook is never offered to *drop*."""
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            raise HooksError(f"hooks.{event} is not a list")
        kept = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
                raise HooksError(f"a hooks.{event} entry is not a hook group")
            original = group.get("hooks", [])
            rest = []
            for entry in original:
                command = entry.get("command") if isinstance(entry, dict) and entry.get("type", "command") == "command" else None
                if not isinstance(command, str) or not drop(event, command):
                    rest.append(entry)
            if len(rest) == len(original):
                kept.append(group)
            elif rest:
                kept.append({**group, "hooks": rest})
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]


def strip(hooks: dict, legacy_markers=()) -> Change:
    """Remove from *hooks* every managed, marked-legacy and prune command. The scripts of LEGACY_SCRIPTS are
    :func:`strip_scripts`'s: a wiring run only, never an uninstall, where they are not shapa's to take out."""
    change = Change()

    def drop(event: str, command: str) -> bool:
        if is_prune(command):
            change.removed_prune += 1
        elif is_legacy(command, legacy_markers):
            change.removed_legacy += 1
        elif is_managed(command):
            change.removed_duplicates += 1
        else:
            if parse(command).owned:
                change.kept_unmanaged += 1
                change.notes.append(f"kept a {event} hook that mixes shapa with another program: {command[:120]}")
            return False
        return True

    _walk(hooks, drop)
    return change


def strip_scripts(hooks: dict, replacements: frozenset) -> Change:
    """Remove the LEGACY_SCRIPTS commands whose replacements are all among *replacements* (:func:`provided` of the hooks
    this run writes), and keep, naming what is missing, one whose replacement is not."""
    change = Change()

    def drop(event: str, command: str) -> bool:
        needs = legacy_needs(command)
        if needs is None:
            return False
        missing = sorted(needs - replacements)
        if missing:
            change.kept_legacy += 1
            change.notes.append(f"kept a {event} hook of the earlier runtime: this shapa has no `shapa {missing[0]}` to replace it: "
                                f"{command[:100]}")
            return False
        change.removed_legacy += 1
        return True

    _walk(hooks, drop)
    return change


def add(hooks: dict, specs, *, with_matcher: bool = True) -> None:
    """Append *specs* to *hooks*: one group per (event, matcher), in table order, after whatever is already there."""
    groups: dict[tuple[str, str], dict] = {}
    for s in specs:
        entry = {"type": "command", "command": s.command, "timeout": s.timeout, **dict(s.extra)}
        key = (s.event, s.matcher)
        if key in groups:
            groups[key]["hooks"].append(entry)
            continue
        group = {"matcher": s.matcher, "hooks": [entry]} if (with_matcher or s.matcher) else {"hooks": [entry]}
        groups[key] = group
        hooks.setdefault(s.event, []).append(group)


def retarget(hooks: dict, invocation: str) -> None:
    """Replace a bare leading ``shapa`` in every managed command of *hooks* by *invocation* (a path, ``python3 -m
    shapa``) when the harness cannot find ``shapa`` on its PATH. ``shapa`` is the form the compilers write."""
    if invocation == "shapa":
        return
    pattern = re.compile(r"(^|[\s;|&(])shapa(?=\s|$)")
    for groups in hooks.values():
        for group in groups if isinstance(groups, list) else ():
            for entry in group.get("hooks", ()) if isinstance(group, dict) else ():
                cmd = entry.get("command") if isinstance(entry, dict) else None
                if isinstance(cmd, str) and is_managed(cmd):
                    entry["command"] = pattern.sub(lambda m: m.group(1) + invocation, cmd)


def managed_commands(hooks: dict) -> list[str]:
    out = []
    for groups in hooks.values():
        for group in groups if isinstance(groups, list) else ():
            for entry in group.get("hooks", ()) if isinstance(group, dict) else ():
                cmd = entry.get("command") if isinstance(entry, dict) else None
                if isinstance(cmd, str) and is_managed(cmd):
                    out.append(cmd)
    return out
