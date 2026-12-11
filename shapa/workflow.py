"""``shapa workflow`` - checklists agents follow, as versioned records, global or per project.

A workflow version is a document (kind ``D``), like a skill version (``skills.py``): no new record kind and no
schema change, the tags carry the state, and it syncs like any document:

=================  =========================================================
tag                meaning
=================  =========================================================
``workflow``       marks the document as a workflow version (reserved, not a project document)
``workflow:NAME``  which workflow (a slug: ``a-z 0-9 -``, up to 64)
``v:N``            the version number, 1 upward
``status:S``       ``active`` (the one in use), ``pending`` (written by a tool
                   that may not activate) or ``previous`` (an earlier active one, kept)
=================  =========================================================

The body is a markdown checklist (``- [ ] step``). An edit writes a NEW version and keeps the old one as
``previous``; a tool that is not the operator's CLI (the local MCP, the Worker) writes a ``pending`` version
and only ``shapa workflow activate`` puts it in use. A new version keeps the scopes and the stage of the one
before it (``action:NAME``, ``service:NAME``, ``folder:PATH``, ``stage:N``: see ``db.check_scope_tags``).

CLI::

    shapa workflow [list] [--scope global|repo] [--json]
    shapa workflow show NAME [--version N] [--scope ...]
    shapa workflow add NAME --scope ... [--body TEXT | --file PATH | stdin]
    shapa workflow edit NAME --scope ... [--body TEXT | --file PATH | stdin]
    shapa workflow activate NAME [--version N] --scope ...
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from shapa import db
from shapa.docs import _add_body_flags, _body_from
from shapa.ledger import CommandError, _connect, _roots, _subcommand_adder, run, scoped_root

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
#: One checklist step: a bullet or a number, then ``[ ]`` or ``[x]``, then text. The Worker's ``workflows.ts`` holds the same pattern.
ITEM_RE = re.compile(r"^[ \t]*(?:[-*+]|\d{1,3}[.)])[ \t]+\[[ xX]\][ \t]+\S", re.M)
BODY_MAX = 50_000        # characters of a workflow body; the Worker holds the same cap
MAX_PENDING = 5          # pending versions of one workflow, as for a skill
STATUSES = ("active", "pending", "previous")
NAME_TAG = "workflow:"
VERSION_TAG = "v:"
STATUS_TAG = "status:"


@dataclass
class WorkflowVersion:
    name: str
    version: int
    status: str
    body: str
    doc_id: str
    created: str
    updated: str
    scopes: dict | None = None


def _name(name: str) -> str:
    name = (name or "").strip()
    if not NAME_RE.match(name):
        raise db.LedgerError(f"a workflow name is a slug: a-z, 0-9 and -, up to 64 (got {name!r})")
    return name


def check_body(body: str) -> str:
    """The body as stored: non-empty, at most :data:`BODY_MAX` characters, with at least one checklist step."""
    body = str(body or "").strip()
    if not body:
        raise db.LedgerError("a workflow needs a body: a markdown checklist")
    if len(body) > BODY_MAX:
        raise db.LedgerError(f"a workflow is at most {BODY_MAX} characters")
    if not ITEM_RE.search(body):
        raise db.LedgerError("a workflow is a checklist: at least one step written `- [ ] text`")
    return body


def steps(body: str) -> int:
    return len(ITEM_RE.findall(body or ""))


def _from_doc(d: db.Doc) -> WorkflowVersion | None:
    tags = set(d.tags)
    if db.WORKFLOW_TAG not in tags:
        return None
    name = next((t[len(NAME_TAG):] for t in sorted(tags) if t.startswith(NAME_TAG)), "")
    version = next((t[len(VERSION_TAG):] for t in sorted(tags) if t.startswith(VERSION_TAG)), "")
    status = next((t[len(STATUS_TAG):] for t in sorted(tags) if t.startswith(STATUS_TAG)), "pending")
    if not NAME_RE.match(name) or not version.isdigit() or status not in STATUSES:
        return None  # a record that only looks like a workflow (a synced one, hand-tagged)
    return WorkflowVersion(name, int(version), status, d.body, d.id, d.created, d.updated, db.scope_tags_of(tags))


def versions(conn: sqlite3.Connection, name: str) -> list[WorkflowVersion]:
    """Every version of a workflow, oldest first, found by its ``workflow:NAME`` tag."""
    ids = [r[0] for r in conn.execute("SELECT id FROM tags WHERE tag = ? AND id >= 'D' AND id < 'E'", (NAME_TAG + name,))]
    out = [v for v in (_from_doc(d) for d in (db.get_doc(conn, i) for i in ids) if d) if v and v.name == name]
    return sorted(out, key=lambda v: (v.version, v.created))


def _all(conn: sqlite3.Connection) -> dict[str, list[WorkflowVersion]]:
    out: dict[str, list[WorkflowVersion]] = {}
    if not db._has_table(conn, "docs"):
        return out
    ids = [r[0] for r in conn.execute("SELECT id FROM tags WHERE tag = ? AND id >= 'D' AND id < 'E'", (db.WORKFLOW_TAG,))]
    for d in (db.get_doc(conn, i) for i in ids):
        v = _from_doc(d) if d else None
        if v:
            out.setdefault(v.name, []).append(v)
    return {k: sorted(vs, key=lambda v: (v.version, v.created)) for k, vs in out.items()}


def get(conn: sqlite3.Connection, name: str, version: int | None = None) -> WorkflowVersion | None:
    """One version: *version* (a pending one included), else the active one."""
    vs = versions(conn, name)
    if version is not None:
        return next((v for v in vs if v.version == version), None)
    active = [v for v in vs if v.status == "active"]
    return active[-1] if active else None


def summaries(conn: sqlite3.Connection) -> list[dict]:
    """Every workflow by name: its active version, pending versions, step count and scopes."""
    out = []
    for name, vs in sorted(_all(conn).items()):
        cur = next((v for v in reversed(vs) if v.status == "active"), vs[-1])
        out.append({"name": name, "active": next((v.version for v in reversed(vs) if v.status == "active"), None),
                    "pending": [v.version for v in vs if v.status == "pending"], "versions": len(vs),
                    "steps": steps(cur.body), "scopes": cur.scopes})
    return out


def as_dict(v: WorkflowVersion, body: bool = False) -> dict:
    out = {"name": v.name, "version": v.version, "status": v.status, "scopes": v.scopes, "steps": steps(v.body), "id": v.doc_id}
    if body:
        out["body"] = v.body
    return out


def add_version(conn: sqlite3.Connection, name: str, body: str, *, new: bool = False, active: bool = False,
                source: str = "workflow", privileged: bool = False) -> WorkflowVersion:
    """Write the next version of a workflow. ``new`` starts one (refused when it exists), otherwise it must exist.
    ``active`` makes it the active version (the one before becomes ``previous``), otherwise it is ``pending``;
    *privileged* (the local CLI) lets a new version of a baseline workflow keep stage 0."""
    from shapa import skills

    name = _name(name)
    body = check_body(body)
    existing = versions(conn, name)
    if new and existing:
        raise db.LedgerError(f"workflow {name!r} exists: use `shapa workflow edit {name}` for a new version")
    if not new and not existing:
        raise db.LedgerError(f"no workflow {name!r}: use `shapa workflow add {name}` to start it")
    if sum(1 for v in existing if v.status == "pending") >= MAX_PENDING:
        raise db.LedgerError(f"{name} has {MAX_PENDING} pending versions: activate or retire one first")
    number = max((v.version for v in existing), default=0) + 1
    first_active = active and not existing
    carried = skills._inherited_stage(conn, existing[-1] if existing else None, privileged)
    doc_id = db.add_doc(conn, name, body, source=source, system=True, alias=f"{NAME_TAG}{name}.v{number}",
                        privileged=privileged,
                        tags=[db.WORKFLOW_TAG, f"{NAME_TAG}{name}", f"{VERSION_TAG}{number}",
                              f"{STATUS_TAG}{'active' if first_active else 'pending'}", *carried])
    version = _from_doc(db.get_doc(conn, doc_id))
    if active and not first_active:
        version = activate(conn, name, number)
    return version


def activate(conn: sqlite3.Connection, name: str, version: int | None = None) -> WorkflowVersion:
    """Make one version active: *version*, or the newest pending one. The one that was active becomes ``previous``;
    nothing is deleted. The stage the old version held passes to the new one (a baseline workflow stays baseline)."""
    name = _name(name)
    vs = versions(conn, name)
    if not vs:
        raise db.LedgerError(f"no workflow {name!r}")
    if version is None:
        pending = [v for v in vs if v.status == "pending"]
        if not pending:
            raise db.LedgerError(f"no pending version of {name!r} to activate")
        target = pending[-1]
    else:
        target = next((v for v in vs if v.version == int(version)), None)
        if target is None:
            raise db.LedgerError(f"no version {version} of {name!r}")
    olds = [v for v in vs if v.status == "active" and v.doc_id != target.doc_id]
    stage = db.stage_of(db._tags_of(conn, target.doc_id))
    if stage is None and olds:
        stage = db.stage_of(db._tags_of(conn, olds[-1].doc_id))
    for v in olds:
        db.retag(conn, v.doc_id, add=[STATUS_TAG + "previous"], drop_prefix=STATUS_TAG, privileged=True)
    if stage is not None and db.stage_of(db._tags_of(conn, target.doc_id)) is None:
        db.retag(conn, target.doc_id, add=[f"{db.STAGE_PREFIX}{stage}"], drop=[db.STAGE_PROPOSED], privileged=True)
    if target.status != "active":
        db.retag(conn, target.doc_id, add=[STATUS_TAG + "active"], drop_prefix=STATUS_TAG, privileged=True)
    return get(conn, name, target.version)


def _line(v: WorkflowVersion) -> str:
    return f"{v.name} v{v.version} ({v.status}, {steps(v.body)} steps)"


def run_workflow(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="shapa workflow", description="Checklists agents follow, as versioned records, "
                                "global or per project.")
    p.add_argument("--cwd", default=None)
    sub = p.add_subparsers(dest="cmd")
    add = _subcommand_adder(sub)
    scope_kw = dict(choices=["repo", "global"])
    ls = add("list")
    ls.add_argument("--scope", default=None, **scope_kw)
    ls.add_argument("--json", action="store_true")
    sh = add("show")
    sh.add_argument("name")
    sh.add_argument("--version", type=int)
    sh.add_argument("--scope", default=None, **scope_kw)
    a = add("add", help="start a workflow: version 1, active")
    a.add_argument("name")
    a.add_argument("--scope", required=True, **scope_kw)
    _add_body_flags(a)
    ed = add("edit", help="a new version (pending unless --activate); the old one is kept")
    ed.add_argument("name")
    ed.add_argument("--scope", required=True, **scope_kw)
    ed.add_argument("--activate", action="store_true")
    _add_body_flags(ed)
    ac = add("activate", help="make the newest pending (or --version N) version the active one")
    ac.add_argument("name")
    ac.add_argument("--version", type=int)
    ac.add_argument("--scope", required=True, **scope_kw)
    args = p.parse_args(argv)
    cmd = args.cmd or "list"

    if cmd in ("list", "show"):
        scope = getattr(args, "scope", None)
        targets = [(scope, scoped_root(scope, args.cwd))] if scope else [
            (wr.kind, Path(wr.path)) for wr in _roots(args.cwd) if wr.kind in ("global", "repo") and db.exists(wr.path)]
        found = False
        listed: list[dict] = []
        for label, root in targets:
            conn = _connect(root)
            try:
                if cmd == "list":
                    listed += [{**s, "scope": label} for s in summaries(conn)]
                    continue
                v = get(conn, args.name, args.version)
                if v is not None:
                    found = True
                    print(f"# {_line(v)} [{label}] {v.doc_id}\n\n{v.body}")
            finally:
                conn.close()
        if cmd == "list":
            if getattr(args, "json", False):
                print(json.dumps({"workflows": listed}, indent=2))
            for s in [] if getattr(args, "json", False) else listed:
                pend = f", pending v{', v'.join(map(str, s['pending']))}" if s["pending"] else ""
                act = f"active v{s['active']}" if s["active"] else "none active"
                print(f"{s['name']} [{s['scope']}] {act}{pend}, {s['steps']} steps")
        elif not found:
            raise CommandError(f"no workflow {args.name!r} version {args.version}" if args.version else
                               f"no active workflow {args.name!r} (a pending version is read with --version N)")
        return 0

    conn = _connect(scoped_root(args.scope, args.cwd), create=cmd == "add")
    try:
        if cmd == "activate":
            print(_line(activate(conn, args.name, args.version)))
            return 0
        body = _body_from(args, allow_stdin=True)
        if body is None:
            raise CommandError("a body is required: --body, --file, or piped stdin")
        v = add_version(conn, args.name, body, new=cmd == "add", active=cmd == "add" or args.activate,
                        source="cli", privileged=True)
        print(_line(v))
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> None:
    run(run_workflow, list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    main()
