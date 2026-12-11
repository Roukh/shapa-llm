"""``shapa env scrub [--roots PATH...] [--targets PATH...] [--dry-run] [--include-active]``

OPERATOR-RUN ONLY. Reads the secret values out of every secret file under the roots (default: the
current repo) and redacts each of them, and their URL, JSON, base64, hex and reversed forms, from the
places a session leaves its text behind: Claude Code's ``projects`` and ``file-history`` under
``$CLAUDE_CONFIG_DIR`` (default ``~/.claude``), ``~/.codex/sessions`` and ``/tmp/claude-*``.
``--targets`` replaces those with the directories you name. It prints counts only, never a value,
not even on ``--dry-run``.

It refuses to run from an agent session: when a known agent harness variable is set, when a parent
process is a known harness or carries one of its variables (read from /proc, so wrapping the command
in ``script`` or ``env -u`` does not help), when there is no controlling terminal or stdin is not one, and (for a real run) unless the word ``scrub`` is typed
back on the terminal. An agent that scrubs its own transcript hides what it did, so this check is
the tool's own, beside whatever policy the harness enforces.

Files are rewritten as bytes (a binary file is never decoded), through a temporary file in the same
directory that keeps the mode and the times, and a file changed since it was read, a symlink and a file
over 256 MB are skipped. A file modified in the last 120 seconds is skipped unless ``--include-active``,
because a live session is still appending to its transcript. A value shorter than 6 characters is not
scrubbed (it would shred every transcript) and is counted.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
from pathlib import Path

from shapa import envredact, envsecrets

ACTIVE_WINDOW_SECONDS = 120
MIN_VALUE_LEN = 6
MAX_FILE_BYTES = 256 * 1024 * 1024
SKIP_DIRS = {".git", "node_modules", ".worktrees"}
CONFIRM_WORD = "scrub"

#: Variables the agent harnesses set in the shell a tool call runs in. The list is best effort: an
#: agent can unset a variable, which is why the terminal checks come as well.
AGENT_ENV_VARS = (
    "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SSE_PORT", "CLAUDE_PID",
    "AI_AGENT", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_THREAD_ID", "OPENCODE", "GEMINI_CLI",
    "CURSOR_AGENT",
)
#: The names an agent harness runs under. A process wrapped in ``script`` or ``env -u`` has lost the
#: variables above, but not the harness above it: the parent chain is read from /proc.
AGENT_PROCESS_NAMES = ("claude", "codex", "opencode", "gemini", "cursor-agent", "aider", "goose")
MAX_ANCESTORS = 64


def _read_parent(proc_root: Path, pid: int) -> int | None:
    try:
        stat = (proc_root / str(pid) / "stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


#: Programs that give a process a pseudo-terminal it did not have: a process under one of them can pass the
#: terminal checks whoever started it, so an operator cannot be told from an agent behind them.
PTY_WRAPPERS = ("script", "expect", "unbuffer", "socat", "faketty", "ptyrun", "pty", "empty", "reptyr", "tmate")
#: What an operator's terminal sits under: a login, a remote shell, a multiplexer or a terminal emulator.
INTERACTIVE_ANCESTOR = re.compile(
    r"sshd|login|getty|mosh|tmux|screen|zellij|term|konsole|alacritty|kitty|wezterm|foot|rxvt|ghostty|tilix|"
    r"tabby|hyper|iterm|guake|yakuake|sakura|lxterminal|^st$|conhost|wsl|windowsterminal", re.I)


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _harness_variable(proc_root: Path, pid: int) -> str | None:
    try:
        entries = (proc_root / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        return None
    names = {entry.split(b"=", 1)[0].decode("utf-8", "replace") for entry in entries if b"=" in entry}
    return next((name for name in AGENT_ENV_VARS if name in names), None)


def _session_leader(proc_root: Path, pid: int) -> int | None:
    try:
        stat = (proc_root / str(pid) / "stat").read_text()
        return int(stat.rsplit(")", 1)[1].split()[3])
    except (OSError, ValueError, IndexError):
        return None


def ancestor_agent(proc_root: Path = Path("/proc"), pid: int | None = None) -> str | None:
    """Why the processes above this one look like an agent session, or are not an operator's terminal, else
    None. Reads /proc as the user's own processes show it: a harness among the ancestors by program name or
    by a variable in its environment (which this process cannot have unset), the environment of the session
    leader, a pseudo-terminal wrapper (``script``, ``expect``, ...) anywhere above, and no login, remote
    shell or terminal emulator above at all, which is what ``setsid -f`` leaves. Whatever cannot be shown to
    be an operator's terminal is refused. With no /proc at all (not Linux) it has nothing to say and the
    terminal checks decide."""
    pid = os.getpid() if pid is None else pid
    if not (proc_root / str(pid)).is_dir():
        return None
    seen, ancestors = {pid}, []
    parent = _read_parent(proc_root, pid)
    for _ in range(MAX_ANCESTORS):
        if parent is None or parent <= 1 or parent in seen:
            break
        seen.add(parent)
        ancestors.append(parent)
        parent = _read_parent(proc_root, parent)
    leader = _session_leader(proc_root, pid)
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
        return "no login, remote shell or terminal emulator was found above this process, so it cannot be shown to be an operator's terminal"
    return None


def agent_refusal(environ, stdin_is_tty: bool, has_controlling_tty: bool, proc_root: Path = Path("/proc"),
                  pid: int | None = None) -> str | None:
    """Why this process must not scrub, or None when it looks like an operator at a terminal."""
    for name in AGENT_ENV_VARS:
        if environ.get(name):
            return f"{name} is set, so this looks like an agent session"
    found = ancestor_agent(proc_root, pid)
    if found:
        return f"{found}, so this looks like an agent session behind a pseudo-terminal"
    if not stdin_is_tty or not has_controlling_tty:
        return "there is no terminal to type at, so this looks like an agent session or a script"
    return None


def _has_controlling_tty() -> bool:
    try:
        os.close(os.open("/dev/tty", os.O_RDWR))
        return True
    except OSError:
        return False


def _stdin_is_tty() -> bool:
    try:
        return os.isatty(0)
    except OSError:
        return False


def confirm_on_terminal() -> bool:
    try:
        fd = os.open("/dev/tty", os.O_RDWR)
    except OSError:
        return False
    try:
        os.write(fd, f"This rewrites session transcripts in place. Type '{CONFIRM_WORD}' to continue: ".encode())
        answer = b""
        while not answer.endswith(b"\n") and len(answer) < 256:
            chunk = os.read(fd, 64)
            if not chunk:
                break
            answer += chunk
        return answer.strip().decode("utf-8", "replace") == CONFIRM_WORD
    except OSError:
        return False
    finally:
        os.close(fd)


def secret_files_under(root: Path, max_entries: int = 200000) -> list[Path]:
    found: list[Path] = []
    seen = 0
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            seen += 1
            if seen > max_entries:
                return found
            path = Path(current) / name
            if envsecrets.is_secret_name(name) and not path.is_symlink():
                found.append(path)
    return found


def collect_secret_values(roots) -> set[str]:
    values: set[str] = set()
    for root in roots:
        root_path = Path(root).expanduser()
        if not root_path.is_dir():
            continue
        for path in secret_files_under(root_path):
            values.update(v for v in envsecrets.parse_env_file(path).values() if v)
    return values


def default_targets(environ=None) -> list[Path]:
    environ = os.environ if environ is None else environ
    config_dir = Path(environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
    dirs = [config_dir / "projects", config_dir / "file-history", Path("~/.codex/sessions").expanduser()]
    tmp = Path("/tmp")
    if tmp.is_dir():
        dirs.extend(sorted(p for p in tmp.glob("claude-*") if p.is_dir() and not p.is_symlink()))
    return [d for d in dirs if d.is_dir()]


def candidate_files(directories):
    for directory in directories:
        for current, _, files in os.walk(directory):
            for name in files:
                yield Path(current) / name


def scrub_file(path: Path, forms: list[bytes], dry_run: bool) -> tuple[int, str]:
    """(replacements, why it was skipped or ''). Bytes in, bytes out."""
    try:
        before = path.lstat()
        if not path.is_file() or path.is_symlink():
            return 0, "not a regular file"
        if before.st_size > MAX_FILE_BYTES:
            return 0, "too large"
        data = path.read_bytes()
    except OSError:
        return 0, "unreadable"
    count = 0
    for form in forms:
        found = data.count(form)
        if found:
            count += found
            data = data.replace(form, envredact.REDACTED.encode())
    if not count:
        return 0, ""
    if dry_run:
        return count, ""
    try:
        now = path.lstat()
        if (now.st_mtime_ns, now.st_size) != (before.st_mtime_ns, before.st_size):
            return 0, "changed while reading"
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".scrubbing")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(tmp, before.st_mode & 0o7777)
            os.utime(tmp, ns=(before.st_atime_ns, before.st_mtime_ns))
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        return 0, "could not be written"
    return count, ""


def scrub(roots, targets, dry_run: bool, include_active: bool, now: float | None = None) -> dict:
    """The scrub itself, with no operator check: callers must have made it."""
    now = time.time() if now is None else now
    values = collect_secret_values(roots)
    usable = {v for v in values if len(v) >= MIN_VALUE_LEN}
    result = {"values": len(usable), "short": len(values) - len(usable), "scanned": 0, "touched": 0,
              "replacements": 0, "active": 0, "skipped": 0}
    if not usable:
        return result
    forms = sorted({f.encode("utf-8", "surrogateescape") for f in envredact.whole_pieces(usable)},
                   key=len, reverse=True)
    for path in candidate_files(targets):
        try:
            if not include_active and now - path.lstat().st_mtime < ACTIVE_WINDOW_SECONDS:
                result["active"] += 1
                continue
        except OSError:
            continue
        result["scanned"] += 1
        count, skipped = scrub_file(path, forms, dry_run)
        if skipped:
            result["skipped"] += 1
        if count:
            result["touched"] += 1
            result["replacements"] += count
    return result


def main(argv: list[str] | None = None, *, environ=None, stdin_is_tty=None, has_tty=None, confirm=None) -> int:
    parser = argparse.ArgumentParser(prog="shapa env scrub", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--roots", nargs="+", help="Where to look for secret files (default: the current repo)")
    parser.add_argument("--targets", nargs="+", help="Directories to scrub instead of the default session stores")
    parser.add_argument("--dry-run", action="store_true", help="Count what would change; write nothing")
    parser.add_argument("--include-active", action="store_true",
                        help="Also scrub files modified in the last 120 seconds")
    args = parser.parse_args(argv)
    reason = agent_refusal(os.environ if environ is None else environ,
                           _stdin_is_tty() if stdin_is_tty is None else stdin_is_tty,
                           _has_controlling_tty() if has_tty is None else has_tty)
    if reason:
        print(f"shapa env scrub: operator-run only; refusing because {reason}.", file=sys.stderr)
        return 2
    if not args.dry_run and not (confirm or confirm_on_terminal)():
        print("shapa env scrub: not confirmed; nothing was changed.", file=sys.stderr)
        return 2
    roots = [Path(r) for r in args.roots] if args.roots else [envsecrets.repo_root(Path.cwd())]
    targets = [Path(t).expanduser() for t in args.targets] if args.targets else default_targets(environ)
    result = scrub(roots, targets, args.dry_run, args.include_active)
    if not result["values"]:
        note = f" ({result['short']} too short to scrub)" if result["short"] else ""
        print(f"No usable secret values found under the given roots{note}; nothing to scrub.")
        return 0
    verb = "Would redact" if args.dry_run else "Redacted"
    print(f"Scanned {result['scanned']} file(s) ({result['active']} skipped as recently active, "
          f"{result['skipped']} unreadable or unsafe to write). {verb} {result['replacements']} occurrence(s) "
          f"across {result['touched']} file(s). {result['values']} secret value(s) loaded from "
          f"{len(roots)} root(s); {result['short']} too short to scrub.")
    return 0
