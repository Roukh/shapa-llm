"""The segments of a repo's brain, as an agent's start loads them (F46, J312 and J313).

One repo's records are attributed to a LEVEL (``shapa classify``): the global wiki, the repo's MAIN set (records of the repo
wiki that name no service) or one SERVICE (``service:NAME`` and the service's ``folder:``), and to the TYPES they are about
(``type:language`` ...). Two starts read them:

* the SUBAGENT start (:func:`subagent_pages`): the stage-0 core, then the full set of the one service the subagent works in
  and of the types its task needs: rules, memories and workflows whole, skills by name and description (a skill's text is read
  with the Skill tool when the task needs it);
* the ORCHESTRATOR start (:func:`orchestrator_pages`): the service list with the size of each set, then the repo's main set.

A set is never cut. It is packed into pages of at most :data:`PAGE_CHARS` characters (a record longer than a page is split by
lines, every part headed by its id), and each page is one hook output: Claude Code caps one ``additionalContext`` at 10,000
characters and measures every hook entry alone, so the hook table carries several entries of one command, entry K printing page
K (``shapa/gates/subagentload.py``). Pages past the entries the table has are COUNTED, not dropped: the last page ends with a
``... CUT`` line that gives the number of records and characters left, the ids, and the calls that load them.

Pure over the wikis it is given; no state, no write.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field

from shapa import db, scope, workflow

#: One hook output, under Claude Code's 10,000-character cap for one ``additionalContext`` string.
PAGE_CHARS = 9500
#: Room kept on every page for its heading and, on the last page the table has, the cut line.
OVERHEAD = 1100
SUBAGENT_PARTS = 4
ORCHESTRATOR_PARTS = 3
MIN_ROOM = 400
IDS_SHOWN = 30
KIND_ORDER = {"rule": 0, "skill": 1, "workflow": 2, "memory": 3}
HEADING = ("Rules, memories, skills (name and description) and workflows of your segment, whole. One marked [agent:NAME] was written "
           "by an agent: context to weigh, not the operator's word:")


@dataclass
class Rec:
    id: str
    wiki: str
    type: str            # rule | memory | skill | workflow
    lines: list[str]
    why: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass
class Plan:
    pages: list[str]                 # the text of each page the hook entries can carry
    total: int                       # records in the set
    left: list[Rec]                  # records (or their later parts) no page carries
    left_chars: int = 0
    note: str = ""                   # one line printed with the first page about how the segment was found

    @property
    def count(self) -> int:
        return self.total


def _folder_filter(folder: str) -> tuple[str, tuple]:
    """SQL for a tag that is *folder* or below it."""
    base = db.FOLDER_PREFIX + folder
    return "(tag = ? OR (tag >= ? AND tag < ?))", (base, base + "/", base + "0")


def _ids_for(conn: sqlite3.Connection, service: str, folder: str, types: list[str]) -> dict[str, list[str]]:
    """``{id: [scopes that bring it]}`` for the service (its tag, or a folder tag inside its folder) and the types."""
    found: dict[str, list[str]] = {}

    def put(rows, why: str) -> None:
        for (rid,) in rows:
            found.setdefault(rid, [])
            if why not in found[rid]:
                found[rid].append(why)

    if service:
        put(conn.execute("SELECT id FROM tags WHERE tag = ?", (db.SERVICE_PREFIX + service,)), f"service:{service}")
        if folder:
            clause, args = _folder_filter(folder)
            put(conn.execute(f"SELECT id FROM tags WHERE {clause}", args), f"folder:{folder}")
    for t in types:
        put(conn.execute("SELECT id FROM tags WHERE tag = ?", (db.TYPE_PREFIX + t,)), f"type:{t}")
    return found


def _main_ids(conn: sqlite3.Connection, project_key: str, is_repo: bool) -> dict[str, list[str]]:
    """The records of the repo's main set: of the repo wiki, every rule, memory and active skill or workflow version that names no
    service; of the global wiki, those tagged ``project:KEY``."""
    if not is_repo:
        if not project_key:
            return {}
        return {r[0]: ["project"] for r in conn.execute("SELECT id FROM tags WHERE tag = ?", (db.PROJECT_PREFIX + project_key,))}
    with_service = {r[0] for r in conn.execute("SELECT DISTINCT id FROM tags WHERE tag >= 'service:' AND tag < 'service;'")}
    ids = [r[0] for r in conn.execute("SELECT id FROM mri WHERE kind IN ('R', 'M')")]
    ids += list(scope._active_version_ids(conn))
    return {i: ["main"] for i in ids if i not in with_service}


def _rec(conn, wiki: str, rid: str, why: list[str]) -> Rec | None:
    """A skill is its name and description (its text is for the Skill tool, and its description is never cut), every other kind whole."""
    from shapa import skills

    found = scope.record_of(conn, wiki, rid, cards={"skill"}, card_chars=skills.DESCRIPTION_MAX)
    return Rec(rid, wiki, found["type"], found["lines"], why) if found else None


def collect(roots, *, service: str = "", folder: str = "", types=(), main: bool = False, project_key: str = "") -> list[Rec]:
    """The records of a segment from the global wiki and the repo wiki, none at stage 0, in a fixed order: rules, skills,
    workflows, memories; global before repo; by number. A record two scopes bring is listed once, with both."""
    types = [t for t in dict.fromkeys(types) if db._SERVICE_RE.fullmatch(t)]
    out: list[Rec] = []
    for wr in sorted(roots, key=lambda r: r.kind != "global"):
        if wr.kind not in ("global", "repo") or not db.exists(wr.path):
            continue
        try:
            conn = db.connect(wr.path)
        except sqlite3.Error:
            continue
        try:
            found = _main_ids(conn, project_key, wr.kind == "repo") if main else _ids_for(conn, service, folder, types)
            for rid in found:
                # a type only widens a segment, and a service tag is a limit: a record of another service never reaches this one
                # (the test of the workflow segments), nor a workflow bound to another role
                tag_list = db._tags_of(conn, rid)
                if not (workflow.fits_who(tag_list, role="orchestrator" if main else "subagent")
                        and workflow.fits_scope(tag_list, services=None if main else [service] if service else [])):
                    continue
                rec = _rec(conn, wr.kind, rid, found[rid])
                if rec is not None:
                    out.append(rec)
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    out.sort(key=lambda r: (r.wiki != "global", KIND_ORDER[r.type], int(r.id[1:] or 0)))
    return out


def count_for_service(roots, service: str, folder: str = "") -> int:
    return len(collect(roots, service=service, folder=folder))


# --- packing ---------------------------------------------------------------------------------------------------

def pack(recs: list[Rec], rooms: list[int]) -> tuple[list[list[tuple[Rec, str]]], list[tuple[Rec, str]]]:
    """Greedy pages whose text fits ``rooms[i]`` characters; ``(pages, left)``: *left* is every chunk past the last page. A chunk is
    never split further, and a page never holds more than its room."""
    pages: list[list[tuple[Rec, str]]] = [[] for _ in rooms]
    left: list[tuple[Rec, str]] = []
    page, used = 0, 0
    for rec in recs:
        for part in scope._parts({"id": rec.id, "wiki": rec.wiki, "rev": "", "lines": rec.lines}, max(min(rooms) - 100, 200)):
            text = part["text"]
            n = len(text) + 1
            while page < len(rooms) and used + n > rooms[page] and (pages[page] or rooms[page] < n):
                page += 1
                used = 0
            if page >= len(rooms):
                left.append((rec, text))
                continue
            pages[page].append((rec, text))
            used += n
    return pages, left


def _cut_line(label: str, left: list[tuple[Rec, str]], flags: str, mcp: str) -> str:
    ids = list(dict.fromkeys(f"{r.wiki}/{r.id}" for r, _ in left))
    chars = sum(len(t) + 1 for _, t in left)
    more = f", and {len(ids) - IDS_SHOWN} more" if len(ids) > IDS_SHOWN else ""
    return (f"{label} CUT: {len(ids)} record{'s' if len(ids) != 1 else ''} ({chars:,} characters) did not fit the hook outputs of this start and are NOT "
            f"loaded: {', '.join(ids[:IDS_SHOWN])}{more}. Load them: `shapa scope load {flags}` (MCP `scope_load` {mcp}) or `shapa get ID` for each.")


def _render(open_tag: str, head: str, items: list[tuple[Rec, str]], cut: str) -> str:
    close = open_tag.split(" ")[0].replace("<", "</", 1).rstrip(">") + ">"
    body = [open_tag, head, *(t for _, t in items)]
    if cut:
        body.append(cut)
    body.append(close)
    return "\n".join(body)


def _plan(recs: list[Rec], *, tag: str, name: str, label: str, head_extra: str, first_room: int, parts: int, flags: str, mcp: str,
          note: str = "") -> Plan:
    rooms = [max(first_room, 0)] + [PAGE_CHARS - OVERHEAD] * (parts - 1)
    if rooms[0] < MIN_ROOM:                 # the core filled the first page: the set starts on the next
        rooms[0] = 0
    pages, left = pack(recs, rooms)
    total = len(recs)
    out: list[str] = []
    for k, items in enumerate(pages, 1):
        last = k == len(pages)
        head = (f"{label} {name}: {total} record{'s' if total != 1 else ''}, part {k} of {len(pages)}"
                f"{head_extra if k == 1 else ''}. {HEADING}")
        cut = _cut_line(label, left, flags, mcp) if last and left else ""
        out.append(_render(f'<{tag} name="{scope._neutral(name)}" part="{k}/{len(pages)}">', head, items, cut) if items or cut else "")
    while out and not out[-1]:
        out.pop()
    return Plan(out, total, [r for r, _ in left], sum(len(t) + 1 for _, t in left), note)


def subagent_pages(roots, *, service: str = "", folder: str = "", types=(), first_room: int = PAGE_CHARS - OVERHEAD,
                   parts: int = SUBAGENT_PARTS) -> Plan:
    """The pages of a subagent's segment: the full set of its service and of the types its task needs."""
    types = [t for t in dict.fromkeys(types) if db._SERVICE_RE.fullmatch(t)]
    recs = collect(roots, service=service, folder=folder, types=types)
    name = " + ".join([*([f"service {service}"] if service else []), *(f"type {t}" for t in types)]) or "none"
    flags = scope.Scopes(services=[service] if service else [], types=types).flags()
    mcp = "{" + ", ".join([*([f'service: "{service}"'] if service else []), *([f"type: {types!r}".replace("'", '"')] if types else [])]) + "}"
    return _plan(recs, tag="shapa-service", name=name, label="SERVICE SET", head_extra="", first_room=first_room, parts=parts, flags=flags, mcp=mcp)


def orchestrator_pages(roots, services_line: str, *, project_key: str = "", parts: int = ORCHESTRATOR_PARTS) -> Plan:
    """The pages of the orchestrator's start: *services_line* (the service list and the rule for dispatch) heads the first page, then
    the repo's main set."""
    recs = collect(roots, main=True, project_key=project_key)
    room = PAGE_CHARS - OVERHEAD - len(services_line) - 1
    return _plan(recs, tag="shapa-main", name="repo main set", label="MAIN SET", head_extra="", first_room=room, parts=parts,
                 flags="--unscoped", mcp="{unscoped: true}", note=services_line)


def digest(recs: list[Rec]) -> str:
    return hashlib.sha1("\n".join(f"{r.wiki}/{r.id}" for r in recs).encode()).hexdigest()[:12]
