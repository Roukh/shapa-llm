"""Is this process under an agent harness, or not an operator's terminal at all?

One helper for every operator-only command (``shapa policy set``, ``policy compile --out``, and F41's
``shapa env scrub``): a check that reads only this process's environment and terminal is beaten by ``env -u
CLAUDECODE`` and by ``script -qec`` (which hands the process a pseudo-terminal of its own), so the processes above
this one are read from ``/proc`` as well: a harness among the ancestors by program name or by a variable in its
environment (which this process cannot have unset), the session leader's environment, a pseudo-terminal wrapper
anywhere above, and no login, remote shell or terminal emulator above at all (what ``setsid -f`` leaves).
Whatever cannot be shown to be an operator's terminal is refused. With no ``/proc`` (not Linux) it has nothing
to say and the terminal checks decide.

Still a second line: an agent that is itself run from a real terminal emulator's process tree, or that can
write the files, is stopped by the harness rules (the sandbox's write denies and the guard), not here.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: Variables the agent harnesses set in the shell a tool call runs in. Best effort: an agent can unset one, which
#: is why the ancestors are read as well.
AGENT_ENV_VARS = (
    "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SSE_PORT", "CLAUDE_PID",
    "AI_AGENT", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_THREAD_ID", "OPENCODE", "GEMINI_CLI",
    "CURSOR_AGENT",
)
#: The names an agent harness runs under.
AGENT_PROCESS_NAMES = ("claude", "codex", "opencode", "gemini", "cursor-agent", "aider", "goose")
#: Programs that give a process a pseudo-terminal it did not have: a process under one of them passes the terminal
#: checks whoever started it.
PTY_WRAPPERS = ("script", "expect", "unbuffer", "socat", "faketty", "ptyrun", "pty", "empty", "reptyr", "tmate")
#: What an operator's terminal sits under: a login, a remote shell, a multiplexer or a terminal emulator.
INTERACTIVE_ANCESTOR = re.compile(
    r"sshd|login|getty|mosh|tmux|screen|zellij|term|konsole|alacritty|kitty|wezterm|foot|rxvt|ghostty|tilix|"
    r"tabby|hyper|iterm|guake|yakuake|sakura|lxterminal|^st$|conhost|wsl|windowsterminal", re.I)
MAX_ANCESTORS = 64


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _stat_field(proc_root: Path, pid: int, index: int) -> int | None:
    try:
        stat = (proc_root / str(pid) / "stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[index])
    except (OSError, ValueError, IndexError):
        return None


def _harness_variable(proc_root: Path, pid: int) -> str | None:
    try:
        entries = (proc_root / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        return None
    names = {entry.split(b"=", 1)[0].decode("utf-8", "replace") for entry in entries if b"=" in entry}
    return next((name for name in AGENT_ENV_VARS if name in names), None)


def ancestor_agent(proc_root: Path = Path("/proc"), pid: int | None = None) -> str | None:
    """Why the processes above *pid* (default: this one) look like an agent session, or are not an operator's
    terminal, else ``None``."""
    pid = os.getpid() if pid is None else pid
    if not (proc_root / str(pid)).is_dir():
        return None
    seen, ancestors = {pid}, []
    parent = _stat_field(proc_root, pid, 1)
    for _ in range(MAX_ANCESTORS):
        if parent is None or parent <= 1 or parent in seen:
            break
        seen.add(parent)
        ancestors.append(parent)
        parent = _stat_field(proc_root, parent, 1)
    leader = _stat_field(proc_root, pid, 3)
    for candidate in [*ancestors, *([leader] if leader and leader > 1 and leader not in seen else [])]:
        comm = (_read(proc_root / str(candidate) / "comm") or "").lower()
        if comm in AGENT_PROCESS_NAMES:
            return f"an ancestor process is {comm}"
        found = _harness_variable(proc_root, candidate)
        if found:
            return f"an ancestor or the session leader has {found} set"
    names = [(_read(proc_root / str(a) / "comm") or "") for a in ancestors]
    for name in names:
        if name.lower() in PTY_WRAPPERS:
            return f"an ancestor process is {name}, which gives a process a terminal of its own"
    if not any(INTERACTIVE_ANCESTOR.search(name) for name in names):
        return ("no login, remote shell or terminal emulator was found above this process, so it cannot be shown "
                "to be an operator's terminal")
    return None
