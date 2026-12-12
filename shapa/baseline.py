"""The stage-0 rules past one hook output are pushed where a hook can push them (operator, 2026-12-12, J354).

Stage 0 has no size cap: it will always change and expand. One hook output holds 8,000 characters (``hookcap.HOOK_CAP``;
Claude Code truncates at 10,000), so a session start or a reload prints the first rules that fit and says, in one
``MEMPM MORE`` line, that the rest follows. This module follows through for the harnesses that run a hook on every prompt and tool
call: ``shapa scope --hook`` (Claude Code's UserPromptSubmit and PreToolUse) and Cursor's ``postToolUse`` (``shapa reload --hook``)
add the next block of rules to their output, once per session, until every stage-0 rule has been delivered.

State is the derived index table ``s_scope`` (per device, never synced), keyed by the session (and the subagent inside it, as
the scope hook keys it):

* ``s0:<wiki>/<id>``  a stage-0 rule this session was handed (by its start, a reload or a push);
* ``s0open``          rules may still be owed: the hook looks only while this mark is there, so a session that holds them all
                      costs one indexed read per call, and none when no start was ever delivered.

A start, a reload or a subagent's reload RESETS the marks to the rules it printed (so the rest is owed again: after a
compaction the whole set comes back, and a subagent with an empty context is handed it all). A start marks what its FINAL text printed
(after the hook cap, ``reload.note_start``), a push marks the entries it returns in the transaction that reads the owed list (two parallel
hook calls cannot both be handed a rule) and drops ``s0open`` with the last page; a page is taken in id order.

A push takes whole entries while the text AS PRINTED fits the room the call has: every entry is measured after the escaping
``bootstrap.mempm_json`` applies (a ``<``, ``>`` or ``&`` is a six-character escape), the fixed lines and the MORE line are counted, and the
room is the hook cap (``hookcap.HOOK_CAP``, 8,000) less whatever else the same call carries (the scoped load, ``scope.hook``), so no call
passes the cap. A call that carries nothing else holds a full page; a prompt is such a call, so a chat session with no tool call is sent
the rest one page a prompt: a stage 0 of any size is delivered in ``ceil(size / page)`` calls after its start.

Where the harness has no such hook (Codex, Gemini, OpenCode: no output of a prompt or tool-call event reaches the model) nothing is pushed,
and the MORE line of the start names the pull: the MCP tool ``reload`` with ``after`` (``reload.tool``), page by page.
"""

from __future__ import annotations

import json
import sqlite3
import time

from shapa import config, db, hierarchy, hookcap, metrics

#: The most characters of one pushed text (see the module text): the hook cap.
PUSH_PAGE = hookcap.HOOK_CAP
KEY = "s0:"
OPEN = "s0open"
HEAD = ("STANDING RULES, CONTINUED: the rest of the operator's standing rules did not fit one output and follow here; "
        "apply them with the ones you already hold.")
_STATE_DAYS = 60


def _state(home) -> sqlite3.Connection | None:
    from shapa import scope

    return scope._state(home)


def session_key(data: dict) -> str:
    """The key a hook payload's session (and the subagent inside it) is tracked under: the scope hook's own."""
    sid = str(data.get("session_id") or data.get("conversation_id") or "")
    agent = str(data.get("agent_id") or "")
    return (sid + (":" + agent if agent else ""))[:120]


def mark(conn: sqlite3.Connection, key: str, refs) -> None:
    """The session *key* now holds exactly the stage-0 rules *refs* (``wiki/id`` or ``wiki/id:rev``) and may be owed the rest."""
    if not key:
        return
    from shapa import scope

    conn.execute(scope._STATE_SQL)
    now = time.time()
    conn.execute("DELETE FROM s_scope WHERE session = ? AND key LIKE ?", (key, KEY + "%"))
    conn.execute("DELETE FROM s_scope WHERE ts < ?", (now - _STATE_DAYS * 86400,))
    conn.executemany("INSERT OR REPLACE INTO s_scope(session, key, ts) VALUES (?,?,?)",
                     [(key, KEY + str(r).split(":")[0], now) for r in refs])
    conn.execute("INSERT OR REPLACE INTO s_scope(session, key, ts) VALUES (?,?,?)", (key, OPEN, now))


def _entries(roots) -> list[tuple[str, list]]:
    """Every stage-0 rule the session reads, in id order: ``("wiki/id", [id, day, text])``."""
    from shapa import bootstrap

    ordered = sorted((wr for wr in roots if wr.kind in ("global", "repo")), key=lambda wr: wr.kind != "global")
    repo_wr = next((wr for wr in ordered if wr.kind == "repo"), None)
    global_wr = next((wr for wr in ordered if wr.kind == "global"), None)
    if global_wr is None or not db.exists(global_wr.path):
        return []
    limit = hierarchy.global_access(repo_wr.path) if repo_wr else None
    conn = db.connect(global_wr.path, busy_ms=bootstrap.SESSION_BUSY_MS)
    try:
        mem = bootstrap.build_mempm(conn, 0, limit, reload=True, max_p=10 ** 9)
    finally:
        conn.close()
    return [(f"{w}/{i}", entry) for (w, i), entry in zip(mem["src"], mem["P"])]


def render(entries: list[list], left: int, after: str = "R0") -> str:
    from shapa import bootstrap

    block = f"{bootstrap.MEMPM_HEAD}\n{bootstrap.mempm_json({'P': entries, 'X': [], 'M': []})}"
    parts = ["<shapa-memory>", HEAD, block]
    if left:
        parts.append(bootstrap.more_note(left, after))
    parts.append("</shapa-memory>")
    return "\n".join(parts)


def push(home, roots, key: str, room: int = PUSH_PAGE) -> str:
    """The next block of stage-0 rules the session *key* is owed, printed in at most *room* characters, or ``""`` (nothing owed, no start
    was ever delivered to it, or *room* holds not even one rule). Never raises: a hook never blocks a call."""
    if home is None or not key:
        return ""
    try:
        conn = _state(home)
        if conn is None:
            return ""
        try:
            if conn.execute("SELECT 1 FROM s_scope WHERE session = ? AND key = ?", (key, OPEN)).fetchone() is None:
                return ""
            from shapa import bootstrap

            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            held = {r[0] for r in conn.execute("SELECT key FROM s_scope WHERE session = ? AND key LIKE ?", (key, KEY + "%"))}
            owed = [(ref, e) for ref, e in _entries(roots) if KEY + ref not in held]
            if not owed:
                conn.execute("DELETE FROM s_scope WHERE session = ? AND key = ?", (key, OPEN))
                conn.commit()
                return ""
            take: list[tuple[str, list]] = []
            used = len(render([], len(owed), "R" + "9" * 9))        # the lines around the entries, with the longest MORE line they may carry
            for ref, e in owed:
                size = bootstrap._entry_len(e) + 1                    # as printed, escapes included, and its comma
                if used + size > room:
                    break
                take.append((ref, e))
                used += size
            if not take:
                conn.rollback()
                return ""
            now = time.time()
            conn.executemany("INSERT OR REPLACE INTO s_scope(session, key, ts) VALUES (?,?,?)", [(key, KEY + r, now) for r, _ in take])
            left = len(owed) - len(take)
            if not left:
                conn.execute("DELETE FROM s_scope WHERE session = ? AND key = ?", (key, OPEN))
            conn.commit()
            return render([e for _, e in take], left, take[-1][1][0])
        finally:
            conn.close()
    except Exception:
        return ""


def push_for(data: dict, room: int = PUSH_PAGE) -> str:
    """:func:`push` for a hook payload (``cwd``, ``session_id``, ``agent_id``), in at most *room* characters."""
    if not isinstance(data, dict):
        return ""
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
    roots = config.wiki_roots(cwd)
    return push(metrics.home_of(roots), roots, session_key(data), room)
