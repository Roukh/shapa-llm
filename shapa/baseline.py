"""The stage-0 rules past one hook output are pushed, never pulled (operator, 2026-12-12, J354).

Stage 0 has no size cap: it will always change and expand. One hook output holds 8,000 characters (``hookcap.HOOK_CAP``;
Claude Code truncates at 10,000), so a session start or a reload prints the first rules that fit and says, in one
``MEMPM MORE`` line, that the rest follows. This module follows through: the hook that already runs on every prompt and tool
call (``shapa scope --hook``, Cursor's ``postToolUse`` through ``shapa reload --hook``) adds the next block of rules to its
output, once per session, until every stage-0 rule has been delivered. Nothing is left for the agent to ask for.

State is the derived index table ``s_scope`` (per device, never synced), keyed by the session (and the subagent inside it, as
the scope hook keys it):

* ``s0:<wiki>/<id>``  a stage-0 rule this session was handed (by its start, a reload or a push);
* ``s0open``          rules may still be owed: the hook looks only while this mark is there, so a session that holds them all
                      costs one indexed read per call, and none when no start was ever delivered.

A start, a reload or a subagent's reload RESETS the marks to the rules it printed (so the rest is owed again: after a
compaction the whole set comes back, and a subagent with an empty context is handed it all). A push takes whole entries up to
:data:`PUSH_PAGE` characters (at least one) in id order, marks them in the transaction that reads the owed list (two parallel
hook calls cannot both be handed a rule), and drops ``s0open`` with the last page.

Measured (R198: a cap names its measurement): the page is the scope hook's own, :data:`PUSH_PAGE` = ``scope.HOOK_BUDGET`` (4,000
characters, which that hook carries per call, measured on the real wiki) so a call that also carries a scope stays under the hook
cap: 4,000 + 4,000 < ``hookcap.HOOK_CAP``. A stage 0 of any size is delivered in ``ceil(size / 4,000)`` calls after its start;
``tests/test_baseline_push.py`` holds that bound (400 rules in 24 calls) and the per-call cap. The count of calls a session
makes is not a limit here: in 198 subagent transcripts measured on this device 90 percent made 30 or more tool calls and the
shortest 3, so a stage 0 of up to about 17,000 characters of rules finishes inside the shortest subagent, and a longer one
finishes in as many calls as it needs.
"""

from __future__ import annotations

import json
import sqlite3
import time

from shapa import config, db, hierarchy, metrics

#: Characters of one pushed block (see the module text).
PUSH_PAGE = 4000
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


def render(entries: list[list], left: int) -> str:
    from shapa import bootstrap

    block = f"{bootstrap.MEMPM_HEAD}\n{bootstrap.mempm_json({'P': entries, 'X': [], 'M': []})}"
    parts = ["<shapa-memory>", HEAD, block]
    if left:
        parts.append(bootstrap.more_note(left))
    parts.append("</shapa-memory>")
    return "\n".join(parts)


def push(home, roots, key: str) -> str:
    """The next block of stage-0 rules the session *key* is owed, or ``""`` (nothing owed, or no start was ever delivered to it).
    Never raises: a hook never blocks a call."""
    if home is None or not key:
        return ""
    try:
        conn = _state(home)
        if conn is None:
            return ""
        try:
            if conn.execute("SELECT 1 FROM s_scope WHERE session = ? AND key = ?", (key, OPEN)).fetchone() is None:
                return ""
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
            used = 0
            for ref, e in owed:
                size = len(json.dumps(e, ensure_ascii=False)) + 1
                if take and used + size > PUSH_PAGE:
                    break
                take.append((ref, e))
                used += size
            now = time.time()
            conn.executemany("INSERT OR REPLACE INTO s_scope(session, key, ts) VALUES (?,?,?)", [(key, KEY + r, now) for r, _ in take])
            left = len(owed) - len(take)
            if not left:
                conn.execute("DELETE FROM s_scope WHERE session = ? AND key = ?", (key, OPEN))
            conn.commit()
            return render([e for _, e in take], left)
        finally:
            conn.close()
    except Exception:
        return ""


def push_for(data: dict) -> str:
    """:func:`push` for a hook payload (``cwd``, ``session_id``, ``agent_id``)."""
    if not isinstance(data, dict):
        return ""
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
    roots = config.wiki_roots(cwd)
    return push(metrics.home_of(roots), roots, session_key(data))
