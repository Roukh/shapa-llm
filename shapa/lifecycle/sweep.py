"""``shapa lifecycle sweep``: clear the disk agent sessions fill and never empty (transcripts, caches,
rebuildable build output). Durable knowledge lives in the wiki; everything below is transcript, cache or
rebuildable output.

Run once a day at most, from SessionStart, in a detached process so a session never waits on it. What goes:

- Claude Code's own data under ``$CLAUDE_CONFIG_DIR``: session and subagent transcripts and their tool results
  under ``projects/`` (each project's ``memory/`` folder is kept), file-history, paste-cache, shell-snapshots,
  debug, telemetry, todos and session-env entries untouched for 3 days;
- ``/tmp/claude-<uid>/`` entries untouched for 2 days (only while that directory is this user's own);
- old Claude Code versions in ``~/.local/share/claude/versions``: the one the launcher points at and the newest
  other one (a rollback) stay;
- browser builds Playwright, Puppeteer and agent-browser downloaded: only the newest build of each stays;
- npx installs untouched for 7 days; npm's cache emptied once a week while no npm runs; ``uv cache prune`` and
  ``pnpm store prune``;
- rebuildable output (``node_modules``, ``.next``) in idle worktrees and ``.next/cache`` in idle checkouts of the
  registered wikis' repos (``shapa`` registry), after 3 days without a change to the git index.

Dry run first: the first automatic run only reports what it would free (``sweep.log`` beside the state under
``$SHAPA_HOME/lifecycle``); later runs delete. ``SHAPA_LIFECYCLE_SWEEP=dry`` keeps every run a report,
``SHAPA_LIFECYCLE_SWEEP=off`` stops it, ``=apply`` skips the first dry run.

Every delete goes through ``safe.remove``: a direct child of its area's root through no symlink, never home, the
filesystem root or a checkout root, never an entry named like a wiki (``shapa.db``, ``.shapa``), a symlink only
as a link and never one leaving the root. Nothing a running process has as its working directory or executable
is removed. Always exits 0.

    shapa lifecycle sweep --session-start   hook: start a detached sweep when the last one is a day old
    shapa lifecycle sweep --now             sweep in the foreground under the policy above and print the report
    shapa lifecycle sweep --dry-run         print what would go, delete nothing, change no state
    shapa lifecycle sweep --apply           sweep in the foreground and delete, skipping the first-run dry run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import safe

DAY = 86400
CLAUDE_TTL = 3 * DAY
TMP_TTL = 2 * DAY
CACHE_TTL = 7 * DAY
BUILD_TTL = 3 * DAY
INTERVAL = DAY
CLAUDE_DATA = ("file-history", "paste-cache", "shell-snapshots", "debug", "telemetry", "todos", "session-env")
BUILD_DIRS = ("node_modules", ".next")
BUILD_NAME = re.compile(r"^(.*?)[-_]?(\d+(?:\.\d+)*)$")


def home() -> Path:
    return safe.real(Path(os.environ.get("HOME") or Path.home()))


def config_dir() -> Path:
    return safe.real(Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser())


def state_dir() -> Path:
    env = os.environ.get("SHAPA_HOME")
    return (Path(env).expanduser() if env else home() / ".shapa") / "lifecycle"


def state_path() -> Path:
    return state_dir() / "sweep.json"


def load_state() -> dict:
    try:
        data = json.loads(state_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + f".{os.getpid()}")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)


def policy(state: dict) -> str:
    """'apply', 'dry' or 'off': the env decides, else the first run is a dry run and the rest apply."""
    forced = os.environ.get("SHAPA_LIFECYCLE_SWEEP", "").strip().lower()
    if forced in ("apply", "dry", "off"):
        return forced
    return "apply" if state.get("dry_run_done") else "dry"


def busy_paths(proc: Path = Path("/proc")) -> set:
    """Working directories and executables of this user's running processes."""
    busy = set()
    try:
        entries = list(proc.iterdir())
    except OSError:
        return busy
    for entry in entries:
        if not entry.name.isdigit():
            continue
        for link in ("cwd", "exe"):
            try:
                busy.add(Path(os.readlink(entry / link)))
            except OSError:
                pass
    return busy


class Sweep:
    """Collects what goes, then deletes it (or only reports, on a dry run)."""

    def __init__(self, dry_run=False, now=None, busy=None):
        self.dry_run = dry_run
        self.now = time.time() if now is None else now
        self.freed: dict[str, int] = {}
        self.refused: list = []
        self.busy = busy_paths() if busy is None else busy

    def in_use(self, area: Path) -> bool:
        """True when a running process works in `area` or runs a binary from it."""
        return any(b == area or area in b.parents for b in self.busy)

    def drop(self, path: Path, label: str, root: Path, area: Path | None = None) -> None:
        """Delete `path` (a direct child of a directory inside `root`) unless a running process uses it (or
        `area`, the tree it serves) or the guard refuses it."""
        if self.in_use(path) or (area is not None and self.in_use(area)):
            return
        try:
            size = safe.size_of(path)
            if not self.dry_run:
                safe.remove(path, path.parent, root)
            else:
                safe.guard(path, path.parent, root, scan_wiki=False)
        except safe.Refused as why:
            self.refused.append((path, str(why)))
            return
        except OSError:
            return
        self.freed[label] = self.freed.get(label, 0) + size

    def older(self, path: Path, ttl: int) -> bool:
        try:
            return self.now - safe.newest_mtime(path) > ttl
        except OSError:
            return False


def sweep_transcripts(s: Sweep) -> None:
    config = config_dir()
    projects = config / "projects"
    if not projects.is_dir() or projects.is_symlink():
        return
    for project in projects.iterdir():
        if not project.is_dir() or project.is_symlink():
            continue
        for entry in project.iterdir():
            if entry.name == "memory" or entry.is_symlink():
                continue
            if s.older(entry, CLAUDE_TTL):
                s.drop(entry, "Claude transcripts", config)


def sweep_claude_data(s: Sweep) -> None:
    config = config_dir()
    for name in CLAUDE_DATA:
        base = config / name
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in base.iterdir():
            if s.older(entry, CLAUDE_TTL):
                s.drop(entry, "Claude history and caches", config)


def sweep_tmp(s: Sweep, base: Path | None = None) -> None:
    base = Path(f"/tmp/claude-{os.getuid()}") if base is None else base
    try:
        if not base.is_dir() or base.is_symlink() or base.stat().st_uid != os.getuid():
            return
        base = safe.real(base)  # a symlinked /tmp itself is fine; the directory below it is not
    except OSError:
        return
    for entry in base.iterdir():
        if s.older(entry, TMP_TTL):
            s.drop(entry, "/tmp/claude", base)


def sweep_versions(s: Sweep) -> None:
    root = home() / ".local/share/claude/versions"
    if not root.is_dir() or root.is_symlink():
        return
    current = None
    launcher = home() / ".local/bin/claude"
    if launcher.is_symlink():
        current = Path(os.readlink(launcher)).name
    versions = sorted((v for v in root.iterdir() if v.name != current),
                      key=lambda v: [int(p) if p.isdigit() else 0 for p in v.name.split(".")], reverse=True)
    for old in versions[1:]:  # the newest non-current version stays as a rollback
        s.drop(old, "old Claude versions", root)


def browser_caches() -> tuple:
    h = home()
    return (h / ".cache/ms-playwright", h / ".cache/puppeteer", h / ".agent-browser/browsers")


def sweep_browser_builds(s: Sweep, bases=None, top: Path | None = None) -> None:
    """Keep the newest build of each browser; Puppeteer nests builds one level down."""
    for base in browser_caches() if bases is None else bases:
        if not base.is_dir() or base.is_symlink():
            continue
        root = base if top is None else top
        families: dict[str, list] = {}
        for build in base.iterdir():
            if build.is_symlink():
                continue
            if build.is_file() and build.name.endswith(".zip"):
                s.drop(build, "old browser builds", root)  # a finished download's archive
                continue
            match = BUILD_NAME.match(build.name)
            if build.is_dir() and match:
                version = tuple(int(p) for p in match.group(2).split("."))
                families.setdefault(match.group(1), []).append((version, build))
            elif build.is_dir():
                sweep_browser_builds(s, (build,), root)
        for builds in families.values():
            for _, old in sorted(builds, reverse=True)[1:]:
                s.drop(old, "old browser builds", root)


def npm_running(proc: Path = Path("/proc")) -> bool:
    """True while any npm or npx command runs (its cache must not vanish under it)."""
    try:
        entries = list(proc.iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")[:2]
        except OSError:
            continue
        if any(os.path.basename(a.decode(errors="replace")) in ("npm", "npx", "npm-cli.js", "npx-cli.js")
               for a in argv):
            return True
    return False


def cache_size(name: str) -> int:
    h = home()
    path = {"_cacache": h / ".npm/_cacache", "uv": h / ".cache/uv", "pnpm": h / ".local/share/pnpm"}[name]
    return safe.size_of(path) if path.is_dir() and not path.is_symlink() else 0


def sweep_package_caches(s: Sweep) -> None:
    npx = home() / ".npm/_npx"
    if npx.is_dir() and not npx.is_symlink():
        for entry in npx.iterdir():
            if s.older(entry, CACHE_TTL):
                s.drop(entry, "npx installs", npx)
    if s.dry_run:
        return
    # npm's cache is emptied outright once a week, while no npm is running (it refills on the next install);
    # uv and pnpm drop only what nothing references. Each is that tool's own prune, run without a shell.
    npm_stamp = state_dir() / "npm-clean.stamp"
    npm_due = not npm_stamp.exists() or s.now - npm_stamp.stat().st_mtime > CACHE_TTL
    for name, label, command in (("_cacache", "npm cache", ["npm", "cache", "clean", "--force"]),
                                 ("uv", "uv cache", ["uv", "cache", "prune"]),
                                 ("pnpm", "pnpm store", ["pnpm", "store", "prune"])):
        if not shutil.which(command[0]) or (name == "_cacache" and not (npm_due and not npm_running())):
            continue
        if name == "_cacache":
            npm_stamp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            npm_stamp.touch()
        before = cache_size(name)
        try:
            subprocess.run(command, capture_output=True, timeout=600, check=False, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        freed = before - cache_size(name)
        if freed > 0:
            s.freed[label] = s.freed.get(label, 0) + freed


def checkouts() -> list:
    """Repos of the registered wikis, and their linked worktrees. A repo that is `/`, the home directory or one
    of its parents is never one."""
    from shapa import registry

    found, seen = [], set()
    for wiki in registry.load():
        repo = Path(wiki).parent
        try:
            repo = safe.check_root(repo)
        except safe.Refused:
            continue
        if repo in seen or not (repo / ".git").exists():
            continue
        seen.add(repo)
        found.append(repo)
        worktrees = repo / ".worktrees"
        try:
            if worktrees.is_dir() and not worktrees.is_symlink():
                for wt in worktrees.iterdir():
                    if wt.is_dir() and not wt.is_symlink() and (wt / ".git").exists():
                        found.append(safe.real(wt))
        except OSError:
            continue
    return found


def last_touched(checkout: Path) -> float:
    """When the checkout last changed: its git index (staging, checkout, commit) or HEAD."""
    times = []
    git = checkout / ".git"
    if git.is_file():  # a worktree: .git points at <repo>/.git/worktrees/<name>
        try:
            git = (checkout / git.read_text().split(":", 1)[1].strip()).resolve()
        except (OSError, IndexError):
            return time.time()
    for name in ("index", "HEAD", "logs/HEAD"):
        try:
            times.append((git / name).stat().st_mtime)
        except OSError:
            pass
    return max(times) if times else time.time()


def sweep_build_output(s: Sweep, repos=None) -> None:
    for checkout in checkouts() if repos is None else repos:
        if s.now - last_touched(checkout) <= BUILD_TTL:
            continue
        is_worktree = checkout.parent.name == ".worktrees"
        if is_worktree:
            for name in BUILD_DIRS:
                target = checkout / name
                if target.is_dir() and not target.is_symlink():
                    s.drop(target, "build output in idle worktrees", checkout, area=checkout)
        cache = checkout / ".next" / "cache"
        if cache.is_dir() and not cache.is_symlink() and not (checkout / ".next").is_symlink():
            s.drop(cache, "build output in idle worktrees" if is_worktree else ".next caches", checkout,
                   area=checkout)


def run(dry_run=False, now=None) -> Sweep:
    s = Sweep(dry_run=dry_run, now=now)
    for step in (sweep_transcripts, sweep_claude_data, sweep_tmp, sweep_versions, sweep_browser_builds,
                 sweep_build_output, sweep_package_caches):
        try:
            step(s)
        except OSError:
            continue
    return s


def report(s: Sweep) -> str:
    total = sum(s.freed.values())
    verb = "Would free" if s.dry_run else "Freed"
    lines = [f"{verb} {total / 1e9:.1f} GB"]
    lines += [f"  {size / 1e9:6.2f} GB  {label}" for label, size in sorted(s.freed.items(), key=lambda kv: -kv[1])]
    lines += [f"  refused {path}: {why}" for path, why in s.refused[:20]]
    return "\n".join(lines)


def due(now=None, state: dict | None = None) -> bool:
    state = load_state() if state is None else state
    now = time.time() if now is None else now
    try:
        return now - float(state.get("last", 0)) > INTERVAL
    except (TypeError, ValueError):
        return True


def start_detached(now=None) -> Path:
    """Mark the run, then sweep in a new session with no agent environment, so the session never waits and
    the process reaper never counts the sweep as a leftover. Returns the log path."""
    state = load_state()
    state["last"] = time.time() if now is None else now
    save_state(state)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "OPENCODE", "SHAPA_OPENCODE"))}
    env["CLAUDE_CONFIG_DIR"] = str(config_dir())
    log = state_dir() / "sweep.log"
    with open(log, "w") as out:
        subprocess.Popen([sys.executable, "-m", "shapa", "lifecycle", "sweep", "--now"], stdin=subprocess.DEVNULL,
                         stdout=out, stderr=out, env=env, start_new_session=True, cwd=str(home()))
    return log


def sweep_now(force_apply=False) -> str:
    state = load_state()
    mode = "apply" if force_apply else policy(state)
    if mode == "off":
        return "Sweep is off (SHAPA_LIFECYCLE_SWEEP=off)."
    s = run(dry_run=(mode == "dry"))
    state["last"] = time.time()
    if mode == "dry":
        state["dry_run_done"] = True
    save_state(state)
    text = report(s)
    if mode == "dry" and not os.environ.get("SHAPA_LIFECYCLE_SWEEP"):
        text += "\nThis first run only reported. The next daily run deletes; SHAPA_LIFECYCLE_SWEEP=dry|off changes that."
    return text


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="shapa lifecycle sweep", description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    for flag in ("session-start", "now", "dry-run", "apply"):
        group.add_argument("--" + flag, action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.session_start:
            if not sys.stdin.isatty():
                sys.stdin.read()
            if policy(load_state()) != "off" and due():
                first = policy(load_state()) == "dry" and not load_state().get("dry_run_done")
                log = start_detached()
                if first:
                    print(f"Disk sweep: the first run only reports what it would free ({log}); "
                          "the next daily run deletes. `shapa lifecycle sweep --dry-run` shows the plan.")
        elif args.dry_run:
            print(report(run(dry_run=True)))
        else:
            print(sweep_now(force_apply=args.apply))
    except Exception as error:  # noqa: BLE001 - never block a session over cleanup
        print(f"shapa lifecycle sweep: {error}", file=sys.stderr)
    return 0
