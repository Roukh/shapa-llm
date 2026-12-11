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

A workflow is SEGMENTED like a rule (J316): ``role:orchestrator`` or ``role:subagent`` (both tags, or neither, for every
role), an optional ``agent:NAME`` (one named agent), and its segment: the wiki it lives in (``global`` or ``repo``), narrowed
by ``service:NAME`` and ``folder:PATH`` tags. :func:`applies` is the one test of whether a workflow fits an active role, agent
and scope, and :func:`for_segment` returns the active versions that do (what a scoped load and a subagent start call).

A workflow also UPDATES FROM FEEDBACK, as a skill does (``skills.lesson_from_row``): a rule, memory or issue that names it (a
``workflow:NAME`` tag, an ``about`` link to a version, or ``shapa learn apply --into workflow:NAME``) files a PENDING new
version with the lesson quoted; only ``shapa workflow activate`` makes it live, and nothing here activates by itself.

CLI::

    shapa workflow [list] [--scope global|repo] [--role R] [--agent A] [--segment S] [--json]
    shapa workflow show NAME [--version N] [--scope ...]
    shapa workflow add NAME --scope ... [--role R]... [--agent A]... [--service S]... [--folder P]... [--body TEXT | --file PATH | stdin]
    shapa workflow edit NAME --scope ... [--role R]... [--body TEXT | --file PATH | stdin]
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
    roles: list[str] | None = None
    agents: list[str] | None = None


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
    return WorkflowVersion(name, int(version), status, d.body, d.id, d.created, d.updated, db.scope_tags_of(tags),
                           *_who_of(tags))


def _who_of(tags) -> tuple[list[str], list[str]]:
    """The roles and agent names a tag list carries (well-formed values only, sorted)."""
    roles = sorted(t[len(db.ROLE_PREFIX):] for t in tags if t.startswith(db.ROLE_PREFIX) and t[len(db.ROLE_PREFIX):] in db.ROLES)
    agents = sorted(t[len(db.AGENT_PREFIX):] for t in tags if t.startswith(db.AGENT_PREFIX)
                    and db._SERVICE_RE.fullmatch(t[len(db.AGENT_PREFIX):]))
    return roles, agents


def segments_of(label: str, v: WorkflowVersion) -> list[str]:
    """The segments a workflow belongs to: its ``service:NAME`` and ``folder:PATH`` tags, or the wiki it lives in
    (*label*: ``global`` or ``repo``) when it carries neither."""
    scopes = v.scopes or {}
    named = [db.SERVICE_PREFIX + x for x in scopes.get("service", [])] + [db.FOLDER_PREFIX + x for x in scopes.get("folder", [])]
    return named or [label]


def applies(tags, *, role: str | None = None, agent: str | None = None, actions=(), services=(), folders=()) -> bool:
    """Does a workflow carrying *tags* fit this role, agent and scope? A role tag limits it to that role (a caller that
    names no role gets none of the role-bound workflows), an ``agent:`` tag to that agent, and in each of the families
    action, service and folder in which it carries a tag, the caller's active values must hold one of them; a family it
    carries no tag in does not limit it. ``hosted/src/workflows.ts`` ``workflowApplies`` is the twin
    (``hosted/test/workflow-segment-cases.json`` holds the two equal)."""
    tags = set(tags)
    roles, agents = _who_of(tags)
    if roles and role not in roles:
        return False
    if agents and agent not in agents:
        return False
    scopes = db.scope_tags_of(tags)
    return all(not wanted or set(wanted) & set(have) for wanted, have in
               ((scopes["action"], actions), (scopes["service"], services), (scopes["folder"], folders)))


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
                    "steps": steps(cur.body), "scopes": cur.scopes, "roles": cur.roles, "agents": cur.agents})
    return out


def as_dict(v: WorkflowVersion, body: bool = False) -> dict:
    out = {"name": v.name, "version": v.version, "status": v.status, "scopes": v.scopes, "roles": v.roles,
           "agents": v.agents, "steps": steps(v.body), "id": v.doc_id}
    if body:
        out["body"] = v.body
    return out


#: The tag families a workflow's segment is made of: a new version keeps the ones the version before it carried, and
#: tags given for a family replace that family.
_SEGMENT_FAMILIES = (db.ACTION_PREFIX, db.SERVICE_PREFIX, db.FOLDER_PREFIX, db.ROLE_PREFIX, db.AGENT_PREFIX)


def _segment_tags(conn: sqlite3.Connection, prev: WorkflowVersion | None, given: list[str]) -> list[str]:
    """The segment tags of a new version: *given* tags win per family, the rest come from the version before."""
    kept = [t for t in (sorted(db._tags_of(conn, prev.doc_id)) if prev else [])
            if t.startswith(_SEGMENT_FAMILIES) and not any(t.startswith(f) and any(g.startswith(f) for g in given) for f in _SEGMENT_FAMILIES)]
    return [*kept, *dict.fromkeys(given)]


def segment_tags(*, roles=(), agents=(), actions=(), services=(), folders=()) -> list[str]:
    """Tags for the segment a workflow is written for (each value checked when the version is stored)."""
    return [*(db.ROLE_PREFIX + r for r in roles), *(db.AGENT_PREFIX + a for a in agents), *(db.ACTION_PREFIX + a for a in actions),
            *(db.SERVICE_PREFIX + s for s in services), *(db.FOLDER_PREFIX + f for f in folders)]


def add_version(conn: sqlite3.Connection, name: str, body: str, *, new: bool = False, active: bool = False,
                source: str = "workflow", privileged: bool = False, segment: list[str] | None = None) -> WorkflowVersion:
    """Write the next version of a workflow. ``new`` starts one (refused when it exists), otherwise it must exist.
    ``active`` makes it the active version (the one before becomes ``previous``), otherwise it is ``pending``;
    *privileged* (the local CLI) lets a new version of a baseline workflow keep stage 0. *segment* (see
    :func:`segment_tags`) sets the role, agent and scope tags; a version without any keeps the previous one's."""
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
    prev = existing[-1] if existing else None
    carried = skills._inherited_stage(conn, prev, privileged)
    # the scope tags of the stage helper and the segment tags overlap: the segment is decided once, here
    carried = [t for t in carried if not t.startswith(_SEGMENT_FAMILIES)] + _segment_tags(conn, prev, segment or [])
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


def for_segment(roots, *, role: str | None = None, agent: str | None = None, actions=(), services=(), folders=()) -> list[dict]:
    """The ACTIVE workflows of the global and repo wikis in *roots* that fit a role, agent and scope (:func:`applies`): what
    the scoped load and the subagent start call. Each is ``{name, version, wiki, roles, agents, segments, steps, id, body}``,
    the global wiki's first, then each wiki's by name; a wiki with no database is skipped."""
    out: list[dict] = []
    for wr in sorted(roots, key=lambda r: r.kind != "global"):
        if wr.kind not in ("global", "repo") or not db.exists(wr.path):
            continue
        try:
            conn = db.connect(wr.path)
        except sqlite3.Error:
            continue
        try:
            for name, vs in sorted(_all(conn).items()):
                cur = next((v for v in reversed(vs) if v.status == "active"), None)
                if cur is None or not applies(db._tags_of(conn, cur.doc_id), role=role, agent=agent, actions=actions,
                                              services=services, folders=folders):
                    continue
                out.append({**as_dict(cur, body=True), "wiki": wr.kind, "segments": segments_of(wr.kind, cur)})
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    return out


# --- feedback: a lesson from a row ----------------------------------------------------------------

#: Lesson text kept in a version (the skills' cap), and workflows one row may feed.
LESSON_BODY_MAX = 1500
MAX_LESSON_WORKFLOWS = 3


def _named_workflows(conn: sqlite3.Connection, row_id: str) -> list[str]:
    """Workflows a row names: a ``workflow:NAME`` tag, or an ``about`` link to a version."""
    names: list[str] = []
    for (t,) in conn.execute("SELECT tag FROM tags WHERE id = ? AND tag LIKE 'workflow:%'", (row_id,)):
        n = t[len(NAME_TAG):]
        if NAME_RE.match(n) and n not in names:
            names.append(n)
    for (dst,) in conn.execute("SELECT dst FROM links WHERE src = ? AND rel = 'about'", (row_id,)):
        d = db.get_doc(conn, dst) if db.kind_of(dst) == "D" else None
        v = _from_doc(d) if d else None
        if v and v.name not in names:
            names.append(v.name)
    return names


_MENTION_RE = re.compile(r"(?<![\w:-])workflow:([a-z0-9][a-z0-9-]{0,63})(?![\w:-])")


def named_in(conn: sqlite3.Connection, text: str) -> list[str]:
    """The ``workflow:NAME`` tags for the workflows that exist and that *text* names as ``workflow:NAME`` (at most
    :data:`MAX_LESSON_WORKFLOWS`): how a correction that names a workflow is tied to it. A name that is no workflow is ignored."""
    out: list[str] = []
    for name in _MENTION_RE.findall(str(text or "")):
        if name not in [t[len(NAME_TAG):] for t in out] and versions(conn, name):
            out.append(NAME_TAG + name)
    return out[:MAX_LESSON_WORKFLOWS]


def _quote(text: str, limit: int) -> str:
    return "\n".join("> " + line for line in text.strip()[:limit].splitlines() if line.strip())


def lesson_from_row(conn: sqlite3.Connection, row_id: str) -> list[WorkflowVersion]:
    """File a PENDING version for each workflow the row names (once per row): the workflow's latest version plus the
    lesson, quoted line by line so it can open no step of its own. Never activates; ``shapa workflow activate`` does."""
    row = db.get_row(conn, row_id)
    if row is None:
        return []
    out = []
    for name in _named_workflows(conn, row_id)[:MAX_LESSON_WORKFLOWS]:
        vs = versions(conn, name)
        if not vs:
            continue
        marker = f"[{row.id}]"
        if any(marker in v.body for v in vs):
            continue
        if sum(1 for v in vs if v.status == "pending") >= MAX_PENDING:
            continue  # the review queue is full: new lessons wait until the operator clears it
        lesson = f"\n\n## Lesson {marker} ({db.KIND_NAMES[row.kind]}, pending review)\n\n{_quote(row.summary, 200)}"
        if row.body.strip():
            lesson += "\n>\n" + _quote(row.body, LESSON_BODY_MAX)
        if len(vs[-1].body) + len(lesson) > BODY_MAX:
            continue
        out.append(add_version(conn, name, vs[-1].body + lesson, source=f"lesson:{row.id}"))
    return out


def _line(v: WorkflowVersion) -> str:
    return f"{v.name} v{v.version} ({v.status}, {steps(v.body)} steps)"


def _add_segment_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--role", action="append", choices=list(db.ROLES), help="orchestrator or subagent (give both, or none, for every role)")
    p.add_argument("--agent", action="append", help="the agent this workflow is for")
    p.add_argument("--action", action="append", choices=list(db.ACTIONS))
    p.add_argument("--service", action="append")
    p.add_argument("--folder", action="append")


def _listed(s: dict, label: str, role: str | None, agent: str | None, segment: str | None) -> bool:
    """Does a summary match the ``list`` filters? A role or agent filter keeps the workflows bound to it and those bound
    to none; a segment is ``global``, ``repo`` (the wiki, for a workflow with no service or folder tag), ``service:NAME`` or ``folder:PATH``."""
    if role and s["roles"] and role not in s["roles"]:
        return False
    if agent and s["agents"] and agent not in s["agents"]:
        return False
    if segment:
        scopes = s["scopes"] or {}
        named = [db.SERVICE_PREFIX + x for x in scopes.get("service", [])] + [db.FOLDER_PREFIX + x for x in scopes.get("folder", [])]
        return segment in (named or [label])
    return True


def run_workflow(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="shapa workflow", description="Checklists agents follow, as versioned records, "
                                "global or per project.")
    p.add_argument("--cwd", default=None)
    sub = p.add_subparsers(dest="cmd")
    add = _subcommand_adder(sub)
    scope_kw = dict(choices=["repo", "global"])
    ls = add("list")
    ls.add_argument("--scope", default=None, **scope_kw)
    ls.add_argument("--role", choices=list(db.ROLES), help="only workflows for this role (and those bound to no role)")
    ls.add_argument("--agent", help="only workflows for this agent (and those bound to no agent)")
    ls.add_argument("--segment", help="only workflows in this segment: global, repo, service:NAME or folder:PATH")
    ls.add_argument("--json", action="store_true")
    sh = add("show")
    sh.add_argument("name")
    sh.add_argument("--version", type=int)
    sh.add_argument("--scope", default=None, **scope_kw)
    a = add("add", help="start a workflow: version 1, active")
    a.add_argument("name")
    a.add_argument("--scope", required=True, **scope_kw)
    _add_segment_flags(a)
    _add_body_flags(a)
    ed = add("edit", help="a new version (pending unless --activate); the old one is kept")
    ed.add_argument("name")
    ed.add_argument("--scope", required=True, **scope_kw)
    ed.add_argument("--activate", action="store_true")
    _add_segment_flags(ed)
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
                    listed += [{**s, "scope": label} for s in summaries(conn)
                               if _listed(s, label, args.role, args.agent, args.segment)]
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
                who = "".join(f" {k}:{','.join(s[key])}" for k, key in (("role", "roles"), ("agent", "agents")) if s[key])
                print(f"{s['name']} [{s['scope']}] {act}{pend}, {s['steps']} steps{who}")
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
                        source="cli", privileged=True,
                        segment=segment_tags(roles=args.role or (), agents=args.agent or (), actions=args.action or (),
                                             services=args.service or (), folders=args.folder or ()))
        print(_line(v))
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> None:
    run(run_workflow, list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    main()
