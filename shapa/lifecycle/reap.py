"""``shapa lifecycle reap``: stop the processes agent sessions start and never stop (a dev stack a session
launched can run for days and hold gigabytes).

Every process a Claude Code session starts inherits ``CLAUDE_PID`` (the session's claude process) and
``CLAUDE_CODE_SESSION_ID`` in its environment; an OpenCode adapter sets ``SHAPA_OPENCODE_PID`` (the server's
pid) beside the ``OPENCODE_SESSION_ID`` OpenCode sets itself. The reaper reads ``/proc`` (hooks run outside the
sandbox: this is the host's) and only ever touches processes of THIS USER that carry those variables. The
operator's own Chrome, terminals and editors never do. It stops, with SIGTERM and then SIGKILL after a grace
period:

- orphans: the agent process named by the tag has exited (any session);
- the ending session's processes, at SessionEnd (only those owned by the agent the hook runs under, so a
  second claude that resumed the same session id keeps its own);
- headless browsers (Playwright, agent-browser, Puppeteer, chrome-devtools) of the current session at the end
  of every turn: they relaunch on next use;
- detached leftovers: still-running sessions' processes that left the agent's process tree (nohup, setsid,
  ``&`` in a script, daemons) and are older than 4 h: a dev server started for a look, then forgotten.

Never touched: agent processes themselves, this hook's own process chain, another user's processes, and
anything still inside a live session's tree (its tools, MCP servers, tracked background tasks) except headless
browsers at turn end. A signal goes out only after the target's start time and owner are checked again, through
a pidfd where the kernel has one, so a pid reused since the snapshot is never signalled. An empty or malformed
session id selects nothing by session. Always exits 0.

``SHAPA_REAP_WITHIN=DIR`` narrows every run to processes whose working directory is inside DIR (a test world, or
one workspace), so a scoped run cannot reach another tree's orphans.

``shapa lifecycle reap --session-start|--stop|--session-end`` read the hook payload on stdin;
``--dry-run`` lists what ``--session-start`` would stop and stops nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path

from shapa import hookpayload

from . import safe

PROC = Path("/proc")
DETACHED_TTL = 4 * 3600
GRACE_SECONDS = 3
TAGS = (b"CLAUDE_PID", b"CLAUDE_CODE_SESSION_ID", b"SHAPA_OPENCODE_PID", b"OPENCODE_SESSION_ID")
# A browser an agent drove: a binary from an automation tool's own download dir, or any Chrome/Chromium run
# headless or on chrome-devtools-mcp's profile. Only browser processes: the MCP servers and CLIs that drive them
# stay (killing an MCP server would cut it off for the rest of the session).
BROWSER_DIRS = ("/ms-playwright/", "/.agent-browser/", "/puppeteer/")
BROWSER_NAMES = ("chrome", "chromium", "chromium-browser", "chrome-headless-shell", "headless_shell",
                 "firefox", "pw_run.sh", "MiniBrowser")


def boot_time(proc: Path = PROC) -> int:
    for line in (proc / "stat").read_text().splitlines():
        if line.startswith("btime "):
            return int(line.split()[1])
    return 0


def read_process(entry: Path, uid: int, btime: int, tick: int):
    """One /proc/<pid> as a dict, or None when it is not this user's or is gone."""
    try:
        if entry.stat().st_uid != uid:
            return None
        fields = (entry / "stat").read_text().rsplit(")", 1)[-1].split()
        env = {}
        for item in (entry / "environ").read_bytes().split(b"\0"):
            key, _, value = item.partition(b"=")
            if key in TAGS:
                env[key.decode()] = value.decode(errors="replace")
        argv = [a.decode(errors="replace") for a in (entry / "cmdline").read_bytes().split(b"\0") if a]
        rss_pages = int((entry / "statm").read_text().split()[1])
    except (OSError, ValueError, IndexError):
        return None
    try:
        cwd = os.readlink(entry / "cwd")
    except OSError:
        cwd = None
    return {
        "cwd": cwd,
        "pid": int(entry.name),
        "ppid": int(fields[1]),
        "started": btime + int(fields[19]) / tick,
        "claude_pid": int(env["CLAUDE_PID"]) if env.get("CLAUDE_PID", "").isdigit() else None,
        "session": env.get("CLAUDE_CODE_SESSION_ID"),
        "opencode_pid": int(env["SHAPA_OPENCODE_PID"]) if env.get("SHAPA_OPENCODE_PID", "").isdigit() else None,
        "opencode_session": env.get("OPENCODE_SESSION_ID"),
        "argv": argv,
        "rss": rss_pages * os.sysconf("SC_PAGE_SIZE"),
    }


def snapshot(proc: Path = PROC) -> dict:
    uid, btime, tick = os.getuid(), boot_time(proc), os.sysconf("SC_CLK_TCK")
    table = {}
    for entry in proc.iterdir():
        if entry.name.isdigit():
            info = read_process(entry, uid, btime, tick)
            if info:
                table[info["pid"]] = info
    return table


def is_claude(info) -> bool:
    """The claude CLI itself (a native binary under .../claude/versions/ or on PATH as `claude`)."""
    if not info or not info["argv"]:
        return False
    first = info["argv"][0]
    return os.path.basename(first) == "claude" or "/claude/versions/" in first


def is_opencode(info) -> bool:
    """The OpenCode CLI or server itself."""
    if not info or not info["argv"]:
        return False
    first = info["argv"][0]
    return os.path.basename(first) == "opencode" or "/.opencode/bin/" in first


def ancestors(pid: int, table: dict) -> list:
    seen = []
    while pid in table and pid not in seen and pid > 1:
        seen.append(pid)
        pid = table[pid]["ppid"]
    return seen


def owner(pid: int, info: dict, table: dict):
    """(owner pid, owner check, session) for a process an agent started, or (None, None, None). OpenCode's tag
    wins unless the process sits under the live claude its CLAUDE_PID names."""
    claude = info["claude_pid"]
    opencode = info.get("opencode_pid")
    if opencode is not None and not (claude is not None and claude in ancestors(pid, table)):
        return opencode, is_opencode, info.get("opencode_session")
    if claude is not None:
        return claude, is_claude, info["session"]
    return None, None, None


def is_browser(info) -> bool:
    if not info["argv"]:
        return False
    binary = info["argv"][0]
    if any(d in binary for d in BROWSER_DIRS):
        return True
    if os.path.basename(binary) not in BROWSER_NAMES:
        return False
    rest = " ".join(info["argv"][1:])
    return "--headless" in rest or "chrome-devtools-mcp" in rest or "--remote-debugging" in rest


def foreign_alive(pid: int, is_agent, proc: Path = PROC) -> bool:
    """True when `pid` is a live agent process of ANOTHER user (invisible to the snapshot): a process of ours
    that names it is not an orphan."""
    try:
        argv = [a.decode(errors="replace") for a in (proc / str(pid) / "cmdline").read_bytes().split(b"\0") if a]
    except OSError:
        return False
    return is_agent({"argv": argv})


def in_tree(info, within) -> bool:
    cwd = info.get("cwd")
    return bool(cwd) and Path(cwd).is_relative_to(within)


def targets(table, mode, session, me, now, foreign=None, within=None):
    """The pids to stop, each with the reason, for one hook event.

    `session` must be a valid session id for the stop and session-end modes to select anything by session.
    `foreign(pid, check)` says whether a missing owner is alive under another user (real runs pass it).
    `within` limits the candidates to processes whose working directory is inside that tree (one with an
    unreadable working directory is left alone)."""
    protected = set(ancestors(me, table))
    session = session if safe.SESSION_ID.fullmatch(session or "") else None
    # The agent this hook runs under: a session's processes are the ones this agent owns.
    own_agents = [p for p in protected if is_claude(table.get(p)) or is_opencode(table.get(p))]
    chosen = {}
    for pid, info in table.items():
        agent, is_agent, own_session = owner(pid, info, table)
        if agent is None or pid in protected or is_claude(info) or is_opencode(info):
            continue
        if within is not None and not in_tree(info, within):
            continue
        if not is_agent(table.get(agent)):
            if foreign is not None and foreign(agent, is_agent):
                continue
            chosen[pid] = "orphan"
            continue
        mine = session is not None and own_session == session and (not own_agents or agent in own_agents)
        if mode == "session-end" and mine:
            chosen[pid] = "session ended"
            continue
        if mode == "stop" and mine and is_browser(info):
            chosen[pid] = "browser after use"
            continue
        if agent not in ancestors(pid, table) and now - info["started"] > DETACHED_TTL:
            chosen[pid] = "detached leftover"
    return chosen


def still_same(pid: int, started: float, proc: Path = PROC) -> bool:
    """True while `pid` is the process snapshotted (same start time) and still this user's."""
    try:
        if (proc / str(pid)).stat().st_uid != os.getuid():
            return False
        fields = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[-1].split()
        began = boot_time(proc) + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return False
    return abs(began - started) < 1


def send(pid: int, sig: int, started: float, proc: Path = PROC) -> bool:
    """Signal `pid` only if it is still the selected process. A pidfd pins the process between the check and the
    signal; without one (old kernel, other OS) the check and the kill are a few microseconds apart."""
    if pid <= 1 or pid == os.getpid():
        return False
    fd = None
    try:
        try:
            fd = os.pidfd_open(pid)
        except (AttributeError, OSError):
            fd = None
        if not still_same(pid, started, proc):
            return False
        if fd is not None and hasattr(signal, "pidfd_send_signal"):
            signal.pidfd_send_signal(fd, sig)
        else:
            os.kill(pid, sig)
        return True
    except OSError:
        return False
    finally:
        if fd is not None:
            os.close(fd)


def stop_all(pids, table, grace=GRACE_SECONDS, proc: Path = PROC) -> None:
    for pid in pids:
        send(pid, signal.SIGTERM, table[pid]["started"], proc)
    deadline = time.time() + grace
    alive = set(pids)
    while alive and time.time() < deadline:
        time.sleep(0.2)
        alive = {pid for pid in alive if (proc / str(pid)).exists() and still_same(pid, table[pid]["started"], proc)}
    for pid in alive:
        send(pid, signal.SIGKILL, table[pid]["started"], proc)


def reap(mode, session, me=None, proc: Path = PROC, now=None, kill=stop_all):
    table = snapshot(proc)
    scope = os.environ.get("SHAPA_REAP_WITHIN")
    chosen = targets(table, mode, session, os.getpid() if me is None else me,
                     time.time() if now is None else now, foreign=lambda pid, check: foreign_alive(pid, check, proc),
                     within=safe.real(scope) if scope else None)
    if chosen:
        kill(sorted(chosen), table)
    return chosen, table


def summary(chosen, table) -> str:
    freed = sum(table[pid]["rss"] for pid in chosen) // (1024 * 1024)
    reasons = {}
    for reason in chosen.values():
        reasons[reason] = reasons.get(reason, 0) + 1
    detail = ", ".join(f"{n} {reason}" for reason, n in sorted(reasons.items()))
    return f"Stopped {len(chosen)} agent-started process(es), ~{freed} MB ({detail})."


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="shapa lifecycle reap", description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    for flag in ("session-start", "stop", "session-end", "dry-run"):
        group.add_argument("--" + flag, action="store_true")
    args = parser.parse_args(argv)
    if args.dry_run:
        try:
            chosen, table = reap("session-start", "", kill=lambda pids, table: None)
        except Exception as error:  # noqa: BLE001 - never raise from a hook command
            print(f"shapa lifecycle reap: {error}", file=sys.stderr)
            return 0
        for pid, reason in sorted(chosen.items()):
            info = table[pid]
            print(f"{pid:>8} {info['rss'] // (1024 * 1024):>6} MB  {reason:<18} {' '.join(info['argv'])[:110]}")
        print("Would stop " + summary(chosen, table)[len("Stopped "):] if chosen else "Nothing to stop.")
        return 0
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            payload = {}
    except (ValueError, OSError):
        payload = {}
    if args.stop and hookpayload.is_subagent(payload):
        return 0  # the stop of a subagent is not the end of the turn: its parent's processes are still in use
    mode = "session-start" if args.session_start else "stop" if args.stop else "session-end"
    session = str(payload.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")
                  or os.environ.get("OPENCODE_SESSION_ID") or "")
    try:
        chosen, table = reap(mode, session)
        if chosen:
            print(summary(chosen, table), file=sys.stderr)
    except Exception as error:  # noqa: BLE001 - never block a session over cleanup
        print(f"shapa lifecycle reap: {error}", file=sys.stderr)
    return 0
