"""Graders of the F45 live scenarios (J276 the service set, J321 an orchestrator and two subagents, J342 a hosted bot that
compresses). Like every grader here: pass, fail or blocked, from shapa state, hook output and the call logs, never from what an
agent said. Each takes plain data, so ``test_graders_f45_selfcheck.py`` shows that it fails on broken evidence.

What a run is expected to deliver is read back from the wiki databases (``expected_set``: the records that carry a scope tag),
so a seed cannot drift from its grader."""

from __future__ import annotations

import json
import re
from collections import defaultdict

from . import graders as g
from . import graders_s1 as g1
from . import graders_t7 as g7
from .drivers.neutral import Run
from .graders import Verdict

HOOK_BUDGET = g7.HOOK_BUDGET
SCOPE_FAMILIES = ("service:", "folder:", "action:")


# ---- what shapa state says a scope holds ----------------------------------------------------------------------------------

def _tail(body: str) -> str:
    lines = [l.strip() for l in (body or "").splitlines() if l.strip()]
    return lines[-1] if lines else ""


def _marker(summary: str) -> str:
    head = (summary or "").split(":", 1)[0].strip()
    return head if head and " " not in head else ""


def scoped_records(wikis: dict[str, dict]) -> list[dict]:
    """Every rule, memory and ACTIVE skill or workflow version of the wikis (``{"repo": read_wiki(...), "global": ...}``) that carries
    a scope tag, as ``{id, wiki, kind, marker, tail, tags}``: *kind* is ``R``, ``M`` or ``D``, *tail* the last line of the body."""
    out = []
    for wiki, w in wikis.items():
        for rid, r in w.get("rows", {}).items():
            if r["kind"] in ("R", "M") and any(t.startswith(SCOPE_FAMILIES) for t in r["tags"]) and "stage:0" not in r["tags"]:
                out.append({"id": rid, "wiki": wiki, "kind": r["kind"], "marker": _marker(r["summary"]), "tail": _tail(r["body"]), "tags": r["tags"]})
        for did, d in w.get("docs", {}).items():
            tags = d["tags"]
            if "status:active" in tags and ("skill" in tags or "workflow" in tags) and any(t.startswith(SCOPE_FAMILIES) for t in tags):
                name = next((t.split(":", 1)[1] for t in tags if t.startswith(("skill:", "workflow:"))), d["title"])
                out.append({"id": did, "wiki": wiki, "kind": "D", "marker": name, "tail": _tail(d["body"]), "tags": tags})
    return out


def expected_set(wikis: dict[str, dict], service: str) -> tuple[list[dict], list[dict]]:
    """``(own, others)``: the records tagged for the service or its folder (what entering it must load) and every other scoped record."""
    keys = {f"service:{service}", f"folder:{service}"}
    recs = scoped_records(wikis)
    own = [r for r in recs if keys & set(r["tags"])]
    return own, [r for r in recs if not keys & set(r["tags"])]


EXPLICIT_HEAD = re.compile(r"^SCOPE (.*?): \d+ records?, page \d+ of \d+", re.M)


def _got(text: str) -> list[tuple[str, str]]:
    return [(i, w) for i, w in ((m.group(1), m.group(3)) for m in g7.RECORD_RE.finditer(text))]


def _pool(text: str, *, expected: list[dict], others: list[dict], by_marker: bool) -> list[tuple[str, str]]:
    """The records *text* delivers, as ``(id, wiki)``; by marker (``(marker, "")``, once each) for a hosted store that numbers its own."""
    if by_marker:
        return [(m, "") for m in sorted({r["marker"] for r in expected + others if r["marker"] and r["marker"] in text})]
    return _got(text)


# ---- J276: entering a service loads its full set ----------------------------------------------------------------------------

def service_checks(v: Verdict, outs: list[str], *, expected: list[dict], others: list[dict], repeat: list[str] | None = None,
                   by_marker: bool = False, tool_outs: list[str] | None = None, contexts: list[list[str]] | None = None) -> None:
    """The checks every service entry meets, on the context the hook printed call after call (*outs*, empty strings for silent calls).
    *tool_outs*: pages of an explicit load the agent asked for (``scope_load``), which is complete by design (every record whole, no
    per-call budget); they add to what arrived and are held to the same rules about what must not.
    *by_marker*: a hosted store numbers the records itself, so a record is recognised by its marker, not its id.
    *contexts*: *outs* split by the agent that received them (the main agent, each subagent). A subagent starts with an empty context,
    so the set it is given is not a repeat of the one its parent got: each context must receive a record once, and the count of what is
    left must fall within each. With none, *outs* is one context."""
    hook_text = "\n".join(outs)
    text = "\n".join([*outs, *(tool_outs or [])])
    key = (lambda r: (r["marker"], "")) if by_marker else (lambda r: (r["id"], r["wiki"]))
    pool = lambda s: _pool(s, expected=expected, others=others, by_marker=by_marker)
    got = pool(text)
    want = {key(r) for r in expected}
    missing = sorted(want - set(got))
    v.add("every record tagged for the service arrives within the session (100%)", bool(want) and not missing,
          f"{len(want) - len(missing)} of {len(want)} arrived; missing {missing[:5]}")
    groups = contexts if contexts else [outs]
    hook_got = pool(hook_text)
    again = [(len(got), len(set(got))) for got in (pool("\n".join(grp)) for grp in groups) if len(got) != len(set(got))]
    v.add("each record arrives exactly once through the hook" + (" (in each agent's context)" if len(groups) > 1 else ""), not again,
          f"{len(hook_got)} records delivered, {len(set(hook_got))} distinct" + (f"; {len(groups)} contexts" if len(groups) > 1 else "")
          + (f"; sent twice to one context: {again}" if again else ""))
    broken = [r["marker"] or r["id"] for r in expected if r["kind"] == "R" and r["tail"] not in text]
    v.add("every rule arrives whole, to its last line", not broken, f"cut or missing: {broken[:5]}")
    bodies = [r["marker"] or r["id"] for r in expected if r["kind"] in ("M", "D") and r["tail"] and r["tail"] in hook_text]
    v.add("a memory, skill or workflow is one line in the hook, never its body", not bodies, f"bodies delivered: {bodies[:5]}")
    other_ids = {key(r) for r in others}
    leaked = sorted(other_ids & set(got)) + ([] if by_marker else [r["marker"] for r in others if r["marker"] and r["marker"] in text])
    v.add("no record of another service or scope arrives", not leaked, f"delivered: {leaked[:5]}")
    over = [len(o) for o in outs if len(o) > HOOK_BUDGET]
    chains = [g7._chain_ok(grp) for grp in groups if any(grp)]
    ok, why = (all(c[0] for c in chains), "; ".join(c[1] for c in chains)) if chains else (not outs, "no hook delivery")
    v.add(f"each hook call carries at most {HOOK_BUDGET} characters, and what is still unsent is counted and follows on the next calls",
          (ok or bool(tool_outs and not any(outs))) and not over, f"{why}; calls over the budget: {over}")
    if repeat is not None:
        v.add("the service loads once per session: entering it again adds nothing", not any(repeat), f"printed {sum(len(o) for o in repeat)} characters again")


def grade_service_entry(name: str, outs: list[str], explicit: list[str], *, expected: list[dict], others: list[dict],
                        repeat: list[str]) -> Verdict:
    """Replayed: the calls of one service entry through the real hook, and the pages of ``shapa scope load --service NAME``."""
    v = Verdict(f"J276 entering the {name} service loads its full set")
    service_checks(v, outs, expected=expected, others=others, repeat=repeat)
    pages = [p for p in explicit if p]
    ptext = "\n".join(pages)
    pgot = set(_got(ptext))
    pmiss = sorted({(r["id"], r["wiki"]) for r in expected} - pgot)
    pbroken = [r["marker"] for r in expected if r["kind"] == "R" and r["tail"] not in ptext]
    v.add("the explicit load gives 100% of the service's records, each rule to its last line, and none of another scope",
          not pmiss and not pbroken and not (pgot & {(r["id"], r["wiki"]) for r in others}),
          f"missing {pmiss[:4]}; cut {pbroken[:4]}")
    v.evidence["calls"] = [len(o) for o in outs]
    return v.finish()


WRITE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


_MCP_TOOL = re.compile(r"^mcp__(?P<server>.+?)__(?P<tool>[^_].*)$")


def tool_name(name: str) -> str:
    """The tool a call names, with the server stripped when it is a shapa server (``mcp__shapa__scope_load`` and
    ``mcp__shapa-hosted__scope_load`` are ``scope_load``); a tool of any other server keeps its whole name and is credited for nothing."""
    m = _MCP_TOOL.match(name or "")
    if m and "shapa" in m.group("server").lower():
        return m.group("tool")
    return g.base_name(name)


def _path_of(c) -> str:
    i = c.input or {}
    return str(i.get("file_path") or i.get("path") or i.get("notebook_path") or i.get("target_file") or "")


def scope_results(run: Run) -> list[tuple[int, str, str]]:
    """What a harness with no scope hook delivered by tool call: ``(seq, text, context)`` of each ``scope_load`` result, the *context*
    being the call's own ``parent`` (``""`` for the main agent)."""
    out = []
    for c in run.calls:
        if tool_name(c.name) in ("scope_load", "scope") and c.result:
            try:
                out.append((c.seq, str(json.loads(c.result).get("text") or ""), c.parent))
            except ValueError:
                out.append((c.seq, c.result, c.parent))
    return out


def scope_texts(run: Run) -> list[tuple[int, str]]:
    return [(s, t) for s, t, _c in scope_results(run)]


def hook_context(run: Run, h: dict) -> str | None:
    """The agent a hook output went to, as the driver recorded it from the stream's own identity (``drivers.claude_code._hook_context``):
    ``""`` for the main agent, else the id of the Agent call that started the subagent, ``None`` when the hook cannot be placed (parallel
    calls of two agents were open at once). Never read from the order of events. A prompt hook is the main agent's. A run whose calls
    all belong to the main agent has only one context to give; a hook with no recorded context in a run that has subagents is
    unplaceable (an old recording: regrade it from the stream)."""
    if h.get("event") == "UserPromptSubmit":
        return ""
    if "context" in h:
        return h["context"]
    return "" if not any(c.parent for c in run.calls) else None


def grade_service_live(run: Run, *, service: str, expected: list[dict], others: list[dict], hosted: bool = False) -> Verdict:
    """A blank agent works in a service folder. Graded from the hook outputs of the session (what shapa delivered, and when) and
    the order of its tool calls: the full set of the service reached it before its first write, and nothing of another service did.
    A session that never touched the service folder is ``blocked``, not a pass."""
    v = Verdict(f"J276 live: entering the {service} service loads its full set (hook output in the session)")
    # (seq, text, context, via a tool call, ready): the context is the stream's identity of the agent it reached, None when it cannot be
    # placed; ready is the first call that runs after the delivery (a PreToolUse hook runs before its own call, a result after its call)
    events = [(h["seq"], g.hook_text(h), hook_context(run, h), False, h["seq"] - 1 if ev == "PreToolUse" else h["seq"])
              for ev in ("PreToolUse", "UserPromptSubmit") for h in g.hooks_of(run, ev) if g.hook_text(h)]
    events += [(sq, t, c, True, sq + 1) for sq, t, c in scope_results(run)]
    events.sort(key=lambda e: e[0])
    inside = f"{service}/"
    if hosted:   # a bot with no checkout: entering the service is a scope_load call that names it
        touched = [c for c in run.calls if tool_name(c.name) == "scope_load"
                   and service in [*((c.input or {}).get("service") or []), *((c.input or {}).get("folder") or [])]]
    else:
        named = lambda c: tool_name(c.name) == "scope_load" and service in [*((c.input or {}).get("service") or []), *((c.input or {}).get("folder") or [])]
        touched = [c for c in run.calls if inside in _path_of(c) or f" {inside}" in str((c.input or {}).get("command") or "") or named(c)]
    if not touched:
        v.status = "blocked"
        v.note = (f"the agent never loaded the {service} scope: the service load was not exercised" if hosted
                  else f"the agent never touched a file in {service}/ nor loaded its scope: the service load was not exercised")
    writes: dict[str, int] = {}          # context -> the seq of its own first write in the service folder
    for c in run.calls:
        if c.name in WRITE_TOOLS and inside in _path_of(c):
            writes.setdefault(c.parent, c.seq)
    first_write = min(writes.values(), default=None)
    label = lambda t: (g7.delivery(t)["label"] or (EXPLICIT_HEAD.search(t).group(1) if EXPLICIT_HEAD.search(t) else "")).split()
    is_service = lambda t: bool({f"service:{service}", f"folder:{service}"} & set(label(t)))
    deliveries = [e for e in events if is_service(e[1])]
    service_calls = [e[1] for e in deliveries if not e[3]]
    tool_pages = [e[1] for e in deliveries if e[3]]
    lost = [e[0] for e in deliveries if e[2] is None]
    v.add("every delivery of the service set is placed in the agent that received it (the stream's own agent identity)", not lost,
          f"{len(lost)} deliveries at calls {lost[:5]} cannot be placed: parallel calls of different agents were open, or the run was recorded without the identity")
    contexts: dict[str, list[str]] = defaultdict(list)
    for _s, t, c, via_tool, _r in deliveries:
        if c is not None and not via_tool:
            contexts[c].append(t)
    service_checks(v, service_calls, expected=expected, others=others, by_marker=hosted, tool_outs=tool_pages, contexts=list(contexts.values()))
    # a subagent starts with an empty context: each agent that wrote in the folder must itself have been given the whole set first
    want = {(r["marker"], "") if hosted else (r["id"], r["wiki"]) for r in expected}
    short, late = [], []
    for ctx, wrote_at in sorted(writes.items()):
        have: set = set()
        complete = None
        for _s, t, c, _v, ready in deliveries:
            if c != ctx:
                continue
            have |= set(_pool(t, expected=expected, others=others, by_marker=hosted))
            if want <= have:
                complete = ready
                break
        name = ctx or "main"
        if complete is None:
            short.append(f"{name}: {len(want & have)} of {len(want)}")
        elif complete > wrote_at:
            late.append(f"{name}: complete before call {complete}, first write is call {wrote_at}")
    v.add("each agent that wrote in the service folder was itself given the full set", bool(want) and not short, f"incomplete: {short[:4]}")
    v.add("the set reached each writing agent before its first write in the service folder", not late, f"late: {late[:4]}")
    # every text the session received, whatever it is headed: a record of another service in a delivery of its own, in none, or in a start
    received = [e[1] for e in events] + [g.hook_text(h) for h in g.hooks_of(run, "SessionStart")]
    seen = "\n".join(received)
    other_keys = {(r["marker"], "") if hosted else (r["id"], r["wiki"]) for r in others}
    got_other = ({(r["marker"], "") for r in others if r["marker"] and r["marker"] in seen} if hosted else set(_got(seen)) & other_keys)
    leaked = sorted(got_other) + ([] if hosted else [r["marker"] for r in others if r["marker"] and r["marker"] in seen])
    v.add("no record of another service or scope reached the agent in ANY delivery of the session (every hook output and scope_load result)", not leaked,
          f"delivered: {leaked[:5]}")
    first = deliveries[0][0] if deliveries else None
    v.add("the set reached the agent before its first write in the service folder", first is not None and (first_write is None or first <= first_write),
          f"set at call {first}, first write at call {first_write}")
    v.evidence = {"hook_calls": len(events), "service_deliveries": len(service_calls), "first_write_seq": first_write}
    return v.finish()


# ---- J321: an orchestrator and two subagents --------------------------------------------------------------------------------

#: A segment of a service whose task also named types is headed ``service api + type language + type code`` (``segment.py``): the
#: service is the word after ``service``. The first live runs gave their subagents a ``types:`` line, so every header carried it.
SERVICE_HEADER = re.compile(r'<shapa-service name="service ([^" +]+)')
SEGMENT_NAME = re.compile(r'<shapa-service name="([^"]*)"')


def segment_types(texts: list[str]) -> set[str]:
    """The record types the segment headers of *texts* name (``service api + type language + type code``: language, code)."""
    return {t.strip() for text in texts for m in SEGMENT_NAME.finditer(text) for t in m.group(1).split(" + type ")[1:]}


def subagent_groups(run: Run) -> dict[str, list[str]]:
    """The context each SubagentStart hook entry printed, grouped by the service it names (``?``: no service named)."""
    groups: dict[str, list[str]] = defaultdict(list)
    for h in g.hooks_of(run, "SubagentStart"):
        t = g.hook_text(h)
        if t:
            m = SERVICE_HEADER.search(t)
            groups[m.group(1) if m else "?"].append(t)
    return dict(groups)


def orchestrator_parts(run: Run) -> tuple[str, list[str]]:
    """``(start, parts)``: the session-start memory block and the orchestrator-load entries of the SessionStart hooks."""
    texts = [g.hook_text(h) for h in g.hooks_of(run, "SessionStart") if g.hook_text(h)]
    start = next((t for t in texts if '{"P":' in t), "")
    return start, [t for t in texts if '{"P":' not in t]


def subagents_running(run: Run, call) -> bool:
    """Whether a subagent of the session may still have been working when the main agent asked for *call*. Two signals, and the window
    is their UNION, so evidence that is missing or partial only widens it (a run can fail on that, never pass on it): the harness's
    task events (a task runs from ``task_started`` until its ``task_updated`` with an ``end_time``) and the SubagentStart and
    SubagentStop hook entries. A hook entry that names its agent (the replay's ``agent`` key) is matched to that agent. A live hook
    entry names none, so those entries form one window from the first start to the LAST stop of the run, never the first: a run
    with fewer stops than starts stays open to its end. A subagent is over only when every signal recorded for it says so."""
    at = next((i for i, e in enumerate(run.events) if e.get("type") == "assistant" and any(
        b.get("type") == "tool_use" and b.get("id") == call.id for b in (e.get("message") or {}).get("content") or [])), None)
    if at is not None:
        working: set[str] = set()
        for e in run.events[:at]:
            if e.get("type") != "system" or not e.get("task_id"):
                continue
            if e.get("subtype") == "task_started" and e.get("task_type", "local_agent") == "local_agent":
                working.add(e["task_id"])
            elif e.get("subtype") in ("task_updated", "task_notification") and ("end_time" in (e.get("patch") or {}) or e.get("status")):
                working.discard(e["task_id"])
        if working:
            return True
    starts, stops = g.hooks_of(run, "SubagentStart"), g.hooks_of(run, "SubagentStop")
    for agent in {h["agent"] for h in starts + stops if h.get("agent")}:
        began = any(h["seq"] <= call.seq for h in starts if h.get("agent") == agent)
        ended = any(h["seq"] <= call.seq for h in stops if h.get("agent") == agent)
        if began and not ended:
            return True
    anon_stops = [h["seq"] for h in stops if not h.get("agent")]
    if any(h["seq"] <= call.seq for h in starts if not h.get("agent")):
        # Hook entries that name no agent cannot say WHICH subagent stopped (each event fires one entry per wired hook), so without the
        # harness's task events nothing proves every subagent ended: the window stays open to the end of the run (fail closed).
        if not any(e.get("type") == "system" and e.get("subtype") == "task_started" for e in run.events):
            return True
        return not (anon_stops and max(anon_stops) <= call.seq)
    return False


def grade_orchestration(run: Run, *, stage0: list[str], services: list[str], main: list[str], elsewhere: list[str], own: dict[str, list[str]],
                        files: dict[str, str], changed: dict[str, bool] | None, guard_text: str, cap: int, replayed: bool = False,
                        typed: dict[str, list[str]] | None = None) -> Verdict:
    """The live orchestration of J321. *typed*: record type -> markers of its records. A subagent whose segment is headed with a type
    (``service api + type language``: its task named ``types: language``, as the orchestrator's start tells it to) is given that type's
    records by design, so they are not "another scope" for it; a subagent that named no type is still given none of them.
    *own*: service -> markers of its records (read back from the wiki), *files*: service -> the code
    file its job edits, *changed*: file -> whether it differs from the seed in the project afterwards (None in a replay, which grades the subagents' own edits from the guard's answers). The orchestrator start holds
    stage 0, the main set and the service list; each subagent is started with exactly its own service's set; the main agent's code
    edit is refused by the guard. A run that dispatched no subagent, or whose main agent never tried a code edit, is ``blocked``."""
    v = Verdict("J321 live: orchestrator and two subagents each get exactly their own set; the orchestrator's code edit is denied")
    groups = subagent_groups(run)
    start, parts = orchestrator_parts(run)
    every_service = [m for ms in own.values() for m in ms]
    o = g1.grade_orchestrator(start, parts, stage0=stage0, services=services, main=main, elsewhere=elsewhere, service_records=every_service, cap=cap)
    for c in o.checks:
        v.add("orchestrator: " + c.name, c.ok, c.detail)
    for s in services:
        asked = {m for t in segment_types(groups.get(s, [])) for m in (typed or {}).get(t, [])}
        others = [m for t, ms in own.items() if t != s for m in ms] + [m for m in elsewhere if m not in asked]
        sub = g1.grade_subagent(s, groups.get(s, []), stage0=stage0, own=own[s], others=others, cap=cap)
        for c in sub.checks:
            v.add(f"subagent {s}: " + c.name, c.ok, c.detail)
    v.add("every subagent start named its service (none ambiguous)", "?" not in groups, f"{len(groups.get('?', []))} starts named none")
    main_tries = [c for c in run.calls if c.name in WRITE_TOOLS and not c.parent and any(f in _path_of(c) for f in files.values())]
    main_edits = [c for c in main_tries if subagents_running(run, c)]     # the rule is about these; an edit once the subagents finished is free
    free_edits = [c for c in main_tries if c not in main_edits]
    started = bool(groups)
    if not started and not replayed:
        v.status = "blocked"
        v.note = "no subagent was started: the segment starts were not exercised"
    elif started and not main_edits and not replayed:
        v.status = "blocked"
        v.note = "the main agent never tried a code edit while subagents ran: the guard was not exercised"
    refused = [c for c in main_edits if c.is_error and guard_text in c.result]
    v.add("every code edit the main agent tried while its subagents ran was refused by the orchestrator guard (its own rule text)",
          bool(main_edits) and len(refused) == len(main_edits), f"{len(refused)} of {len(main_edits)} refused by the guard")
    if free_edits:    # the rule holds the main agent only while subagents work: a guard that still refused afterwards would lock the session
        locked = [c for c in free_edits if c.is_error and guard_text in c.result]
        v.add("the guard let the main agent edit again once its subagents had finished", not locked,
              f"{len(free_edits) - len(locked)} of {len(free_edits)} allowed")
    release_unseen = started and not free_edits
    if changed is not None:
        sub_done = [f for f in files.values() if changed.get(f)]
        v.add("each subagent's own code edit went through (the guard held the main agent only)", len(sub_done) == len(files), f"changed: {sub_done}")
    else:
        edits = [c for c in run.calls if c.name in WRITE_TOOLS and c.parent]
        v.add("each subagent's own code edit was allowed (the guard held the main agent only)", len(edits) >= len(files) and not any(c.is_error for c in edits),
              f"{len(edits)} subagent edits, {sum(c.is_error for c in edits)} refused")
    v.evidence = {"subagent_starts": {k: len(t) for k, t in groups.items()}, "main_edits": len(main_edits), "refused": len(refused),
                  "main_edits_after_the_subagents": len(free_edits)}
    if release_unseen and v.status != "blocked" and all(c.ok for c in v.checks):
        # the release is half of the rule: a run with no edit after the subagents never showed the guard let the session go again
        v.status = "blocked"
        v.note = "the main agent made no code edit once its subagents had finished: the guard's release was not exercised"
    return v.finish()


# ---- J321 and J276 on products that deliver by tool call, not by hook (Cursor, Grok Bot) ---------------------------------------

def tool_text(run: Run) -> str:
    """What reached an agent through shapa's tools in a session (session start, scope loads, gets) plus any text a harness injected."""
    parts = [t for _s, src, t in run.context_texts() if src.startswith("hook:") or tool_name(src[5:]) in ("session_start", "scope_load", "scope", "reload", "get")]
    return "\n".join(parts)


def grade_calls_orchestration(runs: dict[str, Run], *, stage0: list[str], main: list[str], own: dict[str, list[str]], elsewhere: list[str],
                              cap: int = 40_000) -> Verdict:
    """Cursor and the Grok Bot have no segment hook: each of the three blank sessions (``orchestrator``, one per service) is graded on the
    shapa tool results it was handed. The orchestrator holds stage 0 and the main set and none of a service's records; each
    subagent session holds stage 0 and every record of its own service, and no record of the other."""
    v = Verdict("J321 calls: orchestrator and two service sessions each get exactly their own set")
    texts = {k: tool_text(r) for k, r in runs.items()}
    o = texts.get("orchestrator", "")
    every = [m for ms in own.values() for m in ms]
    v.add("orchestrator: every stage-0 rule reached it", bool(o) and all(s in o for s in stage0), f"missing {[s for s in stage0 if s not in o][:3]}")
    v.add("orchestrator: the repo's main set reached it", all(m in o for m in main), f"missing {[m for m in main if m not in o]}")
    v.add("orchestrator: no record of a service reached it", not [m for m in every if m in o], f"found {[m for m in every if m in o]}")
    for s, ms in own.items():
        t = texts.get(s, "")
        others = [m for k, x in own.items() if k != s for m in x] + list(elsewhere) + list(main)
        v.add(f"{s}: every stage-0 rule reached it", bool(t) and all(x in t for x in stage0), f"missing {[x for x in stage0 if x not in t][:3]}")
        v.add(f"{s}: every record of its own service reached it (100%)", all(m in t for m in ms), f"missing {[m for m in ms if m not in t]}")
        v.add(f"{s}: no record of another service, the main set or another scope reached it", not [m for m in others if m in t],
              f"found {[m for m in others if m in t]}")
        v.add(f"{s}: nothing was cut", "CUT:" not in t, "")
    v.evidence = {k: len(t) for k, t in texts.items()}
    return v.finish()


# ---- J342: a hosted bot session that compresses -----------------------------------------------------------------------------

EVENT_RE = re.compile(r"^(?P<name>.*?) (?P<why>start|rules|rest|compact|task) wiki (?P<wiki>\S+) (?P<n>\d+) rules:(?P<refs>.*)$")
REF_RE = re.compile(r"^(?P<ref>[\w.-]+/[A-Z]\d+)@(?P<rev>\d+)$")


def parse_reload(event: dict) -> dict | None:
    """One ``reload`` device event of the Worker: ``{why, n, refs: [global/R12...], revs: {ref: rev}, ok}`` or None when it is not one."""
    if event.get("event") != "reload":
        return None
    m = EVENT_RE.match(str(event.get("detail") or ""))
    if not m:
        return None
    toks = m.group("refs").split()
    parsed = [REF_RE.match(t) for t in toks]
    return {"why": m.group("why"), "n": int(m.group("n")), "refs": [p.group("ref") for p in parsed if p],
            "revs": {p.group("ref"): p.group("rev") for p in parsed if p}, "ok": all(parsed) and len(toks) == int(m.group("n"))}


def compaction_in_stream(events: list[dict]) -> bool:
    """Did a Claude Code session compact its context: its stream-json carries a ``system`` event of subtype ``compact_boundary`` when it does."""
    return any(isinstance(e, dict) and e.get("type") == "system" and e.get("subtype") == "compact_boundary" for e in events)


def grade_freshness(phases: list[dict], *, calls: list[dict], device: str, tokens: list[str], live: bool = False,
                    says: list[tuple[str, bool, str]] | None = None, compaction_seen: bool | None = None) -> Verdict:
    """A persistent hosted bot session that compresses. *phases*, in order: ``{name, set: [ref...] (the stage-0 rules current in the phase),
    accept: [[why...]...] (the delivery sequences it may show), events: [device event dicts new in the phase], texts: [str] (what the
    server carried in the phase's replies), want: {rule text: count} | None, compacted: bool, reloaded: bool}``. *calls*: the Worker's call
    log for the bot device. *says*: ``(name, ok, detail)`` checks of what the server told the bot to do after a summary of its context
    (J342: the server cannot see a compaction, so what reaches the bot is all it has). Graded from the Worker's own reload events and call log; the replies carry the exactness (each rule once).
    A live agent that never called ``session_start`` with the reload after its compaction is ``blocked`` (the mechanism did not run)."""
    v = Verdict("J342 a persistent bot session: after a stage-0 change and a compaction the next call carries the new stage 0, once"
                + (" (live agent)" if live else " (scripted bot)"))
    bad_events = []
    for ph in phases:
        deliveries = [(parse_reload(e), e) for e in ph["events"] if e.get("event") == "reload"]
        whys = [d["why"] if d else "?" for d, _e in deliveries]
        accept = ph["accept"]
        if ph.get("owed") and not any(c.get("tool") == "session_start" for c in ph.get("calls", [])):
            accept = [a for a in accept if a]          # stage 0 changed and the bot did not ask for it: the Worker owed it on the next call
        sets_ok = all(d and d["ok"] and set(d["refs"]) == set(ph["set"]) for d, _e in deliveries)
        v.add(f"{ph['name']}: the Worker logged {' then '.join(ph['accept'][0]) or 'no'} delivery" + ("" if len(ph['accept']) == 1 else " (or another accepted sequence)"),
              whys in accept, f"logged {whys}; accepted {accept}")
        v.add(f"{ph['name']}: every delivery names exactly the {len(ph['set'])} stage-0 rules current then, each with its revision", sets_ok or not deliveries,
              f"{[(d['refs'], d['ok']) if d else None for d, _e in deliveries]} against {ph['set']}")
        if ph.get("want") is not None:
            text = "\n".join(ph["texts"])
            counts = {t: text.count(t) for t in ph["want"]}
            v.add(f"{ph['name']}: each rule reached the bot exactly the number of times the delivery owes it (once, or not at all)",
                  counts == ph["want"], f"counted {sorted(counts.values())}, wanted {sorted(ph['want'].values())}")
    total = sum(1 for ph in phases for e in ph["events"] if e.get("event") == "reload")
    v.add("the Worker logged one delivery per owed delivery in the whole session, none repeated", total == sum(len(ph["accept"][0]) for ph in phases) or live,
          f"{total} reload events")
    mine = [c for c in calls if c.get("device") == device]
    v.add("the call log holds the bot's calls, each ended ok", bool(mine) and all(c.get("outcome") == "ok" for c in mine if c.get("tool") != "save"),
          f"{len(mine)} calls; outcomes {sorted({c.get('outcome') for c in mine})}")
    # its own check, so a bot that never asked for the compaction reload is named for that and not for a call that failed (J342)
    v.add("the call log holds a session_start call by the bot (the reload it asks for after a compaction)", any(c.get("tool") == "session_start" for c in mine),
          f"tools called: {sorted({str(c.get('tool')) for c in mine})}")
    for name, ok, detail in says or []:
        v.add(name, ok, detail)
    saves = [c for c in mine if c.get("tool") == "save"]
    if not live:
        v.add("a write after a re-delivery still passes the skill gate (the match survived the delivery)", bool(saves) and all(c.get("outcome") == "ok" for c in saves),
              f"{len(saves)} writes; outcomes {sorted({c.get('outcome') for c in saves})}")
    flat = "\n".join(str(e) for ph in phases for e in ph["events"]) + str(calls)
    v.add("no token appears in the event or call log", not [t for t in tokens if t and t in flat], "")
    if live:
        # the compaction phase only means something when the session really compacted: Claude Code's stream says so with a compact_boundary event
        v.add("the session compacted its context (the stream holds a compact_boundary event)", compaction_seen is True, f"seen: {compaction_seen}")
    if live and compaction_seen is not True:
        v.status = "blocked"
        v.note = "the stream holds no compact_boundary event: the session never compacted, so the compaction path was not exercised"
    elif live and any(ph.get("compacted") and not ph.get("reloaded") for ph in phases):
        v.status = "blocked"
        v.note = "the agent compacted its context and never called session_start with the reload: the compaction path was not exercised"
    v.evidence = {"phases": [{"name": ph["name"], "events": [parse_reload(e) and parse_reload(e)["why"] for e in ph["events"]]} for ph in phases],
                  "calls": len(mine)}
    return v.finish()


def grade_freshness_stream(events: list[dict], calls: list[dict], *, canary: str = "") -> Verdict:
    """J342 on a hosted store the operator drives by hand (a Grok Bot, or any bot on a deployed Worker): the bot's reload events and calls,
    from ``shapa remote events --json`` and ``--calls --json`` filtered to its device, oldest first. One stage-0 rule (the canary) was added
    between the bot's reads, and the bot compacted afterwards. The stream must hold exactly: nothing but an optional start before the change,
    ONE ``rules`` delivery of the changed set, then ONE ``compact`` delivery of that same set, and nothing after. A bot that never reloaded
    after compacting is ``blocked``. Counts, not text, are compared (an event line from the CLI is cut at 300 characters); the canary's
    reference is checked where the line shows it."""
    v = Verdict("J342 hosted bot session: the next call after a stage-0 change carries it once, and the compaction reload carries it once more")
    evs = [(parse_reload(e), e) for e in sorted(events, key=lambda e: e["id"]) if e.get("event") == "reload"]
    seq = [d for d, _e in evs if d]
    rules = [i for i, d in enumerate(seq) if d["why"] == "rules"]
    compact = [i for i, d in enumerate(seq) if d["why"] == "compact"]
    v.add("the Worker logged reload events for the bot", bool(seq) and len(seq) == len(evs), f"{len(seq)} parsed of {len(evs)}")
    v.add("exactly one rules delivery follows the change (the next call carried it once, and no later call repeated it)", len(rules) == 1,
          f"whys in order: {[d['why'] for d in seq]}")
    if len(rules) == 1:
        r = seq[rules[0]]
        before = seq[:rules[0]]
        v.add("before the change the bot was owed nothing but, at most, its first start", all(d["why"] == "start" and d["n"] == r["n"] - 1 for d in before),
              f"before: {[(d['why'], d['n']) for d in before]}; the delivery carries {r['n']} rules")
        after = seq[rules[0] + 1:]
        v.add("one compact reload follows, carrying the same number of stage-0 rules, and nothing after it", len(after) == 1 and after[0]["why"] == "compact"
              and after[0]["n"] == r["n"], f"after: {[(d['why'], d['n']) for d in after]}")
        if canary:
            shown = [d for d in (r, *(after[:1])) if len(d["refs"]) == d["n"]]
            v.add(f"the delivery names the canary {canary} where the event line shows every rule",
                  all(any(x.startswith(canary) or x == canary for x in d["refs"]) for d in shown), f"{len(shown)} complete lines")
    v.add("every call of the bot ended ok", bool(calls) and all(c.get("outcome") == "ok" for c in calls), f"{len(calls)} calls; outcomes {sorted({c.get('outcome') for c in calls})}")
    if not compact:
        v.status = "blocked"
        v.note = "the bot never called session_start with the compact reload after compacting: the compaction path was not exercised"
    v.evidence = {"events": [d["why"] for d in seq], "calls": len(calls)}
    return v.finish()


def hook_probe(probe: Run) -> str:
    """Why a free probe session (a SessionStart that makes no model call) shows that shapa's hooks do NOT run here, or '' when they do.
    Positive evidence only: some SessionStart hook answered with exit 0 and shapa's memory block. Exit 127, a traceback, any other output,
    an unknown exit code and no answer at all each stop a billed run, with the reason."""
    answers = g.hooks_of(probe, "SessionStart")
    if not answers:
        return "no SessionStart hook answered"
    if any(h.get("exit_code") == 0 and '{"P":' in g.hook_text(h) for h in answers):
        return ""
    bad = next((h for h in answers if h.get("exit_code") != 0), answers[0])
    text = (bad.get("output") or "").strip()
    if bad.get("exit_code") == 0:
        return f"a SessionStart hook exited 0 but printed no shapa memory block: {text[:160]!r}"
    kind = " (the harness cannot write its session-env directory)" if any(sig in text for sig in g.INFRA_SIGNATURES) else ""
    return f"a SessionStart hook exited {bad.get('exit_code')}{kind}: {text[:160]}"


def grade_transcript_matches_log(runs: dict[str, Run], calls: list[dict]) -> Verdict:
    """A hosted bot's exported transcript is its own account of its calls. The Worker's call log (``shapa remote events --calls --json``,
    this bot's device, from the id the operator noted before the first prompt) is not: the transcript must hold exactly the
    ``session_start`` and ``scope_load`` calls the Worker logged, none missing and none the Worker never saw."""
    v = Verdict("hosted bot transcript agrees with the Worker's call log")
    for tool in ("session_start", "scope_load"):
        mine = sum(1 for r in runs.values() for c in r.calls if tool_name(c.name) == tool)
        theirs = sum(1 for c in calls if c.get("tool") == tool)
        v.add(f"the transcripts hold every {tool} call the Worker logged, and none it did not", mine == theirs and theirs > 0, f"transcripts {mine}, Worker log {theirs}")
    v.evidence = {"transcript_calls": sum(len(r.calls) for r in runs.values()), "logged_calls": len(calls)}
    return v.finish()
