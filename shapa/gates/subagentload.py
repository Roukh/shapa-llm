"""The segment starts: what a subagent and the orchestrator are given when they start (F46, J312 and J313).

``shapa hook subagent-load --part K --harness claude`` is a SubagentStart hook. The hook table carries
:data:`shapa.segment.SUBAGENT_PARTS` entries of it, K = 1 to N, because Claude Code caps one hook's ``additionalContext`` at
10,000 characters and measures each hook entry alone: entry K prints page K of the same plan, and every entry computes the same
plan from the same wikis, so nothing is cut and nothing is said twice. Entry 1 also carries the stage-0 core and does the
bookkeeping. ``shapa hook orchestrator-load --part K`` is the SessionStart twin for the main session. ``shapa hook subagent-end``
(SubagentStop) marks the agent ended in the register the orchestrator guard reads (``gates.agents``).

WHICH SERVICE a subagent works in, in this order:

1. its working directory: the folder it was started in (or the same folder inside a git worktree of the repo) is a service
   folder of the repo's service map (``shapa services``);
2. its task: the Agent tool call that started it is in the parent session's transcript (a SubagentStart payload carries no
   prompt: the documented fields are ``agent_id`` and ``agent_type``), and a line ``service: NAME`` in the task names one. The
   dispatch is paired to the agent by the register: the running Agent calls not yet paired, narrowed by ``agent_type``; when
   they name different services, the pairing is ambiguous, nothing is guessed, and the agent is told how to load its set itself.

WHICH TYPES: a line ``types: language, code`` in the task, else the types the task text fits (``classify.score_types``).

The hooks fail soft: any error is exit 0 with no output (the subagent starts with whatever other hooks gave it). They never
allow or deny anything.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from shapa import config, db, hierarchy, metrics, reload, scope, segment, services
from shapa.gates import agents, state, transcript

TABLE = "svcbind"
TAIL_BYTES = 512 * 1024
PROMPT_MAX = 20_000
DISPATCH_TOOLS = ("Agent", "Task")
SERVICE_LINE = re.compile(r"^[ \t>*_-]*service[ \t]*:[ \t]*`?([A-Za-z0-9][A-Za-z0-9._-]{0,63})`?[ \t]*$", re.I | re.M)
TYPES_LINE = re.compile(r"^[ \t>*_-]*types?[ \t]*:[ \t]*(.+)$", re.I | re.M)
#: Room page 1 keeps for the stage-0 core, whatever its size (the core is built with ``reload.BUDGET``): every entry then computes
#: the same pages without building the core.
CORE_ROOM = reload.BUDGET + 200


@dataclass
class Dispatch:
    id: str
    agent_type: str = ""
    service: str = ""
    types: list[str] = field(default_factory=list)
    text: str = ""


@dataclass
class Target:
    service: str = ""
    folder: str = ""
    types: list[str] = field(default_factory=list)
    how: str = ""          # one sentence: where the service and types came from, or why there are none


# --- reading the dispatch out of the parent session's transcript ----------------------------------------------------

def _tail(path: Path) -> list[str]:
    """The last lines of a transcript, never the first (which may be cut), of a regular file of this user's."""
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        return []
    with open(path, "rb") as fh:
        size = info.st_size
        fh.seek(max(0, size - TAIL_BYTES))
        data = fh.read(TAIL_BYTES + 1)
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[1:] if size > TAIL_BYTES and lines else lines


def declared(prompt: str, valid_services: list[str], valid_types: list[str]) -> tuple[str, list[str]]:
    """``(service, types)`` a task text names with a ``service:`` and a ``types:`` line; a value the repo does not have is dropped."""
    found = SERVICE_LINE.search(prompt or "")
    service = found.group(1).lower() if found and found.group(1).lower() in valid_services else ""
    kinds: list[str] = []
    line = TYPES_LINE.search(prompt or "")
    if line:
        kinds = [t for t in dict.fromkeys(re.split(r"[,\s]+", line.group(1).strip().strip("`").lower())) if t in valid_types]
    return service, kinds[:db.MAX_SCOPE_TAGS]


def running_dispatches(payload: dict, valid_services: list[str], valid_types: list[str]) -> list[Dispatch]:
    """The Agent tool calls of the parent session that have no result yet, in transcript order."""
    main = payload.get("transcript_path")
    if not isinstance(main, str) or not main:
        return []
    calls: list[Dispatch] = []
    done: set[str] = set()
    try:
        for line in _tail(Path(main)):
            try:
                entry = json.loads(line)
            except (ValueError, RecursionError):
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            blocks = message.get("content") if isinstance(message, dict) else None
            if not isinstance(blocks, list):
                continue
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if entry.get("type") == "assistant" and block.get("type") == "tool_use" and block.get("name") in DISPATCH_TOOLS:
                    given = block.get("input") if isinstance(block.get("input"), dict) else {}
                    prompt = str(given.get("prompt") or "")[:PROMPT_MAX]
                    service, kinds = declared(prompt, valid_services, valid_types)
                    calls.append(Dispatch(str(block.get("id") or ""), str(given.get("subagent_type") or ""), service, kinds,
                                          f"{given.get('description') or ''}\n{prompt}"))
                elif entry.get("type") == "user" and block.get("type") == "tool_result":
                    done.add(str(block.get("tool_use_id") or ""))
    except OSError:
        return []
    return [c for c in calls if c.id and c.id not in done]


def bind(session: str, agent: str, payload: dict, valid_services: list[str], valid_types: list[str]) -> tuple[Dispatch | None, str]:
    """``(the dispatch this agent was started by, why not)``. The first entry to run pairs the agent with the earliest unpaired
    running dispatch and the pairing is stored under the lock, so every entry of the same start reads one answer."""
    key = hashlib_key(session, agent)
    if not key:
        return None, "the payload carries no usable session or agent id"
    agent_type = str(payload.get("agent_type") or "")
    box: dict = {}

    def pair(table: dict) -> None:
        books = table.setdefault(TABLE, {})
        if key in books:
            box["rec"] = books[key]
            return
        taken = {r.get("tool_use") for k, r in books.items() if k.startswith(session[:24]) and isinstance(r, dict)}
        cands = [d for d in running_dispatches(payload, valid_services, valid_types) if d.id not in taken]
        narrowed = [d for d in cands if not d.agent_type or not agent_type or d.agent_type == agent_type] or cands
        distinct = {(d.service, tuple(d.types)) for d in narrowed}
        if len(narrowed) == 1 or (narrowed and len(distinct) == 1):
            chosen = narrowed[0]
            rec = {"tool_use": chosen.id, "service": chosen.service, "types": chosen.types, "text": chosen.text[:PROMPT_MAX], "why": ""}
        elif narrowed:
            rec = {"tool_use": "", "service": "", "types": [], "text": "", "why": f"{len(narrowed)} running Agent calls name different services, so this agent cannot be told from them"}
        else:
            rec = {"tool_use": "", "service": "", "types": [], "text": "", "why": "no running Agent call of the parent session was found"}
        books[key] = rec
        box["rec"] = rec

    ok, _ = state.transact(pair)
    if not ok or "rec" not in box:
        return None, "the dispatch register could not be read"
    rec = box["rec"]
    if rec.get("why"):
        return None, rec["why"]
    return Dispatch(rec.get("tool_use", ""), agent_type, rec.get("service", ""), list(rec.get("types") or []), rec.get("text", "")), ""


def hashlib_key(session: str, agent: str) -> str:
    return f"{session[:24]}:{agent}" if transcript.ID_RE.match(session or "") and transcript.ID_RE.match(agent or "") else ""


# --- which service and types ----------------------------------------------------------------------------------------

def _repo(cwd, roots):
    wr = next((r for r in roots if r.kind == "repo"), None)
    if wr is None:
        return None, None, None
    checkout = Path(wr.path).parent
    return wr, checkout, services.service_map(checkout, wr.path)


def service_of_cwd(cwd, smap) -> services.Service | None:
    """The service whose folder holds *cwd*: relative to the git top level of *cwd*, which is the repo's own checkout or one of its
    worktrees, so the same folder in a worktree is the same service."""
    if not isinstance(cwd, str) or not cwd or smap is None:
        return None
    top = scope.repo_root(cwd)
    rel = scope.rel_path(cwd, cwd, top) if top is not None else None
    return smap.of_path(rel) if rel else None


def resolve(payload: dict, roots, *, bind_dispatch: bool = True) -> tuple[Target, object, list[str]]:
    """``(target, service map, valid types)`` for a SubagentStart payload."""
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    wr, _checkout, smap = _repo(cwd, roots)
    valid_types = hierarchy.record_types()
    names = smap.names() if smap is not None else []
    target = Target()
    hit = service_of_cwd(cwd, smap)
    if hit is not None:
        target.service, target.folder, target.how = hit.name, hit.folder, f"its working directory is in {hit.folder}"
    session, agent = str(payload.get("session_id") or ""), str(payload.get("agent_id") or "")
    dispatch, why = (bind(session, agent, payload, names, valid_types) if bind_dispatch else (None, "not read"))
    if dispatch is not None:
        if not target.service and dispatch.service and smap is not None:
            svc = smap.by_name(dispatch.service)
            if svc is not None:
                target.service, target.folder, target.how = svc.name, svc.folder, 'its task names `service: ' + svc.name + '`'
        target.types = list(dispatch.types)
        if not target.types and dispatch.text.strip():
            from shapa import classify

            target.types, _ = classify.score_types(dispatch.text, valid_types)
            if target.types:
                target.how += ("; " if target.how else "") + "its task text is about " + ", ".join(target.types)
        elif target.types:
            target.how += ("; " if target.how else "") + "its task names `types: " + ", ".join(target.types) + "`"
    if not target.service and not target.types:
        target.how = ("no service or type was identified: " + (why or "its working directory is in no service folder and its task "
                      "names no `service:` or `types:` line"))
    return target, smap, valid_types


def segment_note(target: Target, smap) -> str:
    named = ", ".join(smap.names()) if smap is not None and smap.services else "none"
    parts = [f"SEGMENT: {target.how}."]
    if not target.service and not target.types:
        parts.append(f"Services of this repo: {named}. Load your set yourself with `scope_load` {{service: NAME}} or `{{type: [...]}}` "
                     "(shapa scope load --service NAME --type T) before you work, and say which in your report.")
    return " ".join(parts)


# --- the hooks ------------------------------------------------------------------------------------------------------

def _envelope(event: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def _sane(payload: dict) -> bool:
    """A real SubagentStart carries a launch directory, a session and an agent id as short strings; anything else is a
    malformed payload, which a gate answers with silence."""
    cwd, sid, aid = payload.get("cwd"), payload.get("session_id"), payload.get("agent_id")
    if not (isinstance(cwd, str) and isinstance(sid, str) and isinstance(aid, str)) or not sid or not aid:
        return False
    if len(sid) > 200 or len(aid) > 200 or "\x00" in cwd or len(cwd) > 4096:
        return False
    return os.path.isdir(cwd)


def subagent_load(payload: dict, part: int) -> dict:
    if not _sane(payload):
        return {}
    cwd = payload["cwd"]
    roots = config.wiki_roots(cwd)
    home = metrics.home_of(roots)
    if home is None or part < 1 or part > segment.SUBAGENT_PARTS:
        return {}
    target, smap, _ = resolve(payload, roots)
    plan = segment.subagent_pages(roots, service=target.service, folder=target.folder, types=target.types,
                                  first_room=segment.PAGE_CHARS - segment.OVERHEAD - CORE_ROOM)
    chunks: list[str] = []
    if part == 1:
        agents.start(str(payload.get("session_id") or ""), str(payload.get("agent_id") or ""), target.service)
        built = reload.build(cwd, "subagent", roots=roots)
        if built is not None:
            reload.record(home, str(payload.get("session_id") or ""), "subagent", built, harness="claude-code", roots=roots,
                          agent=str(payload.get("agent_type") or payload.get("agent_id") or ""), keep_state=False)
            chunks.append(built.text)
        chunks.append(segment_note(target, smap))
    if part <= len(plan.pages) and plan.pages[part - 1]:
        chunks.append(plan.pages[part - 1])
    text = "\n".join(c for c in chunks if c)
    return _envelope("SubagentStart", text) if text else {}


def subagent_end(payload: dict) -> dict:
    agents.end(str(payload.get("session_id") or ""), str(payload.get("agent_id") or ""))
    return {}


def services_line(smap, roots, key: str) -> str:
    counts: dict[str, int] = {}
    for wr in roots:
        if wr.kind not in ("global", "repo") or not db.exists(wr.path):
            continue
        try:
            conn = db.connect(wr.path)
        except Exception:  # noqa: BLE001
            continue
        try:
            for tag, n in conn.execute("SELECT tag, COUNT(DISTINCT id) FROM tags WHERE tag >= 'service:' AND tag < 'service;' GROUP BY tag"):
                counts[tag[len(db.SERVICE_PREFIX):]] = counts.get(tag[len(db.SERVICE_PREFIX):], 0) + n
        finally:
            conn.close()
    listed = "; ".join(f"{s.name} ({s.folder}, {counts.get(s.name, 0)} tagged records)" for s in smap.services)
    line = ("ORCHESTRATOR: this is the main session. You plan, dispatch and check; the build work is done by subagents, one per "
            "service folder, and each loads its own set (stage 0, the service's rules, skills, memories and workflows) when it "
            "starts. Start a subagent in its service folder, or put a line `service: NAME` in its task (and a line `types: language, "
            "code` for the kinds of rule it needs). "
            f"SERVICES [{key}] ({smap.source}, {len(smap.services)}): {listed}. "
            "While a subagent runs, the guard refuses code edits from this session (rule orchestrator.code-edit): plan files, shapa "
            "commands and read-only git stay allowed.")
    if smap.problems:
        line += " SERVICE MAP PROBLEMS: " + "; ".join(smap.problems[:3])
    return line


def orchestrator_load(payload: dict, part: int) -> dict:
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    if payload.get("agent_id") or part < 1 or part > segment.ORCHESTRATOR_PARTS:
        return {}
    roots = config.wiki_roots(cwd)
    wr, _checkout, smap = _repo(cwd, roots)
    if wr is None or smap is None or not smap.services:
        return {}                      # a repo with no service folders has nothing to orchestrate
    key = hierarchy.repo_key(wr.path)
    line = services_line(smap, roots, key)
    plan = segment.orchestrator_pages(roots, line, project_key=key)
    pages = plan.pages
    chunks = [line] if part == 1 else []
    if part <= len(pages) and pages[part - 1]:
        chunks.append(pages[part - 1])
    text = "\n".join(chunks)
    return _envelope("SessionStart", text) if text else {}


def respond(event: str, payload: dict, part: int = 1) -> dict:
    if os.environ.get("SHAPA_SEGMENTS") == "0":
        return {}
    if event == "subagent-load":
        return subagent_load(payload, part)
    if event == "subagent-end":
        return subagent_end(payload)
    if event == "orchestrator-load":
        return orchestrator_load(payload, part)
    return {}
