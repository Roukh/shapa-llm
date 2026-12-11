"""One event for every harness: what a pre-tool payload says, in a shape the rules can read.

Each harness sends its own JSON before a tool runs (Claude Code and Codex ``PreToolUse``, Gemini
``BeforeTool``, OpenCode ``tool.execute.before`` through a shim that posts ``{"tool", "args", "cwd"}``).
:func:`normalize` turns any of them into an :class:`Event`; a payload that cannot be read with certainty
raises :class:`Malformed`, and the caller denies. Nothing here decides anything.

Kinds: ``shell`` (a command line), ``write`` (a file edit or a patch), ``read``, ``search``, ``web``,
``mcp`` and ``other``. A tool the tables do not list is ``other``: it is allowed unless a pack rule names
it, so a new harness tool does not break every session. A tool of a listed kind whose input lacks what that
kind needs (a shell call with no command, a write with no path) is *malformed*, never ``other``.
"""

from __future__ import annotations

import dataclasses
import os
import shlex
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from shapa import policy as policymod
from shapa.guard import scope

ALLOW, DENY, ASK = "allow", "deny", "ask"
KINDS = ("shell", "write", "read", "search", "web", "mcp", "other")
HARNESSES = ("claude", "codex", "gemini", "opencode")


class Malformed(ValueError):
    """The payload is not one this engine can read with certainty."""


@dataclass(frozen=True)
class Decision:
    verdict: str
    reason: str = ""
    rule: str = ""


@dataclass(frozen=True)
class Event:
    harness: str
    tool: str                    # the harness's own tool name, as sent
    kind: str                    # one of KINDS
    cwd: str
    roots: tuple[str, ...]       # directories a write may land in (resolved)
    command: str | None = None   # shell kind
    paths: tuple[str, ...] = ()  # write kind, as sent
    patch: str | None = None     # write kind: an apply_patch envelope
    session: str = ""
    protected: tuple[str, ...] = ()  # files no write may touch, resolved
    search: tuple | None = None  # search kind: (the directory it walks, the name patterns that narrow it)
    web: dict | None = None      # web and mcp kinds: the tool's input, as sent
    texts: tuple[str, ...] = ()  # write kind: the text it writes (a file's content, a replacement, an edit's parts)
    policy: object = field(default=None, compare=False, repr=False)  # the effective policy of the session
    agent: str = ""              # the subagent's id when the hook fires inside one (Claude Code's ``agent_id``), "" in the main session


# Tool name (lower case) -> kind, per harness. Lower case because OpenCode names tools in lower case and the
# others in their own case; a name differing only in case is the same tool to every table here.
SHELL_TOOLS = {
    "claude": {"bash"},
    "codex": {"bash", "shell", "shell_command", "exec_command", "local_shell"},
    "gemini": {"run_shell_command"},
    "opencode": {"bash"},
}
WRITE_TOOLS = {
    "claude": {"edit", "write", "multiedit", "notebookedit"},
    "codex": {"edit", "write", "apply_patch"},
    "gemini": {"write_file", "replace"},
    "opencode": {"edit", "write", "multiedit", "patch", "apply_patch"},
}
READ_TOOLS = {
    "claude": {"read"},
    "codex": {"read"},
    "gemini": {"read_file", "read_many_files", "list_directory"},
    "opencode": {"read", "list"},
}
SEARCH_TOOLS = {
    "claude": {"grep", "glob"},
    "codex": {"grep", "glob"},
    "gemini": {"glob", "search_file_content", "grep_search"},
    "opencode": {"grep", "glob"},
}
WEB_TOOLS = {
    "claude": {"webfetch", "websearch"},
    "codex": {"web_search"},
    "gemini": {"web_fetch", "google_web_search"},
    "opencode": {"webfetch", "websearch"},
}
MCP_PREFIX = {"claude": "mcp__", "codex": "mcp__", "gemini": "mcp_", "opencode": "mcp_"}
PATH_KEYS = ("file_path", "notebook_path", "filePath", "path")
#: Command tools whose language this check does not read.
NON_POSIX_SHELLS = {"powershell", "pwsh", "cmd", "cmd.exe"}
#: Tools that type into a process already running: their input is never shown to a PreToolUse hook.
STDIN_TOOLS = {"write_stdin", "send_input", "send_stdin", "write_to_process", "write_to_terminal", "terminal_input"}
PATCH_KEYS = ("patch", "patchText", "input")
PATCH_START = "*** Begin Patch"
# What a read or search call names: paths and directories, and glob patterns. A search tool's `pattern` is a
# regular expression (Grep) except for the glob tools, where it is a path pattern.
READ_PATH_KEYS = ("file_path", "filePath", "path", "dir_path", "notebook_path", "paths")
READ_GLOB_KEYS = ("glob", "include")
GLOB_TOOLS = {"glob"}


def canonical_tool(name: str) -> str:
    """The tool name as a table reads it: compatibility-folded, with spaces, control and zero-width characters dropped,
    so ``Write `` or ``Bash`` plus an invisible character is the tool it imitates and not an unknown one."""
    folded = unicodedata.normalize("NFKC", name)
    return "".join(ch for ch in folded if not ch.isspace() and unicodedata.category(ch) not in ("Cc", "Cf", "Zs"))


def _kind(harness: str, name: str) -> str:
    lower = name.lower()
    if lower.startswith(MCP_PREFIX[harness]):
        return "mcp"
    for kind, table in (("shell", SHELL_TOOLS), ("write", WRITE_TOOLS), ("read", READ_TOOLS),
                        ("search", SEARCH_TOOLS), ("web", WEB_TOOLS)):
        if lower in table[harness]:
            return kind
    return "other"


def _text(value, what: str) -> str:
    if not isinstance(value, str):
        raise Malformed(f"{what} is not text")
    return value


def _names(data: dict, keys) -> tuple[str, ...]:
    """The text values (or lists of them) the call holds under ``keys``. A value of any other type is not
    skipped: what it names could not be checked."""
    found = []
    for key in keys:
        value = data.get(key)
        if value is None:
            continue
        for item in value if isinstance(value, list) else [value]:
            found.append(_text(item, key))
    return tuple(found)


def _command(data: dict) -> str:
    for key in ("command", "cmd"):
        if key in data:
            raw = data[key]
            if isinstance(raw, (list, tuple)):
                if not all(isinstance(item, str) for item in raw):
                    raise Malformed("command list holds a non-text item")
                return shlex.join(raw)
            return _text(raw, "command")
    raise Malformed("shell call without a command")


WORKDIR_KEYS = ("directory", "workdir", "working_directory", "workingDirectory", "cwd")


def _workdir(data: dict, cwd: str) -> str:
    """Where a shell call runs when the tool names a directory of its own (Gemini ``directory``, Codex and
    OpenCode ``workdir``): relative names in the command then resolve there, not in the session cwd."""
    for key in WORKDIR_KEYS:
        value = data.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value:
            raise Malformed(f"{key} is not a directory name")
        value = os.path.expanduser(value)
        return value if os.path.isabs(value) else str(Path(cwd) / value)
    return cwd


PATHISH_KEYS = ("path", "file", "dir", "uri", "url", "source", "destination", "target", "folder", "root", "location")
MAX_MCP_PATHS = 200


#: Keys that hold text a tool writes or searches, not a file name: a string under one of them is not read as a path (a
#: patch or a diff inside one is still read for the files it names).
CONTENT_KEYS = frozenset({"content", "text", "new_string", "old_string", "new_str", "old_str", "file_text", "new_source", "body",
                          "message", "description", "title", "prompt", "query", "code", "script", "command", "cmd", "comment",
                          "summary", "note", "notes", "pattern", "regex", "instructions", "value", "values"})


def _mcp_paths(data, key: str = "", depth: int = 0, found=None) -> tuple:
    """The file names an MCP call may carry: every one-line string, at any depth under any key, that looks like a path
    (holds a slash, or starts with a dot or a tilde, and has no blank in it), and every string under a key that names one
    (path, file, dir, uri, source, destination, target ...). A ``file:`` URI is read as its path. Strings under the keys that
    hold content are left out. The tool's name decides whether these are read or written."""
    found = [] if found is None else found
    if depth > 6 or len(found) >= MAX_MCP_PATHS:
        return tuple(found)
    if isinstance(data, dict):
        for name, value in data.items():
            _mcp_paths(value, str(name).lower(), depth + 1, found)
    elif isinstance(data, list):
        for item in data[:MAX_MCP_PATHS]:
            _mcp_paths(item, key, depth + 1, found)
    elif isinstance(data, str) and data and "\n" not in data and key not in CONTENT_KEYS:
        named = any(piece in key for piece in PATHISH_KEYS)
        shaped = ("/" in data or data.startswith((".", "~"))) and not any(ch.isspace() for ch in data)
        if named or shaped:
            if data.lower().startswith("file:"):
                data = unquote(urlparse(data).path) or data
            found.append(data[:4096])
    return tuple(found)


def _search_dir(data: dict, cwd: str) -> str:
    """The directory a search or glob call walks: its ``path`` or ``dir_path``, else where it runs."""
    for key in ("path", "dir_path", "directory"):
        value = data.get(key)
        if value is None:
            continue
        value = os.path.expanduser(_text(value, key))
        return value if os.path.isabs(value) else str(Path(cwd) / value)
    return cwd


def default_roots(cwd: str) -> tuple[str, ...]:
    """The directory the session was launched in. Claude Code pins ``CLAUDE_PROJECT_DIR`` to it, so a later
    ``cd`` cannot move the boundary; ``SHAPA_PROJECT_DIR`` is the same pin for a harness that sets nothing of
    its own (the installer writes it into the hook command). Without either the boundary is the cwd of the
    call, which a harness that keeps the shell's directory between calls lets a ``cd`` move."""
    launched = os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("SHAPA_PROJECT_DIR")
    base = Path(cwd)
    root = Path(os.path.expanduser(launched)) if launched else base
    root = root if root.is_absolute() else base / root
    return (str(root.resolve()),)


TEXT_KEYS = ("content", "new_string", "old_string", "new_source", "source", "file_text", "new_str", "old_str", "text")


def _written_texts(data: dict) -> tuple[str, ...]:
    found = [data[key] for key in TEXT_KEYS if isinstance(data.get(key), str)]
    for edit in data.get("edits") or ():
        if isinstance(edit, dict):
            found += [edit[key] for key in ("new_string", "old_string") if isinstance(edit.get(key), str)]
    return tuple(found)


def normalize(harness: str, payload) -> Event:
    """The event a payload describes, with the roots a write may land in and the files no write may touch."""
    event = _normalize(harness, payload)
    effective = policymod.load(event.roots[0])
    agent = payload.get("agent_id") if isinstance(payload, dict) else None
    return dataclasses.replace(event, roots=scope.write_roots(event.roots, effective),
                               protected=scope.protected_paths(), policy=effective,
                               agent=agent[:80] if isinstance(agent, str) else "")


def _normalize(harness: str, payload) -> Event:
    if harness not in HARNESSES:
        raise Malformed(f"unknown harness {harness!r}")
    if not isinstance(payload, dict):
        raise Malformed("payload is not an object")
    name = payload.get("tool_name", payload.get("tool"))
    if not isinstance(name, str) or not name:
        raise Malformed("payload names no tool")
    cwd = payload.get("cwd")
    if cwd is None:
        cwd = os.getcwd()
    elif not isinstance(cwd, str) or not cwd:
        raise Malformed("cwd is not text")
    session = payload.get("session_id", "")
    session = session if isinstance(session, str) else ""
    name = canonical_tool(name) or name
    if name.lower() in NON_POSIX_SHELLS:
        raise Malformed(f"{name} is not a POSIX shell, so its commands cannot be read here; use the shell tool")
    if name.lower() in STDIN_TOOLS:
        raise Malformed(f"{name} feeds input to a running process, and what is typed into it never reaches the guard")
    kind = _kind(harness, name)
    data = payload.get("tool_input", payload.get("args", payload.get("input")))
    if kind in ("other", "mcp") and isinstance(data, dict) and isinstance(data.get("command", data.get("cmd")), (str, list)):
        kind = "shell"  # a tool this table does not know that is handed a command line is read as a shell
    if kind in ("other", "mcp"):
        found = _mcp_paths(data) if isinstance(data, dict) else ()
        return Event(harness, name, kind, cwd, default_roots(cwd), paths=found, session=session,
                     web=data if isinstance(data, dict) else None,
                     texts=_written_texts(data) if isinstance(data, dict) else ())
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise Malformed("tool input is not an object")
    if kind == "shell":
        if data.get("tty") or data.get("interactive"):
            raise Malformed("a command with a terminal (tty) is an interactive session: what is typed into it later never "
                            "reaches the guard; run the command without one")
        command = _command(data)
        roots = default_roots(cwd)
        if command.startswith(PATCH_START):  # a patch handed to a shell tool is a write
            return Event(harness, name, "write", _workdir(data, cwd), roots, patch=command, session=session)
        return Event(harness, name, "shell", _workdir(data, cwd), roots, command=command, session=session)
    if kind == "write":
        paths = tuple(_text(data[key], key) for key in PATH_KEYS if key in data)
        patch = next((_text(data[key], key) for key in PATCH_KEYS + ("command",)
                      if key in data and isinstance(data[key], str) and data[key].lstrip().startswith(PATCH_START)), None)
        if not any(paths) and patch is None:
            raise Malformed("write call without a path")
        if not all(paths):
            raise Malformed("write call with an empty path")
        return Event(harness, name, "write", cwd, default_roots(cwd), paths=paths, patch=patch, session=session,
                     texts=_written_texts(data))
    glob_tool = name.lower() in GLOB_TOOLS
    keys = READ_PATH_KEYS + READ_GLOB_KEYS + (("pattern",) if glob_tool else ())
    search = None
    if kind == "search":
        search = (_search_dir(data, cwd), _names(data, READ_GLOB_KEYS + (("pattern",) if glob_tool else ())))
    elif kind == "read" and name.lower() == "read_many_files":
        # reads every file its paths and include globs reach, a directory path meaning everything below it
        chosen = []
        for entry in _names(data, ("paths",)):
            full = os.path.expanduser(entry)
            full = full if os.path.isabs(full) else os.path.join(cwd, full)
            chosen.append(entry.rstrip("/") + "/**" if os.path.isdir(full) else entry)
        search = (cwd, tuple(chosen) + tuple(_names(data, ("include",))))
    return Event(harness, name, kind, cwd, default_roots(cwd), paths=_names(data, keys) if kind in ("read", "search") else (),
                 session=session, search=search, web=data if kind == "web" else None)
