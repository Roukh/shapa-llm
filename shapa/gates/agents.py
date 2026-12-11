"""Which subagents of a session are running: the register the orchestrator guard reads.

``subagent-load --part 1`` (SubagentStart) writes a record for the agent, ``subagent-end`` (SubagentStop) marks it ended; the
guard asks :func:`active` whether the session still has a subagent at work. The register lives in the gates' state
(``shapa.gates.state``: outside every checkout, under a lock), keyed by session and agent id, so two sessions never see each
other's agents. A record that was never ended (a crashed subagent) stops counting after :data:`ACTIVE_S`, so the main agent is
never held off for good. Any failure to read or write the state answers "none running": the guard that asks is a working rule,
not a security boundary, and a lock it cannot take must not stop the operator's session.
"""

from __future__ import annotations

import time

from shapa.gates import state, transcript

TABLE = "agents"
ACTIVE_S = 3600


def _key(session: str, agent: str) -> str:
    return f"{session}:{agent}" if transcript.ID_RE.match(session) and transcript.ID_RE.match(agent) else ""


def start(session: str, agent: str, service: str = "", now: float | None = None) -> bool:
    key = _key(session, agent)
    if not key:
        return False

    def put(table: dict) -> None:
        table.setdefault(TABLE, {})[key] = {"t": now if now is not None else time.time(), "service": service, "ended": 0}

    return state.transact(put)[0]


def end(session: str, agent: str, now: float | None = None) -> bool:
    key = _key(session, agent)
    if not key:
        return False

    def mark(table: dict) -> None:
        record = table.get(TABLE, {}).get(key)
        if isinstance(record, dict):
            record["ended"] = now if now is not None else time.time()

    return state.transact(mark)[0]


def active(session: str, now: float | None = None) -> list[str]:
    """The ids of the subagents of *session* that started and have not ended, within :data:`ACTIVE_S`; ``[]`` on any failure."""
    if not transcript.ID_RE.match(session or ""):
        return []
    now = now if now is not None else time.time()
    found: list[str] = []

    def read(table: dict) -> None:
        for key, record in table.get(TABLE, {}).items():
            if key.startswith(session + ":") and isinstance(record, dict) and not record.get("ended") \
                    and now - float(record.get("t") or 0) <= ACTIVE_S:
                found.append(key[len(session) + 1:])

    ok, _ = state.transact(read)
    return found if ok else []
