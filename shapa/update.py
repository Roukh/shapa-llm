"""``shapa update`` - the manual steps after a merge, as one command, on a laptop or a server.

::

    shapa update [--dry-run] [--local] [--yes] [--json] [--checkout DIR] [--trust WIKI] [--url URL] [--keep-clones]

The tree: every repo linked in the global wiki's ``shapa.toml`` tree is resolved to the wiki of its PRIMARY checkout on this
machine (the registry, then the folders next to a resolved checkout; ``resolve_tree``), trusted because the tree is the operator's
own config, and treated in order: upgraded (the items that need the shapa-upgrade skill are named), classified until the model pass
has seen every record it can place (a measured time and call budget per run; the rest, and the records the model cannot place, are
counted, never silent), and synced, a first sync included. One line per repo closes the run: ``done``, ``skipped`` (no checkout
here, a wiki that is not safe to treat, nothing to do) or ``failed`` with the reason; one repo's failure never stops the others.
Worktree and clone wikis (under a ``.worktrees`` or ``agent-*`` folder, in a temp folder, a linked worktree, or a checkout of a
repository another checkout holds) are never treated; they are reported and dropped from the registry (its entry only) unless
``--keep-clones``. A wiki in the registry that is not in the tree is trusted only as below.

Six steps, in order. Each is idempotent, each reports ``done``, ``skipped`` (with a one-line reason) or
``failed``, and the exit status is 0 only when nothing failed (2: refused to start).

1. ``cli``     reinstall the CLI: from this shapa-llm checkout (``uv tool install --force '.[semantic,mcp]'``)
               when run inside one or given ``--checkout``, else ``uv tool upgrade shapa``; then re-execute
               into the new install, so the remaining steps run the new code.
2. ``harness`` ``shapa connect``: rewire the hooks, sandbox and permissions from the compiled policy, the MCP servers,
               the harness prompts (each harness keeps its stored mode) and the host extras, for every detected harness.
3. ``wikis``   ``shapa upgrade`` every trusted registered wiki, a check first, then the mechanical changes.
4. ``worker``  only with a ``hosted/`` directory, a Wrangler config and Cloudflare credentials: create a missing
               Worker secret, deploy, and when the server has no second factor, run
               ``shapa remote totp enroll`` at the terminal.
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
import shutil
import stat as _stat
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from shapa import __version__, config, db, hierarchy, redact, registry, remote, remotesync, syncstate
from shapa.remotehttp import Client, RemoteError, check_url, clean_text

#: The git origins (``host/owner/repo``) whose checkout ``uv tool install`` may build without being told.
TRUSTED_ORIGINS = ("github.com/Roukh/shapa-llm",)
EXTRAS = "semantic,mcp"
STEPS = ("cli", "harness", "wikis", "classify", "worker", "sync", "doctor")
STATUSES = ("done", "skipped", "failed", "planned")
PRIOR_ENV = "SHAPA_UPDATE_PRIOR"
CONFIRM_ENV = "SHAPA_UPDATE_CONFIRMED"
CONFIRM_DIR = "update-confirm"
CONFIRM_TTL = 300
_TOKEN = re.compile(r"^[0-9a-f]{32}$")
OWNER_KEY = "SHAPA_OWNER_KEY"
TOTP_KEY = "SHAPA_TOTP_KEY"
#: Environment names (or prefixes) a child never inherits unless it is named in ``keep``.
_SECRET_ENV = (OWNER_KEY, "SHAPA_TOTP_", "CLOUDFLARE_", "CF_API_", "SHAPA_MCP_TOKEN", PRIOR_ENV, CONFIRM_ENV)
#: What Wrangler authenticates with; every other secret stays out of its environment.
WRANGLER_ENV = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL")
MIN_SECRET = 32
CONFIG_TIMEOUT = 900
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
    keep_clones: bool = False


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
    tree: str = ""    # the repo key of the tree this wiki is the primary checkout's wiki of ("" when it is not in the tree)
    clone: str = ""   # why this wiki PROVABLY belongs to a worktree or a clone, so it is never treated ("" for a primary)
    twin: str = ""    # a checkout that holds the same repository: reported, never a reason to drop or skip this wiki


def classify_wiki(path: str, entry: dict, ctx: Ctx, tree_key: str = "") -> Wiki:
    """Whether the wiki registered at *path* may be upgraded and synced by an unattended command. *tree_key* is the repo key of
    the tree this wiki was resolved for: the tree is the operator's own config, so a wiki in it is trusted (J107's reason, a wiki a
    session merely opened, does not apply), after the same structural checks as any other: a real path, a wiki, the operator's own."""
    p = Path(path)
    if not p.is_absolute():
        return Wiki(path, False, "the registry path is not absolute")
    if not p.exists():
        return Wiki(path, False, "gone (`shapa upgrade --all` drops it from the registry)")
    if _same(p, config.global_root()):  # the operator's own pointer: a symlink there is theirs
        return Wiki(path, registry.is_wiki(p), "" if registry.is_wiki(p) else "no AGENTS.md: not a wiki")
    clone = remotesync.clone_reason(p) if registry.is_wiki(p) else ""
    if clone:  # a worktree is a copy of a primary's wiki, never a wiki of its own: the only thing that is dropped
        return Wiki(path, False, f"a clone or worktree: {clone}", clone=clone)
    twin = _twin_of(p) if registry.is_wiki(p) else ""
    if p.is_symlink() or os.path.realpath(p) != str(p):
        return Wiki(path, False, f"a symlink to {os.path.realpath(p)}: register the real path")
    if not registry.is_wiki(p):
        return Wiki(path, False, "no AGENTS.md: not a wiki")
    if hasattr(os, "getuid") and p.stat().st_uid != os.getuid():
        return Wiki(path, False, "owned by another user")
    if tree_key:
        if hasattr(os, "getuid") and p.parent.stat().st_uid != os.getuid():
            return Wiki(path, False, "its checkout is owned by another user", tree=tree_key)
        return Wiki(path, True, tree=tree_key, twin=twin)
    via = str(entry.get("via", ""))
    if via in registry.OPERATOR_VIA:
        return Wiki(path, True, twin=twin)
    if any(_same(p, Path(t).expanduser()) or _same(p.parent, Path(t).expanduser()) for t in ctx.opts.trust):
        return Wiki(path, True, twin=twin)
    return Wiki(path, False, twin=twin, reason=f"registered by {via or 'a session'} only, never initialised or upgraded by you "
                             f"(a sync state proves nothing: the sync hook makes one for every repo a session "
                             f"opens): check the repo, then `shapa update --trust {path}`")


def _twin_of(p: Path) -> str:
    """Another checkout that holds the same repository as the wiki at *p* (its origin names it, or an older registration has the
    same origin), or ``""``. Only for the report: nothing is dropped or skipped for it, and a wiki the operator keyed is none."""
    try:
        other = remotesync.clone_of(p, named=remotesync.is_named(p))
    except Exception:
        return ""
    return str(other) if other else ""


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _state_file(root: Path, rdir: Path) -> Path:
    return syncstate.state_path(rdir, db.db_path(root))


@dataclass
class TreeRepo:
    """One repo linked in the global wiki's tree, and the wiki of its primary checkout on this machine (none: ``reason`` says why).
    ``bound_by`` says what tied the key to that checkout: the recorded origin's source (``node``, ``tree``, ``server``), a sync key the
    operator named, or the operator's own setup of the wiki."""
    key: str
    groups: list[str]
    path: str | None = None
    reason: str = ""
    bound_by: str = ""


#: The most entries of a parent folder looked through for a sibling checkout (a home folder can hold thousands).
SIBLING_SCAN = 2000
#: The most wikis one answer of the hosted server's list is read for.
SERVER_LIST_MAX = 2000


def _wiki_in(folder: Path) -> Path | None:
    return next((folder / n for n in config.WIKI_DIRNAMES if registry.is_wiki(folder / n)), None)


def canon_key(key) -> str:
    """A repo key as it is COMPARED with another: lowercase, every run of other characters one ``-``, so the tree's ``ghobz-projects``
    and the folder ``ghobz_projects`` (which ``repo_key`` keeps as it is) are one key. Never joined into a path."""
    return re.sub(r"[^a-z0-9]+", "-", str(key).lower()).strip("-")


def _same_origin(a, b) -> str:
    """The normalised ``host/owner/repo`` (lowercase: a host and GitHub's owner and repo read alike in any case) when *a* and *b* are
    the same repository, else ``""``. Ssh and https forms and a trailing ``.git`` read alike; no origin never matches."""
    x, y = remotesync.identity(a).lower(), remotesync.identity(b).lower()
    return x if x and x == y else ""


def _node_origins(glob: Path) -> dict[str, str]:
    """The git origin each repo's node in the global wiki records, by repo key (a node written before origins, or a repo with none,
    is absent). Read-only; any failure is an empty answer, so no key is tied to a checkout by a node that cannot be read."""
    from shapa import node

    try:
        conn = db.connect(glob, busy_ms=1000)
    except Exception:
        return {}
    try:
        return {n["key"]: n["origin"] for n in node.read_nodes(conn) if n.get("origin")}
    except Exception:
        return {}
    finally:
        conn.close()


def server_origins(ctx: Ctx) -> tuple[dict[str, str], str]:
    """``({folded key: origin}, problem)``: the git origin the hosted server lists for each wiki key, from ``GET /v1/wikis`` of the
    logged-in server, the operator's own (a device token, over HTTPS to the address they logged in to). A dry run makes no call. A
    key the list gives twice with different origins, an entry that is no object, a key or an origin that is not what they are
    written as, is left out: the list is untrusted text, and an origin only ever matters when a checkout's own git origin equals it."""
    if ctx.opts.dry_run:
        return {}, "a dry run does not ask the server"
    creds = syncstate.load_credentials()
    if creds is None:
        return {}, "not logged in to a hosted store, so its list of origins is not available"
    try:
        listed = Client(creds.url, creds.token, transport=remote.TRANSPORT).request("GET", "/v1/wikis", timeout=15).get("wikis")
    except RemoteError as exc:
        return {}, f"the hosted server's wiki list could not be read ({ctx.clean(exc, 120)})"
    if not isinstance(listed, list):
        return {}, "the hosted server's wiki list has an unexpected shape"
    out: dict[str, str] = {}
    clash: set[str] = set()
    for entry in listed[:SERVER_LIST_MAX]:
        key = entry.get("key") if isinstance(entry, dict) else None
        origin = remotesync.identity(entry.get("origin")) if isinstance(entry, dict) else ""
        if not (isinstance(key, str) and remotesync.KEY_RE.match(key) and origin):
            continue
        c = canon_key(key)
        if out.get(c, origin.lower()) != origin.lower():
            clash.add(c)
        out[c] = origin.lower()
    return {c: o for c, o in out.items() if c not in clash}, ""


def _recorded_origins(ctx: Ctx, glob: Path, cfg: dict, keys: list[str]) -> dict[str, tuple[str, str]]:
    """``{folded key: (origin, source)}`` for the tree keys with a trusted origin: the repo's node, else the binding an earlier run
    wrote into the tree, else (asked only when one is still missing) the hosted server's list. The first source that has one wins."""
    folded = {canon_key(k) for k in keys}
    out: dict[str, tuple[str, str]] = {}
    for key, origin in _node_origins(glob).items():
        if (c := canon_key(key)) in folded and (o := remotesync.identity(origin).lower()):
            out.setdefault(c, (o, "node"))
    for key, ent in cfg.get("bindings", {}).items():
        if (c := canon_key(key)) in folded and (o := remotesync.identity(ent["origin"]).lower()):
            out.setdefault(c, (o, "tree"))
    if folded - set(out):
        served, problem = server_origins(ctx)
        for c in folded - set(out):
            if c in served:
                out[c] = (served[c], "server")
        if problem and any(c not in out for c in folded):
            ctx.cache["origin_problem"] = problem
    return out


def _named_as(w: Path, folded: str) -> bool:
    """Whether the operator gave this wiki the sync key *folded* stands for (``shapa remote sync --key``, kept as ``named`` in its sync
    state; the key the sync hook makes for every repo a session opens is not named)."""
    named = syncstate.named_key(_state_file(w, syncstate.remote_dir()))
    return bool(named) and canon_key(named) == folded


def _ties_to(folded: str, w: Path, via: str, recorded: dict[str, tuple[str, str]], trust: list[Path]) -> str:
    """What ties the checkout of the wiki *w* to the tree key *folded*, or ``""``. A folder name alone proves nothing (any repo can be
    called anything): when an origin is recorded for the key (its node, an earlier binding, the hosted server's list) the checkout's
    own git origin must equal it, and that is the only way; with none recorded, a sync key the operator named for the wiki, or the
    operator's own setup of it (``shapa init``, ``upgrade``, ``--trust``) ties it."""
    want = recorded.get(folded)
    if want:
        return want[1] if _same_origin(remotesync.git_origin(w), want[0]) else ""
    if _named_as(w, folded):
        return "sync key"
    return "operator" if via in registry.OPERATOR_VIA or any(_same(w, t) for t in trust) else ""


def resolve_tree(ctx: Ctx) -> list[TreeRepo]:
    """Every repo key linked in the global wiki's ``shapa.toml`` tree, resolved to the wiki of its PRIMARY checkout: first by the
    registry, then, for a key it does not settle, among the folders next to a checkout that is resolved (sibling checkouts). Keys are
    compared folded (:func:`canon_key`). A folder name is only a candidate: it becomes the repo's checkout only when its git origin
    equals the origin recorded for the key (:func:`_recorded_origins`), or, with none recorded, when the operator named its sync key
    or set the wiki up (:func:`_ties_to`); a path an earlier run recorded finds a renamed folder when its origin still matches. A worktree
    or a clone (:func:`remotesync.clone_reason`) is never a candidate; more than one checkout for a key is ambiguous and resolves to
    none. A bound repo's origin and path are written back to the tree config (a real run only). A key is only ever compared with a
    checkout's key, never joined into a path. A key with no checkout here is reported, not an error. An unreadable tree sets
    ``ctx.cache["tree_error"]`` and resolves nothing."""
    try:
        cfg = hierarchy.load_global()
    except hierarchy.HierarchyError as exc:
        ctx.cache["tree_error"] = ctx.clean(exc)
        return []
    glob = config.global_root()
    repos = [TreeRepo(k, g) for k, g in hierarchy.tree_repos(cfg)]
    if not repos:
        return []
    folded_of = {r.key: canon_key(r.key) for r in repos}
    owners: dict[str, list[str]] = {}
    for key, c in folded_of.items():
        owners.setdefault(c, []).append(key)
    recorded = _recorded_origins(ctx, glob, cfg, list(folded_of))
    registered = registry.load()
    trust = [Path(t).expanduser() for t in ctx.opts.trust]
    found: dict[str, dict[str, tuple[Path, str]]] = {}
    clones: dict[str, int] = {}
    foreign: dict[str, list[str]] = {}

    def consider(c: str, p: Path, via: str) -> None:
        how = _ties_to(c, p, via, recorded, trust)
        if how:
            found.setdefault(c, {})[os.path.realpath(p)] = (p, how)
        else:
            foreign.setdefault(c, []).append(str(p))

    parents: set[Path] = set()
    for raw, entry in registered.items():
        p = Path(raw)
        if not p.is_absolute() or not p.is_dir() or _same(p, glob) or not registry.is_wiki(p):
            continue
        c = canon_key(hierarchy.repo_key(p))
        if remotesync.clone_reason(p):
            if c in owners:
                clones[c] = clones.get(c, 0) + 1
            continue
        parents.update((p.parent.parent, p.parent))  # next to a checkout, and inside one (a repo that holds the repos of a project)
        if c in owners:
            consider(c, p, str(entry.get("via", "")))
    for key, ent in cfg.get("bindings", {}).items():  # where an earlier run found it: the folder may have been renamed since
        c, hint = canon_key(key), Path(ent["path"])
        if c in owners and recorded.get(c, ("", ""))[0] and os.path.realpath(hint) not in found.get(c, {}) and registry.is_wiki(hint) \
                and not remotesync.clone_reason(hint) and not _same(hint, glob) and canon_key(hierarchy.repo_key(hint)) != c:
            consider(c, hint, str(registered.get(os.path.realpath(hint), {}).get("via", "")))
    unresolved = {c for c in owners if not found.get(c)}
    if unresolved:
        for parent in sorted(parents):
            try:
                with os.scandir(parent) as it:
                    names = sorted(e.name for _, e in zip(range(SIBLING_SCAN), it) if e.is_dir(follow_symlinks=False))
            except OSError:
                continue
            for name in names:
                c = canon_key(hierarchy.repo_key(parent / name / config.WIKI_DIRNAMES[0]))
                w = _wiki_in(parent / name) if c in unresolved else None
                if w is None or _same(w, glob) or os.path.realpath(w) in registered or remotesync.clone_reason(w):
                    continue  # a registered one was judged above
                consider(c, w, "")
    for r in repos:
        c = folded_of[r.key]
        here = found.get(c, {})
        if len(owners[c]) > 1:
            r.reason = f"the tree keys {', '.join(owners[c])} read as one key: link one of them"
        elif len(here) == 1:
            r.path = str(next(iter(here.values()))[0])
            r.bound_by = next(iter(here.values()))[1]
        elif here:
            r.reason = f"{len(here)} checkouts claim this key ({', '.join(sorted(here))}): register only the one you mean"
        else:
            skipped = [f"{clones[c]} worktree or clone wiki(s) of that name do not count"] if clones.get(c) else []
            if foreign.get(c):
                tail = ""
                if c not in recorded:
                    tail = (f"; its origin is recorded nowhere ({ctx.cache.get('origin_problem') or 'no node, tree binding or server entry'}), "
                            f"so a candidate such as {foreign[c][0]} (origin {remotesync.git_origin(foreign[c][0]) or 'none'}) binds when the "
                            f"hosted server lists that origin for it, or when you `shapa update --trust` it")
                skipped.append(f"{len(foreign[c])} checkout(s) of that folder name are not tied to the repo by its recorded git origin "
                               f"or your `shapa init`" + tail)
            r.reason = "no checkout of it found on this machine" + (f" ({'; '.join(skipped)})" if skipped else "")
    if not ctx.opts.dry_run:
        _record_bindings(ctx, glob, cfg, repos)
    return repos


def _record_bindings(ctx: Ctx, glob: Path, cfg: dict, repos: list[TreeRepo]) -> None:
    """Write the origin and wiki path of every bound repo into the tree config (the hierarchy writer), so a later run needs no
    server. A write that fails is reported, never fatal."""
    notes: list[str] = []
    changed = False
    for r in repos:
        origin = remotesync.git_origin(r.path) if r.path else ""
        if not (r.path and r.bound_by and origin):
            continue
        try:
            if hierarchy.bind(cfg, r.key, origin, r.path):
                changed = True
                notes.append(f"bound {r.key} to {r.path} (origin {origin}, by {r.bound_by}); recorded in the global wiki's {hierarchy.BINDINGS_NAME}")
        except hierarchy.HierarchyError as exc:
            notes.append(f"could not record the binding of {r.key}: {ctx.clean(exc, 160)}")
    if changed:
        try:
            hierarchy.save_bindings(glob, cfg)
        except hierarchy.HierarchyError as exc:
            notes.append(f"could not write the bindings file ({hierarchy.BINDINGS_NAME}): {ctx.clean(exc, 160)}")
    ctx.cache["tree_notes"] = notes


def wikis(ctx: Ctx) -> list[Wiki]:
    if "wikis" not in ctx.cache:
        entries = dict(registry.load())
        entries.setdefault(os.path.realpath(config.global_root()), {"via": "global"})
        tree = resolve_tree(ctx)
        ctx.cache["tree"] = tree
        tree_of = {t.path: t.key for t in tree if t.path}
        for p in tree_of:
            entries.setdefault(p, {"via": "tree"})
        ctx.cache["wikis"] = [classify_wiki(p, e, ctx, tree_of.get(p, "")) for p, e in sorted(entries.items())]
    return ctx.cache["wikis"]


def _stage(ctx: Ctx, w: Wiki, stage: str, status: str, text: str = "") -> None:
    """Record what one step did to a tree wiki, for the per-wiki line at the end of the run."""
    if w.tree:
        ctx.cache.setdefault("tree_out", {}).setdefault(w.tree, {})[stage] = (status, text)


def tree_report(ctx: Ctx) -> list[dict]:
    """One entry per repo of the tree: ``done``, ``skipped`` (no checkout here, a wiki that is not safe to treat, nothing to do) or
    ``failed``, with the reason, and each stage's outcome (upgrade, classify, sync). A dry run's are ``planned``."""
    out: list[dict] = []
    by_path = {w.path: w for w in ctx.cache.get("wikis", [])}
    for t in ctx.cache.get("tree", []):
        stages = ctx.cache.get("tree_out", {}).get(t.key, {})
        entry = {"key": t.key, "path": t.path, "groups": t.groups, "bound_by": t.bound_by, "stages": {k: {"status": s, "detail": d} for k, (s, d) in stages.items()}}
        w = by_path.get(t.path or "")
        if t.path is None:
            entry.update(status="skipped", reason=t.reason)
        elif w is None or not w.trusted:
            entry.update(status="skipped", reason=w.reason if w else "not found")
        else:
            failed = [f"{k}: {d}" for k, (s, d) in stages.items() if s == "failed"]
            states = {s for s, _ in stages.values()}
            if failed:
                entry.update(status="failed", reason="; ".join(failed))
            else:
                status = "planned" if ctx.opts.dry_run else ("done" if "done" in states else "skipped")
                entry.update(status=status, reason="; ".join(f"{k}: {d}" for k, (s, d) in stages.items() if d))
        out.append(entry)
    return out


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
                             ("--allow-repo-config", o.allow_repo_config), ("--keep-clones", o.keep_clones)) if on]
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


# --- 2. hooks, MCP servers and harness prompts: one `shapa connect` --------------------------------------------

def step_harness(ctx: Ctx) -> StepResult:
    from shapa import connect, harness

    plan = ctx.opts.dry_run
    agent = connect.agent_session()
    if agent and not plan:  # connect writes the guard and the sandbox, which only the operator does; a refusal here would fail the update
        return _skip("harness", f"`shapa connect` is the operator's to run: {agent} is set, so this is an agent session; "
                                "run `shapa connect` in your own terminal")
    checkout, _ = find_checkout(ctx)
    settings = harness.config_root("claude-code") / "settings.json"
    try:
        no_commit = "commit --hook" not in settings.read_text(encoding="utf-8")  # a wiring the operator left out stays out
    except OSError:
        no_commit = False

    def run_child(argv: list[str], timeout: int) -> tuple[int, str, str]:
        proc = ctx.runner.run(argv, env=ctx.child_env(), timeout=timeout)
        return proc.rc, proc.out, proc.err

    opts = connect.Opts(dry_run=plan, no_auto_commit=no_commit, no_install=True, memory=str(config.global_root()),
                        allow_repo_config=ctx.opts.allow_repo_config, repo=checkout, runner=run_child)
    reports, status = connect.run(opts)  # a harness's stored prompt mode is kept: prompt_mode is None
    details: list[str] = []
    failed: list[str] = []
    for r in reports:
        line = f"connect {r.harness}: {r.action}"
        if r.action == "refused":
            more = ctx.clean(r.hint) if r.hint else ("pass --allow-repo-config if that is intended"
                                                     if "git work tree" in r.reason else "")
            failed.append(f"{line}: {ctx.clean(r.reason)}" + (f" - {more}" if more else ""))
        else:
            details.append(line)
            details += [f"  {ctx.clean(n)}" for n in r.notes[:5]]
    if not reports or (len(reports) == 1 and reports[0].action == "skipped"):
        return _skip("harness", "no agent harness detected")
    if failed and agent:  # only a plan gets here in an agent session: the real run skips the step, so the plan must not fail where it does not
        details += [f"connect would refuse in the operator's own terminal: {line}" for line in failed]
        return StepResult("harness", "planned", details=details)
    if failed:
        return StepResult("harness", "failed", "; ".join(failed), details)
    return StepResult("harness", "planned" if plan else "done", details=details)


# --- 3. the wikis ------------------------------------------------------------------------------------

def _drop_clones(ctx: Ctx) -> list[str]:
    """Report every registered wiki of a worktree or a clone, and drop it from the registry (never its files) unless ``--keep-clones``.
    Only an entry :func:`classify_wiki` marked a clone is dropped: never the global wiki, never a wiki the tree resolved to."""
    lines: list[str] = []
    registered = registry.load()
    victims = [w for w in wikis(ctx) if w.clone and w.path in registered and not w.tree]
    for w in victims:
        if ctx.opts.keep_clones:
            lines.append(f"clone {w.path}: {w.clone}; kept in the registry (--keep-clones)")
        elif ctx.opts.dry_run:
            lines.append(f"would drop clone {w.path} from the registry: {w.clone}")
    if victims and not ctx.opts.keep_clones and not ctx.opts.dry_run:
        dropped = set(registry.unregister([w.path for w in victims]))
        for w in victims:
            lines.append(f"clone {w.path}: {w.clone}; "
                         + ("dropped from the registry (its files are untouched)" if w.path in dropped else "was already gone from the registry"))
    return lines


def _persist_trust(ctx: Ctx) -> list[str]:
    """``--trust PATH`` (a wiki, or the checkout folder that holds one) is the operator's word, so it is kept: the registry entry becomes
    ``via: trust`` and later runs need no flag. A clone, a symlink and a path that is no wiki are refused with the reason; a dry run
    says what it would do and writes nothing. One line per path."""
    lines: list[str] = []
    for raw in ctx.opts.trust:
        p = Path(raw).expanduser()
        wiki = p if registry.is_wiki(p) else (_wiki_in(p) if p.is_dir() else None)
        if p.is_symlink() or (wiki is not None and (wiki.is_symlink() or os.path.realpath(wiki) != str(wiki))):
            lines.append(f"not trusted {raw}: a symlink; give the real path of the wiki")
        elif wiki is None:
            lines.append(f"not trusted {raw}: not a wiki (no AGENTS.md there)")
        elif remotesync.clone_reason(wiki):
            lines.append(f"not trusted {raw}: a clone or worktree ({remotesync.clone_reason(wiki)}); trust the primary checkout")
        elif registry.load().get(str(wiki), {}).get("via") in registry.OPERATOR_VIA:
            lines.append(f"{wiki} is already trusted (registered by {registry.load()[str(wiki)]['via']})")
        elif ctx.opts.dry_run:
            lines.append(f"would trust {wiki}: written to the registry, so later runs need no --trust")
        elif registry.trust([wiki]):
            lines.append(f"trusted {wiki}: written to the registry (via trust), so later runs need no --trust")
        else:
            lines.append(f"trusted {wiki} for this run only: the registry could not be written")
    return lines


def step_wikis(ctx: Ctx) -> StepResult:
    from shapa import skillmirror, upgrade

    details: list[str] = []
    failed: list[str] = []
    trusted = gone = 0
    details += _persist_trust(ctx)
    wikis(ctx)  # resolves the tree once, so a tree that cannot be read fails this step instead of being skipped silently
    if ctx.cache.get("tree_error"):
        failed.append(f"the tree in the global shapa.toml is unreadable: {ctx.cache['tree_error']}")
    details += ctx.cache.get("tree_notes", [])
    details += _drop_clones(ctx)
    details += [f"kept {w.path}: it holds the same repository as {w.twin}; both stay, none is dropped"
                for w in wikis(ctx) if w.twin and not w.clone]
    for w in wikis(ctx):
        if not w.trusted:
            if w.clone:
                continue  # reported, and dropped from the registry, above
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
                _stage(ctx, w, "upgrade", "failed", check.work[0].message)
                continue
            if check.status in ("ahead", "missing", "not-a-wiki"):
                details.append(f"skipped {w.path}: {check.status}"
                               + (" (written by a newer shapa)" if check.status == "ahead" else ""))
                _stage(ctx, w, "upgrade", "skipped", check.status)
                continue
            changed = ", ".join(check.mechanical) or "nothing mechanical"
            if ctx.opts.dry_run:
                details.append(f"would upgrade {w.path}: {check.status}, {changed}")
                _stage(ctx, w, "upgrade", "planned", f"would upgrade ({check.status})")
                continue
            report = upgrade.upgrade_wiki(w.path) if check.mechanical or check.status == "behind" else check
            todo = f", {len(report.work)} item(s) need the shapa-upgrade skill" if report.work else ""
            details.append(f"{report.status} {w.path}: {changed}{todo}")
            _stage(ctx, w, "upgrade", "done", f"{report.status}{todo}")
        except Exception as exc:  # one wiki must not stop the rest, and never silently
            failed.append(f"{w.path}: {type(exc).__name__}")
            _stage(ctx, w, "upgrade", "failed", type(exc).__name__)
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


# --- 3b. the scope tags ---------------------------------------------------------------------------------

#: Lines of changes one wiki shows in the report (the rest is counted; `shapa classify --dry-run` lists them all).
CLASSIFY_LINES = 200


def step_classify(ctx: Ctx) -> StepResult:
    """``shapa classify`` on every trusted wiki that has a database, after the upgrade: the action, service and folder scopes
    a rule, memory, skill or workflow lacks, from its text; an unclear one is reported and left. A dry run reads and plans."""
    from shapa import classify

    details: list[str] = []
    failed: list[str] = []
    done = 0
    for w in wikis(ctx):
        if not w.trusted or not db.exists(w.path):
            continue
        try:
            rep = classify.classify_wiki(w.path, dry_run=ctx.opts.dry_run, label=Path(w.path).parent.name or Path(w.path).name)
        except Exception as exc:  # one wiki must not stop the rest, and never silently
            failed.append(f"{w.path}: {type(exc).__name__}")
            _stage(ctx, w, "classify", "failed", type(exc).__name__)
            continue
        done += 1
        would = "would " if ctx.opts.dry_run else ""
        details.append(f"{would}classify {w.path}: {rep.scanned} scanned, {len(rep.changes)} {'to change' if would else 'changed'}, "
                       f"{len(rep.unclear)} unclear (left as they are; `shapa classify --json` names them), {len(rep.refused)} refused")
        details += [f"  {would}{c.id} +{' +'.join(c.added)}  ({c.why})  {c.text}" for c in rep.changes[:CLASSIFY_LINES]]
        details += [f"  refused {r['id']}: {r['reason']}" for r in rep.refused[:20]]
        if len(rep.changes) > CLASSIFY_LINES:
            details.append(f"  ... and {len(rep.changes) - CLASSIFY_LINES} more changes")
        details += [f"  {n}" for n in rep.notes]
        m = rep.model
        if classify.model_summary(rep):  # the calls really made, or why none was: never a silent zero
            details.append(f"  {classify.model_summary(rep)}")
        if m["remaining"]:
            details.append(f"  {m['remaining']} record(s) not reached by the model pass: the next `shapa update` takes them")
        left = f"{m['remaining']} left for the next run, " if m["remaining"] else ""
        unplaceable = f"{m['unplaceable']} the model cannot place (they stay unscoped: `scope_load --unscoped` lists them)" if m["unplaceable"] else ""
        if unplaceable:
            details.append(f"  {unplaceable}")
        _stage(ctx, w, "classify", "planned" if would else "done",
               f"{len(rep.changes)} scoped, {left}{unplaceable}".rstrip(", ") if (rep.changes or left or unplaceable) else "nothing to scope")
    if failed:
        return StepResult("classify", "failed", "; ".join(failed), details)
    if not done:
        return StepResult("classify", "skipped", "no trusted wiki with a database", details)
    return StepResult("classify", "planned" if ctx.opts.dry_run else "done", details=details)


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


def _deploy(ctx: Ctx, hosted: Path, cfg: Path) -> Proc:
    return _wr(ctx, hosted, ["deploy", "-c", cfg.name])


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
    if o.dry_run:
        return StepResult("worker", "planned", details=[
            f"npm ci in hosted/ when node_modules is missing; Cloudflare credentials must be present "
            f"({'CLOUDFLARE_API_TOKEN set' if ctx.environ.get('CLOUDFLARE_API_TOKEN') else 'wrangler login'}; "
            f"checked at run time, skipped without them)",
            f"secrets: {', '.join(required)} must exist on the Worker (a missing one is created)",
            f"wrangler deploy -c {cfg.name}",
            "if the server reports no second factor: `shapa remote totp enroll` at the terminal"])
    details: list[str] = []
    if not (hosted / "node_modules" / ".bin" / "wrangler").exists():
        proc = ctx.runner.run(["npm", "ci", "--no-audit", "--no-fund"], cwd=hosted, env=ctx.child_env())
        if proc.rc != 0:
            return StepResult("worker", "failed", f"npm ci in hosted/ exited {proc.rc}: {ctx.tail(proc)}")
        details.append("npm ci in hosted/")
    who = _wr(ctx, hosted, ["whoami", "--json"])
    if who.rc != 0:
        return _skip("worker", "no Cloudflare credentials (`wrangler login`, or CLOUDFLARE_API_TOKEN through shapa env run)")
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
    return _second_factor(ctx, url, details)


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


def _second_factor(ctx: Ctx, url: str | None, details: list[str]) -> StepResult:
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
    if not (ctx.opts.yes or ctx.confirm("No second factor is enrolled. Enrol one now? [y/N] ")):
        return StepResult("worker", "failed", "no second factor is enrolled and the enrolment was declined", details)
    env = ctx.child_env()
    env[OWNER_KEY] = owner  # the child's environment, the one secret it needs: never argv
    enrol = ctx.runner.run(shapa_argv("remote", "totp", "enroll", "--url", url), env=env, capture=False)
    if enrol.rc != 0:
        return StepResult("worker", "failed", f"`shapa remote totp enroll` exited {enrol.rc}", details)
    details.append("second factor enrolled")
    return StepResult("worker", "done", details=details)


# --- 5. sync -------------------------------------------------------------------------------------------

def step_sync(ctx: Ctx) -> StepResult:
    in_tree = [w for w in wikis(ctx) if w.trusted and w.tree]

    def all_tree(status: str, why: str) -> None:
        for w in in_tree:
            _stage(ctx, w, "sync", status, why)

    if "worker" in ctx.cache.get("failed", ()):
        all_tree("skipped", "the Worker step failed")
        return _skip("sync", "the Worker step failed: a new CLI must not sync to an older Worker")
    creds = syncstate.load_credentials()
    if creds is None:
        all_tree("skipped", "not logged in to a hosted store")
        return _skip("sync", "not logged in to a hosted store (`shapa remote login URL`)")
    rdir = syncstate.remote_dir()
    roots: list[Path] = []
    wiki_of: dict[Path, Wiki] = {}
    first: set[Path] = set()
    details: list[str] = []
    for w in wikis(ctx):
        if not w.trusted:
            continue
        p = Path(w.path)
        state = _read_state(p, rdir)
        if state is None:
            if not w.tree or not db.exists(w.path):
                continue  # only a wiki the operator linked in the tree is synced for the first time
            first.add(p)
        else:
            key = remotesync.wiki_key(p, None, rdir)
            if state.get("key") != key or state.get("url") != creds.url:
                details.append(f"skipped {w.path}: its sync state is for another key or server")
                _stage(ctx, w, "sync", "skipped", "its sync state is for another key or server")
                continue
        roots.append(p)
        wiki_of[p] = w
    if not roots:
        return StepResult("sync", "skipped", "no trusted wiki has a sync state for this server, and none in the tree is waiting for "
                          "its first sync", details)
    if ctx.opts.dry_run:
        for p in roots:
            details.append(f"would {'first-sync' if p in first else 'sync'} {p}")
            _stage(ctx, wiki_of[p], "sync", "planned", "would first-sync (never synced)" if p in first else "would sync")
        return StepResult("sync", "planned", details=details)
    client = Client(creds.url, creds.token, transport=remote.TRANSPORT)
    failed = []
    for p, res in zip(roots, remotesync.run_sync(client, rdir, roots)):
        line = f"{res.key}: {res.status} (sent {res.sent_put + res.sent_del}, received {res.applied})"
        details.append(ctx.clean(line + (f" - {res.message}" if res.message and res.status != "ok" else "")))
        if res.status == "error":
            failed.append(f"{res.key}: {ctx.clean(res.message or 'error')}")
        if res.status == "ok":
            _stage(ctx, wiki_of[p], "sync", "done", f"{'first sync' if p in first else 'synced'}: sent {res.sent_put + res.sent_del}, received {res.applied}")
        elif res.status == "error":
            _stage(ctx, wiki_of[p], "sync", "failed", ctx.clean(res.message or "error"))
        else:
            _stage(ctx, wiki_of[p], "sync", "skipped", ctx.clean(f"{res.status}: {res.message}" if res.message else res.status))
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


STEP_FUNCS = {"cli": step_cli, "harness": step_harness, "wikis": step_wikis, "classify": step_classify,
              "worker": step_worker, "sync": step_sync, "doctor": step_doctor}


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
    p.add_argument("--keep-clones", action="store_true",
                   help="report the wikis of worktrees and clones but leave them in the registry (they are never treated either way)")
    p.add_argument("--after-install", action="store_true", help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None, *, ctx: Ctx | None = None) -> None:
    args = build_parser().parse_args(argv)
    opts = Opts(args.dry_run, args.local, args.yes, args.json, args.checkout, args.trust, args.url, args.after_install,
                args.allow_repo_config, args.keep_clones)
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
    tree = tree_report(ctx)
    if opts.json:
        print(json.dumps({"shapa": __version__, "dry_run": opts.dry_run, "ok": not failed,
                          "steps": [r.as_dict() for r in results], "tree": tree}, indent=2))
    else:
        for t in tree:
            print(f"[{t['status']}] tree {t['key']}" + (f": {ctx.clean(t['reason'], 400)}" if t.get("reason") else ""))
        counts = {s: sum(r.status == s for r in results) for s in STATUSES}
        print("shapa update: " + ", ".join(f"{n} {s}" for s, n in counts.items() if n))
        if not opts.dry_run:      # the report above is what each step said; the state itself is read from the commands
            print("shapa update: read the result from the state, not from this report: `shapa status` (wikis and harnesses), "
                  "`shapa classify --dry-run` (records still without a scope)")
        if failed:   # the last line is the one an agent reads through `| tail` or `| head`: it must say the run failed and how it ends
            print("shapa update: FAILED (exit status 1): " + ", ".join(r.name for r in failed) + " - the [failed] lines above say why")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
