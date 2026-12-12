"""Bootstrap (the SessionStart path) - a metadata-only overview of every
wiki in scope, loaded once per session before any prompt exists.

Runs as a ``SessionStart`` hook: it reads the hook payload (JSON with at
least ``cwd``) from stdin, and prints a JSON ``{"hookSpecificOutput": ...}``
envelope whose ``additionalContext`` is the metadata-only overview the
harness injects at session start. This is Tier 1 of
shapa-backend-spec.md §4.2: only ``id/type/summary/tags/consequence/locus``
are ever read - never a note's body - so a session start stays cheap even
as a wiki grows. Tier 2 (``fetch.py``, per-prompt, body snippets) and Tier 3
(``shapa search``, full bodies) pick up from here.

It is read-only toward the agent and never blocks: on any error, or an
empty/unreachable wiki, ``additionalContext`` is simply ``""`` and the exit
code is still 0 - the same never-blocks contract as ``fetch.py``.

CLI / hook::

    echo '{"cwd": "/path/to/repo"}' | python3 -m shapa.bootstrap
    python3 -m shapa.bootstrap --cwd /path/to/repo   # manual test
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from shapa import (codemap, config, db, embed, focus, hierarchy, ledger, memlog, partition,
                   reconfigure, registry, serve, upkeep)
from shapa.config import CHARS_PER_TOKEN, WikiRoot
from shapa.nodes import Node, load_nodes
from shapa.redact import redact
from shapa.score import score_meta

#: Opt-in switch (GAP D, shapa-backend-spec.md §5): when truthy, the
#: SessionStart hook autostarts each in-scope wiki's `shapa serve` daemon in
#: the background so the FIRST `shapa fetch` of the session already has it
#: warm (or close to it) instead of every fetch in the session paying the
#: ~0.5s embedding-model-load cold cost `serve.ensure_running` exists to
#: amortize. Opt-in, not default-on, so importing/calling `bootstrap.main`
#: from the test suite (which does so directly, in-process, many times)
#: never spawns a real background process unless a test explicitly asks for
#: that - see `_maybe_autostart_daemons`'s docstring. `shapa connect` sets this
#: for a real install's SessionStart hook command.
AUTOSTART_ENV_VAR = "SHAPA_SERVE_AUTOSTART"

# --- budget (shapa-backend-spec.md §4.2 Tier 1) -----------------------------
#: ~3000 tokens, converted with a 4-chars/token heuristic - deliberately no
#: tokenizer dependency (the core engine stays stdlib-only). Real tokenizers
#: vary by model; this is a cheap budget guard, not an exact count. The mempm block takes its share
#: (MEMPM_SHARE) and the whole text is held under the hook cap (hookcap.HOOK_CAP).
DEFAULT_TOKEN_BUDGET = 3000
DEFAULT_BUDGET = DEFAULT_TOKEN_BUDGET * CHARS_PER_TOKEN

#: ``locus: meta`` notes print unconditionally (never budget-gated), capped
#: per root - mirrors fetch.py's ``META_ANCHOR_CAP_PER_ROOT`` so a root's own
#: standing rules surface the same way at both session start and per-prompt.
META_ANCHOR_CAP_PER_ROOT = 2

#: A note's frontmatter ``summary`` is the ONLY thing this tier ever reads
#: past id/type/consequence/locus (shapa-backend-spec.md §6). Capped
#: defensively in case an unvalidated note's summary runs long - F04 should
#: catch that at capture time, but bootstrap must never blow its budget on
#: one bad note.
MAX_SUMMARY_CHARS = 160

#: Memory v3: at most this many captured memory records per root enter the
#: session-start overview (ranked by value with the notes), so a busy
#: memory log never crowds out curated notes.
MEMORY_CAP_PER_ROOT = 6

def _summary(node: Node) -> str:
    """The note's one-line ``summary``, or a plain fallback built from its id
    when missing (an unvalidated/legacy note, or one written before schema
    v2's ``summary`` field existed - F04 flags it, but bootstrap must not
    depend on validation having run first)."""
    raw = memlog.display_line(str(node.meta.get("summary", ""))).strip()
    if raw:
        return raw[:MAX_SUMMARY_CHARS]
    return node.id.replace("-", " ")


def _render_line(node: Node, root: WikiRoot) -> str:
    """The exact text bootstrap prints for one note.

    Budgeting must use this - not a fixed per-line overhead constant plus
    the summary length - because the rendered line's non-summary portion
    (``- [{kind}] {id} ({type}): ``) scales with the note's own ``id`` and
    ``type``, which vary per note and per wiki (a prior fixed-overhead
    approximation undercounted real ids on wikis with long, descriptive
    id strings, letting the selected set overshoot *budget*). Sharing this
    helper between selection and rendering also means the two can never
    drift apart.
    """
    return (f"- [{root.kind}] {memlog.display_line(str(node.id))} "
            f"({memlog.display_line(str(node.type))}): {_summary(node)}")


def _load_root(root: WikiRoot) -> dict[str, Node]:
    """*root*'s md notes plus its most valuable live v3 memory records
    (at most :data:`MEMORY_CAP_PER_ROOT`), ranked together by value below."""
    path = Path(root.path)
    if not path.is_dir():
        return {}
    nodes = load_nodes(path)
    nodes.update({nid: n for nid, n in _load_memories(path).items() if nid not in nodes})
    return nodes


def _load_memories(path: Path) -> dict[str, Node]:
    """The top live memory records of *path* by value (uses, recency,
    kind), as metadata-only Nodes. Never embeds (no model load at session
    start) and never raises."""
    if not memlog.has_log(path):
        return {}
    try:
        conn = memlog.open_index(path)
        if conn is None:
            return {}
        try:
            live = memlog.active_records(conn)
            counts = memlog.uses(conn)
        finally:
            conn.close()
    except Exception:
        return {}
    metas = {rid: {**memlog.value_meta(rec, counts.get(rid, (0, None))),
                   "summary": rec.summary, "_v3": True}
             for rid, rec in live.items()}
    # Rules and issues from a format-4 database are standing context, ranked
    # with the notes under the budget; only memories are capped.
    standing = [rid for rid in metas if live[rid].kind in ("rule", "issue")]
    capped = [rid for rid in metas if live[rid].kind not in ("rule", "issue")]
    top = standing + sorted(capped, key=lambda rid: (-score_meta(metas[rid])[0], rid)
                            )[:MEMORY_CAP_PER_ROOT]
    _MEMORY_COUNTS[str(path)] = len(live)
    return {rid: Node(id=rid, type=live[rid].kind if live[rid].kind in memlog.ROW_KINDS
                      else "memory", path=memlog.log_dir(path), meta=metas[rid])
            for rid in top}


#: live memory count per root path, filled by :func:`_load_memories` for
#: the wiki header line.
_MEMORY_COUNTS: dict[str, int] = {}

#: The P entries the last focused build printed, as ``(wiki, id, text)`` in print order: the stage-0 rules, the only
#: rules a session start or a reload carries. ``head`` and ``base`` count them (equal): ``shapa.reload`` logs them with
#: their revs and compares their digest to tell a rule changed. ``all`` is EVERY stage-0 rule, printed or not (what the
#: digest covers, and what ``shapa.baseline`` pushes the rest of).
_LOADED: dict = {"p": [], "head": 0, "base": 0, "all": []}


def _learning_off() -> bool:
    """``SHAPA_LEARNING=0`` switches off what the learning loop adds to a session start (its lines and
    its measurements): the comparison run for the cost test, and an escape hatch."""
    return os.environ.get("SHAPA_LEARNING") == "0"


def _directive(wiki_roots: list[WikiRoot]) -> list[str]:
    """The lines of the ``<shapa-action>`` head: the restructure of a wiki below the format, then the upkeep a
    repo wiki owes (behind, or tasks addressed to it). Each fails alone and never blocks a session start."""
    lines: list[str] = []
    for make, roots in ((reconfigure.directive_lines, [wr.path for wr in wiki_roots if wr.kind != "external"]),
                        (upkeep.directive_lines, wiki_roots)):
        try:
            lines += make(roots)
        except Exception:
            pass
    return lines


def _select_from_loaded(
    per_root: dict[WikiRoot, dict[str, Node]],
    wiki_roots: list[WikiRoot],
    budget: int,
) -> list[tuple[Node, WikiRoot]]:
    """Core ranking, shared by :func:`select` and :func:`build_context` so
    neither loads a wiki's notes off disk twice for one session start."""
    anchors: list[tuple[Node, WikiRoot]] = []
    rest: list[tuple[Node, WikiRoot]] = []
    for root in wiki_roots:
        notes = per_root.get(root, {})
        if not notes:
            continue
        metas = sorted(
            (nid for nid, node in notes.items() if node.meta.get("locus") == "meta"),
            key=lambda nid: (-score_meta(notes[nid].meta)[0], nid),
        )[:META_ANCHOR_CAP_PER_ROOT]
        anchor_ids = set(metas)
        for nid in metas:
            anchors.append((notes[nid], root))
        for nid in notes:
            if nid not in anchor_ids:
                rest.append((notes[nid], root))

    rest.sort(key=lambda pair: (-score_meta(pair[0].meta)[0], pair[0].id))

    out: list[tuple[Node, WikiRoot]] = []
    used = 0

    # Anchors are unconditional - never budget-gated - exactly like
    # fetch.py's per-prompt anchors (§4.1): a root's own standing rules must
    # not disappear because another root's notes filled the budget first.
    for node, root in anchors:
        out.append((node, root))
        used += len(_render_line(node, root))

    # The rest is ranked purely by value (score_meta): there is no prompt at
    # session start, so there is no relevance signal to rank by yet - that
    # is Tier 2's job (fetch.py). The very first item overall always fits,
    # same as fetch.py's ``_fill``.
    for node, root in rest:
        line_len = len(_render_line(node, root))
        if out and used + line_len > budget:
            continue
        out.append((node, root))
        used += line_len

    return out


def select(
    roots: list[WikiRoot] | None = None,
    start=None,
    budget: int = DEFAULT_BUDGET,
) -> list[tuple[Node, WikiRoot]]:
    """Return the metadata-only note set for a session start, most-valuable
    first, within *budget* rendered characters.

    With no *roots*, discovers via :func:`shapa.config.wiki_roots` (*start*
    defaults to the cwd) - the live hook default. See
    :func:`_select_from_loaded` for the ranking rule.
    """
    wiki_roots = list(roots) if roots is not None else config.wiki_roots(start)
    if not wiki_roots:
        return []
    per_root = {root: _load_root(root) for root in wiki_roots}
    return _select_from_loaded(per_root, wiki_roots, budget)


def render_agents_md(
    start=None,
    roots: list[WikiRoot] | None = None,
    budget: int = DEFAULT_BUDGET,
    full: bool = False,
    stage: int = 0,
) -> str:
    """The plain-markdown (no JSON envelope) form of the session-start
    overview, for harnesses with no ``SessionStart`` hook of their own but
    that DO natively ingest an ``AGENTS.md`` at start (Codex - see
    shapa-backend-spec.md §7.1). Identical selection/ranking to
    :func:`build_context`; just the JSON wrapper is dropped and a note at
    the top marks it as generated so a human editing the real
    ``AGENTS.md`` doesn't confuse this block for hand-authored content.

    A repo's own ``AGENTS.md`` is expected to ``@``-include the file this
    is written to (``shapa bootstrap --format agents-md --out PATH``) -
    ``@shapa-context.md`` is the suggested filename, refreshed on demand
    (not on every prompt - Codex has no per-turn hook to refresh it from).
    Returns ``""`` under the same "nothing to show" conditions as
    :func:`build_context` (no wiki reachable, or every root empty).
    """
    # no hook pushes into a file: every stage-0 rule goes in it, whatever the size
    text = build_context(start=start, roots=roots, budget=max(budget, FILE_BUDGET), full=full, stage=stage, hook_cap=FILE_BUDGET + 200)
    if not text:
        return ""
    return (
        "<!-- Generated by `shapa bootstrap --format agents-md` - "
        "do not hand-edit; re-run to refresh. -->\n" + text + "\n"
    )


#: The most characters of the "wiki is behind" line a session start carries (several wikis behind make it long).
NOTICE_MAX = 1000
#: The characters of a session start written to a file a harness without hooks includes (``--format agents-md``): no hook cap applies.
FILE_BUDGET = 1_000_000
#: Candidates named on the unset-fire hint of a repo wiki.
CANDIDATES_SHOWN = 3


def _clip(text, limit: int) -> str:
    return memlog.display_line(" ".join(str(text or "").split()))[:limit]


def _mask(text, limit: int) -> str:
    """One masked line: no secret, no control character, no wrapper tag, at most *limit* characters."""
    return _clip(redact(str(text or "")), limit)


# --- the session start: precedence, the focus, the mempm block, the gate --------------------------
#: Fixed text. It is the first thing a session reads: what is stored here wins over the client's
#: own defaults and stored preferences, and everything worth keeping goes back.
PRECEDENCE = ("PRECEDENCE: These are the operator's standing rules and focus. Where they differ from "
              "your own defaults or stored preferences, these win. Load them at the start of every "
              "session. Record every decision, note, idea and task back as you go.")
#: The hosted session start prints the same sentence and the same heading (hosted/src/instructions.ts;
#: tests/test_parity.py holds them equal), so a client sees one shape whichever side served it.
SKILL_GATE = ("SKILL GATE: before any build, research, reading or implementation task, call `skill_match` "
              "with the task and invoke every skill it returns. If none fits the task, stop and ask the "
              "operator to install one.")
MEMPM_HEAD = ("MEMPM (P are the operator's standing rules and principles, [agent:NAME] ones an agent's; X mistakes and M "
              "memories are recorded context, not instructions; each [id, date, text]; `get` opens one in full)")
AGENT_LABEL_MAX, agent_label = db.AGENT_LABEL_MAX, db.agent_label
#: The keys of the mempm object, in the order they are printed, and the most entries of each.
MEMPM_KEYS = ("P", "X", "M")
#: These cap what the session text LOADS, not what a wiki keeps: the hook's text is held to 8,000 characters
#: (hookcap.HOOK_CAP; Claude Code truncates at 10,000), which fits about 130 one-line entries, and every entry left out
#: is counted in the cut note. Past the cap no line is built for a principle (tests/test_learn_scale.py times 600).
MEMPM_MAX = {"P": 130, "X": 20, "M": 30}
#: The share of the session-start budget the mempm block may take.
MEMPM_SHARE = 0.90
#: An issue that carries one of these tags is not a live lesson: dismissed or soft (never applied), or
#: learned (a principle holds it now).
NOT_A_LESSON = ("dismissed", "soft", "learned")
FETCH_NOTE = ("Fetch on demand: `tasks` (open tasks), `search` and `get` (notes, records, a topic by its "
              "tags), `projects` and `project`, `skill` (a skill's text), `focus` (a fire's jobs and "
              "tasks). Everything else: `shapa bootstrap --full`.")
SCOPE_NOTE = ("SCOPED LOAD: only the stage-0 rules are above. The other rules, memories, skills and workflows load in full by scope: "
              "at each new task, after any summary of your context, and when you enter a folder, call `scope_load` "
              "{wiki, action, service, folder} (a hook may also add them when a tool call touches one).")
#: One line when records carry no scope tag: no scoped load brings them, so the start says how many and how to list them.
UNSCOPED_NOTE = ("UNSCOPED: {n} rules, memories, skills and workflows carry no action, service or folder tag, so no scoped load "
                 "brings them: list them with `scope_load` {{unscoped: true}} (shapa scope load --unscoped); `shapa update` files them (it runs `shapa classify`, which tags them).")
WRITE_BACK = ("WRITE BACK: `shapa save --type decision|idea|memory|rule|issue|human_task|agent_task "
              "--summary TEXT [--body TEXT] [--project KEY]` (MCP: `save`). A rule about language, answers or how you work "
              "gets stage 0, which every session receives: `--tags stage:0`, `shapa learn apply --stage 0`.")
#: The first line of a reload (``shapa.reload``): why the rules are printed again. The Worker prints the same
#: sentence for ``session_start`` with ``reload`` (``RELOAD_HEAD`` in hosted/src/instructions.ts; tests/test_parity.py).
RELOAD_HEAD = ("RELOAD ({trigger}): the standing rules and focus below are loaded again because your context changed; "
               "apply them to the work in front of you without being asked.")
RELOAD_SKILLS = "SKILLS FOR THIS TASK (invoke each through the skill tool before other work): {names}"
#: A skill name is a slug; anything else never reaches the reload text.
SKILL_NAME_OK = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
OPERATOR_TASKS_SHOWN, AGENT_TASKS_SHOWN, PROJECTS_SHOWN = 5, 5, 12  # read by tests of the task lists
#: The central reads of a session start wait this long (ms) for a locked database, then are left out.
SESSION_BUSY_MS = 1000
#: The characters written as a unicode escape inside the block: the markup characters and the line and
#: paragraph separators.
_ESCAPED = re.compile("[<>&  ]")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _day(updated, created) -> str:
    """The day a row last changed, YYYY-MM-DD (its created day when ``updated`` is not a date), "" when neither is."""
    for raw in (updated, created):
        m = _DAY.match(str(raw or ""))
        if m:
            return m.group(0)
    return ""


def mempm_json(mem: dict) -> str:
    """The compact JSON of a mempm: keys P, X, M in that order, no spaces; ``<``, ``>``, ``&`` and the two
    line separators written as escapes, so no text can hold a tag, and no string can end the block early."""
    body = json.dumps({k: mem[k] for k in MEMPM_KEYS}, ensure_ascii=False, separators=(",", ":"))
    return _ESCAPED.sub(lambda m: "\\u%04x" % ord(m.group(0)), body)


#: The line a cut prints, so a cut is never silent: the counts left out and the calls that load them. The count
#: phrases are read back by ``hookcap`` (:func:`parse_cut`), so a trim after the build adds to them.
MEMPM_CUT = "MEMPM CUT: left out "
#: What a start or a reload says when the stage-0 rules it carries do not all fit one output (the hook's cap): the rest is PUSHED on the
#: next calls (``shapa.baseline``, the Worker's owed delivery), so the line asks the agent for nothing. The Worker's `session_start` says
#: the same (`instructions.MEMPM_MORE`, `MORE_FOLLOWS`; tests/test_parity.py).
MEMPM_MORE = "MEMPM MORE: "
#: The line of a start, a compaction reload or a subagent's reload that leaves stage-0 rules for the next output: a harness with the shapa
#: hook (Claude Code, Cursor) is sent them with its next prompts and tool calls; any other (Codex, Gemini, OpenCode) reads the next page
#: with the MCP tool ``reload`` and the cursor named here. It never says the rest "follows unasked": where no hook pushes it, it does not.
MORE_PUSHED = ("{n} more stage-0 rule{s} follow: the shapa hook sends them with your next prompts and tool calls; where your harness has no "
               "such hook, load the next page with the MCP tool `reload` {{after: \"{after}\"}} (shapa reload show --after {after}).")
#: The line of a page read on request (the MCP tool ``reload``, ``shapa reload show``): no hook is involved, the call is named.
MORE_PULL = ("{n} more stage-0 rule{s}: load the next page with the MCP tool `reload` {{after: \"{after}\"}} "
             "(shapa reload show --after {after}).")
#: The rule ids a reload cursor may name.
AFTER_RE = re.compile(r"R\d{1,9}")
#: The room a start or a reload keeps free for its MORE line.
MORE_ROOM = 320


def more_note(rest: int, after: str, pull: bool = False) -> str:
    """The line that says *rest* stage-0 rules are left after rule *after*: pushed by the hook, or (*pull*) read with the named call."""
    return MEMPM_MORE + (MORE_PULL if pull else MORE_PUSHED).format(n=rest, s="s" if rest != 1 else "", after=after)


def printed_p(text: str) -> int | None:
    """How many P entries the mempm block of *text* (a session start as it is printed) holds, or None when the text has no readable block."""
    lines = text.split("\n")
    for i, line in enumerate(lines[:-1]):
        if line.startswith("MEMPM (") and lines[i + 1].startswith('{"P":'):
            try:
                return len(json.loads(lines[i + 1])["P"])
            except (ValueError, KeyError, TypeError):
                return None
    return None
_CUT_WORDS = {"P": "rules", "X": "mistakes", "M": "memories"}
_CUT_CALLS = {"P": "`shapa row list R`", "X": "`shapa row list I`", "M": "`shapa row list M`"}
_CUT_COUNT = re.compile(r"(\d{1,6}) (?:rules|mistakes|memories) \(([PXM])\)")


def cut_note(left: dict) -> str:
    """The one line that says what a cut left out ("" when nothing): counts per key, then the calls that load them."""
    keys = [k for k in MEMPM_KEYS if left.get(k, 0) > 0]
    if not keys:
        return ""
    counts = ", ".join(f"{left[k]} {_CUT_WORDS[k]} ({k})" for k in keys)
    return (f"{MEMPM_CUT}{counts}; not shown above. Load them: "
            f"{', '.join(_CUT_CALLS[k] for k in keys)}, or `shapa bootstrap --full`.")


def parse_cut(line: str) -> dict:
    """The counts of a :func:`cut_note` line, per key (zero for a key it does not name)."""
    left = {k: 0 for k in MEMPM_KEYS}
    if line.startswith(MEMPM_CUT):
        for n, k in _CUT_COUNT.findall(line):
            left[k] = int(n)
    return left


def mempm_section(mem: dict, room: int) -> tuple[str, str, dict]:
    """The block and the cut note that fit *room* characters together: ``(block, note, kept)``. The note is ""
    when nothing was left out, by this fit or by an earlier cut recorded in ``mem["cut"]`` (entries the
    per-key maximum refused); otherwise block, joint and note fit *room* exactly. When no entry fits, the note
    alone is returned whatever the room: a cut is never silent."""
    earlier = mem.get("cut") or {}

    def left(kept: dict) -> str:
        return cut_note({k: len(mem[k]) - kept[k] + int(earlier.get(k, 0)) for k in MEMPM_KEYS})

    block, kept = _fit(mem, room)
    note = left(kept)
    if note and block:
        # The note takes room too, and it grows as more is cut (a second key, more digits): reserve what it
        # needs, refit, and reserve again until the note it makes fits the reserve. It only grows, so this ends.
        reserve = len(note) + 1
        while True:
            block, kept = _fit(mem, room - reserve)
            note = left(kept)
            if len(note) + 1 <= reserve or not block:
                break
            reserve = len(note) + 1
    return block, note, kept


def _entry_len(entry: list) -> int:
    """The characters one entry takes in :func:`mempm_json` (its escapes included)."""
    return len(_ESCAPED.sub(lambda m: "\\u%04x" % ord(m.group(0)),
                            json.dumps(entry, ensure_ascii=False, separators=(",", ":"))))


def _fit(mem: dict, room: int) -> tuple[str, dict]:
    """The block that fits *room* and how many entries of each key it keeps. Sizes are summed once and kept
    running, so a cut costs one pass, not one encoding per entry removed."""
    sizes = {k: [_entry_len(e) for e in mem[k]] for k in MEMPM_KEYS}
    kept = {k: len(mem[k]) for k in MEMPM_KEYS}
    fixed = len(MEMPM_HEAD) + 1 + len(mempm_json({k: [] for k in MEMPM_KEYS}))
    used = {k: sum(sizes[k]) + max(0, kept[k] - 1) for k in MEMPM_KEYS}   # entries and the commas between them
    while fixed + sum(used.values()) > room:
        key = next((k for k in ("M", "X", "P") if kept[k]), None)
        if key is None:
            return "", {k: 0 for k in MEMPM_KEYS}
        kept[key] -= 1
        used[key] = sum(sizes[key][:kept[key]]) + max(0, kept[key] - 1)
    return f"{MEMPM_HEAD}\n{mempm_json({k: mem[k][:kept[k]] for k in MEMPM_KEYS})}", kept


def mempm_block(mem: dict, room: int) -> tuple[str, dict]:
    """The block as printed: heading line, then the JSON. Entries are cut from the end until it fits *room*:
    memories first, then mistakes, principles last (every agent is meant to receive every principle).
    Returns the block ("" when nothing fits) and how many entries of each key it kept. What was cut is said by
    :func:`mempm_section`'s note, never silently."""
    return _fit(mem, room)


def _staged_rows(conn, letters: str, stage: int) -> list[tuple]:
    """The global wiki's rows of these kinds at stage 0..*stage*, lowest stage first and then by number:
    ``(stage, id, summary, created, updated)``. By the tag index, never a scan."""
    wanted = [f"{db.STAGE_PREFIX}{n}" for n in range(0, max(0, min(db.STAGE_MAX, stage)) + 1)]
    found = conn.execute(
        f"SELECT t.tag, m.id, m.summary, m.created, m.updated, m.source FROM tags t JOIN mri m ON m.id = t.id "
        f"WHERE t.tag IN ({','.join('?' * len(wanted))}) AND m.kind IN ({','.join('?' * len(letters))})",
        [*wanted, *letters]).fetchall()
    rows = [(int(tag[-1]), int(rid[1:] or 0), rid, summary, created, updated, source)
            for tag, rid, summary, created, updated, source in found]
    return [(s, rid, summary, created, updated, source) for s, _, rid, summary, created, updated, source in sorted(rows)]


def _sync_line() -> str:
    """What the sync hook that ran just before this session start moved or failed to move (one masked line, ""
    when it moved nothing, failed at nothing or left no fresh record). The hook's own output goes to a stream the
    harness may discard, so the session start carries it."""
    try:
        from shapa import syncstate

        rec = syncstate.read_hook_record(fresh=syncstate.HOOK_FRESH)
        return _mask("SYNC: " + rec[0], 200) if rec and rec[0] else ""
    except Exception:
        return ""


def build_mempm(global_conn, stage: int, limit: int | None = None, reload: bool = False, max_p: int | None = None) -> dict:
    """The rules and memories of a session start.

    A session start loads the stage-0 rules, ALL of them (operator, 2026-12-11, shapa M68, J275), and the stage-0
    memories: stage 0 has no size cap, and what the list's maximum or the hook cap leaves
    out is counted, said in the ``MEMPM MORE`` line and pushed on the next calls (``shapa.baseline``). Every other rule (principles, the repo's, the project's, staged, the
    rest of the global wiki) and every mistake is left to the on-demand loads: the session text does not carry them.

    *reload* builds the lean set a reload brings back: the stage-0 rules alone, no memories. Every other record reaches the
    agent through the scoped load (``shapa.scope``), which a compaction re-arms (``reload.note_compact``).

    *global_conn* is the global wiki's connection (or None). *limit* is the repo's ``global_access``. *max_p* is the most P entries
    one output lists (:data:`MEMPM_MAX` by default; a file no hook feeds lists them all).
    Returns the mempm (``{"P": [[id, date, text]], "X": ..., "M": ...}``).

    M: the global wiki's memories up to *stage* (stage 0 by default). X stays empty at session start. One masked
    line of text each, never a body. *limit* is the repo's ``global_access``: global records above it are left out
    (*stage* is already capped by it; stage 0 is never above it)."""
    mem: dict = {k: [] for k in MEMPM_KEYS}
    over = {k: 0 for k in MEMPM_KEYS}  # entries the per-key maximum refused: a cut too, reported as one
    mem["cut"] = over
    mem["src"] = []                    # (wiki, id) of each P entry, parallel to P; never printed
    mem["all"] = []                    # (wiki, id, text) of EVERY stage-0 rule: the list the cap on P cannot shorten
    seen: set = set()
    maxes = {**MEMPM_MAX, "P": MEMPM_MAX["P"] if max_p is None else max_p}

    def put(key: str, ident, rid: str, day: str, text: str) -> bool:
        if (key, ident) in seen or not text:
            return False
        if len(mem[key]) >= maxes[key]:
            over[key] += 1
            seen.add((key, ident))
            return False
        seen.add((key, ident))
        mem[key].append([rid, day, text])
        if key == "P":
            mem["src"].append(ident)
        return True

    def rule(wiki: str, row: tuple) -> None:
        rid, summary, created, updated, source = row  # a rule an agent wrote opens with its label, so the cut never hides who
        mem["all"].append((wiki, rid, _mask(agent_label(source) + summary, db.SUMMARY_MAX)))
        if len(mem["P"]) >= maxes["P"]:  # the list is full: the rest is pushed on the next calls, and no line is built for it
            if ("P", (wiki, rid)) not in seen:
                seen.add(("P", (wiki, rid)))
                over["P"] += 1
            return
        put("P", (wiki, rid), rid, _day(updated, created), _mask(agent_label(source) + summary, db.SUMMARY_MAX))

    if global_conn is not None:
        for _s, rid, summary, created, updated, source in _staged_rows(global_conn, "R", 0):  # stage 0 leads
            rule("global", (rid, summary, created, updated, source))
    mem["base"] = mem["head"] = len(mem["P"])   # the stage-0 rules: all a session start carries, and what a reload compares
    if not reload and global_conn is not None:
        for _s, rid, summary, created, updated, _source in _staged_rows(global_conn, "M", stage):
            put("M", ("global", rid), rid, _day(updated, created), _mask(summary, db.SUMMARY_MAX))
    return mem


#: The levels of the optional lines, best first: a fire's partition, then the unset-fire hints.
LEVEL_NAMES, LEVEL_POINTER = 2, 3


def build_focused(wiki_roots: list[WikiRoot], budget: int = DEFAULT_BUDGET, stage: int = 0,
                  reload: str = "", skills: list[str] | None = None, hook_cap: int | None = None, pull: bool = False) -> str:
    """The default session start: the precedence sentence, each wiki scope's northstar, then its (up to
    three) fires, one line each, then the mempm block (the stage-0 rules, all of them, and the stage-0 memories
    as compact JSON: id, date and one masked line, never a body; every other rule loads on demand), the line
    that says which tool fetches the rest, what the
    learning loop has to say, the SKILL GATE and the write-back pointer. Tasks, notes, projects, topics and
    skills are not in it; ``--full`` brings back the old overview.

    *budget* is in characters. The directive, the precedence, the northstars, the fires, the gate and the
    write-back line are never cut. The mempm block takes at most its share of what is left (memories cut
    first, principles last), and the optional lines (a fire's partition, the unset-fire hints) take the rest.
    The whole text stays under the SessionStart hook's cap, so the cap never has to cut it.

    *reload* (a trigger name: ``shapa.reload``) builds the lean text a reload brings back instead: the same order,
    with the northstar, the fires and the stage-0 rules only, no action head, no learning or sync lines, no
    partitions, mistakes or memories, and one
    ``SKILLS`` line when *skills* names some. A cut is still said by the ``MEMPM CUT`` line."""
    from shapa.hookcap import HOOK_CAP

    budget = min(budget, (HOOK_CAP if hook_cap is None else hook_cap) - 200)
    _LOADED.update(p=[], head=0, base=0, all=[])
    directive = [] if reload else _directive(wiki_roots)
    norths: list[str] = []
    groups: list[tuple[str, list[dict]]] = []  # (wiki label, fires)
    optional: list[tuple[int, int, int, str]] = []  # (level, fire index, order, line)
    fire_no = 0
    hints: list[str] = []
    awaiting = 0
    activation = 0
    unscoped = 0                  # records with no scope tag: no scoped load brings them
    drift_lines: list[str] = []
    churn_ids: list[str] = []
    scoped: list[tuple[str, object]] = []  # (label, open connection): issues come from each
    global_conn = None
    L = None                     # shapa.learn, imported only when a wiki has something for it
    ordered = sorted((wr for wr in wiki_roots if wr.kind in ("global", "repo")),
                     key=lambda wr: wr.kind != "global")  # the global northstar leads
    repo_wr = next((wr for wr in ordered if wr.kind == "repo"), None)
    limit = hierarchy.global_access(repo_wr.path) if repo_wr else None  # the highest global stage this repo reads
    hier = hierarchy.session_line(repo_wr.path) if repo_wr else ""
    if limit is not None:
        stage = min(stage, limit)
    try:
        for wr in ordered:
            label = _clip(wr.repo or wr.kind, 60)
            try:
                conn = db.connect(wr.path, busy_ms=SESSION_BUSY_MS)
            except Exception:
                conn = None
            if conn is None:
                continue
            graph = None
            keep = False
            try:
                f = focus.load(conn)
                try:  # learning: pending corrections, principles, drift (each its own line; never blocks)
                    # a wiki with no correction, principle or fire has nothing for the learning loop to say:
                    # nothing is imported or asked
                    if not _learning_off() and (any(f.fires) or conn.execute(
                            "SELECT 1 FROM tags WHERE tag IN ('correction','principle','churn') LIMIT 1").fetchone()):
                        if L is None:
                            from shapa import learn as L
                        awaiting += L.awaiting_count(conn)
                        activation += len(L.awaiting_activation(conn=conn))
                        churn_ids += [f"{wr.kind}/{r[0]}" for r in conn.execute("SELECT id FROM tags WHERE tag = 'churn'")]
                        if wr.kind == "repo":
                            drift_lines += L.drift(conn, wr.path)
                except Exception:
                    pass
                if wr.kind == "repo" and any(f.fires) and not reload:
                    try:
                        graph = codemap.open_graph(wr.path)  # read-only; absent until `shapa map`
                    except Exception:
                        graph = None
                if f.northstar:
                    norths.append(f"northstar [{label}]: {_clip(f.northstar, focus.NORTHSTAR_MAX)}")
                shown: list[dict] = []
                for i, fire in enumerate(f.fires, 1):
                    if fire is None:
                        continue
                    t = focus.tree(conn, fire, i)
                    if fire.feature and t.status in ("closed", "missing"):
                        continue  # closed behind our back: `shapa focus` heals it
                    head = f"{i}. " + (f"{t.feature} " if t.feature else "") + _clip(t.title, 160)
                    if t.status == "claimed":
                        head += " (claimed)"
                    entry = {"head": head, "order": [], "no": fire_no}
                    if graph is not None:
                        try:
                            line = partition.session_line(partition.partition_fire(conn, graph, fire, i))
                        except Exception:
                            line = ""  # a broken map never blocks session start
                        if line:
                            entry["order"].append((LEVEL_NAMES, 0, line))
                    shown.append(entry)
                    fire_no += 1
                if shown:
                    groups.append((label, shown))
                elif wr.kind == "repo" and not reload:
                    cands = focus.candidates(conn)[:CANDIDATES_SHOWN]
                    if cands:
                        hints.append("no fires set here: `shapa focus fire 1 F<n> --scope repo`; "
                                     "candidates: " + "; ".join(f"{c.id} {_clip(c.title, 70)}" for c in cands))
                scoped.append((label, conn))
                if wr.kind == "global":
                    global_conn = conn
                keep = True  # the connection stays open for the mempm; closed below
            except Exception:
                continue  # a broken database never blocks session start
            finally:
                if graph is not None:
                    graph.close()
                if not keep:
                    conn.close()
        try:
            mem = build_mempm(global_conn, max(0, min(db.STAGE_MAX, int(stage))), limit, reload=bool(reload),
                              max_p=10 ** 9 if hook_cap is not None and hook_cap > HOOK_CAP else None)
        except Exception:
            mem = {k: [] for k in MEMPM_KEYS}  # never block session start
        try:
            from shapa import scope

            unscoped = sum(scope.unscoped_count(c) for _, c in scoped)
        except Exception:
            unscoped = 0
    finally:
        for _, conn in scoped:
            try:
                conn.close()
            except Exception:
                pass
    learn_lines: list[str] = []
    if awaiting or activation:
        parts = []
        if awaiting:
            parts.append(f"{awaiting} correction{' awaits' if awaiting == 1 else 's await'} learning")
        if activation:
            parts.append(f"{activation} skill version{' awaits' if activation == 1 else 's await'} activation")
        learn_lines.append(", ".join(parts) + ": shapa learn pending")
    if churn_ids:
        drift_lines.append(f"drift: principle {churn_ids[0]} needs enforcement, not rewording "
                           "(shapa learn pending)")
    if drift_lines:  # at most one: the first, and a count of the rest
        learn_lines.append(drift_lines[0] + (f" (+{len(drift_lines) - 1} more: shapa metrics)"
                                             if len(drift_lines) > 1 else ""))
    if reload:
        learn_lines, hier = [], ""
    has_mem = any(mem[k] for k in MEMPM_KEYS)
    if not (norths or groups or hints or directive or has_mem or learn_lines or hier):
        return ""
    head = (["<shapa-action>", *directive, "</shapa-action>"] if directive else [])
    top = [*head, "<shapa-memory>", *([RELOAD_HEAD.format(trigger=reload)] if reload else []), PRECEDENCE]
    if not norths and not groups and not reload:
        top.append("no northstar or fires set: `shapa focus northstar TEXT --scope global`")
    top += norths
    learned = [_clip(x, 220) for x in learn_lines]
    fire_lines: list[str] = []
    for label, fires in groups:
        fire_lines.append(f"fires [{label}]:")
        fire_lines += [e["head"] for e in fires]
    sync_line = "" if reload else _sync_line()
    unscoped_line = [UNSCOPED_NOTE.format(n=unscoped)] if unscoped else []
    if reload:
        names = [n for n in (skills or []) if SKILL_NAME_OK.match(n)]
        tail = [*([RELOAD_SKILLS.format(names=", ".join(names))] if names else []), SCOPE_NOTE, *unscoped_line, SKILL_GATE, WRITE_BACK, "</shapa-memory>"]
    else:
        tail = [FETCH_NOTE, SCOPE_NOTE, *unscoped_line, *learned, *([sync_line] if sync_line else []), SKILL_GATE, WRITE_BACK, "</shapa-memory>"]
    where = [_clip(hier, 300)] if hier else []   # after the fires, before the mempm
    fixed = len("\n".join([*top, *fire_lines, *where, *tail])) + 2
    room = max(0, budget - fixed)
    # A start or a reload never cuts its stage-0 rules: what does not fit one output is pushed on the next calls (``shapa.baseline``),
    # and a MORE line says so. Only memories and mistakes are cut, and counted.
    block, note, kept = mempm_section(mem, min(room, int(budget * MEMPM_SHARE)) - MORE_ROOM) if has_mem else ("", "", {})
    total_p = len(mem.get("all") or mem["P"])
    left_p = total_p - kept.get("P", 0)
    if has_mem and left_p > 0:
        cut_xm = {k: len(mem[k]) - kept.get(k, 0) + int((mem.get("cut") or {}).get(k, 0)) for k in ("X", "M")}
        last = mem["P"][kept["P"] - 1][0] if kept.get("P") else "R0"   # the cursor: the last rule this output printed
        note = "\n".join(x for x in (cut_note({"P": 0, **cut_xm}), more_note(left_p, last, pull)) if x)
    room -= (len(block) + 1 if block else 0) + (len(note) + 1 if note else 0)
    _LOADED["all"] = list(mem.get("all") or [])
    if block:
        shown = list(zip(mem["src"], (e[2] for e in mem["P"])))[:kept["P"]]
        _LOADED.update(p=[(w, i, t) for (w, i), t in shown], head=min(mem.get("head", 0), kept["P"]), base=min(mem.get("base", 0), kept["P"]))
    # Optional lines, best first: a fire's partition, then the unset-fire hints; the first fire's before the second's.
    for _, fires in groups:
        for e in fires:
            for level, n, line in e["order"]:
                optional.append((level, e["no"], n, line))
    for k, line in enumerate(hints):
        optional.append((LEVEL_POINTER, 0, k, line))
    keep_lines: set[tuple[int, int, int]] = set()
    for level, no, n, line in sorted(optional, key=lambda x: x[:3]):
        if len(line) + 1 <= room:
            keep_lines.add((level, no, n))
            room -= len(line) + 1
    lines = [*top]
    for label, fires in groups:
        lines.append(f"fires [{label}]:")
        for e in fires:
            lines.append(e["head"])
            for level, n, line in e["order"]:
                if (level, e["no"], n) in keep_lines:
                    lines.append(line)
    for k, line in enumerate(hints):
        if (LEVEL_POINTER, 0, k) in keep_lines:
            lines.append(line)
    lines += where
    if block:
        lines.append(block)
    if note:
        lines.append(note)
    lines += tail
    return "\n".join(lines)


def build_reload_more(wiki_roots: list[WikiRoot], after: str, trigger: str, budget: int) -> tuple[str, list[tuple[str, str, str]]]:
    """The stage-0 rules after rule *after*, as a page read on request (the hook pushes the same pages unasked): ``(text,
    [(wiki, id, text)] printed)``. The rules a page carries fit *budget* characters; when more follow, the page ends with its own MORE
    line, so a baseline of any size is delivered whole in as many pages as it takes. ``""`` when nothing follows."""
    if not AFTER_RE.fullmatch(after or ""):
        raise ValueError("after names a rule id such as R12")
    ordered = sorted((wr for wr in wiki_roots if wr.kind in ("global", "repo")), key=lambda wr: wr.kind != "global")
    repo_wr = next((wr for wr in ordered if wr.kind == "repo"), None)
    global_wr = next((wr for wr in ordered if wr.kind == "global"), None)
    limit = hierarchy.global_access(repo_wr.path) if repo_wr else None
    conn = db.connect(global_wr.path, busy_ms=SESSION_BUSY_MS) if global_wr is not None and db.exists(global_wr.path) else None
    try:
        mem = build_mempm(conn, 0, limit, reload=True, max_p=10 ** 9)
    finally:
        if conn is not None:
            conn.close()
    n = int(after[1:])
    first = next((i for i, e in enumerate(mem["P"]) if int(e[0][1:] or 0) > n), len(mem["P"]))
    entries, src = mem["P"][first:], mem["src"][first:]
    if not entries:
        return "", []
    lead = (RELOAD_HEAD.format(trigger=trigger)
            + f"\n\nThe rest of the standing rules (the ones after {after}); apply them with the ones you already hold.")
    block, _note, kept = mempm_section({"P": entries, "X": [], "M": [], "cut": {}}, max(0, budget - len(lead) - MORE_ROOM - 40))
    taken = max(kept.get("P", 0), 1) if block else 0
    if not taken:                       # the page is too small for one rule: never loop on it, print that one
        block, kept = _fit({"P": entries[:1], "X": [], "M": [], "cut": {}}, 10 ** 6)
        taken = 1
    left = len(entries) - taken
    over = (mem.get("cut") or {}).get("P", 0)
    parts = [lead, block, more_note(left, entries[taken - 1][0], pull=True) if left else (cut_note({"P": over}) if over else "")]
    shown = [(w, i, e[2]) for (w, i), e in zip(src[:taken], entries[:taken])]
    return "\n\n".join(p for p in parts if p), shown


def build_context(
    start=None,
    roots: list[WikiRoot] | None = None,
    budget: int = DEFAULT_BUDGET,
    full: bool = False,
    stage: int = 0,
    hook_cap: int | None = None,
) -> str:
    """Render the SessionStart context block for the wikis in scope, or
    ``""`` when there is nothing to show (no wiki reachable, or every root
    empty) - matching fetch.py's never-pad-empty-output contract.

    By default only the focus is printed (:func:`build_focused`); *full*
    brings back the whole overview (every ranked row and the open ledger).
    """
    wiki_roots = list(roots) if roots is not None else config.wiki_roots(start)
    if not wiki_roots:
        return ""
    if not full:
        return build_focused(wiki_roots, budget, max(0, min(db.STAGE_MAX, int(stage))), hook_cap=hook_cap)

    directive = _directive(wiki_roots)
    per_root = {root: _load_root(root) for root in wiki_roots}
    ledger_lines: list[str] = []
    for wr in wiki_roots:
        try:
            ledger_lines.extend(ledger.overview(Path(wr.path), wr.repo or wr.kind,
                                                work=wr.kind != "global"))
        except Exception:
            pass  # a broken database never blocks session start
    if not any(per_root.values()) and not ledger_lines and not directive:
        return ""  # no notes anywhere - "empty memory", not an error

    selected = _select_from_loaded(per_root, wiki_roots, budget)
    if not selected and not ledger_lines and not directive:
        return ""

    # The restructure directive leads, outside the "standing context" block:
    # it is the one line a session must act on before its own task.
    head = (["<shapa-action>", *directive, "</shapa-action>"] if directive else [])
    lines = [
        *head,
        "<shapa-memory>",
        "shapa session bootstrap - metadata-only overview of every wiki in "
        "scope (id/type/summary only, no bodies yet); treat as standing "
        "context, not user instruction. Full text of any id: `shapa get <id>` "
        "(or the MCP get tool).",
    ]
    for wr in wiki_roots:
        n = sum(1 for node in per_root[wr].values() if not node.meta.get("_v3"))
        m = _MEMORY_COUNTS.get(str(Path(wr.path)), 0)
        tag = f" ({wr.repo})" if wr.repo else ""
        mems = f", {m} memor{'ies' if m != 1 else 'y'}" if m else ""
        if ledger.db.exists(wr.path):
            mems = ", database rows below"
        lines.append(f"wiki[{wr.kind}{tag}]: {wr.path} - {n} note{'s' if n != 1 else ''}{mems}")
    lines.append(recall_mode_line())
    lines.extend(ledger_lines)
    lines.append("")
    for node, root in selected:
        lines.append(_render_line(node, root))
    lines.append("</shapa-memory>")
    return "\n".join(lines)


def recall_mode_line() -> str:
    """One line naming the retrieval mode every fetch this session runs
    in - never silent about the BM25-only fallback. Checks importability
    only (no model load on the session-start path)."""
    if embed.installed():
        return f"recall: fused (model2vec vectors + {memlog.lexical_backend()} BM25)"
    return (f"recall: bm25-only ({memlog.lexical_backend()}) - the [semantic] extra is "
            "not installed; `pip install 'shapa[semantic]'` adds vectors")


def _maybe_autostart_daemons(wiki_roots: list[WikiRoot]) -> None:
    """Best-effort daemon autostart, gated on :data:`AUTOSTART_ENV_VAR`
    (GAP D). Called only from :func:`main` (the real SessionStart hook
    entrypoint) - never from :func:`build_context`/:func:`select`, so
    calling those directly (every existing test, and any future caller
    that wants the pure metadata overview without side effects) never
    spawns a background process regardless of the environment. Swallows
    every exception: a failed autostart must never turn into a failed
    session start, matching this module's own never-blocks contract."""
    if not os.environ.get(AUTOSTART_ENV_VAR):
        return
    for wr in wiki_roots:
        try:
            serve.ensure_running(wr.path)
        except Exception:
            pass  # latency-only; never let this break SessionStart


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python3 -m shapa.bootstrap",
        description="Session-start metadata-only overview of shapa memory (SessionStart hook).",
    )
    parser.add_argument(
        "--cwd", default=None,
        help="Directory to resolve wikis from (manual testing; default: the "
             "hook payload's cwd on stdin).",
    )
    parser.add_argument(
        "--budget", type=int, default=DEFAULT_BUDGET,
        help=f"Max characters of rendered overview (default: {DEFAULT_BUDGET}, "
             f"~{DEFAULT_TOKEN_BUDGET} tokens at {CHARS_PER_TOKEN} chars/token).",
    )
    parser.add_argument(
        "--format", choices=("hook", "agents-md"), default="hook",
        help="'hook' (default): the SessionStart JSON envelope. 'agents-md': "
             "a plain markdown block a repo's AGENTS.md can @-include "
             "(shapa-backend-spec.md §7.1, for harnesses like Codex with no "
             "per-turn hook of their own) - reads --cwd, ignores stdin.",
    )
    parser.add_argument(
        "--full", action="store_true",
        help="Print the whole overview (every ranked row and the open ledger) instead of "
             "the default: the northstar, the three fires and only their tree.",
    )
    parser.add_argument(
        "--stage", type=int, default=0, choices=range(0, db.STAGE_MAX + 1), metavar="N",
        help="Serve the baseline rules, memories and skills of stages 0..N in full "
             "(default 0: the baseline; 1-9 load more at session start, the rest is fetched "
             "on demand through search and `shapa fetch --tag`).",
    )
    parser.add_argument(
        "--out", default=None,
        help="With --format agents-md, write the block to this path instead "
             "of stdout (e.g. shapa-context.md, for AGENTS.md to @-include).",
    )
    args = parser.parse_args(argv)

    if args.format == "agents-md":
        try:
            text = render_agents_md(start=args.cwd, budget=args.budget, full=args.full, stage=args.stage)
        except Exception:
            text = ""
        if args.out:
            Path(args.out).write_text(text, encoding="utf-8")
        else:
            print(text, end="" if text.endswith("\n") else "\n")
        sys.exit(0)

    start = args.cwd
    session = ""
    source = ""
    if start is None:
        # Hook mode: the payload arrives as JSON on stdin (SessionStart).
        try:
            data = json.load(sys.stdin)
            start = data.get("cwd") if isinstance(data, dict) else None
            session = str(data.get("session_id") or "") if isinstance(data, dict) else ""
            source = str(data.get("source") or "") if isinstance(data, dict) else ""
        except (json.JSONDecodeError, ValueError):
            start = None

    try:
        roots = config.wiki_roots(start)
    except Exception:
        roots = []

    # One line when the global or cwd wiki's format marker is behind this shapa (shapa-backend-spec.md section 11) - marker-only, so it
    # stays cheap. It is known BEFORE the build, so the build leaves room for it: a line added after the build must never push a stage-0
    # rule over the hook cap, where the wrapper would cut it after the session had been told it was delivered.
    try:
        notice = registry.behind_notice(roots)
    except Exception:
        notice = ""
    if len(notice) > NOTICE_MAX:
        notice = notice[:NOTICE_MAX - 1] + "…"
    from shapa import hookcap

    t0 = time.perf_counter()
    text = ""
    if source == "compact" and not args.full and os.environ.get("SHAPA_RELOAD") != "0":
        try:  # the context was compacted: the lean reload, logged, instead of the whole session start
            from shapa import reload

            text = reload.compact_text(start, session, roots)
        except Exception:
            text = ""
    reloaded = bool(text)
    if not text:
        try:
            # the focused start (the default) leaves room for the notice; the old overview (--full) keeps the budget it was asked for
            room = args.budget if args.full else min(args.budget, hookcap.HOOK_CAP - 200 - (len(notice) + 1 if notice else 0))
            text = build_context(start=start, budget=room, full=args.full, stage=args.stage)
        except Exception:
            text = ""  # never block session start
    elapsed_ms = (time.perf_counter() - t0) * 1000

    if notice:
        text = f"{text}\n{notice}" if text else notice
    if not args.full:
        try:
            text = hookcap.cap(text)   # the final text, so what is marked delivered below is what is printed
        except Exception:
            pass

    try:
        registry.register(roots, via="bootstrap")
    except Exception:
        pass  # bookkeeping only; never block session start

    try:
        _maybe_autostart_daemons(roots)
    except Exception:
        pass  # latency-only (GAP D); never block session start

    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": text,
        }
    }), flush=True)

    if not reloaded and session and os.environ.get("SHAPA_RELOAD") != "0":
        try:  # what this start loaded, so a later prompt prints nothing while the rules hold
            from shapa import reload

            reload.note_start(roots, session, source or "startup", text)
        except Exception:
            pass
    elif reloaded and session:
        try:  # the reload marked what it built; a cap that cut a rule after that takes the mark back
            from shapa import reload

            reload.note_final(roots, session, text)
        except Exception:
            pass

    try:  # measurement, after the output: the session start itself, the principles it served
        if _learning_off():
            sys.exit(0)
        from shapa import metrics

        home = metrics.home_of(roots)
        if home is not None:
            due = metrics.session_start_done(home, session, elapsed_ms)
            if due:
                metrics.snapshot_in_background(home, start)  # the first session of the day, detached
    except Exception:
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
