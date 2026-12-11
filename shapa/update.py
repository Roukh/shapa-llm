"""``shapa update`` - the manual steps after a merge, as one command, on a laptop or a server.

::

    shapa update [--dry-run] [--local] [--yes] [--json] [--checkout DIR] [--trust WIKI] [--url URL]

Six steps, in order. Each is idempotent, each reports ``done``, ``skipped`` (with a one-line reason) or
``failed``, and the exit status is 0 only when nothing failed (2: refused to start).

1. ``cli``     reinstall the CLI: from this shapa-llm checkout (``uv tool install --force '.[semantic,mcp]'``)
               when run inside one or given ``--checkout``, else ``uv tool upgrade shapa``; then re-execute
               into the new install, so the remaining steps run the new code.
2. ``harness`` rewire the hooks (the checkout's ``install.sh``, MCP and prompts left to the next line) and the
               harness prompts (``shapa harness install``, which keeps each harness's stored mode).
3. ``wikis``   ``shapa upgrade`` every trusted registered wiki, a check first, then the mechanical changes.
4. ``worker``  only with a ``hosted/`` directory, a Wrangler config and Cloudflare credentials: create a missing
               Worker secret, deploy, and when the server has no second factor, run the enrolment window
               (deploy open, ``shapa remote totp enroll``, deploy closed - the close always runs).
5. ``sync``    ``shapa remote sync`` for every trusted wiki that already has a sync state.
6. ``doctor``  ``shapa doctor``.

A registered wiki is trusted to upgrade or sync only when it is the global wiki, or the operator initialised
or upgraded it, or names it with ``--trust``: the registry also holds every wiki a session merely opened, and
a cloned third-party repo may ship one (a sync state is no proof: the sync hook creates one for every repo a
session opens). A wiki path that is a symlink, is another user's, or is gone is refused with its reason, and
so is a wiki whose managed files (AGENTS.md, placement.md, .gitignore, .gitattributes) are symlinks. The same
rule keeps the checkout trusted: ``uv tool install`` builds the project, so only a checkout whose git origin
is the shapa-llm repository (or one named with ``--checkout``) is installed from.

Secrets: a generated Worker secret goes to ``wrangler secret put`` on stdin only; the owner key comes from
``$SHAPA_OWNER_KEY`` or a hidden prompt and is never generated, shown or put in argv. Every line a command
prints is cleaned of the secret values this run holds before it is kept. A child process gets the
environment minus the secrets it does not use (``child_env``): the owner key only reaches the enrolment,
the Cloudflare credentials only Wrangler. A child shapa runs with ``-P`` so a ``shapa/`` package in the
working directory is never imported.

The re-exec into the new install carries the confirmation as a one-time token (``issue_confirmation``: a
file in the private sync directory plus its name in the environment), not as a flag: ``--after-install``
without a live token is refused.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets as _secrets
import shlex
import shutil
import signal
import stat as _stat
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from shapa import __version__, config, db, redact, registry, remote, remotesync, syncstate
from shapa.remotehttp import Client, RemoteError, check_url, clean_text

#: The git origins (``host/owner/repo``) whose checkout ``uv tool install`` may build without being told.
TRUSTED_ORIGINS = ("github.com/Roukh/shapa-llm",)
EXTRAS = "semantic,mcp"
STEPS = ("cli", "harness", "wikis", "worker", "sync", "doctor")
STATUSES = ("done", "skipped", "failed", "planned")
PRIOR_ENV = "SHAPA_UPDATE_PRIOR"
CONFIRM_ENV = "SHAPA_UPDATE_CONFIRMED"
CONFIRM_DIR = "update-confirm"
CONFIRM_TTL = 300
_TOKEN = re.compile(r"^[0-9a-f]{32}$")
OWNER_KEY = "SHAPA_OWNER_KEY"
TOTP_KEY = "SHAPA_TOTP_KEY"
ENROLL_NAME = "SHAPA_TOTP_ENROLL"
ENROLL_VAR = f"{ENROLL_NAME}:open"
#: Environment names (or prefixes) a child never inherits unless it is named in ``keep``.
_SECRET_ENV = (OWNER_KEY, "SHAPA_TOTP_", "CLOUDFLARE_", "CF_API_", "SHAPA_MCP_TOKEN", PRIOR_ENV, CONFIRM_ENV)
#: What Wrangler authenticates with; every other secret stays out of its environment.
WRANGLER_ENV = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL")
MIN_SECRET = 32
CONFIG_TIMEOUT = 900
CLOSE_ATTEMPTS = 3
#: A deploy returns before the Durable Object serves the new version, so the enrolment waits for the Worker to say
#: its window is open: this long in all, asking this often.
WINDOW_WAIT_S = 90
WINDOW_POLL_S = 2
#: Hosts the hooks of these harnesses are wired for by ``install.sh`` (the others only need their prompt).
HOOK_HARNESSES = (("claude", "claude-code"), ("codex", "codex"), ("opencode", "opencode"))
_SECRET_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_WORKERS_DEV = re.compile(r"https://[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.workers\.dev")


# --- plumbing --------------------------------------------------------------------------------

@dataclass
class Proc:
    rc: int
    out: str = ""
    err: str = ""


class Runner:
    """Runs one external command: an argument list, never a shell. ``capture=False`` hands the terminal to the
    child (the enrolment shows its seed there and nowhere else)."""

    def run(self, argv: list[str], *, cwd=None, input: str | None = None, env: dict | None = None,
            capture: bool = True, timeout: int = CONFIG_TIMEOUT) -> Proc:
        extra = {"input": input} if input is not None else ({"stdin": subprocess.DEVNULL} if capture else {})
        try:
            done = subprocess.run(argv, cwd=cwd, env=env, text=True, timeout=timeout, check=False,
                                  stdout=subprocess.PIPE if capture else None,
                                  stderr=subprocess.PIPE if capture else None, **extra)
        except FileNotFoundError:
            return Proc(127, "", f"{argv[0]}: not found")
        except subprocess.TimeoutExpired:
            return Proc(124, "", f"{argv[0]}: timed out after {timeout}s")
        except OSError as exc:
            return Proc(126, "", f"{argv[0]}: {type(exc).__name__}")
        return Proc(done.returncode, done.stdout or "", done.stderr or "")


class Redactor:
    """Holds the secret values of this run (generated, typed or from the environment) and removes them, and
    anything shaped like a credential, from every text before it is kept or shown."""

    def __init__(self, environ: dict | None = None):
        self.values: set[str] = set()
        for name in (OWNER_KEY, "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_KEY", "SHAPA_TOTP_CODE"):
            self.add((environ or {}).get(name, ""))

    def add(self, value) -> None:
        if isinstance(value, str) and len(value.strip()) >= 6:
            self.values.add(value.strip())

    def clean(self, text, limit: int = 300) -> str:
        text = str(text)
        for value in sorted(self.values, key=len, reverse=True):
            text = text.replace(value, "[redacted]")
        return clean_text(redact.redact(text), limit)


@dataclass
class Opts:
    dry_run: bool = False
    local: bool = False
    yes: bool = False
    json: bool = False
    checkout: str | None = None
    trust: list[str] = field(default_factory=list)
    url: str | None = None
    after_install: bool = False
    allow_repo_config: bool = False


@dataclass
class StepResult:
    name: str
    status: str
    reason: str = ""
    details: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"name": self.name, "status": self.status, "reason": self.reason, "details": self.details}


@dataclass
class Ctx:
    opts: Opts
    cwd: Path
    redactor: Redactor
    runner: Runner = field(default_factory=Runner)
    environ: dict = field(default_factory=lambda: dict(os.environ))
    interactive: bool = False
    which: Callable[[str], str | None] = shutil.which
    prompt_secret: Callable[[str], str | None] = lambda label: _getpass(label)
    confirm: Callable[[str], bool] = lambda question: _ask(question)
    exec_fn: Callable[[str, list[str], dict], None] = lambda exe, argv, env: os.execve(exe, argv, env)
    cache: dict = field(default_factory=dict)
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic

    def clean(self, text, limit: int = 300) -> str:
        return self.redactor.clean(text, limit)

    def child_env(self, keep: tuple[str, ...] = ()) -> dict:
        """This run's environment for a child, without the secrets it was not named to receive."""
        return {k: v for k, v in self.environ.items() if k in keep or not k.startswith(_SECRET_ENV)}

    def tail(self, proc: Proc, lines: int = 4) -> str:
        text = (proc.err.strip() or proc.out.strip()).splitlines()[-lines:]
        return self.clean(" | ".join(t.strip() for t in text if t.strip()), 400)


def _getpass(label: str) -> str | None:
    try:
        return getpass.getpass(label)
    except (EOFError, KeyboardInterrupt):
        return None


def _ask(question: str) -> bool:
    try:
        return input(question).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def _skip(name: str, reason: str) -> StepResult:
    return StepResult(name, "skipped", reason)


def shapa_argv(*args: str) -> list[str]:
    """A child ``shapa``: ``-P`` keeps the working directory off ``sys.path``, so a cloned repo that ships a
    ``shapa/`` package is never imported with the operator's environment."""
    return [sys.executable, "-P", "-m", "shapa", *args]


# --- the confirmation that travels through the re-exec -------------------------------------------------

def _confirm_dir() -> Path:
    return syncstate.remote_dir() / CONFIRM_DIR


def issue_confirmation() -> str:
    """Record that the operator confirmed this run: a token, and a 0600 file of that name in a 0700 directory
    that only this user can write. Raises OSError when it cannot."""
    d = _confirm_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = _secrets.token_hex(16)
    fd = os.open(d / token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    return token


def consume_confirmation(token) -> bool:
    """True once for a token this user issued in the last few minutes; the file is deleted as it is read."""
    if not isinstance(token, str) or not _TOKEN.match(token):
        return False
    path = _confirm_dir() / token
    try:
        st = os.lstat(path)
        fresh = time.time() - st.st_mtime <= CONFIRM_TTL
        mine = not hasattr(os, "getuid") or st.st_uid == os.getuid()
        os.unlink(path)  # spent, whatever the answer
    except OSError:
        return False
    return fresh and mine and _stat.S_ISREG(st.st_mode)


# --- the checkout and the wikis we trust ---------------------------------------------------------

def find_checkout(ctx: Ctx) -> tuple[Path | None, str]:
    """The shapa-llm checkout to install and deploy from, with the reason when there is none. ``--checkout`` is
    the operator's word; otherwise the git top level of the cwd must have this project's name and a trusted
    origin, because installing builds that directory's code."""
    if "checkout" in ctx.cache:
        return ctx.cache["checkout"]
    named = ctx.opts.checkout is not None
    if named:
        root = Path(ctx.opts.checkout).expanduser()
    else:
        root = next((p for p in (ctx.cwd, *ctx.cwd.parents) if (p / ".git").exists()), None)
    found: tuple[Path | None, str]
    if root is None:
        found = (None, "the working directory is not in a git checkout")
    else:
        found = _check_checkout(root, named)
    ctx.cache["checkout"] = found
    return found


def _check_checkout(root: Path, named: bool) -> tuple[Path | None, str]:
    try:
        root = root.resolve()
        meta = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, f"{root} has no readable pyproject.toml"
    if meta.get("project", {}).get("name") != "shapa" or not (root / "shapa" / "cli.py").is_file():
        return None, f"{root} is not a shapa-llm checkout"
    if not named:
        origin = remotesync.git_origin(root / ".shapa")
        if origin not in TRUSTED_ORIGINS:
            return None, (f"{root} has the shapa project but its git origin is {origin or 'unset'}, not "
                          f"{TRUSTED_ORIGINS[0]}; pass --checkout {root} to build it")
    return root, ""


@dataclass
class Wiki:
    path: str
    trusted: bool
    reason: str = ""


def classify_wiki(path: str, entry: dict, ctx: Ctx) -> Wiki:
    """Whether the wiki registered at *path* may be upgraded and synced by an unattended command."""
    p = Path(path)
    if not p.is_absolute():
        return Wiki(path, False, "the registry path is not absolute")
    if not p.exists():
        return Wiki(path, False, "gone (`shapa upgrade --all` drops it from the registry)")
    if _same(p, config.global_root()):  # the operator's own pointer: a symlink there is theirs
        return Wiki(path, registry.is_wiki(p), "" if registry.is_wiki(p) else "no AGENTS.md: not a wiki")
    if p.is_symlink() or os.path.realpath(p) != str(p):
        return Wiki(path, False, f"a symlink to {os.path.realpath(p)}: register the real path")
    if not registry.is_wiki(p):
        return Wiki(path, False, "no AGENTS.md: not a wiki")
    if hasattr(os, "getuid") and p.stat().st_uid != os.getuid():
        return Wiki(path, False, "owned by another user")
    via = str(entry.get("via", ""))
    if via in ("init", "upgrade", "import-memri"):
        return Wiki(path, True)
    if any(_same(p, Path(t).expanduser()) for t in ctx.opts.trust):
        return Wiki(path, True)
    return Wiki(path, False, f"registered by {via or 'a session'} only, never initialised or upgraded by you "
                             f"(a sync state proves nothing: the sync hook makes one for every repo a session "
                             f"opens): check the repo, then `shapa update --trust {path}`")


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _state_file(root: Path, rdir: Path) -> Path:
    return syncstate.state_path(rdir, db.db_path(root))


def wikis(ctx: Ctx) -> list[Wiki]:
    if "wikis" not in ctx.cache:
        entries = dict(registry.load())
        entries.setdefault(os.path.realpath(config.global_root()), {"via": "global"})
        ctx.cache["wikis"] = [classify_wiki(p, e, ctx) for p, e in sorted(entries.items())]
    return ctx.cache["wikis"]


# --- 1. the CLI ----------------------------------------------------------------------------------

def step_cli(ctx: Ctx) -> StepResult:
    uv = ctx.which("uv")
    if not uv:
        return _skip("cli", "uv not found on PATH: update shapa with the tool that installed it")
    checkout, why = find_checkout(ctx)
    if checkout:
        argv, cwd, label = [uv, "tool", "install", "--force", f".[{EXTRAS}]"], checkout, f"from {checkout}"
    else:
        listed = ctx.runner.run([uv, "tool", "list"], env=ctx.child_env())
        if not any(line.startswith("shapa ") for line in listed.out.splitlines()):
            return _skip("cli", f"shapa is not a uv tool here, and {why}")
        argv, cwd, label = [uv, "tool", "upgrade", "shapa"], None, "from the package index"
    shown = " ".join(argv[1:])
    if ctx.opts.dry_run:
        return StepResult("cli", "planned", details=[f"uv {shown}  ({label}), then re-execute into the new install"])
    proc = ctx.runner.run(argv, cwd=cwd, env=ctx.child_env())
    if proc.rc != 0:
        return StepResult("cli", "failed", f"uv {shown} exited {proc.rc}: {ctx.tail(proc)}")
    return StepResult("cli", "done", f"reinstalled {label}", [f"uv {shown}"])


def installed_shapa(ctx: Ctx) -> str | None:
    """The absolute path of the ``shapa`` that uv just installed (``uv tool dir --bin``), never the first
    ``shapa`` on PATH, which anything earlier on PATH could be."""
    uv = ctx.which("uv")
    if not uv:
        return None
    proc = ctx.runner.run([uv, "tool", "dir", "--bin"], env=ctx.child_env())
    lines = proc.out.strip().splitlines() if proc.rc == 0 else []
    if not lines:
        return None
    exe = Path(lines[-1].strip()) / ("shapa.exe" if os.name == "nt" else "shapa")
    if exe.is_absolute() and exe.is_file() and os.access(exe, os.X_OK):
        return str(exe)
    return None


def reexec(ctx: Ctx, results: list[StepResult]) -> str:
    """Replace this process with the new install's ``shapa update --after-install``; the steps so far travel in
    the environment. Returns why it did not, or "" (only a test's exec returns)."""
    exe = installed_shapa(ctx)
    if not exe:
        return "the reinstalled `shapa` was not found in uv's tool bin directory; the remaining steps ran " \
               "with the previous code"
    o = ctx.opts
    argv = [exe, "update", "--after-install"]
    argv += [f for f, on in (("--local", o.local), ("--yes", o.yes), ("--json", o.json),
                             ("--allow-repo-config", o.allow_repo_config)) if on]
    for flag, value in (("--checkout", o.checkout), ("--url", o.url)):
        if value:
            argv += [flag, value]
    for t in o.trust:
        argv += ["--trust", t]
    env = dict(ctx.environ)
    env[PRIOR_ENV] = json.dumps([r.as_dict() for r in results])
    try:
        env[CONFIRM_ENV] = issue_confirmation()  # what the operator confirmed here, handed on once
    except OSError as exc:
        return f"could not record the confirmation ({type(exc).__name__}); the remaining steps ran with the " \
               "previous code"
    sys.stdout.flush()
    try:
        ctx.exec_fn(exe, argv, env)
    except OSError as exc:
        consume_confirmation(env[CONFIRM_ENV])  # nobody will use it
        return f"could not re-execute ({type(exc).__name__}); the remaining steps ran with the previous code"
    return ""


def read_prior(environ: dict) -> list[StepResult]:
    """The steps the previous process finished, from its environment; anything off-shape is dropped."""
    raw = environ.pop(PRIOR_ENV, None)
    out: list[StepResult] = []
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        return out
    for item in items[: len(STEPS)] if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("name") not in STEPS or item.get("status") not in STATUSES:
            continue
        details = item.get("details")
        out.append(StepResult(item["name"], item["status"], clean_text(item.get("reason", ""), 400),
                              [clean_text(d, 300) for d in details[:50]] if isinstance(details, list) else []))
    return out


# --- 2. hooks and harness prompts ---------------------------------------------------------------------

def step_harness(ctx: Ctx) -> StepResult:
    from shapa import harness

    details: list[str] = []
    failed: list[str] = []
    checkout, _ = find_checkout(ctx)
    install_sh = checkout / "install.sh" if checkout else None
    plan = ctx.opts.dry_run
    hooked = False
    if install_sh and install_sh.is_file() and ctx.which("bash") and ctx.which("jq"):
        flags = ["--prompt-mode", "skip", "--no-mcp", "--no-obsidian", "--no-embeddings",
                 "--memory", str(config.global_root())]
        settings = harness.config_root("claude-code") / "settings.json"
        try:
            if "commit --hook" not in settings.read_text(encoding="utf-8"):
                flags.append("--no-auto-commit")  # a wiring the operator left out stays out
        except OSError:
            pass
        for short, full in HOOK_HARNESSES:
            if not harness.detected(full):
                continue
            argv = ["bash", str(install_sh), "--harness", short, *flags]
            hooked = True
            if plan:
                details.append(f"hooks: install.sh --harness {short} (cwd {checkout})")
                continue
            # cwd is the trusted checkout: install.sh registers its wiki
            proc = ctx.runner.run(argv, cwd=checkout, env=ctx.child_env())
            if proc.rc == 0:
                details.append(f"hooks: install.sh --harness {short}")
            else:
                failed.append(f"hooks {short}: install.sh exited {proc.rc}: {ctx.tail(proc)}")
    else:
        details.append("hooks: skipped (needs the checkout's install.sh, bash and jq)")
    try:
        results = harness.install(None, None, dry_run=plan, allow_repo_config=ctx.opts.allow_repo_config)
    except harness.HarnessError as exc:
        failed.append(f"prompts: {ctx.clean(exc)}")
        results = []
    for r in results:
        line = f"prompts {r.harness}: {r.action}" + (f" (mode {r.mode})" if r.mode else "")
        if r.action == "refused":
            more = ctx.clean(r.hint) if r.hint else ("pass --allow-repo-config if that is intended"
                                                     if "git work tree" in r.reason else "")
            failed.append(f"{line}: {ctx.clean(r.reason)}" + (f" - {more}" if more else ""))
        else:
            details.append(line)
    if not results and not hooked and not failed:
        return _skip("harness", "no agent harness detected, and no checkout to wire hooks from")
    if failed:
        return StepResult("harness", "failed", "; ".join(failed), details)
    return StepResult("harness", "planned" if plan else "done", details=details)


# --- 3. the wikis ------------------------------------------------------------------------------------

def step_wikis(ctx: Ctx) -> StepResult:
    from shapa import skillmirror, upgrade

    details: list[str] = []
    failed: list[str] = []
    trusted = gone = 0
    for w in wikis(ctx):
        if not w.trusted:
            if w.reason.startswith("gone"):
                gone += 1  # one line for all of them: a long-lived registry holds many
            else:
                details.append(f"skipped {w.path}: {w.reason}")
            continue
        trusted += 1
        try:
            check = upgrade.upgrade_wiki(w.path, check=True)
            if check.status == "refused":  # a managed file is a symlink: the operator has to look
                failed.append(f"{w.path}: {check.work[0].message} ({', '.join(check.work[0].files)})")
                continue
            if check.status in ("ahead", "missing", "not-a-wiki"):
                details.append(f"skipped {w.path}: {check.status}"
                               + (" (written by a newer shapa)" if check.status == "ahead" else ""))
                continue
            changed = ", ".join(check.mechanical) or "nothing mechanical"
            if ctx.opts.dry_run:
                details.append(f"would upgrade {w.path}: {check.status}, {changed}")
                continue
            report = upgrade.upgrade_wiki(w.path) if check.mechanical or check.status == "behind" else check
            todo = f", {len(report.work)} item(s) need the shapa-upgrade skill" if report.work else ""
            details.append(f"{report.status} {w.path}: {changed}{todo}")
        except Exception as exc:  # one wiki must not stop the rest, and never silently
            failed.append(f"{w.path}: {type(exc).__name__}")
    if gone:
        details.append(f"skipped {gone} registered path(s) that no longer exist (`shapa upgrade --all` drops them)")
    if not trusted:
        return StepResult("wikis", "skipped", "no trusted registered wiki", details)
    if not ctx.opts.dry_run:
        # the skill libraries, as `shapa upgrade` mirrors them: from a trusted repo wiki's checkout, never the cwd's
        homes = [Path(w.path).parent for w in wikis(ctx) if w.trusted and Path(w.path).name in config.WIKI_DIRNAMES]
        for home in homes or [config.global_root()]:
            try:
                skillmirror.auto(cwd=home)  # gated by a fingerprint: usually a no-op
            except Exception:
                pass
    if failed:
        return StepResult("wikis", "failed", "; ".join(failed), details)
    return StepResult("wikis", "planned" if ctx.opts.dry_run else "done", details=details)


# --- 4. the Worker ---------------------------------------------------------------------------------

def jsonc_loads(text: str):
    """Parse JSON with comments and trailing commas (a Wrangler config)."""
    out: list[str] = []
    i, n, in_str = 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 1
        else:
            out.append(c)
        i += 1
    flat = "".join(out)
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", flat))


def required_secrets(hosted: Path) -> list[str]:
    """``secrets.required`` of the tracked config and of the deploy config, together. Raises ValueError."""
    names: list[str] = []
    for fname in ("wrangler.jsonc", "wrangler.deploy.jsonc"):
        path = hosted / fname
        if not path.is_file():
            continue
        try:
            listed = jsonc_loads(path.read_text(encoding="utf-8")).get("secrets", {}).get("required", [])
        except (OSError, ValueError, AttributeError) as exc:
            raise ValueError(f"{fname} is not readable JSON with comments ({type(exc).__name__})") from None
        names += [n for n in listed if isinstance(n, str) and _SECRET_NAME.match(n)]
    return list(dict.fromkeys(names))


def enroll_var_configs(hosted: Path) -> list[str]:
    """The Wrangler configs in *hosted* that set ``SHAPA_TOTP_ENROLL`` in ``vars`` (top level, or in any
    ``env.*``). Raises ValueError for a config that does not parse."""
    found: list[str] = []
    for fname in ("wrangler.jsonc", "wrangler.deploy.jsonc"):
        path = hosted / fname
        if not path.is_file():
            continue
        try:
            conf = jsonc_loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"{fname} is not readable JSON with comments ({type(exc).__name__})") from None
        envs = conf.get("env") if isinstance(conf, dict) else None
        scopes = [conf, *(e for e in envs.values() if isinstance(e, dict))] if isinstance(envs, dict) \
            else ([conf] if isinstance(conf, dict) else [])
        if any(isinstance(s.get("vars"), dict) and ENROLL_NAME in s["vars"] for s in scopes):
            found.append(fname)
    return found


def parse_secret_names(out: str) -> set[str] | None:
    """The names in ``wrangler secret list``'s JSON, or None when the output holds no such list."""
    dec = json.JSONDecoder()
    for m in re.finditer(r"(?m)^\[", out):
        try:
            data, _ = dec.raw_decode(out[m.start():])
        except ValueError:
            continue
        if isinstance(data, list) and all(isinstance(d, dict) and isinstance(d.get("name"), str) for d in data):
            return {d["name"] for d in data}
    return None


def _wr(ctx: Ctx, hosted: Path, args: list[str], **kw) -> Proc:
    return ctx.runner.run(["npx", "--no-install", "wrangler", *args], cwd=hosted,
                          env=ctx.child_env(keep=WRANGLER_ENV), **kw)


def _hosted(ctx: Ctx) -> tuple[Path | None, Path | None, str]:
    checkout, why = find_checkout(ctx)
    if not checkout:
        return None, None, f"no shapa-llm checkout: {why}"
    hosted = checkout / "hosted"
    cfg = next((hosted / n for n in ("wrangler.deploy.jsonc", "wrangler.jsonc") if (hosted / n).is_file()), None)
    if cfg is None:
        return None, None, "no wrangler config in hosted/"
    return hosted, cfg, ""


def _owner_key(ctx: Ctx) -> str | None:
    key = ctx.environ.get(OWNER_KEY) or (ctx.prompt_secret("Owner key (not shown): ") if ctx.interactive else None)
    key = (key or "").strip()
    if key:
        ctx.redactor.add(key)
    return key or None


def _put_secret(ctx: Ctx, hosted: Path, cfg: Path, name: str, value: str) -> Proc:
    ctx.redactor.add(value)
    return _wr(ctx, hosted, ["secret", "put", name, "-c", cfg.name], input=value)


def _deploy(ctx: Ctx, hosted: Path, cfg: Path, extra: list[str] | None = None) -> Proc:
    return _wr(ctx, hosted, ["deploy", "-c", cfg.name, *(extra or [])])


def step_worker(ctx: Ctx) -> StepResult:
    o = ctx.opts
    if o.local:
        return _skip("worker", "--local")
    hosted, cfg, why = _hosted(ctx)
    if hosted is None or cfg is None:
        return _skip("worker", why)
    if not (ctx.which("npx") and ctx.which("node")):
        return _skip("worker", "node and npx are needed to run Wrangler")
    try:
        required = required_secrets(hosted)
    except ValueError as exc:
        return StepResult("worker", "failed", str(exc))
    try:
        opened = enroll_var_configs(hosted)
    except ValueError as exc:
        return StepResult("worker", "failed", str(exc))
    if opened:
        return StepResult("worker", "failed", (
            f"{', '.join(opened)} set {ENROLL_NAME} in its own vars, so every deploy (the closing one too) "
            f"would leave the enrolment window open: remove it; the window is opened only by this command's "
            f"`--var {ENROLL_VAR}` and closed by the next deploy"))
    if o.dry_run:
        return StepResult("worker", "planned", details=[
            f"npm ci in hosted/ when node_modules is missing; Cloudflare credentials must be present "
            f"({'CLOUDFLARE_API_TOKEN set' if ctx.environ.get('CLOUDFLARE_API_TOKEN') else 'wrangler login'}; "
            f"checked at run time, skipped without them)",
            f"secrets: {', '.join(required)} must exist on the Worker (a missing one is created)",
            f"wrangler deploy -c {cfg.name}",
            "if the server reports no second factor: deploy with the enrolment window open, "
            "`shapa remote totp enroll` at the terminal, deploy closed (always)"])
    details: list[str] = []
    if not (hosted / "node_modules" / ".bin" / "wrangler").exists():
        proc = ctx.runner.run(["npm", "ci", "--no-audit", "--no-fund"], cwd=hosted, env=ctx.child_env())
        if proc.rc != 0:
            return StepResult("worker", "failed", f"npm ci in hosted/ exited {proc.rc}: {ctx.tail(proc)}")
        details.append("npm ci in hosted/")
    who = _wr(ctx, hosted, ["whoami", "--json"])
    if who.rc != 0:
        return _skip("worker", "no Cloudflare credentials (`wrangler login`, or CLOUDFLARE_API_TOKEN through envrun)")
    listed = _wr(ctx, hosted, ["secret", "list", "-c", cfg.name, "--format", "json"])
    names = parse_secret_names(listed.out) if listed.rc == 0 else None
    if names is None:
        first = " (a Worker that was never deployed: do hosted/README.md's Deploy steps 2 to 4 once by hand)" \
            if "does not exist" in listed.out + listed.err else ""
        return StepResult("worker", "failed", f"could not read the Worker's secret list: {ctx.tail(listed)}{first}",
                          details)
    for name in [n for n in required if n not in names]:
        created = _create_secret(ctx, hosted, cfg, name)
        if created:
            return StepResult("worker", "failed", created, details)
        details.append(f"created secret {name}")
    deployed = _deploy(ctx, hosted, cfg)
    if deployed.rc != 0:
        return StepResult("worker", "failed", f"wrangler deploy exited {deployed.rc}: {ctx.tail(deployed)}", details)
    details.append(f"deployed with {cfg.name}")
    url = o.url or (_WORKERS_DEV.search(deployed.out + deployed.err) or [None])[0] or _creds_url()
    return _second_factor(ctx, hosted, cfg, url, details)


def _creds_url() -> str | None:
    creds = syncstate.load_credentials()
    return creds.url if creds else None


def _create_secret(ctx: Ctx, hosted: Path, cfg: Path, name: str) -> str:
    """Create the missing Worker secret *name*; returns the failure text, or "" when it exists now."""
    if name == OWNER_KEY:
        value = _owner_key(ctx)
        if not value or len(value) < MIN_SECRET:
            return (f"{name} is not set on the Worker and is never generated (you need to know it): set "
                    f"${OWNER_KEY} to a value of {MIN_SECRET}+ characters, or run `wrangler secret put {name}`")
    else:
        if not (ctx.opts.yes or (ctx.interactive and ctx.confirm(f"Create the missing Worker secret {name}? [y/N] "))):
            return f"{name} is not set on the Worker; creation was not confirmed"
        value = _secrets.token_urlsafe(48)
    proc = _put_secret(ctx, hosted, cfg, name, value)
    if proc.rc != 0:
        return f"wrangler secret put {name} exited {proc.rc}: {ctx.tail(proc)}"
    return ""


def _second_factor(ctx: Ctx, hosted: Path, cfg: Path, url: str | None, details: list[str]) -> StepResult:
    if not url:
        details.append("second factor not checked: no Worker URL (pass --url, or `shapa remote login URL`)")
        return StepResult("worker", "done", details=details)
    owner = _owner_key(ctx)
    if not owner:
        details.append(f"second factor not checked: ${OWNER_KEY} is not set and there is no terminal to ask")
        return StepResult("worker", "done", details=details)
    try:
        st = Client(check_url(url), owner, transport=remote.TRANSPORT).request("GET", "/admin/totp", timeout=15)
    except RemoteError as exc:
        return StepResult("worker", "failed", f"second factor status: {ctx.clean(exc)}", details)
    if not st.get("key_configured"):
        return StepResult("worker", "failed", f"the server has no {TOTP_KEY} after the deploy", details)
    if st.get("enrolled"):
        details.append("second factor enrolled")
        return StepResult("worker", "done", details=details)
    if not ctx.interactive:  # main() sets it from stdin AND stdout being terminals
        return StepResult("worker", "failed", "refused: no second factor is enrolled, and enrolment shows its seed "
                          "once, so it needs a terminal: run `shapa update` there", details)
    if not (ctx.opts.yes or ctx.confirm("No second factor is enrolled. Open the enrolment window, enrol, "
                                        "and close it again? [y/N] ")):
        return StepResult("worker", "failed", "no second factor is enrolled and the enrolment was declined", details)
    return _enrolment_window(ctx, hosted, cfg, url, owner, details)


def _enrolment_window(ctx: Ctx, hosted: Path, cfg: Path, url: str, owner: str, details: list[str]) -> StepResult:
    problems: list[str] = []
    try:
        opened = _deploy(ctx, hosted, cfg, ["--var", ENROLL_VAR])
        if opened.rc != 0:
            problems.append(f"deploying with the window open exited {opened.rc}: {ctx.tail(opened)}")
        else:
            details.append("enrolment window opened")
            unready = _wait_for_window(ctx, url, owner)
            if unready:
                problems.append(unready)
            else:
                details.append("enrolment window reported open by the Worker")
                env = ctx.child_env()
                env[OWNER_KEY] = owner  # the child's environment, the one secret it needs: never argv
                enrol = ctx.runner.run(shapa_argv("remote", "totp", "enroll", "--url", url), env=env, capture=False)
                if enrol.rc != 0:
                    problems.append(f"`shapa remote totp enroll` exited {enrol.rc}")
                else:
                    details.append("second factor enrolled")
    finally:
        closed = _close_window(ctx, hosted, cfg)
        if closed.rc == 0:
            details.append("enrolment window closed")
            if _window_reported_open(ctx, url, owner):
                details.append("the window may take a minute to close: the Worker still reports it open "
                               "(`GET /admin/totp` shows `enroll_open`)")
        else:
            problems.append(f"{WINDOW_OPEN}: the closing deploy failed {CLOSE_ATTEMPTS} times "
                            f"({ctx.tail(closed)}); run `{_close_command(hosted, cfg)}` now")
    return StepResult("worker", "failed" if problems else "done", "; ".join(problems), details)


def _read_window(ctx: Ctx, url: str, owner: str, timeout: float = 15) -> bool | str:
    """Whether the Worker reports its enrolment window open, or the cleaned reason it could not say."""
    try:
        st = Client(check_url(url), owner, transport=remote.TRANSPORT).request("GET", "/admin/totp", timeout=timeout)
    except RemoteError as exc:
        return ctx.clean(exc) or "no answer"
    return st.get("enroll_open") is True


def _wait_for_window(ctx: Ctx, url: str, owner: str) -> str:
    """"" once the Worker reports the window open; else why it did not. A deploy returns before the Durable Object
    serves the new version (the enrolment reads the variable there), so enrolling at once can meet the old,
    closed one. Bounded by the clock, every read has a timeout, and no read is allowed to end the wait early."""
    deadline = ctx.clock() + WINDOW_WAIT_S
    seen: bool | str = False
    while True:
        seen = _read_window(ctx, url, owner, timeout=max(1.0, min(15.0, deadline - ctx.clock())))
        if seen is True:
            return ""
        if ctx.clock() >= deadline:
            break
        ctx.sleep(WINDOW_POLL_S)
    why = f" (last answer: {seen})" if isinstance(seen, str) else ""
    return f"the Worker did not report the enrolment window open within {WINDOW_WAIT_S} s{why}; nothing was enrolled"


def _window_reported_open(ctx: Ctx, url: str, owner: str) -> bool:
    try:
        return _read_window(ctx, url, owner, timeout=10) is True
    except Exception:  # noqa: BLE001 - an advisory read after the close, which already happened, never fails the run
        return False


WINDOW_OPEN = "THE ENROLMENT WINDOW MAY STILL BE OPEN"
_HANDLED_SIGNALS = tuple(getattr(signal, n) for n in ("SIGINT", "SIGHUP", "SIGTERM") if hasattr(signal, n))


def _close_command(hosted: Path, cfg: Path) -> str:
    return f"cd {shlex.quote(str(hosted))} && npx wrangler deploy -c {shlex.quote(cfg.name)}"


def _close_window(ctx: Ctx, hosted: Path, cfg: Path) -> Proc:
    """The closing deploy, up to ``CLOSE_ATTEMPTS`` tries, that a second Ctrl-C, a hangup or a kill cannot stop
    (the signals are ignored, and restored after; the children inherit that). Whatever still interrupts it
    (a signal that came before the first was ignored, an exception) is announced with the exact command and
    re-raised once the tries are done."""
    saved = []
    for sig in _HANDLED_SIGNALS:
        try:
            saved.append((sig, signal.signal(sig, signal.SIG_IGN)))
        except (ValueError, OSError):  # not the main thread: nothing to ignore
            pass
    closed = Proc(1)
    interrupted: BaseException | None = None
    try:
        for _ in range(CLOSE_ATTEMPTS):
            try:
                closed = _deploy(ctx, hosted, cfg)
            except BaseException as exc:  # noqa: BLE001 - the window must not outlive the command
                print(f"{WINDOW_OPEN}: the closing deploy was interrupted ({type(exc).__name__}); "
                      f"if it does not finish, run `{_close_command(hosted, cfg)}` now", file=sys.stderr, flush=True)
                interrupted = interrupted or exc
                closed = Proc(1)
                continue
            if closed.rc == 0:
                break
    finally:
        for sig, previous in saved:
            try:
                signal.signal(sig, previous)
            except (ValueError, OSError):
                pass
    if interrupted is not None:
        if closed.rc == 0:
            print("the enrolment window is closed", file=sys.stderr, flush=True)
        raise interrupted
    return closed


# --- 5. sync -------------------------------------------------------------------------------------------

def step_sync(ctx: Ctx) -> StepResult:
    if "worker" in ctx.cache.get("failed", ()):
        return _skip("sync", "the Worker step failed: a new CLI must not sync to an older Worker")
    creds = syncstate.load_credentials()
    if creds is None:
        return _skip("sync", "not logged in to a hosted store (`shapa remote login URL`)")
    rdir = syncstate.remote_dir()
    roots: list[Path] = []
    details: list[str] = []
    for w in wikis(ctx):
        if not w.trusted:
            continue
        p = Path(w.path)
        state = _read_state(p, rdir)
        if state is None:
            continue
        key = remotesync.wiki_key(p, None, rdir)
        if state.get("key") != key or state.get("url") != creds.url:
            details.append(f"skipped {w.path}: its sync state is for another key or server")
            continue
        roots.append(p)
    if not roots:
        return StepResult("sync", "skipped", "no trusted wiki has a sync state for this server", details)
    if ctx.opts.dry_run:
        return StepResult("sync", "planned", details=details + [f"would sync {r}" for r in roots])
    client = Client(creds.url, creds.token, transport=remote.TRANSPORT)
    failed = []
    for res in remotesync.run_sync(client, rdir, roots):
        line = f"{res.key}: {res.status} (sent {res.sent_put + res.sent_del}, received {res.applied})"
        details.append(ctx.clean(line + (f" - {res.message}" if res.message and res.status != "ok" else "")))
        if res.status == "error":
            failed.append(f"{res.key}: {ctx.clean(res.message or 'error')}")
    return StepResult("sync", "failed" if failed else "done", "; ".join(failed), details)


def _read_state(root: Path, rdir: Path) -> dict | None:
    try:
        data = json.loads(_state_file(root, rdir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("version") == syncstate.STATE_VERSION else None


# --- 6. doctor -----------------------------------------------------------------------------------------

def step_doctor(ctx: Ctx) -> StepResult:
    if ctx.opts.dry_run:
        return StepResult("doctor", "planned", details=["shapa doctor"])
    proc = ctx.runner.run(shapa_argv("doctor"), cwd=ctx.cwd, env=ctx.child_env())
    lines = [ctx.clean(ln, 300) for ln in proc.out.splitlines() if ln.strip()][-12:]
    if proc.rc != 0:
        return StepResult("doctor", "failed", f"doctor exited {proc.rc}: the install needs a hand", lines)
    return StepResult("doctor", "done", details=lines)


STEP_FUNCS = {"cli": step_cli, "harness": step_harness, "wikis": step_wikis, "worker": step_worker,
              "sync": step_sync, "doctor": step_doctor}


# --- orchestration ---------------------------------------------------------------------------------------

def run_steps(ctx: Ctx, emit: Callable[[StepResult], None] = lambda r: None) -> list[StepResult]:
    results = read_prior(ctx.environ) if ctx.opts.after_install else []
    os.environ.pop(PRIOR_ENV, None)  # the steps' own children do not inherit it
    for r in results:
        emit(r)
    for name in STEPS:
        if any(r.name == name for r in results):
            continue
        try:
            res = STEP_FUNCS[name](ctx)
        except Exception as exc:  # a step's bug is its failure, not the run's
            res = StepResult(name, "failed", f"unexpected {type(exc).__name__}: {ctx.clean(exc)}")
        results.append(res)
        if res.status == "failed":
            ctx.cache.setdefault("failed", set()).add(name)
        if name == "cli" and res.status == "done" and not ctx.opts.dry_run and not ctx.opts.after_install:
            note = reexec(ctx, results)  # does not return when it works
            if note:
                res.details.append(note)
        emit(res)
    return results


def render(r: StepResult) -> str:
    head = f"[{r.status}] {r.name}" + (f": {r.reason}" if r.reason else "")
    return "\n".join([head, *(f"    {d}" for d in r.details)])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="shapa update", description=__doc__.split("\n\n")[0])
    p.add_argument("--dry-run", action="store_true", help="print the plan; change nothing, call no network")
    p.add_argument("--local", action="store_true", help="skip the Worker step")
    p.add_argument("--yes", action="store_true", help="answer the confirmations (needed with no terminal)")
    p.add_argument("--json", action="store_true", help="machine-readable report")
    p.add_argument("--checkout", default=None, metavar="DIR", help="a shapa-llm checkout to install and deploy from")
    p.add_argument("--trust", action="append", default=[], metavar="WIKI",
                   help="a registered wiki to upgrade and sync this once although you never initialised it")
    p.add_argument("--url", default=None, help="the Worker's URL, when it is not the workers.dev address or the login")
    p.add_argument("--allow-repo-config", action="store_true",
                   help="let the harness step write a config directory that sits inside a git work tree")
    p.add_argument("--after-install", action="store_true", help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None, *, ctx: Ctx | None = None) -> None:
    args = build_parser().parse_args(argv)
    opts = Opts(args.dry_run, args.local, args.yes, args.json, args.checkout, args.trust, args.url, args.after_install,
                args.allow_repo_config)
    if ctx is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
        env = dict(os.environ)
        ctx = Ctx(opts, Path.cwd(), Redactor(env), environ=env, interactive=interactive)
    else:
        ctx.opts = opts
    token = ctx.environ.pop(CONFIRM_ENV, None)
    os.environ.pop(CONFIRM_ENV, None)  # the steps' own children do not inherit it
    if opts.after_install and not consume_confirmation(token):
        print("shapa update: --after-install is internal: it needs the one-time confirmation the first process "
              "hands over; run `shapa update` itself", file=sys.stderr)
        sys.exit(2)
    if not (opts.dry_run or opts.yes or opts.after_install):
        if not ctx.interactive:
            print("shapa update: no terminal to confirm on; run it in one, or pass --yes (or --dry-run)",
                  file=sys.stderr)
            sys.exit(2)
        print(f"shapa update {__version__}: " + ", ".join(STEPS) + (" (no worker)" if opts.local else ""))
        if not ctx.confirm("Run these steps? [y/N] "):
            print("not run")
            sys.exit(2)
    results = run_steps(ctx, (lambda r: None) if opts.json else (lambda r: print(render(r), flush=True)))
    failed = [r for r in results if r.status == "failed"]
    if opts.json:
        print(json.dumps({"shapa": __version__, "dry_run": opts.dry_run, "ok": not failed,
                          "steps": [r.as_dict() for r in results]}, indent=2))
    else:
        counts = {s: sum(r.status == s for r in results) for s in STATUSES}
        print("shapa update: " + ", ".join(f"{n} {s}" for s, n in counts.items() if n))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
