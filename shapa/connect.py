"""``shapa connect``: wire every detected agent harness to shapa in one command.

::

    shapa connect [--all | --harness NAME]... [--dry-run] [--check] [--uninstall]
                  [--prompt-mode append|replace|default|skip] [--shapa CMD] [--json]
                  [--no-auto-commit] [--no-mcp] [--no-host] [--no-install] [--legacy MARKER]...
                  [--mcp-server NAME]... [--allow-repo-config] [--follow-symlinks]

Pure Python (no jq, no bash): it replaces ``install.sh``'s jq path. For each harness that is detected (its binary on
PATH, or its config folder) it writes, from the compiled policy (``shapa policy compile``), the guard's pre-tool
hook (with the harness's fail-closed switch where it has one), the sandbox and permission entries, the session hooks
that read and write shapa's memory, the MCP servers, shapa's system prompt (``shapa harness install``, which keeps
its own backups) and the output style; then the host extras (a global git ignore for ``.claude``, the shared skills
link, git hooks). Per harness the modules are ``connectclaude``, ``connectothers`` (Codex, OpenCode, Gemini),
``connectmcp`` (the server table and the tier-2 harnesses) and ``connecthost``.

What is shapa's and what is not. Every hook command that runs one of shapa's own hook subcommands is replaced on every
run (a doubled, retargeted or legacy spelling cannot survive, and no hook ever runs ``shapa maintain --prune``); a
hook of anything else, every key of a settings file the policy does not manage and every entry of a list shapa
appends to stays as it was (``connecthooks``). A file that is not valid, is a symlink, is not a regular file or is
over 1 MB refuses that harness, names the file and how to recover, and is never overwritten.

Staging, backups and the lock are ``shapa harness``'s (``harness.FS``: every write is staged in memory, a dry run
stops there, a real run flushes atomically with a rollback). Before the first write the original bytes of every file
connect may touch are kept in ``$SHAPA_HOME/connect/orig`` (0600), with the hash of what connect left. ``--uninstall``
puts back, byte for byte, every file that is still as connect left it, and removes only shapa's own entries from a
file that was edited since (what it cannot take out precisely, such as a permission rule, it leaves and names). A
second run changes nothing, ``--check`` exits 1 on any difference between the files and what a run would write
(including a hook command that no longer resolves), and ``--dry-run`` prints the diff and writes nothing.
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import importlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from shapa import config, harness
from shapa.harness import FS, HarnessError

STATE_VERSION = 1
MAX_FILE = 1024 * 1024
MIN_MARKER = 4
#: The modules whose import registers a wirer (see :func:`register`).
WIRER_MODULES = ("connectclaude", "connectothers", "connectmcp", "connecthost")
#: The harnesses connect knows, by the name ``--harness`` takes. The first four also take shapa's prompt (``harness.py``).
CORE = ("claude-code", "codex", "opencode", "gemini")
TIER2 = ("cursor", "qwen-code", "factory-droid", "copilot-cli")
HARNESSES = CORE + TIER2
ALIASES = {"claude": "claude-code", "claudecode": "claude-code", "gemini-cli": "gemini", "qwen": "qwen-code",
           "droid": "factory-droid", "factory": "factory-droid", "copilot": "copilot-cli"}
BINARIES = {"claude-code": "claude", "codex": "codex", "opencode": "opencode", "gemini": "gemini", "cursor": "cursor-agent",
            "qwen-code": "qwen", "factory-droid": "droid", "copilot-cli": "copilot"}
ENV_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SPEC_DEFAULT = "shapa @ git+https://github.com/Roukh/shapa-llm.git"  # the core: hooks need no extra, and 60 s is the budget
INSTALL_TIMEOUT = 300


class ConnectError(Exception):
    """A refusal: the reason is the message, ``hint`` says how to go on."""

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


# --- paths ------------------------------------------------------------------------------------------------------

def state_path() -> Path:
    return harness.shapa_home() / "connect.json"


def orig_dir() -> Path:
    return harness.shapa_home() / "connect" / "orig"


def conf_path() -> Path:
    return harness.shapa_home() / "connect.toml"


def home() -> Path:
    return Path.home()


def sha(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


# --- options, context, results ----------------------------------------------------------------------------------

@dataclass
class Opts:
    harnesses: list[str] | None = None   # None: every detected one
    dry_run: bool = False
    check: bool = False
    uninstall: bool = False
    prompt_mode: str | None = None       # append | replace | default | skip; None keeps the stored mode of each harness
    shapa: str | None = None
    no_auto_commit: bool = False
    no_mcp: bool = False
    no_host: bool = False
    no_install: bool = False
    no_wiki: bool = False
    relocate_gitconfig: bool = False
    legacy: list[str] = field(default_factory=list)
    mcp_servers: list[str] = field(default_factory=list)
    allow_repo_config: bool = False
    follow_symlinks: bool = False
    memory: str | None = None
    runner: Callable | None = None       # run(argv, timeout) -> (rc, stdout, stderr); tests inject one
    repo: Path | None = None             # the repository whose git hooks are wired (default: the current directory)


@dataclass
class Report:
    harness: str
    action: str = "unchanged"    # wired | unchanged | removed | refused | skipped
    changes: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    reason: str = ""
    hint: str = ""
    diff: str = ""

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in ("", [])} | {"harness": self.harness, "action": self.action}


@dataclass
class Action:
    """A step that is not a file write (a harness CLI, a link): done after the files, never in a dry run or a check."""
    text: str
    fn: Callable[[], None]


class Wirer:
    """One harness (or one host extra). ``paths`` lists every file it may write, so the originals are kept before
    the first write; ``wire`` stages the files into ``ctx.fs`` and queues ``ctx.actions``; ``unwire`` stages the
    precise removal of what a run wrote (used for a file edited since)."""

    id = ""

    def detected(self, ctx: "Ctx") -> str | None:
        found = shutil.which(BINARIES.get(self.id, self.id))
        if found:
            return found
        root = self.root()
        return str(root) if root is not None and root.is_dir() else None

    def root(self) -> Path | None:
        return None

    def paths(self, ctx: "Ctx") -> list[Path]:
        return []

    def wire(self, ctx: "Ctx", report: Report) -> None:
        raise NotImplementedError

    def unwire(self, ctx: "Ctx", report: Report) -> None:
        raise NotImplementedError


WIRERS: dict[str, Wirer] = {}
EXTRAS: list[Wirer] = []


def new_fs(plan: bool, follow_symlinks: bool) -> FS:
    """The staging layer of a run. The config folder of each harness, the shapa home and the shared skills folder may be
    links (dotfile managers); a file below one is not written when a folder on the way down to it is."""
    roots = [r for w in WIRERS.values() if (r := w.root()) is not None]
    return FS(plan, follow_symlinks, [*roots, harness.shapa_home(), Path.home() / ".agents" / "skills"])


def register(wirer: Wirer, extra: bool = False) -> Wirer:
    if extra:
        EXTRAS.append(wirer)
    else:
        WIRERS[wirer.id] = wirer
    return wirer


def load_wirers() -> None:
    for name in WIRER_MODULES:
        try:
            importlib.import_module(f"shapa.{name}")
        except ModuleNotFoundError as exc:
            if exc.name != f"shapa.{name}":
                raise


class Ctx:
    def __init__(self, opts: Opts):
        self.opts = opts
        self.plan = opts.dry_run or opts.check
        self.fs = new_fs(self.plan, opts.follow_symlinks)
        self.actions: list[Action] = []
        self.invocation = "shapa"
        self.conf: dict = {}
        self._policy = None
        self.notes: list[str] = []
        self.restored: set[Path] = set()   # files an uninstall put back whole: no unwire may touch them again
        self.state: dict | None = None     # what an earlier run recorded
        self.mcp_owned: dict[str, set[str]] = {}   # MCP servers this run wrote or adopted, per harness
        self.targets: list[str] = []       # the harnesses this run is for
        self.links: dict[str, str] = {}    # symlinks this run made: path -> target
        self.githooks: list[str] = []      # git hook files this run wrote
        self.probes: dict[str, bool] = {}  # the shapa subcommands asked for, and whether the shapa hooks start has them

    def checkpoint(self):
        return (dict(self.fs.staged), {k: dict(v) for k, v in self.fs.flags.items()}, len(self.actions),
                {k: set(v) for k, v in self.mcp_owned.items()})

    def rollback(self, cp) -> None:
        """Drop what one wirer staged: a harness that refuses writes nothing of its own."""
        self.fs.staged, self.fs.flags = cp[0], cp[1]
        del self.actions[cp[2]:]
        self.mcp_owned = cp[3]

    def stage(self, path: Path, data, **kw) -> None:
        """Stage a write, unless an uninstall already put the file back to its original bytes."""
        if Path(path) in self.restored:
            return
        self.fs.stage(path, data, **kw)

    # --- the policy, read once for the user-level files (the global layer only: a repo's own layer belongs in that repo)
    def policy(self):
        if self._policy is None:
            from shapa import policy as policymod
            self._policy = policymod.load(home())
        return self._policy

    def run(self, argv: list[str], timeout: int = 10) -> tuple[int, str, str]:
        if self.opts.runner is not None:
            return self.opts.runner(argv, timeout)
        return run_process(argv, timeout)

    def which(self, name: str) -> str | None:
        return shutil.which(name)


def run_process(argv: list[str], timeout: int = 10) -> tuple[int, str, str]:
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]}: timed out after {timeout}s"
    except OSError as exc:
        return 126, "", f"{argv[0]}: {type(exc).__name__}"
    return done.returncode, done.stdout or "", done.stderr or ""


# --- the operator's connect.toml ----------------------------------------------------------------------------------

def load_conf() -> dict:
    """``$SHAPA_HOME/connect.toml``: the operator's own file, read here and never written. ``legacy_hooks`` is a list
    of text a hook command may contain to be removed as legacy; ``mcp_servers`` a list of the built-in server names
    to wire; ``[servers.NAME]`` adds a server (command, args). A broken file is an error, not a default."""
    path = conf_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConnectError(f"{path} cannot be read ({type(exc).__name__})", "fix its permissions or remove it") from None
    if len(raw) > MAX_FILE:
        raise ConnectError(f"{path} is over 1 MB", "shorten it")
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConnectError(f"{path} is not valid TOML ({exc})", "fix or remove it; nothing was changed") from None
    return data


def legacy_markers(ctx: Ctx) -> list[str]:
    items = ctx.conf.get("legacy_hooks", [])
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        raise ConnectError(f"{conf_path()}: legacy_hooks must be a list of strings", "fix it; nothing was changed")
    markers = [*items, *ctx.opts.legacy]
    short = [m for m in markers if len(m.strip()) < MIN_MARKER]
    if short:  # one or two characters would take out nearly every hook
        raise ConnectError(f"a legacy hook marker needs at least {MIN_MARKER} characters ({short[0]!r})", "name the script or command it matches; nothing was changed")
    return markers


# --- harness detection and the shapa invocation ------------------------------------------------------------------

def normalize(name: str) -> str:
    n = ALIASES.get(name.strip().lower(), name.strip().lower())
    if n not in HARNESSES:
        raise ConnectError(f"unknown harness {name!r}", f"one of: {', '.join(HARNESSES)}")
    return n


def repo_with_wiki(ctx: Ctx) -> Path | None:
    """The git work tree of the directory connect runs in, when it has a wiki of its own (``.shapa`` or ``shapa``)."""
    if ctx.opts.repo is None:  # a bare `shapa connect` touches no repository: a clone may ship a wiki of its own
        return None
    here = Path(ctx.opts.repo).resolve()
    for d in (here, *here.parents):
        if (d / ".git").exists():
            return d if any((d / w / "AGENTS.md").is_file() for w in config.WIKI_DIRNAMES) else None
    return None


def targets(ctx: Ctx) -> list[str]:
    load_wirers()
    if ctx.opts.harnesses:
        return list(dict.fromkeys(normalize(h) for h in ctx.opts.harnesses))
    return [h for h in HARNESSES if h in WIRERS and WIRERS[h].detected(ctx)]


def resolve_invocation(ctx: Ctx) -> str:
    """The text hooks and MCP servers use to start shapa: ``shapa`` when the harness will find it on its PATH, else
    an absolute path. Run through ``uvx`` the running copy is a temporary one, so a persistent one is installed
    (``uv tool install``) unless ``--no-install``; without one a hook would fail on every call."""
    if ctx.opts.shapa is not None:
        text = ctx.opts.shapa.strip()
        if not text or len(text) > 400 or any(ord(c) < 32 for c in text):
            raise ConnectError("--shapa is not a usable command", "give the command that starts shapa, e.g. /path/to/shapa")
        return text
    if shutil.which("shapa"):
        return "shapa"
    if not (ctx.opts.no_install or ctx.plan) and shutil.which("uv"):
        spec = os.environ.get("SHAPA_CONNECT_SPEC", SPEC_DEFAULT)
        rc, out, err = ctx.run(["uv", "tool", "install", "--force", spec], INSTALL_TIMEOUT)
        if rc == 0:
            if shutil.which("shapa"):
                return "shapa"
            rc, out, err = ctx.run(["uv", "tool", "dir", "--bin"], 10)
            candidate = Path(out.strip()) / "shapa" if rc == 0 and out.strip() else None
            if candidate and candidate.is_file():
                ctx.notes.append(f"installed shapa with uv; {candidate.parent} is not on PATH, so hooks use {candidate}")
                return shlex.quote(str(candidate))
        else:
            ctx.notes.append(f"uv tool install failed (exit {rc}): {err.strip()[:200]}")
    fallback = f"{shlex.quote(sys.executable)} -m shapa"
    where = "a temporary install" if re.search(r"(^|/)(uv/|archive-v|\.cache/uv|uvx|pipx/.*/tmp)", sys.executable) else "this install"
    ctx.notes.append(f"shapa is not on PATH: hooks run {where} ({sys.executable}); install it (uv tool install, pipx) "
                     "and run connect again")
    return fallback


# --- state: the originals, and what connect left -----------------------------------------------------------------

def load_state() -> dict | None:
    try:
        raw = state_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConnectError(f"{state_path()} cannot be read ({type(exc).__name__})", "remove it and run connect again") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise ConnectError(f"{state_path()} is not valid JSON", "remove it (the wired files stay as they are) and run connect again") from None
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        raise ConnectError(f"{state_path()} is not connect's state", "remove it and run connect again")
    return data


def _read(path: Path) -> bytes | None:
    """The bytes of *path*, ``None`` when there is none. Never through a symlink, never a FIFO, never over 1 MB."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConnectError(f"{path} cannot be read ({type(exc).__name__})", "it was not changed") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):  # checked before a file object is made: a folder has no read
        os.close(fd)
        raise ConnectError(f"{path} is not a regular file", "it was not changed")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ConnectError(f"{path} is over 1 MB", "it was not changed")
    return data


def load_json(ctx: Ctx, path: Path, what: str = "settings") -> tuple[dict, int | str, bool]:
    """A JSON settings file as (data, indent, ends with a newline), read through the staging layer so an earlier
    step of this run is seen. Missing or empty is an empty object. A symlink, a file over 1 MB, not UTF-8, not JSON
    (a comment-bearing file is not) or not an object is refused, naming the file and how to go on."""
    where = "fix or move the file, then run `shapa connect` again; it was not changed"
    data = ctx.fs.read(path)  # a symlink or a non-file is refused here
    if data is not None and len(data) > MAX_FILE:
        raise ConnectError(f"{path} is over 1 MB", where)
    try:
        text = None if data is None else data.decode("utf-8")
        return harness._json_load(text, path)
    except UnicodeDecodeError:
        raise ConnectError(f"{path} is not valid UTF-8", where) from None
    except RecursionError:
        raise ConnectError(f"{path} is nested too deeply to read", where) from None
    except HarnessError as exc:
        raise ConnectError(f"{path} is not a JSON object ({what}): {str(exc).split(';')[0]}", where) from None


def dump_json(data: dict, indent: int | str, newline: bool) -> str:
    return harness._json_dump(data, indent, newline)


# --- managed blocks of Markdown, and the response style -----------------------------------------------------------

STYLE_BEGIN = "<!-- BEGIN shapa-style -->"
STYLE_END = "<!-- END shapa-style -->"
STYLE_NOTE = "response-style.md"
MAX_STYLE = 20_000


def md_set(text: str | None, begin: str, end: str, body: str) -> str:
    """*text* with the block between *begin* and *end* holding *body*: replaced in place, else appended."""
    text = text or ""
    block = f"{begin}\n{body.rstrip(chr(10))}\n{end}\n"
    pattern = re.compile(rf"(?ms)\n?^{re.escape(begin)}\n.*?^{re.escape(end)}\n")
    if begin in text and end in text:
        return pattern.sub(lambda m: ("\n" if m.group(0).startswith("\n") else "") + block, text, count=1)
    if not text:
        return block
    return text + ("" if text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")) + block


def md_clear(text: str, begin: str, end: str) -> str:
    return re.compile(rf"(?ms)\n?^{re.escape(begin)}\n.*?^{re.escape(end)}\n").sub("", text, count=1)


def response_style() -> str | None:
    """The operator's response style: ``response-style.md`` in the global wiki, without its frontmatter, or ``None``.
    It is the operator's own text, read from a regular file inside the wiki and cut at 20 KB."""
    path = config.global_root() / STYLE_NOTE
    try:
        if path.is_symlink() or not path.is_file():
            return None
        raw = path.read_bytes()[:MAX_STYLE + 1].decode("utf-8", "replace")
    except OSError:
        return None
    if raw.startswith("---\n"):
        end = raw.find("\n---", 4)
        raw = raw[end + 4:] if end != -1 else raw
    text = raw.strip()
    if not text:
        return None
    return text[:MAX_STYLE].rstrip() + ("\n\n(cut)" if len(raw) > MAX_STYLE else "")


def _missing_dirs(path: Path) -> list[str]:
    out = []
    for parent in path.parents:
        if parent.exists():
            break
        out.append(str(parent))
    return out


def _check_private() -> None:
    """The folder of the kept originals is never a link: it holds copies of the operator's configs, and a run that
    cannot keep them must not start writing."""
    for folder in (harness.shapa_home() / "connect", orig_dir()):
        if folder.is_symlink():
            raise ConnectError(f"{folder} is a symbolic link: connect keeps the originals of your files there and writes nothing through a link",
                               "remove the link, then run `shapa connect` again; nothing was changed")


def _write_private(path: Path, data: bytes) -> None:
    _check_private()
    path.parent.mkdir(parents=True, exist_ok=True)
    harness._atomic_write(path, data)
    os.chmod(path, 0o600)
    if path.parent.name == "orig":  # the originals may hold a token the operator kept in a settings file
        os.chmod(path.parent, 0o700)


def snapshot(paths: list[Path], state: dict | None) -> tuple[dict, dict[str, bytes]]:
    """The original bytes of every path not already kept (a second run keeps the first run's), read now and written
    by :func:`save_state` only when the run wrote something: a run that refuses everything leaves no trace."""
    state = state or {"version": STATE_VERSION, "files": {}, "created_dirs": [], "harnesses": []}
    files = state["files"]
    pending: dict[str, bytes] = {}
    for path in dict.fromkeys(paths):
        key = str(path)
        try:
            data = _read(path)
        except ConnectError:
            continue  # a link or a non-file: the wirer that owns it refuses it, naming it
        if key in files:
            # The kept original stays the first run's. A file that is neither what the last run left nor the original
            # was edited since: the mark stays, so an uninstall takes shapa's entries out of it instead of putting the
            # old bytes back over the edit.
            rec = files[key]
            if isinstance(rec, dict) and sha(data) not in (rec.get("post_sha"), rec.get("orig_sha")):
                rec["edited"] = True
            continue
        rec = {"existed": data is not None, "orig_sha": sha(data), "post_sha": None, "orig": None}
        if data is not None:
            with contextlib.suppress(OSError):
                rec["mode"] = os.stat(path).st_mode & 0o777
        if data is not None:
            name = hashlib.sha256(key.encode()).hexdigest()[:24]
            pending[name] = data
            rec["orig"] = name
        state["created_dirs"] = list(dict.fromkeys([*state.get("created_dirs", []), *_missing_dirs(path)]))
        files[key] = rec
    return state, pending


def record_post(state: dict) -> None:
    for key, rec in state["files"].items():
        try:
            rec["post_sha"] = sha(_read(Path(key)))
        except ConnectError:
            rec["post_sha"] = None


def save_state(state: dict, pending: dict[str, bytes]) -> None:
    for name, data in pending.items():
        _write_private(orig_dir() / name, data)
    _write_private(state_path(), (json.dumps(state, indent=2, sort_keys=True) + "\n").encode())


# --- reporting ---------------------------------------------------------------------------------------------------

def _diff(fs: FS) -> str:
    out = []
    for verb, path in fs.changed():
        before = (fs.orig.get(path) or b"").decode("utf-8", "replace").splitlines(keepends=True)
        after = (fs.staged.get(path) or b"").decode("utf-8", "replace").splitlines(keepends=True)
        out += difflib.unified_diff(before, after, f"{path} (now)" if verb != "create" else "/dev/null",
                                    f"{path} (after)" if verb != "remove" else "/dev/null", n=1)
    return "".join(out)


# --- the commands ------------------------------------------------------------------------------------------------

def _resolves(program: str) -> bool:
    """Whether a program a hook starts exists: a path that is an executable file, a name that is on the PATH."""
    if "/" in program:
        return os.path.isfile(program) and os.access(program, os.X_OK)
    return shutil.which(program) is not None


def _check_hooks_resolve(ctx: Ctx, report: Report, settings_paths: list[Path]) -> None:
    from shapa import connecthooks

    for path in settings_paths:
        try:
            raw = _read(path)
        except ConnectError:
            continue
        if raw is None:
            continue
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        hooks = data.get("hooks") if isinstance(data, dict) else None
        for cmd in connecthooks.managed_commands(hooks) if isinstance(hooks, dict) else ():
            if not all(_resolves(program) for program in connecthooks.programs(cmd)):
                report.changes.append(f"unresolved hook command in {path}: {cmd[:100]}")


def tracked_paths(ctx: Ctx, names: list[str]) -> list[Path]:
    paths: list[Path] = []
    for name in names:
        paths += WIRERS[name].paths(ctx)
    if ctx.opts.prompt_mode != "skip":
        for name in names:
            if name in harness.SUPPORTED:
                paths += harness_paths(name)
        paths.append(harness.state_path())
    if not ctx.opts.no_host:
        for extra in EXTRAS:
            paths += extra.paths(ctx)
    out = []
    for p in paths:
        out += [p, p.with_name(p.name + harness.BACKUP_SUFFIX)]
    return list(dict.fromkeys(out))


def harness_paths(name: str) -> list[Path]:
    root = harness.config_root(name)
    files = {"claude-code": [root / "CLAUDE.md", root / "agents" / "shapa.md", root / "settings.json"],
             "codex": [root / "AGENTS.md", root / "config.toml"],
             "opencode": [harness.opencode_file(root)],
             "gemini": [root / "GEMINI.md"]}[name]
    return [harness.prompt_path(name), *files]


def agent_session() -> str | None:
    """The variable an agent harness sets in the shell it gives an agent, when one is set. Not a boundary by itself (the
    guard denies the command and the settings files are protected by path); it keeps a hook-less agent run honest."""
    from shapa import agentproc

    return next((name for name in agentproc.AGENT_ENV_VARS if os.environ.get(name)), None)


def run(opts: Opts) -> tuple[list[Report], int]:
    """Do the command. Returns the reports and the exit status (0 done or clean, 1 a refusal or a difference)."""
    load_wirers()
    ctx = Ctx(opts)
    try:
        if not ctx.plan and agent_session():
            raise ConnectError("`shapa connect` writes the hooks, the sandbox and the guard of every harness, which only the operator does: "
                               f"it does not run in an agent session ({agent_session()} is set)",
                               "run it yourself in your own terminal; --check and --dry-run read only and are allowed")
        harness.guard_dir(harness.shapa_home(), "the shapa home", opts.allow_repo_config)
        # nothing to do is answered before the lock, which would create the shapa home on a machine that has none
        if opts.uninstall and not state_path().exists():
            return [Report("connect", "unchanged", notes=["connect has recorded nothing: there is nothing to put back"])], 0
        if not opts.uninstall and not targets(ctx) and not (EXTRAS and not opts.no_host):
            return [Report("connect", "skipped", notes=["no agent harness detected: name one with --harness"])], 0
        with harness._lock(ctx.plan, "connect.lock"):
            ctx.conf = load_conf()
            return (_uninstall(ctx) if opts.uninstall else _connect(ctx))
    except (ConnectError, HarnessError) as exc:
        hint = getattr(exc, "hint", "")
        return [Report("connect", "refused", reason=str(exc), hint=hint)], 1
    except OSError as exc:  # a read-only home, a full disk: said, and whatever was staged has been rolled back
        where = f" ({exc.filename})" if getattr(exc, "filename", None) else ""
        return [Report("connect", "refused", reason=f"{type(exc).__name__}: {exc.strerror or exc}{where}",
                       hint="make the folder writable (or point the harness variable elsewhere) and run `shapa connect` again; "
                            "files already written were put back")], 1
    finally:
        from shapa import connecthooks

        connecthooks.EXTRA_PROGRAMS.clear()


def _prompt_install(ctx: Ctx, names: list[str]) -> list:
    """shapa's system prompt through ``shapa harness install`` (the stored mode of a harness is kept when none is asked
    for). It runs AFTER connect's own files are written: its install takes its block out and puts it back at the end of
    the file, so a second run of both leaves the same bytes only when the harness block is the last thing written."""
    opts = ctx.opts
    if opts.prompt_mode == "skip" or not any(n in harness.SUPPORTED for n in names):
        return []
    return harness.install([n for n in names if n in harness.SUPPORTED], opts.prompt_mode, dry_run=ctx.plan,
                           follow_symlinks=opts.follow_symlinks, allow_repo_config=opts.allow_repo_config)


def _merge_prompt(reports: list[Report], results: list) -> None:
    for res in results:
        r = next((x for x in reports if x.harness == res.harness), None)
        if r is None:
            continue
        if res.action == "refused":
            r.action, r.reason, r.hint = "refused", res.reason, res.hint
        else:
            r.changes += [f"prompt: {c}" for c in res.changes]
            r.notes += res.notes
            if res.action in ("installed", "updated") and r.action == "unchanged":
                r.action = "wired"


def _connect(ctx: Ctx) -> tuple[list[Report], int]:
    opts = ctx.opts
    names = targets(ctx)
    if opts.harnesses:
        missing = [n for n in names if n not in WIRERS]
        if missing:
            raise ConnectError(f"no wiring for {', '.join(missing)} in this shapa", "update shapa")
    ctx.targets = names
    ctx.invocation = resolve_invocation(ctx)
    reports: list[Report] = []
    if not names and not (EXTRAS and not opts.no_host):
        return [Report("connect", "skipped", notes=["no agent harness detected: name one with --harness"])], 0
    state = load_state()
    ctx.state = state
    from shapa import connecthooks

    connecthooks.trust(ctx.invocation, (state or {}).get("invocation"))
    state_existed = state is not None
    pending: dict[str, bytes] = {}
    if not ctx.plan:
        _check_private()
        state, pending = snapshot(tracked_paths(ctx, names), state)
    ctx.fs = new_fs(ctx.plan, opts.follow_symlinks)
    for name in names:
        report = Report(name)
        cp = ctx.checkpoint()
        try:
            root = WIRERS[name].root()
            if root is not None:  # a config folder in a repository would be committed and published with it
                harness.guard_dir(root, f"the {name} config directory", opts.allow_repo_config)
            WIRERS[name].wire(ctx, report)
        except (ConnectError, HarnessError) as exc:
            ctx.rollback(cp)
            report.action, report.reason, report.hint = "refused", str(exc), getattr(exc, "hint", "")
        reports.append(report)
    if not opts.no_host and EXTRAS:
        host = Report("host")
        for extra in EXTRAS:
            cp = ctx.checkpoint()
            try:
                extra.wire(ctx, host)
            except (ConnectError, HarnessError) as exc:
                ctx.rollback(cp)
                host.action, host.reason, host.hint = "refused", str(exc), getattr(exc, "hint", "")
        reports.append(host)
    _ensure_wiki(ctx, reports)
    changed = ctx.fs.changed()
    for verb, path in changed:
        _owner(reports, path).changes.append(f"{verb} {path}")
    for r in reports:
        if r.action != "refused":
            r.action = "wired" if r.changes else "unchanged"
    if ctx.plan:
        _merge_prompt(reports, _prompt_install(ctx, names))
        if opts.check:
            _check_hooks_resolve(ctx, reports[0] if reports else Report("connect"), _settings_files(ctx, names))
        if reports and opts.dry_run:
            reports[0].diff = _diff(ctx.fs)
    else:
        ctx.fs.flush()
        for action in ctx.actions:
            try:
                action.fn()
            except Exception as exc:  # an external CLI must not undo the files
                _owner(reports, None).notes.append(f"{action.text}: failed ({type(exc).__name__}: {str(exc)[:120]})")
        results = _prompt_install(ctx, names)
        _merge_prompt(reports, results)
        state["harnesses"] = sorted(set(state.get("harnesses", [])) | {r.harness for r in reports if r.harness in WIRERS and r.action != "refused"})
        state["invocation"] = ctx.invocation
        if state_existed or changed or any(res.action in ("installed", "updated") for res in results):
            for hid, owned_names in ctx.mcp_owned.items():
                state.setdefault("mcp", {})[hid] = sorted(owned_names)
            if ctx.links:
                state.setdefault("links", {}).update(ctx.links)
            if ctx.githooks:
                state["githooks"] = sorted({*state.get("githooks", []), *ctx.githooks})
            record_post(state)
            try:
                save_state(state, pending)
            except OSError as exc:
                raise ConnectError(f"the files were written but connect could not record them ({type(exc).__name__}: {exc.strerror})",
                                   "`shapa connect --uninstall` cannot put them back until it can; make $SHAPA_HOME writable and run connect again") from None
    for note in ctx.notes:
        (reports[0] if reports else Report("connect")).notes.append(note)
    status = 1 if any(r.action == "refused" for r in reports) else 0
    if opts.check and any(r.changes for r in reports):
        status = 1
    return reports, status


def _ensure_wiki(ctx: Ctx, reports: list[Report]) -> None:
    """A machine with no global wiki gets one (``shapa init --global``), which the hooks need to say anything; one that
    has a wiki is left alone. An uninstall never removes a wiki: it is the operator data."""
    if ctx.opts.no_wiki or not reports:
        return
    target = Path(ctx.opts.memory).expanduser() if ctx.opts.memory else config.global_root()
    if (target / config.WIKI_MARKER).is_file() and (not ctx.opts.memory or config.global_root() == target):
        return
    reports[0].changes.append(f"create the global wiki at {target} (shapa init --global)")
    if not ctx.plan:
        argv = [*shlex.split(ctx.invocation), "init", "--global", str(target)]

        def do() -> None:
            rc, _, err = ctx.run(argv, 60)
            if rc != 0:
                raise RuntimeError(f"exit {rc}: {err.strip()[:120]}")
        ctx.actions.append(Action("init the global wiki", do))


def _settings_files(ctx: Ctx, names: list[str]) -> list[Path]:
    out = []
    for n in names:
        out += [p for p in WIRERS[n].paths(ctx) if p.name in ("settings.json", "hooks.json")]
    return out


def _owner(reports: list[Report], path) -> Report:
    p = str(path) if path else ""
    for r in reports:
        if r.harness in WIRERS and r.harness != "host" and p and WIRERS[r.harness].root() is not None \
                and p.startswith(str(WIRERS[r.harness].root())):
            return r
    return next((r for r in reports if r.harness == "host"), reports[0])


ORIG_NAME = re.compile(r"[0-9a-f]{24}\Z")


def managed_paths(ctx: Ctx) -> set[str]:
    """Every file connect can write on this machine, as the paths it would record: what an uninstall may act on. The
    state file is the operator's record, but it is a file an agent might reach, so it never names a path to delete or
    overwrite that connect does not manage itself."""
    import dataclasses

    wide = Ctx(dataclasses.replace(ctx.opts, relocate_gitconfig=True, prompt_mode=None, no_host=False))
    wide.targets = list(WIRERS)
    wide.invocation = ctx.invocation
    wide.conf = ctx.conf
    return {str(p) for p in tracked_paths(wide, list(WIRERS))}


def _uninstall(ctx: Ctx) -> tuple[list[Report], int]:
    state = load_state()
    ctx.state = state
    refused_paths: list[str] = []
    if state is not None:
        allowed = managed_paths(ctx)
        for key in [k for k in state["files"] if k not in allowed or not isinstance(state["files"][k], dict)
                    or (state["files"][k].get("existed") and not ORIG_NAME.match(str(state["files"][k].get("orig"))))]:
            refused_paths.append(key)
            del state["files"][key]
    names = [n for n in (targets(ctx) if ctx.opts.harnesses else (state or {}).get("harnesses", [])) if n in WIRERS]
    ctx.targets = names
    reports = [Report(n) for n in names]
    host = Report("host")
    restored: list[str] = []
    left: list[str] = []
    modes: dict[Path, int] = {}
    if state is None:
        reports.append(Report("connect", "unchanged", notes=["connect has recorded nothing: there is nothing to put back"]))
        names = names or []
    ctx.invocation = ctx.opts.shapa or (state or {}).get("invocation") or "shapa"
    from shapa import connecthooks

    connecthooks.trust(ctx.invocation, (state or {}).get("invocation"))
    # 1. every file still as connect left it goes back to its original bytes (or is deleted when there was none)
    for key, rec in (state or {}).get("files", {}).items():
        path = Path(key)
        cur = _read(path)
        if sha(cur) == rec.get("post_sha") and rec.get("post_sha") != rec.get("orig_sha") and not rec.get("edited"):
            data = None
            if rec.get("existed"):
                orig = orig_dir() / str(rec.get("orig"))
                data = _read(orig)
                if data is None or sha(data) != rec.get("orig_sha"):
                    raise ConnectError(f"the kept original of {path} is gone or changed", "restore it by hand from its .shapa-bak")
            ctx.fs.stage(path, data)
            ctx.restored.add(path)
            restored.append(key)
            if rec.get("existed") and isinstance(rec.get("mode"), int):
                modes[path] = rec["mode"]
        elif sha(cur) != rec.get("orig_sha"):
            left.append(key)
    # 2. a file edited since: only shapa's own entries come out, through each wirer's unwire
    for name in names:
        rep = next(r for r in reports if r.harness == name)
        try:
            WIRERS[name].unwire(ctx, rep)
        except (ConnectError, HarnessError) as exc:
            rep.action, rep.reason, rep.hint = "refused", str(exc), getattr(exc, "hint", "")
    for extra in EXTRAS if state else ():
        try:
            extra.unwire(ctx, host)
        except (ConnectError, HarnessError) as exc:
            host.action, host.reason = "refused", str(exc)
    changed = ctx.fs.changed()
    for verb, path in changed:
        _owner(reports + [host], path).changes.append(f"{verb} {path}")
    if ctx.plan:
        if reports:
            reports[0].diff = _diff(ctx.fs)
    else:
        ctx.fs.flush()
        for path, mode in modes.items():  # a file that was deleted and is back gets its own permissions again
            with contextlib.suppress(OSError):
                os.chmod(path, mode)
        prompt = harness.uninstall([n for n in names if n in harness.SUPPORTED], follow_symlinks=ctx.opts.follow_symlinks,
                                   allow_repo_config=ctx.opts.allow_repo_config) if names else []
        for res in prompt:
            r = next((x for x in reports if x.harness == res.harness), None)
            if r is not None and res.changes:
                r.changes += [f"prompt: {c}" for c in res.changes]
        for action in ctx.actions:
            with contextlib.suppress(Exception):
                action.fn()
        if state is not None:
            _finish_uninstall(state, left)
    for r in reports:
        if r.action != "refused":
            r.action = "removed" if r.changes or r.harness in (state or {}).get("harnesses", []) else "unchanged"
    reports.append(host) if host.changes or host.action == "refused" else None
    if refused_paths and reports:
        reports[0].notes.append("connect.json names a file connect does not manage, left alone: " + ", ".join(refused_paths[:5]))
    if left:
        reports[0].notes.append(f"edited since connect, so only shapa's own entries were taken out: {', '.join(left)}; "
                                f"what connect cannot take out precisely (permission rules, sandbox entries) stays")
    return reports, 1 if any(r.action == "refused" for r in reports) else 0


def _finish_uninstall(state: dict, left: list[str]) -> None:
    keep = orig_dir()
    if left:  # the originals of what was edited since are the only way back: keep them, named
        target = keep.parent / "orig.kept"
        with contextlib.suppress(OSError):
            if target.exists():
                shutil.rmtree(target)
            os.replace(keep, target)
    else:
        shutil.rmtree(keep, ignore_errors=True)
        with contextlib.suppress(OSError):
            keep.parent.rmdir()
    with contextlib.suppress(OSError):
        state_path().unlink()
    for d in sorted(state.get("created_dirs", []), key=len, reverse=True):
        with contextlib.suppress(OSError):
            Path(d).rmdir()


# --- the command line --------------------------------------------------------------------------------------------

def render(reports: list[Report], opts: Opts, status: int) -> str:
    verb = {"wired": "wired", "unchanged": "unchanged", "removed": "removed", "refused": "REFUSED", "skipped": "skipped"}
    lines = []
    for r in reports:
        lines.append(f"{r.harness}: {verb[r.action]}" + (f" - {r.reason}" if r.reason else ""))
        for c in r.changes:
            lines.append(f"  {'would ' if opts.dry_run else ''}{c}")
        if r.hint:
            lines.append(f"  how to go on: {r.hint}")
        for n in r.notes:
            lines.append(f"  note: {n}")
        if r.diff:
            lines.append(r.diff.rstrip("\n"))
    if opts.check:
        lines.append("connect is clean: nothing differs" if status == 0 else "connect found a difference: run `shapa connect`")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="shapa connect", description="Wire every detected agent harness to shapa.")
    p.add_argument("--all", action="store_true", help="every detected harness (the default)")
    p.add_argument("--harness", action="append", default=None, metavar="NAME", help=f"one of: {', '.join(HARNESSES)} (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="print the diff, write nothing")
    p.add_argument("--check", action="store_true", help="exit 1 when anything differs from what a run would write")
    p.add_argument("--uninstall", action="store_true", help="put back every file byte for byte, or take shapa's entries out")
    p.add_argument("--prompt-mode", choices=("append", "replace", "default", "skip"), default=None,
                   help="the system prompt: append (the default for a harness not wired before), replace, default or skip")
    p.add_argument("--shapa", help="the command hooks use to start shapa (default: shapa on PATH, else installed with uv)")
    p.add_argument("--no-auto-commit", action="store_true", help="wire no `shapa commit --hook`")
    p.add_argument("--no-mcp", action="store_true", help="register no MCP server")
    p.add_argument("--mcp-server", action="append", default=[], metavar="NAME", help="also wire this built-in MCP server")
    p.add_argument("--no-host", action="store_true", help="skip the host extras (git ignore, skills link, git hooks)")
    p.add_argument("--no-install", action="store_true", help="never run uv to install shapa")
    p.add_argument("--relocate-gitconfig", action="store_true", help="move ~/.gitconfig to ~/.config/git/config (undone by --uninstall)")
    p.add_argument("--legacy", action="append", default=[], metavar="TEXT", help="a hook command containing TEXT is removed")
    p.add_argument("--memory", help="the global wiki to connect (default: the current one)")
    p.add_argument("--no-wiki", action="store_true", help="do not create a global wiki when there is none")
    p.add_argument("--repo", help="the repository whose git hooks are wired (default: the current directory)")
    p.add_argument("--allow-repo-config", action="store_true")
    p.add_argument("--follow-symlinks", action="store_true")
    p.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.check and args.uninstall:
        print("shapa: --check and --uninstall do not go together", file=sys.stderr)
        sys.exit(2)
    opts = Opts(harnesses=args.harness, dry_run=args.dry_run, check=args.check, uninstall=args.uninstall,
                prompt_mode=args.prompt_mode, shapa=args.shapa, no_auto_commit=args.no_auto_commit, no_mcp=args.no_mcp,
                no_host=args.no_host, no_install=args.no_install, relocate_gitconfig=args.relocate_gitconfig, no_wiki=args.no_wiki, repo=Path(args.repo) if args.repo else None, legacy=args.legacy, mcp_servers=args.mcp_server,
                allow_repo_config=args.allow_repo_config, follow_symlinks=args.follow_symlinks, memory=args.memory)
    reports, status = run(opts)
    if args.json:
        print(json.dumps({"ok": status == 0, "reports": [r.as_dict() for r in reports]}, indent=2))
    else:
        print(render(reports, opts, status))
    sys.exit(status)
