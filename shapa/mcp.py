"""The MCP stdio server - the vendor-neutral, on-demand surface every MCP
client (Codex, OpenCode, anything else that speaks the protocol) can reach
today (shapa-backend-spec.md §7.1).

Exposes four tools:

  search(query, k=8, root=None)
      Ranked search across every wiki in scope (:func:`shapa.fetch.select_multi`)
      - the same merge Tier 2/3 use, snippet-truncated.
  get(id, root=None)
      One note's FULL body by id (Tier 3 - no snippet truncation), searched
      across every wiki in scope. Reports the id as ambiguous (rather than
      picking one) when it exists in more than one root - the same
      never-silently-decide contract ``fetch.py``'s F09 collision handling
      already has for reads.
  save(scope, summary, body, type="memory", tags=None, id=None, root=None)
      A scope-gated write. ``scope`` is REQUIRED and is exactly
      ``"global"`` or ``"repo"`` (operator decision, spec §10 #4/#6 -
      ``"external"`` is retired); there is no silent default, matching
      ``placement.md``'s "never guess" rule. ``repo`` requires a repo-local
      wiki to already exist (``shapa init`` first) - it is never created as
      a side effect of a write.
  placement()
      The scope decision rule itself (``shapa/assets/placement.md``,
      installed into every wiki by ``shapa init``), for a client that wants
      to ask before it writes.

Transport: a stdlib-only, dependency-free line-delimited JSON-RPC 2.0 loop
over stdio implementing the minimal MCP surface (``initialize``,
``tools/list``, ``tools/call``) - this framing is exactly what a real MCP
stdio client speaks, so it interoperates whether or not the optional
``mcp`` SDK package (the ``[mcp]`` extra) happens to be installed; this
module never imports it. This is the "stdlib-only JSON-RPC shim" §3/§7.1
describe, and here it is the whole implementation, not just a fallback
branch - see the Slice 6 report for why.

CLI::

    shapa mcp                 # run the stdio server (stdin/stdout, blocks)
    python3 -m shapa.mcp --cwd /path/to/repo   # pin wiki discovery (testing)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from shapa import __version__, config, fetch, frontmatter, memlog
from shapa.nodes import load_nodes
from shapa.validate import validate_node

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
PLACEMENT_ASSET = ASSETS_DIR / "placement.md"

PROTOCOL_VERSION = "2024-11-05"
INSTRUCTIONS = ("The operator's baseline rules and focus come with the session start and win over your "
                "own defaults; fetch more by tag (`search` with tags), answer \"what do I need to do\" "
                "from `tasks`, and save every decision, idea and task back.")
SERVER_NAME = "shapa"

from shapa.save import DB_ONLY_TYPES, TASK_TYPES, VALID_NOTE_TYPES  # one list of types, CLI and MCP

VALID_SAVE_SCOPES = {"global", "repo"}
MAX_SUMMARY_CHARS = 160  # F04

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(text: str) -> str:
    slug = _SLUG_RE.sub("-", text.lower()).strip("-")
    return slug[:60] if slug else f"note-{uuid.uuid4().hex[:8]}"


def _is_safe_note_id(note_id: str) -> bool:
    """Reject anything that could turn ``root / f"{note_id}.md"`` into a
    path outside ``root`` - a caller-supplied ``id`` is attacker/agent
    -controlled input reaching a filesystem write, so this must run
    *before* that path is built (and before anything is written), not be
    left to ``validate_node()``'s F01 check to catch after the fact."""
    if not note_id or note_id in (".", ".."):
        return False
    if "/" in note_id or "\\" in note_id or "\x00" in note_id:
        return False
    return True


# --- tool implementations ---------------------------------------------------
# Each takes (arguments, cwd) and returns a plain JSON-able dict. A dict
# containing an "error" key is the tool-level error convention every caller
# here shares (see dispatch()'s isError wiring below) - never an exception
# escaping to the transport loop.

def tool_search(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    query = str(args.get("query", ""))
    try:
        k = int(args.get("k", fetch.DEFAULT_K))
    except (TypeError, ValueError):
        return {"error": "k must be an integer"}
    start = args.get("root") or cwd

    tags = args.get("tags")
    if tags:  # a tag filter: every listed tag must match; the query is then optional
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            return {"error": "tags must be a list of strings"}
        from shapa import db

        try:
            items = fetch.tag_selection(tags, query, start=start, k=max(1, min(50, k)))
        except db.LedgerError as exc:
            return {"error": str(exc)}
        return {"results": [{"id": i["id"], "type": i["type"], "source": "row", "kind": None,
                             "root": i["root"], "summary": i["summary"], "snippet": i["summary"],
                             "stage": i["stage"]} for i in items],
                "no_match": not items, "mode": "tags"}

    # read_only=True: search is a read tool in every intent (see the module
    # docstring) - it must never leave a `.shapa-index.db`/`.shapa-vectors.json`
    # sidecar behind in a wiki it was only asked to search, which a plain
    # search call previously did as an undocumented side effect (fixed
    # here; shapa-backend-spec.md Slice 6 report).
    selection = fetch.select_multi(query, start=start, k=k, read_only=True)
    results = []
    for node, summary in selection.items:
        root_path = selection.item_roots.get(node.id)
        is_mem = fetch.is_memory(node)
        results.append({
            "id": node.id,
            "type": node.type,
            "source": "memory" if is_mem else "note",
            "kind": node.meta.get("kind") if is_mem else None,
            "root": str(root_path) if root_path is not None else None,
            # Memory v3: summaries only (progressive disclosure) - `get`
            # returns the full text of any id here.
            "summary": summary,
            "snippet": summary,
        })
    out: dict[str, Any] = {"results": results, "no_match": selection.no_match,
                           "mode": selection.mode}
    if selection.collisions:
        out["collisions"] = selection.collisions
    return out


def _db_lookup(root_path: Path, key: str) -> dict[str, Any] | None:
    """A format-4 row or ledger item by id or alias, with its tags and links."""
    from shapa import db

    if not db.exists(root_path):
        return None
    conn = db.connect(root_path)
    if conn is None:
        return None
    try:
        row = db.get_row(conn, key)
        if row is not None:
            return {"id": row.id, "type": db.KIND_NAMES[row.kind], "source": "row",
                    "meta": {"summary": row.summary, "alias": row.alias, "tags": row.tags,
                             "created": row.created, "origin": row.source},
                    "links": db.links_of(conn, row.id), "body": row.body}
        doc = db.get_doc(conn, key)
        if doc is not None:
            return {"id": doc.id, "type": "document", "source": "row",
                    "meta": {"summary": doc.title, "alias": doc.alias, "tags": doc.tags,
                             "created": doc.created, "mime": doc.mime, "origin": doc.source},
                    "links": db.links_of(conn, doc.id), "body": doc.body}
        item = db.get_item(conn, key)
        if item is not None:
            lines = []
            for depth, child in db.tree(conn, item.id)[1:]:
                lines.append("  " * depth + f"{child.id} [{child.status}] {child.title}")
            body = item.body + (("\n\n" if item.body else "") + "\n".join(lines) if lines else "")
            return {"id": item.id, "type": db.KIND_NAMES[item.kind], "source": "item",
                    "meta": {"summary": item.title, "status": item.status, "parent": item.parent,
                             "verify": item.verify, "git_ref": item.git_ref, "alias": item.alias},
                    "links": db.links_of(conn, item.id), "body": body}
    finally:
        conn.close()
    return None


def tool_get(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    note_id = str(args.get("id", "")).strip()
    if not note_id:
        return {"error": "id is required"}
    start = args.get("root") or cwd

    matches = []
    roots = config.wiki_roots(start)
    for wr in roots:
        root_path = Path(wr.path)
        if not root_path.is_dir():
            continue
        hit = _db_lookup(root_path, note_id)
        if hit is not None:
            matches.append({**hit, "root_kind": wr.kind, "root": str(wr.path)})
            continue
        if note_id.startswith(memlog.ID_PREFIX):
            hit = memlog.get(root_path, note_id)
            if hit is not None:
                rec, status = hit
                matches.append({"id": note_id, "type": "memory", "source": "memory",
                                "root_kind": wr.kind, "root": str(wr.path), "status": status,
                                "record": {f: getattr(rec, f) for f in memlog.FIELDS},
                                "body": rec.body})
                continue
        nodes = load_nodes(root_path)
        node = nodes.get(note_id)
        if node is None:
            continue
        body = frontmatter.parse(node.path).body
        matches.append({
            "id": note_id,
            "type": node.type,
            "root_kind": wr.kind,
            "root": str(wr.path),
            "meta": node.meta,
            "body": body,
        })

    limit = fetch.global_limit(roots)  # the repo's global_access: a global record above it is not found
    if limit is not None:
        matches = [m for m in matches if m["root_kind"] != "global" or _within_access(m, limit)]
    if not matches:
        return {"error": f"no note '{note_id}' found in any wiki in scope"}
    if len(matches) > 1 and all(m.get("source") == "memory" for m in matches):
        return matches[0]  # content-derived id: the same memory in two roots
    if len(matches) > 1 and all(m.get("source") in ("row", "item") for m in matches):
        # Database ids are per wiki (R1 here, R1 in the global wiki): the most
        # specific wiki wins, the others are named so the caller can ask.
        return {**matches[0], "also_in": [m["root"] for m in matches[1:]]}
    if len(matches) > 1:
        # The F09 cross-root-collision contract (§4.1): never silently pick
        # one - surface every match and let the caller decide.
        return {
            "error": f"id '{note_id}' exists in more than one wiki root - ambiguous",
            "matches": matches,
        }
    return matches[0]


def _within_access(hit: dict[str, Any], limit: int) -> bool:
    """Whether a global record is at or below a repo's ``global_access``; one with no stage counts as stage 9."""
    from shapa import db

    tags = (hit.get("meta") or {}).get("tags") or (hit.get("record") or {}).get("tags") or []
    stage = db.stage_of(tags)
    return (db.STAGE_MAX if stage is None else stage) <= limit


def tool_save(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    scope = str(args.get("scope", "")).strip()
    if scope not in VALID_SAVE_SCOPES:
        return {
            "error": f"scope must be one of {sorted(VALID_SAVE_SCOPES)} (got {scope!r}) - "
                     "'external' was retired (shapa-backend-spec.md §10 decision 4/6); "
                     "call the placement tool if unsure which to use, never guess",
        }

    summary = str(args.get("summary", "")).strip()
    if not summary:
        return {"error": "summary is required"}
    if "\n" in summary or len(summary) > MAX_SUMMARY_CHARS:
        return {"error": f"summary must be a single line, <={MAX_SUMMARY_CHARS} chars (F04)"}

    body = str(args.get("body", "")).strip()
    note_type = str(args.get("type", "memory")).strip()
    if note_type not in VALID_NOTE_TYPES:
        return {"error": f"type must be one of {sorted(VALID_NOTE_TYPES)} (got {note_type!r})"}
    if not body and note_type not in TASK_TYPES:  # a task can be its title alone
        return {"error": "body is required"}

    tags = args.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return {"error": "tags must be a list of strings"}

    start = args.get("root") or cwd
    if scope == "global":
        root = config.global_root()
    else:
        found = config.discover(start)
        if found is None:
            return {
                "error": "scope 'repo' requires a repo-local wiki, and none was found "
                         f"from {start!r} - run `shapa init` there first; a write never "
                         "creates one implicitly (shapa-backend-spec.md §10 decision 4)",
            }
        root = found

    from shapa import db, save as save_mod

    if db.exists(root):
        supersedes, distinct = args.get("supersedes") or [], args.get("distinct_from") or []
        for name, v in (("supersedes", supersedes), ("distinct_from", distinct)):
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                return {"error": f"{name} must be a list of rule ids"}
        return save_mod.save_row(root, scope, note_type, summary, body, tags,
                                 alias=str(args.get("id") or "").strip(),
                                 project=str(args.get("project") or "").strip() or None,
                                 merge=bool(args.get("merge")), supersedes=supersedes, distinct_from=distinct,
                                 repo=str(args.get("repo") or "").strip() or None, agent=True)
    if note_type in DB_ONLY_TYPES:
        return {"error": f"type {note_type!r} needs a format-4 wiki (a shapa.db) - "
                         f"run `shapa upgrade {root}` first"}

    note_id = str(args.get("id") or "").strip() or _slugify(summary)
    if not _is_safe_note_id(note_id):
        return {
            "error": f"invalid id {note_id!r} - ids may not contain '/', '\\\\', a NUL "
                     "byte, or be exactly '.' or '..' (path-traversal guard)",
        }
    # a format-3 wiki's note file: the same personal-data gate as a database row (the id is a path)
    note_warnings, refused = save_mod.pii_screen(summary, body, tags, note_id)
    if refused:
        return {"error": refused}
    path = root / f"{note_id}.md"
    if path.exists():
        return {
            "error": f"a note with id '{note_id}' already exists at {path} - "
                     "pass a different id, or use `get`/edit it directly to update it",
        }
    # A note by this id anywhere else in scope would be an F09 collision the
    # moment a read merges this root back in - refuse it here rather than
    # writing something a subsequent fetch/search will only later flag as
    # ambiguous.
    for wr in config.wiki_roots(start):
        other_root = Path(wr.path)
        if other_root.resolve() == root.resolve():
            continue
        if (other_root / f"{note_id}.md").exists():
            return {
                "error": f"id '{note_id}' already exists in the {wr.kind} wiki "
                         f"({wr.path}) - choose a different id to avoid an F09 "
                         "cross-root collision",
            }

    root.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta_lines = [
        "---",
        f"id: {note_id}",
        f"type: {note_type}",
        f'created: "{now}"',
        "consequence: 5",
        "locus: output",
        "uses: 0",
        f'summary: "{summary}"',
        f"scope: {scope}",
    ]
    if tags:
        meta_lines.append("tags: [" + ", ".join(tags) + "]")
    meta_lines.append("status: active")
    meta_lines.append("---")
    path.write_text("\n".join(meta_lines) + "\n" + body + "\n", encoding="utf-8")

    result = validate_node(path)
    if not result.valid:
        path.unlink(missing_ok=True)
        errors = "; ".join(v.message for v in result.errors)
        return {"error": f"note failed validation and was not saved: {errors}"}

    out: dict[str, Any] = {"id": note_id, "path": str(path), "scope": scope}
    if result.warnings or note_warnings:
        out["warnings"] = [*note_warnings, *(v.message for v in result.warnings)]
    return out


def tool_placement(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    try:
        text = PLACEMENT_ASSET.read_text(encoding="utf-8")
    except OSError as exc:
        return {"error": f"could not read the bundled placement.md: {exc}"}
    return {"text": text}


def _scope_root(args: dict[str, Any], cwd: str | None, *, required: bool):
    """The wiki root a focus or skill tool writes to, or an error dict."""
    scope = str(args.get("scope") or "").strip()
    if scope not in VALID_SAVE_SCOPES:
        return None, {"error": f"scope must be one of {sorted(VALID_SAVE_SCOPES)} (got {scope!r})"}
    if scope == "global":
        return config.global_root(), None
    found = config.discover(args.get("root") or cwd)
    if found is None:
        return None, {"error": "scope 'repo' requires a repo-local wiki here - run `shapa init`"}
    return found, None


def tool_focus(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import db, focus

    action = str(args.get("action") or "show").strip()
    if action == "show":
        out: dict[str, Any] = {}
        for wr in config.wiki_roots(args.get("root") or cwd):
            if wr.kind in ("global", "repo") and db.exists(wr.path):
                conn = db.connect(wr.path)
                try:
                    out[wr.kind] = focus.as_dict(conn)
                finally:
                    conn.close()
        return out
    if action not in ("northstar", "fire", "unfire", "order", "rank", "promote", "candidates"):
        return {"error": f"action must be show, northstar, fire, unfire, order, rank, promote "
                         f"or candidates (got {action!r})"}
    root, err = _scope_root(args, cwd, required=True)
    if err:
        return err
    if not db.exists(root):
        return {"error": f"{root} has no database - run `shapa upgrade {root}`"}
    conn = db.connect(root)
    try:
        try:
            if action == "northstar":
                focus.set_northstar(conn, str(args.get("text") or ""))
            elif action == "fire":
                if args.get("feature") and args.get("scope") == "global":
                    return {"error": "the global wiki has no ledger: a global fire is free text"}
                focus.set_fire(conn, args.get("slot"), feature=args.get("feature") or None,
                               text=args.get("text") or None)
            elif action == "unfire":
                focus.clear_fire(conn, args.get("slot"))
            elif action == "order":
                focus.reorder(conn, args.get("order") or [])
            elif action == "rank":
                rank = args.get("rank")
                focus.rank_feature(conn, str(args.get("feature") or ""),
                                   None if rank in (None, "", "none") else int(rank))
            elif action == "promote":
                focus.promote(conn, feature=args.get("feature") or None, slot=args.get("slot"))
            elif action == "candidates":
                return {"candidates": [{"id": i.id, "title": i.title, "rank": focus.rank_of(conn, i.id)}
                                       for i in focus.candidates(conn)]}
        except (db.LedgerError, ValueError, TypeError) as exc:
            return {"error": str(exc)}
        return focus.as_dict(conn)
    finally:
        conn.close()


#: Settings that decide what a repo may read or where the global wiki lives: the operator's CLI sets them,
#: never an agent (this server runs outside the agent's sandbox).
_OPERATOR_ONLY = "is set by the operator's CLI (`shapa {cmd}`), not through MCP"


def tool_hierarchy(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import hierarchy

    action = str(args.get("action") or "show").strip()
    if action == "store":
        return {"error": f"the global store {_OPERATOR_ONLY.format(cmd='hierarchy store hosted|local')}"}
    try:
        root = config.global_root()
        cfg = hierarchy.load_global(root)
        if action == "check":
            problems = hierarchy.check(cfg, hierarchy.own_type(args.get("root") or cwd))
            return {"ok": not problems, "problems": problems}
        if action != "show":
            hierarchy.edit(cfg, action, {"action": args.get("op"), "name": args.get("name"),
                                         "path": args.get("path"), "repo": args.get("repo"),
                                         "remove": bool(args.get("remove"))}, args.get("root") or cwd)
            hierarchy.save_global(root, cfg)
        return cfg
    except hierarchy.HierarchyError as exc:
        return {"error": str(exc)}


def tool_repo(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import hierarchy

    action = str(args.get("action") or "show").strip()
    if action in ("stage", "access"):
        return {"error": f"a repo's {action} {_OPERATOR_ONLY.format(cmd='repo ' + action)}"}
    try:
        wiki = hierarchy.repo_wiki(args.get("root") or cwd)
        if action != "show":
            hierarchy.set_repo(wiki, action, args.get("value"))
        key = hierarchy.repo_key(wiki)
        return {**hierarchy.load_repo(wiki), "key": key,
                "path": hierarchy.path_of(hierarchy.load_global(), key) or []}
    except hierarchy.HierarchyError as exc:
        return {"error": str(exc)}


def tool_skill_match(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    """At most 6 active skills that fit a task text (BM25 over name and description), each with a reason."""
    from shapa import skills

    text = str(args.get("text") or args.get("query") or "").strip()
    if not text:
        return {"error": "text is required: the task, in a sentence or two"}
    root = args.get("root") or cwd
    found = skills.match_skills(skills.local_candidates(root), text)
    return {"skills": [{k: r[k] for k in ("name", "description", "scope", "reason")} for r in found]}


def tool_serial(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    """The bundle of one serial (S plus digits), the same text the UserPromptSubmit hook prints: the task, its repo,
    rules, skills, and the northstar and fires for this session only. Read-only: no serial is allocated here."""
    from shapa import serial

    text = str(args.get("serial") or "").strip()
    if not serial.SERIAL_RE.fullmatch(text):
        return {"error": "serial is S followed by a number, for example S17"}
    out = serial.bundle(text, args.get("root") or cwd)
    if serial.NOT_RESOLVED in out:
        return {"error": out}
    return {"serial": text, "text": out}


def tool_reload(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    """The lean reload of the standing rules (stage 0, principles, this repo's and project's rules, the skills the
    task text matches), for a harness with no hook that fires after a compaction. Logged; changes nothing else."""
    from shapa import reload

    return reload.tool(args.get("root") or cwd, str(args.get("text") or ""), session=str(args.get("session") or ""),
                       after=str(args.get("after") or ""))


def tool_skill(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import db, skills

    # A bare {name} reads that skill, as the hosted `skill` tool does.
    action = str(args.get("action") or ("show" if args.get("name") else "list")).strip()
    if action in ("list", "show"):
        out: list[Any] = []
        taken: set[str] = set()      # names the global wiki holds: a repo skill of that name is hidden
        for wr in sorted(config.wiki_roots(args.get("root") or cwd), key=lambda r: r.kind != "global"):
            if wr.kind not in ("global", "repo") or not db.exists(wr.path):
                continue
            conn = db.connect(wr.path)
            try:
                if action == "list":
                    mine = [s for s in skills.summaries(conn) if wr.kind == "global" or s["name"] not in taken]
                    out += [{**s, "scope": wr.kind} for s in mine]
                    if wr.kind == "global":
                        taken |= {s["name"] for s in mine}
                else:
                    name = str(args.get("name") or "")
                    if wr.kind == "repo" and name in taken:
                        continue
                    v = skills.get(conn, name, int(args["version"]) if args.get("version") else None)
                    if v is not None:
                        out.append({**skills.as_dict(v, body=True), "scope": wr.kind})
                        if wr.kind == "global":
                            taken.add(name)
            except (ValueError, TypeError) as exc:
                return {"error": str(exc)}
            finally:
                conn.close()
        if action == "show" and not out:
            return {"error": f"no skill {args.get('name')!r} in any wiki in scope"}
        if action == "list":
            try:
                return skills.list_page(out, args.get("page", 1))
            except ValueError as exc:
                return {"error": str(exc)}
        return {"skills": out}
    # Activation is the operator's: `shapa skill activate` on the command line, never an MCP
    # tool, so an agent cannot put into use a version it (or a lesson it filed) wrote.
    if action not in ("add", "update"):
        return {"error": f"action must be list, show, add or update (got {action!r}); "
                         "a version is activated with `shapa skill activate`, not over MCP"}
    root, err = _scope_root(args, cwd, required=True)
    if err:
        return err
    conn = db.connect(root) if db.exists(root) else None
    if conn is None:
        return {"error": f"{root} has no database - run `shapa upgrade {root}`"}
    try:
        try:
            v = skills.add_version(conn, str(args.get("name") or ""), str(args.get("description") or ""),
                                   str(args.get("body") or ""), new=action == "add", active=False,
                                   source="mcp")
        except (db.LedgerError, ValueError, TypeError) as exc:
            return {"error": str(exc)}
        return skills.as_dict(v)
    finally:
        conn.close()


def tool_workflow(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    """Workflows (checklists) as versioned records: list and show read them; add and update write a PENDING version.
    Activation is the operator's (`shapa workflow activate`), never a tool, as for a skill."""
    from shapa import db, workflow

    action = str(args.get("action") or ("show" if args.get("name") else "list")).strip()

    def one(key: str) -> str | None:
        v = args.get(key)
        v = v[0] if isinstance(v, list) and v else v
        return str(v) if v not in (None, "", []) else None

    if action in ("list", "show"):
        out: list[Any] = []
        taken: set[str] = set()
        for wr in sorted(config.wiki_roots(args.get("root") or cwd), key=lambda r: r.kind != "global"):
            if wr.kind not in ("global", "repo") or not db.exists(wr.path):
                continue
            conn = db.connect(wr.path)
            try:
                if action == "list":
                    mine = [s for s in workflow.summaries(conn) if (wr.kind == "global" or s["name"] not in taken)
                            and workflow._listed(s, wr.kind, one("role"), one("agent"), str(args.get("segment") or "") or None)]
                    out += [{**s, "scope": wr.kind} for s in mine]
                    if wr.kind == "global":
                        taken |= {s["name"] for s in mine}
                else:
                    name = str(args.get("name") or "")
                    if wr.kind == "repo" and name in taken:
                        continue
                    v = workflow.get(conn, name, int(args["version"]) if args.get("version") else None)
                    if v is not None:
                        out.append({**workflow.as_dict(v, body=True), "scope": wr.kind})
                        if wr.kind == "global":
                            taken.add(name)
            except (ValueError, TypeError) as exc:
                return {"error": str(exc)}
            finally:
                conn.close()
        if action == "show" and not out:
            return {"error": f"no workflow {args.get('name')!r} in any wiki in scope"}
        return {"workflows": out}
    if action not in ("add", "update"):
        return {"error": f"action must be list, show, add or update (got {action!r}); "
                         "a version is activated with `shapa workflow activate`, not over MCP"}
    root, err = _scope_root(args, cwd, required=True)
    if err:
        return err
    conn = db.connect(root) if db.exists(root) else None
    if conn is None:
        return {"error": f"{root} has no database - run `shapa upgrade {root}`"}
    try:
        try:
            def many(key: str) -> list[str]:
                v = args.get(key)
                return [str(x) for x in v] if isinstance(v, list) else [str(v)] if v not in (None, "") else []

            v = workflow.add_version(conn, str(args.get("name") or ""), str(args.get("body") or ""),
                                     new=action == "add", active=False, source="mcp",
                                     segment=workflow.segment_tags(roles=many("role"), agents=many("agent"),
                                                                   actions=many("action_scope"), services=many("service"),
                                                                   folders=many("folder")))
        except (db.LedgerError, ValueError, TypeError) as exc:
            return {"error": str(exc)}
        return workflow.as_dict(v)
    finally:
        conn.close()


def tool_scope(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    """The records tagged for an action, service or folder, in full, one page at a time (``shapa scope load``): for a harness
    with no hook, and to fetch the next page of a load. Read-only; a value no tag can carry is ignored."""
    from shapa import scope

    def many(key: str) -> list[str]:
        v = args.get(key)
        return [str(x) for x in v] if isinstance(v, list) else [str(v)] if v not in (None, "") else []

    try:
        page = int(args.get("page") or 1)
    except (TypeError, ValueError):
        return {"error": "page is a number, 1 upward"}
    scopes = scope.Scopes(many("action"), many("service"), many("folder"), args.get("unscoped") is True, many("type"),
                          str(args.get("role") or "") or None, str(args.get("agent") or "") or None)
    if not scope.valid(scopes):
        return {"error": f"name at least one scope: action (one of {', '.join(scope.db.ACTIONS)}), service, folder or type, a role or an agent, or unscoped: true"}
    return scope.load(config.wiki_roots(args.get("root") or cwd), scopes, page)


def tool_partition(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    """A fire's related files (``partition``), or the code map's build (``map``). Both are local:
    they read this checkout, so the hosted store neither holds nor serves them."""
    from shapa import codemap, partition

    action = str(args.get("action") or "partition").strip()
    if action not in ("partition", "map"):
        return {"error": f"action must be partition or map (got {action!r})"}
    root = config.discover(args.get("root") or cwd)
    if root is None:
        return {"error": "no repo-local wiki here - run `shapa init`"}

    def num(key: str, default: float, low: float, high: float) -> float:
        try:
            return min(high, max(low, float(args.get(key, default))))
        except (TypeError, ValueError):
            return default

    if action == "map":
        return codemap.build(root, seconds=num("seconds", partition.REFRESH_SECONDS, 0, 60)).as_dict()
    target = args.get("target")
    return partition.compute(
        root, None if target in (None, "") else str(target), refresh=args.get("refresh", True) is not False,
        max_files=int(num("max_files", partition.MAX_MEMBERS, 1, 200)),
        max_bytes=int(num("max_bytes", partition.MAX_BYTES, 1, 4_000_000)),
        seconds=num("seconds", partition.REFRESH_SECONDS, 0, 60))


def _in_scope(args: dict[str, Any], cwd: str | None) -> list[Path]:
    from shapa import tasks

    return tasks.scope_roots(args.get("root") or cwd)


def tool_tags(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import db, relate, tasks

    wiki = str(args.get("wiki") or "").strip() or None
    merged: dict[str, dict] = {}
    for root in _in_scope(args, cwd):
        if wiki and wiki != tasks.wiki_label(root):
            continue
        conn = db.connect(root)
        if conn is None:
            continue
        try:
            for e in relate.tag_index(conn):
                m = merged.setdefault(e["tag"], {"tag": e["tag"], "total": 0,
                                                 "counts": {k: 0 for k in relate.COUNT_KEYS}})
                m["total"] += e["total"]
                for k, n in e["counts"].items():
                    m["counts"][k] += n
        finally:
            conn.close()
    return {"tags": sorted(merged.values(), key=lambda e: (-e["total"], e["tag"]))}


def tool_related(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import db, relate

    ident = str(args.get("id", "")).strip()
    if not ident:
        return {"error": "id is required"}
    try:
        limit = int(args.get("limit", relate.RELATED_DEFAULT))
    except (TypeError, ValueError):
        return {"error": "limit must be an integer"}
    for root in _in_scope(args, cwd):
        conn = db.connect(root)
        if conn is None:
            continue
        try:
            rid = relate.resolve(conn, ident)
            if rid is not None:
                return {"id": rid, "related": relate.related(conn, rid, limit)}
        finally:
            conn.close()
    return {"error": f"no record {ident!r} in any wiki in scope"}


#: The relations an unprivileged writer may add: a `supersedes` link names a rule the sweep may delete, so it stays
#: the operator's CLI alone (`shapa row link`).
MCP_LINK_RELS = ("about", "conflicts", "related")
MAX_LINKS_PER_RECORD = 200
MAX_ID_CHARS = 200


def tool_link(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    """Add one link ``src rel dst`` inside one wiki, through ``db.link`` (the code path of ``shapa row link``). Both ends
    must exist in that wiki (a database record, or for ``dst`` a note file there): a link never dangles or crosses wikis."""
    from shapa import db, relate, tasks

    src, dst, rel = (str(args.get(k) or "").strip() for k in ("src", "dst", "rel"))
    if not src or not dst:
        return {"error": "src and dst are required"}
    if len(src) > MAX_ID_CHARS or len(dst) > MAX_ID_CHARS:
        return {"error": f"an id is at most {MAX_ID_CHARS} characters"}
    if rel not in MCP_LINK_RELS:
        extra = " (supersedes is the operator's CLI: `shapa row link`)" if rel == "supersedes" else ""
        return {"error": f"rel must be one of {list(MCP_LINK_RELS)}{extra}"}
    wiki = str(args.get("wiki") or "").strip() or None
    hits = []
    for root in _in_scope(args, cwd):
        label = tasks.wiki_label(root)
        if wiki and wiki != label:
            continue
        conn = db.connect(root)
        if conn is None:
            continue
        found = relate.resolve(conn, src)
        if found is None:
            conn.close()
            continue
        hits.append((label, root, conn, found))
    if not hits:
        return {"error": f"no record {src!r} in any wiki in scope"}
    for _, _, conn, _ in hits[1:]:
        conn.close()
    if len(hits) > 1:
        hits[0][2].close()
        return {"error": f"{src!r} exists in more than one wiki ({', '.join(h[0] for h in hits)}): pass `wiki`"}
    label, root, conn, src_id = hits[0]
    try:
        dst_id = relate.resolve(conn, dst)
        if dst_id is None:
            from shapa.nodes import load_nodes

            if dst in load_nodes(root):
                dst_id = dst
        if dst_id is None:
            return {"error": f"no record or note {dst!r} in the {label} wiki: a link stays inside one wiki"}
        if src_id == dst_id:
            return {"error": f"{src_id} cannot be linked to itself"}
        baseline = f"{db.STAGE_PREFIX}0"
        if baseline in db._tags_of(conn, src_id):
            return {"error": f"{src_id} is baseline (stage 0): only the local CLI changes it"}
        if rel == "conflicts" and baseline in db._tags_of(conn, dst_id):
            return {"error": f"{dst_id} is baseline (stage 0): only the local CLI marks a conflict with it"}
        for end in (src_id, dst_id):                      # links_of counts both directions: so does the cap
            if len(db.links_of(conn, end)) >= MAX_LINKS_PER_RECORD:
                return {"error": f"{end} already holds {MAX_LINKS_PER_RECORD} links"}
        db.link(conn, src_id, dst_id, rel)
        return {"src": src_id, "rel": rel, "dst": dst_id, "wiki": label}
    except db.LedgerError as exc:
        return {"error": str(exc)}
    finally:
        conn.close()


def _project_conn(args: dict[str, Any], cwd: str | None, *, create: bool = False):
    """``(connection, error)`` of the wiki that holds a project: ``wiki`` global (default) or repo."""
    from shapa import config, db

    wiki = str(args.get("wiki") or "global").strip()
    if wiki not in VALID_SAVE_SCOPES:
        return None, {"error": f"wiki must be one of {sorted(VALID_SAVE_SCOPES)} (got {wiki!r})"}
    root = config.global_root() if wiki == "global" else config.discover(args.get("root") or cwd)
    if root is None:
        return None, {"error": "wiki 'repo' needs a repo-local wiki here - run `shapa init`"}
    conn = db.connect(root, create=create and wiki == "global")
    if conn is None:
        return None, {"error": f"{root} has no database - run `shapa upgrade {root}`"}
    return conn, None


def tool_project(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import db, projectfile, tasks

    conn, err = _project_conn(args, cwd)
    if err:
        return err
    try:
        key = db.clean_project(str(args.get("key") or ""))
        return projectfile.show(conn, key, features=projectfile.repo_features(_in_scope(args, cwd), key))
    except db.LedgerError as exc:
        return {"error": str(exc)}
    finally:
        conn.close()


def tool_projects(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import projectfile

    conn, err = _project_conn(args, cwd)
    if err:
        return err
    try:
        return {"projects": projectfile.listing(conn)}
    finally:
        conn.close()


def tool_project_new(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import db, projectfile

    conn, err = _project_conn(args, cwd, create=True)
    if err:
        return err
    try:
        doc_id, created = projectfile.new_project(conn, str(args.get("key") or ""),
                                                  str(args.get("title") or "") or None)
        return {"id": doc_id, "created": created}
    except db.LedgerError as exc:
        return {"error": str(exc)}
    finally:
        conn.close()


def tool_project_add(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import db, projectfile

    conn, err = _project_conn(args, cwd)
    if err:
        return err
    try:
        return projectfile.add_item(conn, str(args.get("key") or ""), str(args.get("section") or ""),
                                    args.get("text") if isinstance(args.get("text"), str) else "")
    except db.LedgerError as exc:
        return {"error": str(exc)}
    finally:
        conn.close()


def tool_tasks(args: dict[str, Any], cwd: str | None) -> dict[str, Any]:
    from shapa import db, tasks

    try:
        return tasks.open_tasks(_in_scope(args, cwd), owner=str(args.get("owner") or "human"),
                                project=str(args.get("project") or "") or None,
                                status=str(args.get("status") or "open"),
                                wiki=str(args.get("wiki") or "") or None)
    except db.LedgerError as exc:
        return {"error": str(exc)}


_HANDLERS: dict[str, Callable[[dict[str, Any], str | None], dict[str, Any]]] = {
    "tags": tool_tags,
    "related": tool_related,
    "project": tool_project,
    "projects": tool_projects,
    "project_new": tool_project_new,
    "project_add": tool_project_add,
    "tasks": tool_tasks,
    "search": tool_search,
    "get": tool_get,
    "save": tool_save,
    "placement": tool_placement,
    "focus": tool_focus,
    "skill": tool_skill,
    "skill_match": tool_skill_match,
    "workflow": tool_workflow,
    "scope_load": tool_scope,
    "serial": tool_serial,
    "reload": tool_reload,
    "partition": tool_partition,
    "link": tool_link,
    "hierarchy": tool_hierarchy,
    "repo": tool_repo,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search",
        "description": (
            "Search every shapa wiki in scope (the global wiki plus this "
            "repo's own, if it has one) for md notes and captured memory "
            "records relevant to a query, in one fused ranking. Returns ids "
            "and one-line summaries - the same merge the per-prompt fetch "
            "hook uses - plus the retrieval mode (fused or bm25); call `get` "
            "for an id's full text."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The search text."},
                "k": {"type": "integer", "description": "Max results (default 8)."},
                "tags": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Only records carrying EVERY one of these tags (a stage:N, a topic, "
                                   "project:KEY); then the query may be empty. Lower stages rank first.",
                },
                "root": {
                    "type": "string",
                    "description": "Directory to resolve wikis from (default: this server's cwd).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "tags",
        "description": "Every tag in the wikis in scope with its record counts per type (rule, memory, "
                       "issue, skill, document, task, job, feature, note). Tags relate rules, memories, "
                       "skills, tasks and projects; fetch one with `search` {tags}.",
        "inputSchema": {"type": "object", "properties": {
            "wiki": {"type": "string", "description": "global, or a repo wiki's key; default all in scope"},
            "root": {"type": "string"}}},
    },
    {
        "name": "related",
        "description": "Records related to one id: those linked to it first, then those sharing the most "
                       "non-system tags, then the newest (default 10, at most 50).",
        "inputSchema": {"type": "object", "properties": {
            "id": {"type": "string"}, "limit": {"type": "integer"}, "root": {"type": "string"}},
            "required": ["id"]},
    },
    {
        "name": "link",
        "description": "Link two records of one wiki (`get` shows a record's links, `related` follows them): src, rel "
                       "(about, conflicts or related), dst (a record or a note file of that wiki, never another wiki's). "
                       "How a job, rule or skill points at the research it uses. Pass `wiki` when src exists in two wikis. "
                       "A baseline (stage 0) record is not linked from here; supersedes is the operator's CLI.",
        "inputSchema": {"type": "object", "properties": {
            "src": {"type": "string"}, "dst": {"type": "string"},
            "rel": {"type": "string", "enum": list(MCP_LINK_RELS)},
            "wiki": {"type": "string", "description": "global, or the repo's wiki key"},
            "root": {"type": "string"}},
            "required": ["src", "rel", "dst"]},
    },
    {
        "name": "tasks",
        "description": "The overall task list: open tasks of one owner in every wiki in scope, rank first then "
                       "oldest (at most 100, `total` says how many exist). owner human (default) is the operator's "
                       "own list, so answer \"what do I need to do\" from it; owner agent lists the tasks an agent "
                       "may take. Tasks are overall work; a repo's code work is in its ledger (`focus` shows a "
                       "fire's jobs and tasks). status open|closed|all, optional project and wiki.",
        "inputSchema": {"type": "object", "properties": {
            "owner": {"type": "string", "enum": ["human", "agent"]}, "project": {"type": "string"},
            "status": {"type": "string", "enum": ["open", "closed", "all"]}, "wiki": {"type": "string"},
            "root": {"type": "string"}}},
    },
    {
        "name": "projects",
        "description": "The projects of a wiki (default global) with their titles and open task counts.",
        "inputSchema": {"type": "object", "properties": {
            "wiki": {"type": "string", "enum": ["global", "repo"]}, "root": {"type": "string"}}},
    },
    {
        "name": "project",
        "description": "One project: its document's sections (issues, questions, implementations, problem, "
                       "solution, diff, advantages, villains, loop_market, loop_product) and every task, "
                       "idea, rule, memory, skill and feature tied to it (project:KEY).",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string"}, "wiki": {"type": "string", "enum": ["global", "repo"]},
            "root": {"type": "string"}}, "required": ["key"]},
    },
    {
        "name": "project_new",
        "description": "Create a project's document from the template (idempotent). key: lowercase letters, "
                       "digits and . _ / -.",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string"}, "title": {"type": "string"},
            "wiki": {"type": "string", "enum": ["global", "repo"]}, "root": {"type": "string"}},
            "required": ["key"]},
    },
    {
        "name": "project_add",
        "description": "Append one numbered line (one line, at most 500 characters, masked) to a section of "
                       "a project's document; the same text twice changes nothing.",
        "inputSchema": {"type": "object", "properties": {
            "key": {"type": "string"},
            "section": {"type": "string", "enum": ["issues", "questions", "implementations", "problem",
                                                   "solution", "diff", "advantages", "villains",
                                                   "loop_market", "loop_product"]},
            "text": {"type": "string"},
            "wiki": {"type": "string", "enum": ["global", "repo"]}, "root": {"type": "string"}},
            "required": ["key", "section", "text"]},
    },
    {
        "name": "get",
        "description": (
            "Fetch the full text of one note or memory record by id (a "
            "memory id starts with 'm-'), searching every wiki in scope. "
            "Errors, rather than guessing, if a note id exists in more than "
            "one wiki root, or in none."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "The note's id (filename stem)."},
                "root": {"type": "string", "description": "Directory to resolve wikis from."},
            },
            "required": ["id"],
        },
    },
    {
        "name": "save",
        "description": (
            "Write a new note. `scope` is required and is exactly 'global' "
            "(true in any repo) or 'repo' (true only in this checkout - "
            "requires an existing repo-local wiki; run `shapa init` first if "
            "there isn't one). Never guesses a scope - call `placement` "
            "first if unsure which one applies."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["global", "repo"]},
                "summary": {
                    "type": "string",
                    "description": "One line, <=160 chars - the only thing session-start bootstrap loads.",
                },
                "body": {"type": "string", "description": "The note's full body."},
                "type": {
                    "type": "string",
                    "enum": sorted(VALID_NOTE_TYPES),
                    "default": "memory",
                    "description": "idea and decision are memories tagged so; human_task (the operator "
                                   "must do it) and agent_task (an agent may take it) are the overall work: "
                                   "tasks standing alone in the global wiki, never one repo's code work (that "
                                   "is a feature, job or task of the repo's own ledger, `shapa ledger`). "
                                   "stage:0 in `tags` on a rule puts it in the baseline, which "
                                   "every session receives in full and which has no size cap: "
                                   "choose it for a rule about language, answers or how you work "
                                   "(the personal-data gate applies); on any other type it is "
                                   "stored as stage-proposed:0 (the operator accepts it).",
                },
                "tags": {"type": "array", "items": {"type": "string"}},
                "id": {
                    "type": "string",
                    "description": "Optional explicit id; slugified from `summary` otherwise.",
                },
                "project": {
                    "type": "string",
                    "description": "the project key this belongs to (a project is a sub-component bound to "
                                   "its repo, with one document in the global wiki: the project:KEY tag, and an "
                                   "about link to that document). For a document: the project it "
                                   "documents (default: this wiki's own); a project keeps ONE "
                                   "document, a second is refused with the first one's id unless "
                                   "`merge` is true.",
                },
                "repo": {
                    "type": "string",
                    "description": "agent_task only: the repo key (its directory name as a project key) "
                                   "whose next session start dispatches this task (the repo:KEY tag).",
                },
                "merge": {
                    "type": "boolean",
                    "description": "document only: append this one as a section of the project's "
                                   "existing document instead of refusing it.",
                },
                "supersedes": {
                    "type": "array", "items": {"type": "string"},
                    "description": "rule only: the rules of THIS wiki (R<n>, the wiki `scope` names) the new "
                                   "one replaces, at most 5, each about the same subject (they share words or "
                                   "meaning with it). Never a stage-0 rule: the operator's CLI alone replaces "
                                   "one. The old rule is deleted (tombstoned) and its text stays in the new "
                                   "rule's evidence. A rule is ONE imperative sentence; one near an existing "
                                   "rule is refused with the candidates unless it names them here or in "
                                   "`distinct_from`.",
                },
                "distinct_from": {
                    "type": "array", "items": {"type": "string"},
                    "description": "rule only: ids of near rules this one is a different subject from.",
                },
                "root": {
                    "type": "string",
                    "description": "Directory to resolve 'repo' scope from (default: this server's cwd).",
                },
            },
            "required": ["scope", "summary"],  # body too, except for a task (its title is enough)
        },
    },
    {
        "name": "placement",
        "description": (
            "The decision rule for whether a new note belongs in the global "
            "wiki or this repo's own wiki. Call this before `save` if unsure."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "focus",
        "description": (
            "The northstar and the three ranked big fires of the global wiki and this "
            "repo's own. action `show` (default) reads both; `northstar` {text}, "
            "`fire` {slot 1-3, feature | text}, `unfire` {slot}, `order` {order: [2,1,3]}, "
            "`rank` {feature, rank}, `promote` {feature?, slot?}, `candidates` set or move "
            "them and need `scope` (global or repo). A global fire is free text; a repo "
            "fire points at a ledger feature."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["show", "northstar", "fire", "unfire",
                                                      "order", "rank", "promote", "candidates"]},
                "scope": {"type": "string", "enum": ["global", "repo"]},
                "text": {"type": "string"}, "slot": {"type": "integer"},
                "feature": {"type": "string"}, "rank": {"type": "integer"},
                "order": {"type": "array", "items": {"type": "integer"}},
                "root": {"type": "string"},
            },
        },
    },
    {
        "name": "skill",
        "description": (
            "Skills stored as versioned records, global or per repo. action `list` (default, every skill in pages of about 30,000 characters: the answer gives total, page, pages and the call for the next) "
            "and `show` {name, version?} read them; `add` {name, description, body} and "
            "`update` {name, body} write a PENDING version (they need `scope`). Nothing here "
            "activates a version: the operator does, with `shapa skill activate`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "show", "add", "update"]},
                "scope": {"type": "string", "enum": ["global", "repo"]},
                "name": {"type": "string"}, "description": {"type": "string"},
                "body": {"type": "string"}, "version": {"type": "integer"},
                "page": {"type": "integer", "minimum": 1},
                "root": {"type": "string"},
            },
        },
    },
    {
        "name": "workflow",
        "description": (
            "Workflows: checklists agents follow, stored as versioned records, global or per repo. action `list` "
            "(default) and `show` {name, version?} read them; `add` {name, body} and `update` {name, body} "
            "write a PENDING version (they need `scope`; the body is a markdown checklist, `- [ ] step`) for a segment: "
            "`role` (orchestrator, subagent), `agent`, `action_scope`, `service`, `folder`; `list` filters by `role`, `agent` "
            "and `segment` (global, repo, service:NAME, folder:PATH). "
            "Nothing here activates a version: the operator does, with `shapa workflow activate`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "show", "add", "update"]},
                "scope": {"type": "string", "enum": ["global", "repo"]},
                "name": {"type": "string"}, "body": {"type": "string"}, "version": {"type": "integer"},
                "role": {"type": ["string", "array"], "items": {"type": "string", "enum": ["orchestrator", "subagent"]}},
                "agent": {"type": ["string", "array"], "items": {"type": "string"}},
                "action_scope": {"type": ["string", "array"], "items": {"type": "string"}},
                "service": {"type": ["string", "array"], "items": {"type": "string"}},
                "folder": {"type": ["string", "array"], "items": {"type": "string"}},
                "segment": {"type": "string"},
                "root": {"type": "string"},
            },
        },
    },
    {
        "name": "scope_load",
        "description": (
            "Rules, memories, skills and workflows tagged for what you are doing, IN FULL and none cut (one marked [agent:NAME] was written by an agent): "
            "`action` (build, review, test, deploy, commit, research, write, plan), `service` (a service folder) and `folder` "
            "(a repo-relative path; its parent folders are not added, name each) and `type` (what a record is about: language, "
            "code, git, testing ... the operator's list) load the records tagged for them from the "
            "global and this repo's wiki. The result is paged: `pages` says how many, `page` picks one, and a `SCOPE MORE` line "
            "in the text names the next call. Call it when you start on an action or enter a folder, and for the next page; "
            "a harness with hooks delivers it by itself. `unscoped: true` lists the records that carry no scope tag, which no "
            "scope brings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": ["string", "array"], "items": {"type": "string", "enum": ["build", "review", "test", "deploy", "commit", "research", "write", "plan"]}},
                "service": {"type": ["string", "array"], "items": {"type": "string"}},
                "folder": {"type": ["string", "array"], "items": {"type": "string"}},
                "type": {"type": ["string", "array"], "items": {"type": "string"}},
                "unscoped": {"type": "boolean"},
                "role": {"type": "string", "enum": ["orchestrator", "subagent"]}, "agent": {"type": "string"},
                "page": {"type": "integer"}, "root": {"type": "string"},
            },
        },
    },
    {
        "name": "skill_match",
        "description": (
            "Which skills fit this task: at most 6 active skills ranked by BM25 over name and "
            "description, each with its description and a reason (the task words it matched). "
            "Call it before starting a task, then read the ones that fit with `skill` {action: "
            "show, name}. Read-only; returns nothing when no word matches."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "the task, in a sentence or two"},
                           "root": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "serial",
        "description": (
            "Start a builder session from a serial: when the operator's first message is only a serial "
            "(S plus digits, such as S17), call this with it. Returns the task, the repo to work in, the rules "
            "and skills the task names (invoke the skills), and the northstar and fires for this session only. "
            "Anything it could not load is named after NOT LOADED, anything cut after BUNDLE CUT. Read-only: "
            "the wiki's focus is not changed and no serial is allocated here."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"serial": {"type": "string", "description": "S followed by a number, for example S17"},
                           "root": {"type": "string"}},
            "required": ["serial"],
        },
    },
    {
        "name": "reload",
        "description": (
            "Load the operator's standing rules again: call this at the start of every new task and after any "
            "compaction or summarising of your context. Returns the northstar and fires, the stage-0 rules, the "
            "principles, this repo's rules and its project's rules, and the names of the skills the `text` "
            "matches (invoke each). Lean, and every call is logged with the rule revisions it returned. The stage-0 rules "
            "come in pages: when a page ends with a MEMPM MORE line, call this tool again with `after` set to the rule id "
            "that line names, until a page has no such line (a harness with the shapa hook is also sent the rest unasked)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "the task, in a sentence or two (for the skills)"},
                           "session": {"type": "string", "description": "your session or conversation id, if you know it"},
                           "after": {"type": "string", "description": "the next page of the stage-0 rules: the rule id the MEMPM MORE line of the page before names"},
                           "root": {"type": "string"}},
        },
    },
    {
        "name": "hierarchy",
        "description": (
            "The tree your repos sit in (levels, repo types and groups are the operator's own, in "
            "<global wiki>/shapa.toml). action `show` (default) reads it, `check` lists what is wrong; "
            "`level` and `type` {op: add|rm, name}, `group` {path: a/b, remove?}, `link` {path, repo?} "
            "and `unlink` {repo?} edit it (the repo defaults to this one). Limits are enforced on write. "
            "The global store setting is the operator's CLI alone."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["show", "check", "level", "type", "group", "link", "unlink"]},
                "op": {"type": "string", "enum": ["add", "rm"]}, "name": {"type": "string"},
                "path": {"type": "string"}, "repo": {"type": "string"}, "remove": {"type": "boolean"},
                "root": {"type": "string"},
            },
        },
    },
    {
        "name": "repo",
        "description": (
            "This repo's own settings in <repo wiki>/shapa.toml. action `show` (default) reads them with "
            "the repo's key and its path in the tree; `type` {value} sets the repo type (one of the "
            "hierarchy's types, or unset). The repo's read stage and global access are the operator's "
            "CLI alone."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"action": {"type": "string", "enum": ["show", "type"]}, "value": {"type": "string"},
                           "root": {"type": "string"}},
        },
    },
    {
        "name": "partition",
        "description": (
            "A big fire's related files as one bounded partition, without reading the rest of the "
            "codebase: files the fire's feature, jobs, tasks and linked rows name, files recalled for "
            "their words, and files impacted along the code graph (callers, importers), each with why "
            "it is there. `target` is F<n>, a fire slot 1-3, or none for every fire. action `map` "
            "(re)builds the code map, a derived local index; `partition` refreshes it first unless "
            "refresh is false. Local only: it reads this checkout."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["partition", "map"]},
                "target": {"type": "string"}, "refresh": {"type": "boolean"},
                "max_files": {"type": "integer"}, "max_bytes": {"type": "integer"},
                "seconds": {"type": "number"}, "root": {"type": "string"},
            },
        },
    },
]


# --- JSON-RPC 2.0 dispatch (the minimal MCP surface) ------------------------

def dispatch(request: dict[str, Any], cwd: str | None) -> dict[str, Any] | None:
    """Handle one JSON-RPC 2.0 request/notification.

    Returns the response object, or ``None`` for a notification (a message
    with no ``id`` - the JSON-RPC spec says notifications get no reply,
    e.g. the client's ``notifications/initialized``)."""
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any] | None:
        if req_id is None:
            return None  # never answer a malformed/erroring notification
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return ok({
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
            "instructions": INSTRUCTIONS,
        })
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        handler = _HANDLERS.get(str(name))
        if handler is None:
            return err(-32602, f"unknown tool '{name}'")
        args = params.get("arguments") or {}
        try:
            payload = handler(args, cwd)
        except Exception as exc:  # a tool must never take the server down
            payload = {"error": f"{type(exc).__name__}: {exc}"}
        is_error = isinstance(payload, dict) and "error" in payload
        return ok({
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "isError": is_error,
        })

    return err(-32601, f"unknown method '{method}'")


def serve_stdio(stdin=None, stdout=None, cwd: str | None = None) -> None:
    """Run the line-delimited JSON-RPC loop until stdin closes.

    Never blocks on a malformed line (skipped, not a crash) and never lets
    one tool's exception take the server down - matching every other
    hook/CLI entry point in this codebase's never-block contract."""
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(request, dict):
            continue
        response = dispatch(request, cwd)
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python3 -m shapa.mcp",
        description="Run the shapa MCP stdio server (search/get/save/placement tools).",
    )
    parser.add_argument(
        "--cwd", default=None,
        help="Directory to resolve wikis from (default: this process's own cwd).",
    )
    args = parser.parse_args(argv)
    serve_stdio(cwd=args.cwd)


if __name__ == "__main__":
    main()
