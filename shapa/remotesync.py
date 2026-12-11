"""Which wikis ``shapa remote sync`` touches, and how, including the hook mode.

A repo wiki's key is the lowercase slug of its primary checkout's directory
name (``--key`` overrides it); the global wiki's key is ``global``. The origin
sent when a wiki is registered is ``host/owner/repo`` read from the checkout's
``origin`` URL, with any credentials in the URL dropped.

``--hook`` is the SessionStart/SessionEnd form: stdin is the harness hook JSON,
the whole run is held to :data:`HOOK_BUDGET` seconds (it runs in a worker
thread the caller stops waiting for), every error is swallowed, nothing is
raised, and at most one line is printed.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

from shapa import config, db, registry, sync, syncstate
from shapa.remotehttp import Client, clean_text

HOOK_BUDGET = 8.0
_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ORIGIN_RE = re.compile(r"^\s*url\s*=\s*(\S+)\s*$", re.M)


def slug(name: str) -> str:
    """The lowercase slug of *name*, or ``""`` when nothing usable is left (the
    caller then asks for ``--key`` instead of guessing)."""
    out = _SLUG_RE.sub("-", name.lower()).strip("-._")[:64].rstrip("-._")
    return out if KEY_RE.match(out) else ""


def is_global(root) -> bool:
    try:
        return Path(root).resolve() == config.global_root().resolve()
    except OSError:
        return False


def folder_name(root) -> str:
    return db.db_path(root).parent.parent.name


def wiki_key(root, override: str | None = None, rdir: Path | None = None) -> str | None:
    """The server key of *root*: ``global``; the key passed with ``--key``; the key
    kept from an earlier ``--key``; else the slug of the checkout folder, but only
    when the repo has a git origin (two unrelated repos can share a folder name).
    ``None`` means the user has to pass ``--key`` once."""
    if is_global(root):
        return "global"
    if override and KEY_RE.match(override):
        return override
    kept = syncstate.named_key(syncstate.state_path(rdir or syncstate.remote_dir(), db.db_path(root)))
    if kept and KEY_RE.match(kept):
        return kept
    return slug(folder_name(root)) or None if git_origin(root) else None


_LOCAL_URL_RE = re.compile(r"^(?:file://|/|\.{1,2}/|~)")


def checkout_dir(root) -> Path:
    """The checkout a wiki directory sits in (``<checkout>/.shapa``)."""
    return db.db_path(root).parent.parent


def origin_url(folder) -> str:
    """The raw ``origin`` URL of the git checkout at *folder* (a ``.git`` directory; a linked worktree has a file and no
    config of its own here), or ``""``."""
    cfg = Path(folder) / ".git" / "config"
    try:
        text = cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    section = re.search(r'\[remote "origin"\](.*?)(?=^\[|\Z)', text, re.S | re.M)
    m = _ORIGIN_RE.search(section.group(1)) if section else None
    return m.group(1) if m else ""


def _identity(url: str) -> str:
    """``host/owner/repo`` of a remote URL, credentials dropped; ``""`` for anything else, a path on this machine
    included (a clone made from a local checkout has one, and it names no repository on any host)."""
    if not url or _LOCAL_URL_RE.match(url):
        return ""
    url = re.sub(r"^[a-z+]+://", "", url)
    url = re.sub(r"^[^@/]*@", "", url)           # drop user[:password]@
    url = url.replace(":", "/", 1) if re.match(r"^[^/]+:(?!\d+/)", url) else url
    url = re.sub(r"\.git$", "", url).strip("/")
    return url if re.fullmatch(r"[A-Za-z0-9._-]+(?::\d+)?(/[A-Za-z0-9._~-]+)+", url) else ""


def identity(url) -> str:
    """The ``host/owner/repo`` of any form of a remote URL (https, ssh, scp-style, with or without ``.git``); ``""`` for anything that
    names no repository on a host, a non-string, a path on this machine or an origin carrying text the normaliser does not accept."""
    return _identity(url) if isinstance(url, str) and len(url) <= 300 else ""


def git_origin(root) -> str:
    """``host/owner/repo`` from the checkout's ``origin`` URL; ``""`` if none, or if the origin is a path on this machine."""
    return _identity(origin_url(checkout_dir(root)))


def _has_wiki(folder: Path) -> bool:
    return any(registry.is_wiki(folder / name) for name in config.WIKI_DIRNAMES)


def _registered_primary(here: Path, ident: str) -> Path | None:
    """The registered checkout that is the PRIMARY of the repo with origin *ident*, when it is not *here*: the one registered
    first (``added`` in the registry; a tie goes to the shorter path) among the existing checkouts, wherever they sit, that have a
    wiki and the same ``host/owner/repo`` origin. A checkout the registry does not hold counts as the newest, so a registered twin
    is its primary. ``None`` when *here* is the first, or no other exists."""
    ranked = []
    here_is_temp = any(here.is_relative_to(t) for t in temp_roots())
    for path, entry in registry.load().items():
        folder = Path(path).parent
        if not (folder / ".git").is_dir() or not _has_wiki(folder) or _identity(origin_url(folder)) != ident:
            continue
        try:
            folder = folder.resolve()
        except OSError:
            continue
        if _folder_reason(folder, temp=not here_is_temp):
            continue  # a worktree, an agent's copy or (for a checkout that is not itself in a temp folder) a temp checkout is never
            # anybody's primary, whenever it was registered: an older registration must not turn the real repo into a clone
        added = entry.get("added")
        ranked.append(((added if isinstance(added, str) and added else "~"), len(folder.parts), str(folder), folder))
    mine = next((r[:3] for r in ranked if r[3] == here), ("~~", 0, ""))  # unregistered: the newest of them all
    older = [r for r in ranked if r[3] != here and r[:3] < mine]
    return min(older)[3] if older else None


def clone_of(root, *, named: bool = False) -> Path | None:
    """The checkout this wiki's checkout is a CLONE of, or ``None`` when it is a repo of its own.

    A builder works in ``<repo>/.worktrees/F42``, a full clone with its own ``.git`` directory and a copy of the wiki: its folder
    name is not a repo, and a sync from it once registered the stray hosted wiki ``f42``. A checkout is a clone of another one that
    has a wiki when (1) its ``origin`` is a path on this machine that names that checkout, unless *named* (the operator gave the
    wiki a key, now or earlier: a primary cloned from a local copy must still sync), or (2) it sits INSIDE that checkout's tree and
    the two have the same ``host/owner/repo`` origin, or (3) a checkout registered ANYWHERE before it has that same origin (a clone
    made in a scratch folder is no repo of its own either), unless *named*. This is what a SYNC needs to pick ONE hosted wiki; it
    proves nothing about the checkout, so :func:`clone_reason` (what ``shapa update`` drops from the registry) never uses it. A repo
    nested in another with a different origin is its own repo; a clone on another machine has nothing around it and is that
    machine's primary."""
    here = checkout_dir(root)
    try:
        real = here.resolve()
    except OSError:
        return None
    raw = origin_url(real)
    if _LOCAL_URL_RE.match(raw) and not named:
        path = raw[len("file://"):] if raw.startswith("file://") else raw
        try:
            target = (real / Path(path).expanduser()).resolve()  # an absolute path stays itself
        except (OSError, RuntimeError):
            target = None
        if target is not None and target != real and (target / ".git").is_dir() and _has_wiki(target):
            return target
    ident = _identity(raw)
    if ident:
        for parent in real.parents:
            if (parent / ".git").is_dir() and _has_wiki(parent) and _identity(origin_url(parent)) == ident:
                return parent
        # a key the operator chose makes a distinct hosted wiki: an older twin of the same origin is no reason to refuse it
        return None if named else _registered_primary(real, ident)
    return None


_AGENT_OWN = re.compile(r"agent-[0-9a-f]{6,}")   # the name an agent's worktree gets (agent- plus a hex id)


def temp_roots() -> list[Path]:
    """The scratch folders of this machine, resolved: a checkout there is a throwaway, never a repo of the operator's."""
    out: list[Path] = []
    for raw in (tempfile.gettempdir(), "/tmp", "/var/tmp", "/dev/shm", os.environ.get("TMPDIR")):
        if not raw:
            continue
        try:
            p = Path(raw).resolve()
        except OSError:
            continue
        if p != Path(p.anchor) and p not in out:   # never the filesystem root itself
            out.append(p)
    return out


def clone_reason(wiki_root) -> str:
    """Why the checkout *wiki_root* sits in is PROVABLY a worktree or a copy of another checkout, and so no wiki of its own; ``""``
    for anything else. Only the layout a harness or a builder makes counts: a ``.worktrees/<name>`` folder of a git checkout, a
    ``<checkout>/.claude/worktrees/agent-<hex>`` folder, a ``.git`` that is a FILE (a linked git worktree, whose common dir is the
    primary's), or a temp folder of this machine. A folder name further up the path never counts (``~/Projects/agent-pay/web`` is a
    repo), and neither does a shared origin: two checkouts of one repository are both the operator's until they say otherwise
    (:func:`clone_of` names the candidate, for a report). The folder rules read the real path, so a symlink cannot move a clone out
    of its folder. The folder is the wiki's OWN checkout, never :func:`checkout_dir` (a linked worktree's database path resolves to
    its primary's file, which would judge the primary instead and call the worktree a repo)."""
    try:
        return _folder_reason(Path(wiki_root).resolve().parent)
    except OSError:
        return ""


def _layout_reason(real: Path) -> str:
    """The worktree layouts of :func:`clone_reason`, each tied to the checkout that holds it (its ``.git`` is there)."""
    for a in real.parents:
        holder = a.parent
        if a.name == ".worktrees" and (holder / ".git").exists():
            return f"it sits under {holder}/.worktrees"
        if (a.name == "worktrees" and holder.name == ".claude" and (holder.parent / ".git").exists()
                and _AGENT_OWN.fullmatch(real.relative_to(a).parts[0])):
            return f"it is an agent's worktree of {holder.parent}"
    return ""


def _folder_reason(real: Path, temp: bool = True) -> str:
    """The folder rules of :func:`clone_reason` for the resolved checkout *real*: where it sits, and what its ``.git`` is."""
    reason = _layout_reason(real)
    if reason:
        return reason
    for t in (temp_roots() if temp else ()):
        if real.is_relative_to(t):
            return "it sits in a temp folder"
    if (real / ".git").is_file():
        return "its .git is a file: a linked git worktree"
    return ""


def is_named(root, key: str | None = None, rdir: Path | None = None) -> bool:
    """Whether the wiki has a key the operator chose: passed now, or kept from an earlier ``--key``."""
    if key:
        return True
    return bool(syncstate.named_key(syncstate.state_path(rdir or syncstate.remote_dir(), db.db_path(root))))


def wikis_in_scope(cwd, everything: bool) -> list[Path]:
    """The wiki directories to sync: this repo's and the global one, or every
    registered wiki with ``--all`` (the global wiki always included)."""
    if everything:
        found = [Path(p) for p in registry.load() if registry.is_wiki(p)]
        found.append(config.global_root())
    else:
        found = [wr.path for wr in config.wiki_roots(cwd) if wr.kind in ("repo", "global")]
    out, seen = [], set()
    for p in found:
        try:
            real = Path(p).resolve()
        except OSError:
            continue
        if real in seen or not registry.is_wiki(real):
            continue
        seen.add(real)
        out.append(real)
    return out


def run_sync(client: Client, rdir: Path, roots: list[Path], *, key: str | None = None,
             dry_run: bool = False, if_changed: bool = False, wait: float = 30.0
             ) -> list[sync.SyncResult]:
    results = []
    for root in roots:
        primary = None if is_global(root) else clone_of(root, named=is_named(root, key, rdir))
        if primary is not None:
            # A clone's wiki is a copy of the primary's: never a hosted wiki of its own, whatever key it is given.
            results.append(sync.SyncResult(
                key=folder_name(root), status="clone", dry_run=dry_run, primary=str(primary),
                message=f"this checkout is a clone of {primary}: its wiki is a copy, so it is not synced as a wiki of its own; "
                        f"run `shapa remote sync` from {primary}"))
            continue
        k = wiki_key(root, key, rdir)
        if k is None:
            results.append(sync.SyncResult(
                key=folder_name(root), status="needs-key",
                message="this repo has no git origin, so it has no automatic wiki key; "
                        "run `shapa remote sync --key KEY` once (the key is kept)"))
            continue
        try:
            res = sync.sync_wiki(root, client=client, rdir=rdir, key=k, name=k,
                                 kind="global" if is_global(root) else "repo",
                                 origin="" if is_global(root) else git_origin(root),
                                 dry_run=dry_run, if_changed=if_changed, wait=wait,
                                 named=bool(key) and not is_global(root))
        except Exception as exc:  # one wiki's bug must not stop the others
            res = sync.SyncResult(key=k, status="error",
                                  message=f"unexpected {type(exc).__name__}")
        results.append(res)
    return results


def summary_line(results: list[sync.SyncResult]) -> str:
    """One line for what a run moved or failed to move, "" only when it moved nothing and nothing was held back: a
    wiki with no key, one with no database, one a concurrent sync holds, a record the server refused, one that was
    invalid or over the size limit, and note files left out off the default branch are each named."""
    ok = [r for r in results if r.status == "ok"]
    sent = sum(r.sent_put + r.sent_del for r in ok)
    got = sum(r.applied for r in ok)
    refused = sum(len(r.refused) for r in ok)
    parts = []
    if sent or got or refused:
        parts.append(f"synced {len(results)} wiki(s) - sent {sent}, received {got}"
                     + (f", the server refused {refused}" if refused else ""))
    failed = [r for r in results if r.status == "error"]
    if failed:
        parts.append(f"sync failed for {failed[0].key}: {failed[0].message or 'error'}"
                     + (f" (+{len(failed) - 1} more)" if len(failed) > 1 else ""))
    held = sum(r.invalid + len(r.oversized) for r in ok)
    if held:
        parts.append(f"{held} record(s) not synced (invalid or over the size limit)")
    if any(r.notes_skipped for r in ok):
        parts.append("note files not synced (checkout is off its default branch)")
    cloned = [r for r in results if r.status == "clone"]
    if cloned:
        parts.append(f"{cloned[0].key} is a clone of {cloned[0].primary}: sync from there, not from here"
                     + (f" (+{len(cloned) - 1} more)" if len(cloned) > 1 else ""))
    for status, text in (("needs-key", "has no wiki key (no git origin): run `shapa remote sync --key KEY`"),
                         ("skipped", "was skipped (no database: run `shapa upgrade`)"),
                         ("busy", "is busy (another sync holds it)")):
        named = [r for r in results if r.status == status]
        if named:
            parts.append(f"{named[0].key} {text}" + (f" (+{len(named) - 1} more)" if len(named) > 1 else ""))
    return "shapa remote: " + "; ".join(parts) if parts else ""


def _hook_cwd(raw: str) -> str | None:
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return None
    cwd = data.get("cwd") if isinstance(data, dict) else None
    return cwd if isinstance(cwd, str) and cwd else None


def _logged_in_but_unreadable(rdir: Path) -> bool:
    """A login exists (``remote.json``) but its credentials do not load: the token is unreadable (a sandbox that hides it),
    missing or damaged. A device that never logged in has no ``remote.json`` and stays silent."""
    return (rdir / syncstate.CONFIG_NAME).exists()


def run_hook(args, creds, *, transport=None, stdin=None) -> int:
    """The hook form. Always returns 0; prints at most one line, and keeps it in ``last-hook.json`` for the session
    start and ``shapa remote status``: what the run sent and received, or why it did not run or did not finish. A run
    that moved nothing and failed at nothing is silent."""
    try:
        raw = (stdin if stdin is not None else sys.stdin).read()
    except Exception:
        raw = ""
    rdir = syncstate.remote_dir()
    if creds is None:
        if _logged_in_but_unreadable(rdir):
            _report("shapa remote: sync skipped - the stored login cannot be read (token missing, unreadable or "
                    "hidden from this process); run `shapa remote status`", rdir)
        return 0
    deadline = time.monotonic() + HOOK_BUDGET
    box: dict[str, str] = {}

    def work() -> None:
        try:
            client = Client(creds.url, creds.token, transport=transport, deadline=deadline)
            cwd = _hook_cwd(raw) or args.cwd
            results = run_sync(client, rdir, wikis_in_scope(cwd, args.all),
                               key=args.key, if_changed=args.if_changed,
                               wait=max(0.0, deadline - time.monotonic()))
            box["line"] = summary_line(results)
        except Exception as exc:
            box["line"] = f"shapa remote: sync failed - {clean_text(exc, 120) or type(exc).__name__}"

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(HOOK_BUDGET)
    if worker.is_alive() and "line" not in box:
        box["line"] = (f"shapa remote: sync did not finish in {HOOK_BUDGET:g} s (server slow or unreachable); "
                       "run `shapa remote sync` to see why")
    _report(box.get("line", ""), rdir)
    return 0


def _report(line: str, rdir: Path) -> None:
    """Print the one line (never more) and keep it for the session start. Nothing here may raise."""
    try:
        line = clean_text(line, 200)
        syncstate.write_hook_record(line, rdir)
        if line:
            print(line)
    except Exception:
        pass
