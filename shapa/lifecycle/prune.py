"""``shapa lifecycle prune``: session scratch, stale scratch, sandbox stubs and orphan worktree dirs.

Runs at SessionEnd, again at SessionStart to catch what a crashed session never cleaned, and at Stop for
stubs only. Everything it removes lives under the launch directory (``$CLAUDE_PROJECT_DIR``, else the hook
payload's ``cwd``, else the working directory), plus the nested stubs in the harness config directory:

- session scratch: ``.local/tmp/<session_id>/`` goes when its session ends, and anything in ``.local/tmp/``
  untouched for 48 h; both are MOVED to ``.local/trash/`` (purged 48 h later), never deleted outright;
- sandbox stubs: ``.claude/`` dirs (outside the config dir), HEAD-less ``.git/`` dirs and ``!``-named entries
  that hold nothing but empty files and dirs. A sandbox mounts empty stubs over the paths it protects
  (``.claude/settings.json``, ``.git/config.worktree``, ...). Removal is unlink-if-empty plus rmdir, never
  rmtree, so a file written meanwhile makes it fail instead of vanish;
- orphan worktree dirs: ``<repo>/.worktrees/<name>`` that git no longer lists, older than an hour, holding no
  ``.git`` anywhere beneath and no wiki. They are moved to the trash. One that still has a ``.git`` may carry
  uncommitted work: it is reported, never touched.

A stub that a running sandboxed command (any session's) still has mounted is never removed: unlinking it on
the host detaches that mount inside the sandbox and re-opens the path it was hiding. When the mount table
cannot be read, every stub stays.

Never touched: a symlink that leaves the root, anything holding ``shapa.db`` or a ``.shapa`` directory, the
home directory, ``/``, and the launch root itself (a launch root that is ``/``, the home directory or one of
its parents makes the whole run a no-op). Never follows a symlink. Always exits 0.

``shapa lifecycle prune --session-start|--stop|--session-end`` read the hook payload on stdin;
``--dry-run`` prints what a session end would move and changes nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from shapa import hookpayload

from . import safe

TTL_SECONDS = 48 * 3600
ORPHAN_MIN_AGE = 3600  # a worktree mid-creation is briefly unregistered
REPORT_BYTES = 200 * 1024 * 1024
MAX_DEPTH = 5
SKIP_DIRS = {"node_modules", ".git", ".local", ".venv", "venv", "__pycache__", ".next", "dist", "build",
             "target", ".turbo", ".cache"}
# Stubs land wherever a command ran, scratch trees included, so the stub pass goes deeper and enters `.local`.
STUB_DEPTH = 12
STUB_SKIP_DIRS = SKIP_DIRS - {".local"}
STUB_MIN_AGE = 30  # seconds; a stub touched more recently may be mid-use by another session
LOCK_NAME = "scheduled_tasks.lock"  # {"sessionId", "pid", "procStart", ...}; procStart = field 22 of /proc/<pid>/stat
PROC = Path("/proc")
GIT_SCAN_LIMIT = 20000
MOUNTINFO_ESCAPE = re.compile(r"\\([0-7]{3})")


@dataclass
class Report:
    moved: list = field(default_factory=list)     # moved to the trash (or would be, on a dry run)
    stubs: list = field(default_factory=list)     # sandbox stubs removed
    kept: list = field(default_factory=list)      # orphan worktree dirs with their own .git
    stray: list = field(default_factory=list)     # .claude dirs with real content
    refused: list = field(default_factory=list)   # (path, reason) the guard turned down
    purged: int = 0

    @property
    def removed(self):
        return self.moved + self.stubs


def launch_root(payload: dict) -> Path:
    launched = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd()
    return Path(launched).expanduser()


def config_dir() -> Path:
    return safe.real(Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser())


def tmp_base(root: Path) -> Path:
    return root / ".local" / "tmp"


class Run:
    """One prune over one root: holds the clock, the dry-run flag and the report."""

    def __init__(self, root: Path, now=None, dry_run=False):
        self.root = safe.check_root(root)
        self.now = time.time() if now is None else now
        self.dry = dry_run
        self.report = Report()

    def move(self, entry: Path, base: Path, live) -> bool:
        """Move `entry` to the trash unless a live mount sits on it or the guard refuses."""
        try:
            if live is not None and mounted(entry, live):
                return False
            safe.guard(entry, base, self.root)
            if not self.dry:
                safe.to_trash(entry, base, self.root)
        except safe.Refused as why:
            self.report.refused.append((entry, str(why)))
            return False
        except OSError:
            return False
        self.report.moved.append(entry)
        return True


# --- scratch -------------------------------------------------------------------------------------------

def sweep_scratch(run: Run, live) -> list[str]:
    base = tmp_base(run.root)
    gone = []
    if not base.is_dir() or base.is_symlink():
        return gone
    for entry in list(base.iterdir()):
        try:
            if run.now - safe.newest_mtime(entry) > TTL_SECONDS and run.move(entry, base, live):
                gone.append(entry.name)
        except OSError:
            continue
    return gone


def wipe_session(run: Run, session: str, live) -> None:
    if not safe.SESSION_ID.fullmatch(session):
        return
    base = tmp_base(run.root)
    target = base / session
    if target.exists() or target.is_symlink():
        run.move(target, base, live)


# --- stubs ---------------------------------------------------------------------------------------------

def stale_lock(path: Path, proc: Path | None = None) -> bool:
    """True when `path` is a scheduled_tasks.lock whose holder has exited: no process with its pid, or one that
    started at another time (a reused pid). Anything unreadable or unexpected counts as live."""
    proc = PROC if proc is None else proc
    if path.name != LOCK_NAME or path.is_symlink() or not path.is_file():
        return False
    try:
        data = json.loads(path.read_text())
        pid, started = int(data["pid"]), str(data["procStart"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    try:
        stat = (proc / str(pid) / "stat").read_text()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    fields = stat.rsplit(")", 1)[-1].split()
    return len(fields) > 19 and fields[19] != started


def only_empty(path: Path, allow_stale_lock=False) -> bool:
    """True when `path` holds nothing but empty regular files and dirs (no symlinks), plus, with
    `allow_stale_lock`, a dead session's scheduled_tasks.lock."""
    if path.is_symlink():
        return False
    if not path.is_dir():
        return path.is_file() and path.lstat().st_size == 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in dirnames + filenames:
            entry = Path(dirpath, name)
            if entry.is_symlink():
                return False
            if entry.is_dir():
                continue
            if entry.is_file() and (entry.lstat().st_size == 0 or (allow_stale_lock and stale_lock(entry))):
                continue
            return False
    return True


def walk(root: Path, depth=MAX_DEPTH, skip=SKIP_DIRS):
    """Directories under `root` (root included), pruned of `skip` and the config dir; symlinks never followed."""
    config = config_dir()
    stack = [(root, 0)]
    while stack:
        current, level = stack.pop()
        yield current
        if level >= depth:
            continue
        try:
            children = [c for c in current.iterdir() if c.is_dir() and not c.is_symlink()]
        except OSError:
            continue
        for child in children:
            if child.name in skip or child.name == ".claude" or safe.real(child) == config:
                continue
            stack.append((child, level + 1))


def live_mount_points(proc: Path | None = None):
    """Every path some mount namespace on this machine has a mount on (a running sandboxed command's stubs show
    up here), read once per mount namespace, for this user's processes only. None when /proc cannot be listed,
    shows no processes, or holds a mount table of this user's process that cannot be read (a non-dumpable
    sandbox process): unknown, so callers keep every stub."""
    proc = PROC if proc is None else proc
    points, seen = set(), set()
    try:
        pids = [entry for entry in proc.iterdir() if entry.name.isdigit()]
    except OSError:
        return None
    if not pids:
        return None
    uid = os.getuid()
    unreadable = False
    for pid in pids:
        try:
            if pid.stat().st_uid != uid:
                continue  # another user's sandbox cannot mount over this user's paths
        except OSError:
            continue  # gone
        try:
            namespace = os.readlink(pid / "ns" / "mnt")
        except OSError:
            namespace = None
        if namespace is not None and namespace in seen:
            continue
        try:
            text = (pid / "mountinfo").read_text()
        except (FileNotFoundError, ProcessLookupError):
            continue  # exited while we looked
        except OSError:
            unreadable = True  # a mount table of this user's process that we may not read could hold a stub
            continue
        if namespace is not None:
            seen.add(namespace)
        for line in text.splitlines():
            fields = line.split(" ")
            if len(fields) > 4:
                points.add(MOUNTINFO_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), fields[4]))
    return None if unreadable else points


def mounted(path: Path, live) -> bool:
    """True when `path` or anything beneath it is a live mount point."""
    text = str(path)
    return any(point == text or point.startswith(text + "/") for point in live)


def stub_entries(directory: Path, live=frozenset()):
    """Sandbox leftovers directly inside `directory` that no live sandbox has mounted."""
    config = config_dir()
    found = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return found
    for entry in entries:
        name = entry.name
        try:
            if mounted(entry, live):
                continue
            if (name == ".claude" and entry.is_dir() and safe.real(entry) != config
                    and only_empty(entry, allow_stale_lock=True)):
                found.append(entry)
            elif name == ".git" and entry.is_dir() and not (entry / "HEAD").exists() and only_empty(entry):
                found.append(entry)
            elif name.startswith("!") and only_empty(entry):
                found.append(entry)
        except OSError:
            continue
    return found


def delete_stub(path: Path, root: Path) -> None:
    """Remove a stub bottom-up with unlink (zero-byte files only) and rmdir, never rmtree: a file another
    session writes into it between the emptiness check and here makes rmdir fail instead of deleting it."""
    safe.clean_chain(root, path)
    if path.is_symlink() or not path.is_dir():
        if path.lstat().st_size == 0:
            path.unlink()
        return
    for dirpath, dirnames, filenames in os.walk(path, topdown=False, followlinks=False):
        for name in filenames:
            entry = Path(dirpath, name)
            if entry.lstat().st_size and not stale_lock(entry):
                raise OSError(f"no longer empty: {entry}")
            entry.unlink()
        for name in dirnames:
            os.rmdir(os.path.join(dirpath, name))
    os.rmdir(path)


def remove_stubs(run: Run, directories, live, root: Path, fresh=None) -> None:
    """`live` None means the mount check could not run: keep everything. The mount table is read again right
    before deleting in a directory, so a sandbox that started meanwhile keeps its stubs."""
    if live is None:
        return
    fresh = live_mount_points if fresh is None else fresh
    for directory in directories:
        candidates = stub_entries(directory, live)
        if not candidates:
            continue
        again = fresh()
        if again is None:
            continue
        for stub in candidates:
            try:
                if mounted(stub, again) or run.now - safe.newest_mtime(stub) < STUB_MIN_AGE:
                    continue
                if not run.dry:
                    delete_stub(stub, root)
                run.report.stubs.append(stub)
            except (OSError, safe.Refused):
                pass


def config_stub_dirs():
    """The harness config dir and its direct subdirectories: a command run inside it leaves a nested stub there."""
    config = config_dir()
    if not config.is_dir() or config.is_symlink():
        return []
    try:
        return [config] + [c for c in config.iterdir() if c.is_dir() and not c.is_symlink()]
    except OSError:
        return [config]


# --- orphan worktrees ----------------------------------------------------------------------------------

def registered_worktrees(repo: Path):
    result = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                            capture_output=True, text=True, timeout=10)
    if result.returncode != 0:
        return None
    return {safe.real(line[9:]) for line in result.stdout.splitlines() if line.startswith("worktree ")}


def has_git(path: Path) -> bool:
    """True when `path` is or holds a `.git` anywhere (a clone parked in an unregistered dir carries work).
    A tree too large to scan counts as holding one."""
    if path.is_symlink() or not path.is_dir():
        return False
    seen = 0
    for _, dirnames, filenames in os.walk(path, followlinks=False):
        if ".git" in dirnames or ".git" in filenames:
            return True
        seen += len(dirnames) + len(filenames)
        if seen > GIT_SCAN_LIMIT:
            return True
    return False


def orphan_worktrees(repo: Path, now: float):
    """(movable, kept) unregistered dirs in `<repo>/.worktrees/`."""
    base = repo / ".worktrees"
    movable, kept = [], []
    if not base.is_dir() or base.is_symlink() or not (repo / ".git").exists():
        return movable, kept
    registered = registered_worktrees(repo)
    if registered is None:
        return movable, kept
    for entry in base.iterdir():
        try:
            if safe.real(entry) in registered or now - safe.newest_mtime(entry) < ORPHAN_MIN_AGE:
                continue
            if has_git(entry):
                kept.append(entry)
            else:
                movable.append(entry)
        except OSError:
            continue
    return movable, kept


# --- driver --------------------------------------------------------------------------------------------

def prune(run: Run, live, stubs_only=False) -> Report:
    """Remove sandbox stubs and (unless `stubs_only`) move orphaned worktree dirs to the trash."""
    config = config_dir()
    remove_stubs(run, config_stub_dirs(), live, config)
    for directory in walk(run.root, STUB_DEPTH, STUB_SKIP_DIRS):
        remove_stubs(run, [directory], live, run.root)
    if stubs_only:
        return run.report
    for directory in walk(run.root):
        claude = directory / ".claude"
        if (claude.is_dir() and not claude.is_symlink() and safe.real(claude) != config
                and not only_empty(claude, allow_stale_lock=True)):
            run.report.stray.append(claude)
        try:
            movable, keep = orphan_worktrees(directory, run.now)
        except (OSError, subprocess.SubprocessError):
            continue
        run.report.kept += keep
        for orphan in movable:
            run.move(orphan, directory / ".worktrees", live)
    return run.report


def large_kept(root: Path, threshold=None):
    """Items in `.local/` outside `tmp/` and `trash/`, largest first, when they add up past the threshold."""
    threshold = REPORT_BYTES if threshold is None else threshold
    local = root / ".local"
    if not local.is_dir() or local.is_symlink():
        return 0, []
    items = []
    for entry in local.iterdir():
        if entry.name in ("tmp", "trash"):
            continue
        try:
            items.append((safe.size_of(entry), entry.name, safe.newest_mtime(entry)))
        except OSError:
            continue
    total = sum(size for size, _, _ in items)
    return (total, sorted(items, reverse=True)[:5]) if total >= threshold else (total, [])


def relative(paths, root: Path) -> str:
    return ", ".join(str(p.relative_to(root)) if p.is_relative_to(root) else str(p) for p in paths[:5])


def session_start(payload: dict, now=None, live=None) -> list[str]:
    run = Run(launch_root(payload), now=now)
    live = live_mount_points() if live is None else live
    session = str(payload.get("session_id") or "")
    swept = sweep_scratch(run, live)
    prune(run, live)
    run.report.purged = safe.purge_trash(run.root, run.now)
    lines = []
    if safe.SESSION_ID.fullmatch(session):
        lines.append(f"Scratch for this session: {tmp_base(run.root) / session}/ (screenshots, research dumps). "
                     "It is moved to .local/trash when the session ends; condense anything that must survive "
                     "into the wiki.")
    if run.report.removed:
        lines.append(f"Pruned {len(swept)} stale scratch dir(s) and {len(run.report.removed) - len(swept)} "
                     "sandbox stub/orphan path(s); moved paths wait 48 h in .local/trash.")
    if run.report.kept:
        lines.append("Unregistered worktree dir(s) with their own .git, left for the operator: "
                     f"{relative(run.report.kept, run.root)}.")
    if run.report.stray:
        lines.append(f".claude dir(s) with content outside the config dir: {relative(run.report.stray, run.root)}.")
    total, top = large_kept(run.root)
    if top:
        listed = ", ".join(f"{name} ({size // (1024 * 1024)} MB, {int((run.now - mtime) // 86400)}d old)"
                           for size, name, mtime in top)
        lines.append(f".local/ holds {total // (1024 * 1024)} MB outside tmp/: {listed}. "
                     "Delete what a finished task left behind; keep only live inputs and backups.")
    return lines


def session_end(payload: dict, now=None, live=None) -> Report:
    run = Run(launch_root(payload), now=now)
    live = live_mount_points() if live is None else live
    wipe_session(run, str(payload.get("session_id") or ""), live)
    sweep_scratch(run, live)
    prune(run, live)
    run.report.purged = safe.purge_trash(run.root, run.now)
    return run.report


def stop(payload: dict, now=None, live=None) -> Report:
    """End of a turn: only the stubs, silently, so repo folders do not carry them between turns."""
    live = live_mount_points() if live is None else live
    return prune(Run(launch_root(payload), now=now), live, stubs_only=True)


def dry_run(payload: dict, now=None, live=None) -> Report:
    run = Run(launch_root(payload), now=now, dry_run=True)
    live = live_mount_points() if live is None else live
    sweep_scratch(run, live)
    return prune(run, live)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="shapa lifecycle prune", description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    for flag in ("session-start", "stop", "session-end", "dry-run"):
        group.add_argument("--" + flag, action="store_true")
    parser.add_argument("--root", help="launch directory for --dry-run (default: $CLAUDE_PROJECT_DIR or the cwd)")
    args = parser.parse_args(argv)
    if args.dry_run:
        if args.root:
            os.environ.pop("CLAUDE_PROJECT_DIR", None)
        try:
            report = dry_run({"cwd": args.root} if args.root else {})
        except safe.Refused as why:
            print(f"shapa lifecycle prune: {why}", file=sys.stderr)
            return 0
        for path in report.removed:
            print(f"would remove {path}")
        for path, why in report.refused:
            print(f"refused {path}: {why}")
        print(f"{len(report.removed)} path(s) would go." if report.removed else "Nothing to prune.")
        return 0
    try:
        loaded = json.load(sys.stdin)
        payload = loaded if isinstance(loaded, dict) else {}
    except (ValueError, OSError):
        payload = {}
    if args.stop and hookpayload.is_subagent(payload):
        return 0  # the stop of a subagent is not the end of the turn the housekeeping is for
    try:
        if args.session_start:
            text = "\n".join(session_start(payload))
            if text:
                print(text)
        elif args.stop:
            stop(payload)
        else:
            session_end(payload)
    except (OSError, subprocess.SubprocessError, safe.Refused):
        pass  # never block a session over housekeeping
    return 0
