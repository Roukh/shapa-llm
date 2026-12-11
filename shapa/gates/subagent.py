"""The skill gate: a subagent that changed code must have done what the operator's rules ask of a build.

``SubagentStart`` records, for the agent, the skills its claimed ledger job names (the ``Skills:`` line of the
job body, plus the policy's ``gates.always_skills``), a snapshot of the checkout, and tells the agent the list.
``SubagentStop`` blocks ONCE when the agent changed code and its outcome does not meet them:

* the tree changed (:mod:`shapa.gates.tree`: measured, so a script that wrote files counts as much as an edit
  tool) and the agent could have written (its transcript shows a writing tool);
* every required skill has a SUCCESSFUL ``Skill`` call in the agent's own transcript (:mod:`transcript`: a
  sentence saying a skill was used counts for nothing);
* a skill that leaves an artifact has left it: ``tdd`` means a test file changed beside the code that changed.

When it lets a code-changing agent through it tells the parent where that build's security audit runs
(``shapa ledger audit``, once per agent).

Blocking is bounded three ways: the payload's ``stop_hook_active`` (never block a stop that is already the
result of a block), a record in the gates' state (one block per agent, whatever the payload says, so a forged
or lost flag cannot loop it) and fail-soft everywhere (no checkout, no record, no transcript, an unreadable
state file: no block). The state is kept outside the repo, under a lock.

Only Claude Code has these events; the module is wired for ``--harness claude``.
"""

from __future__ import annotations

import hashlib
import re
import time

from shapa.gates import state, transcript, tree

SKILLS_LINE = re.compile(r"^[ \t>*_-]*skills?[ \t]*:[ \t]*(.+)$", re.I | re.M)
SKILL_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
FEATURE_BRANCH = re.compile(r"(F[0-9]{1,6})(?:-|$)")
MAX_SKILLS = 6
MAX_TOKENS = 20
BODY_READ = 65536  # characters of a job body read: a body may be a megabyte
TABLE = "subagents"
#: Skills that leave an artifact the gate can look for in the changed files.
OUTCOMES = {"tdd": "a test file changed beside the code"}
BLOCK_CAP = 1500
NOTICES = "subagent_notices"  # session -> the notices for the parent, oldest first
MAX_NOTICES = 5
NOTICE_TTL_S = 3600
NOTICE_CAP = 4000


def named_skills(body: str) -> list[str]:
    """The skill names of the ``Skills:`` line of a job body, in order, at most MAX_SKILLS. The line ends at the
    first period that follows a name (``Skills: a, b. Spec: ...``)."""
    names: list[str] = []
    for found in SKILLS_LINE.finditer((body or "")[:BODY_READ]):
        text = re.split(r"\.(?:\s|$)", found.group(1), maxsplit=1)[0]
        for token in re.split(r"[,\s]+(?:and\s+)?", text)[:MAX_TOKENS]:
            token = token.strip().strip("`*_()").lower()
            if SKILL_TOKEN.match(token) and token not in names:
                names.append(token)
    return names[:MAX_SKILLS]


def claimed_jobs(cwd) -> tuple[list[str], list[str]]:
    """``(skills, job ids)`` of the jobs claimed in the repo wiki of *cwd*; empty when there is none (never raises)."""
    try:
        from shapa import db, ledger
        root = ledger.default_root_for_hook(cwd)
        conn = db.connect(root, busy_ms=500) if root else None
        if conn is None:
            return [], []
        try:
            found: list[str] = []
            ids: list[str] = []
            for item in db.items(conn, status="claimed")[:3]:
                found += [n for n in named_skills(item.body) if n not in found]
                if item.kind == "J":
                    ids.append(item.id)
            return found[:MAX_SKILLS], ids
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - a memory-side lookup never stops an agent
        return [], []


def required_skills(cwd, policy_values) -> tuple[list[str], list[str]]:
    """``(skills, job ids)``: the policy's always-skills first, then the claimed jobs' own."""
    always = [transcript.canonical(s) for s in policy_values.get("gates.always_skills", ())]
    named, jobs = claimed_jobs(cwd)
    return list(dict.fromkeys([*always, *named])), jobs


def key_of(payload: dict, cwd) -> str:
    """The state key: the session, the agent and the repository (ids restart in every session and repo)."""
    session, agent = str(payload.get("session_id") or ""), str(payload.get("agent_id") or "")
    if not (transcript.ID_RE.match(session) and transcript.ID_RE.match(agent)):
        return ""
    return hashlib.sha1(f"{session}\0{agent}\0{tree.repo_key(cwd)}".encode()).hexdigest()[:24]


def on_start(payload: dict, policy_values) -> dict:
    cwd = payload.get("cwd")
    key = key_of(payload, cwd)
    if not key:
        return {}
    snapshot = tree.snapshot(cwd)
    if snapshot is None:
        return {}  # outside a checkout there is no code tree to hold the agent to
    wanted, jobs = required_skills(cwd, policy_values)
    record = {"skills": wanted, "jobs": jobs, "tree": snapshot, "t": int(time.time())}

    def put(table: dict) -> None:
        table.setdefault(TABLE, {})[key] = record

    if not state.transact(put)[0]:
        return {}  # nothing recorded, so nothing to hold the agent to; say nothing either
    if not wanted:
        return {}
    text = ("Skills for this job: " + ", ".join(wanted) + ". Invoke each through the Skill tool before you write "
            "code, and name the skills you invoked, and any you could not, in your report.")
    return {"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": text}}


def verdict(payload: dict, record: dict) -> tuple[list[str], list[str], list[str]]:
    """``(what the outcome lacks, the code paths changed, the skills invoked)``. Nothing lacking: the outcome is
    met, or there is nothing to hold it to (no readable transcript, nothing written)."""
    path, _problem = transcript.trusted_path(payload)
    if path is None:
        return [], [], []
    activity = transcript.read(path)
    if activity.refused:
        return [], [], []
    snapshot = record.get("tree")
    after = tree.snapshot(payload.get("cwd")) if snapshot else None
    code = tree.changed(snapshot, after) if activity.can_write else []
    if not code:
        return [], [], activity.skills
    wanted = record.get("skills", [])
    missing = [f"{name} (no successful Skill call)" for name in wanted if name not in activity.skills]
    for name in wanted:
        if name in activity.skills and name in OUTCOMES and not any(tree.is_test(p) for p in code):
            missing.append(f"{name} (left no artifact: {OUTCOMES[name]})")
    return missing, code, activity.skills


def feature_open(cwd, item: str) -> bool:
    try:
        from shapa import db, ledger
        root = ledger.default_root_for_hook(cwd)
        conn = db.connect(root, busy_ms=500) if root else None
        if conn is None:
            return False
        try:
            found = db.get_item(conn, item)
            return found is not None and found.kind == "F" and found.status != "closed"
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return False


def audit_hint(cwd, jobs: list[str]) -> str:
    """Where the security audit of this build runs (operator, 2026-11-01: one audit per feature, at its close, on the
    whole branch; a standalone job outside a feature gets its own after its build)."""
    root = tree.top_level(cwd)
    branch = (tree.git_out(root, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() if root else ""
    found = FEATURE_BRANCH.match(branch)
    if found and feature_open(cwd, found.group(1)):
        item = found.group(1)
        return (f"This build is part of feature {item} (branch {branch}), so it gets no audit of its own: {item} gets "
                f"one at its close, on the whole branch, before the push. At that close run `shapa ledger audit add "
                f"{item}`, then `shapa ledger audit next {item} --wait` as a background command and launch the brief "
                "it prints in its own subagent.")
    item = jobs[0] if jobs else "ITEM"
    return (f"A job outside a feature gets its own security audit after its build: `shapa ledger audit add {item}`, "
            f"then `shapa ledger audit next {item} --wait` as a background command, and launch the brief it prints "
            "in its own subagent. One audit runs at a time per repo.")


def on_stop(payload: dict, policy_values) -> dict:
    del policy_values  # the record made at SubagentStart is the contract; policy was applied then
    key = key_of(payload, payload.get("cwd"))
    if not key or payload.get("stop_hook_active"):
        return {}  # a stop that is already the result of a block is never judged or spent
    box: dict = {}

    def read(table: dict) -> None:
        record = table.get(TABLE, {}).get(key)
        if isinstance(record, dict) and not record.get("advised"):
            box["record"] = dict(record)

    if not state.transact(read)[0] or "record" not in box:
        return {}
    record = box["record"]
    missing, code, invoked = verdict(payload, record)  # outside the lock: it reads files and runs git
    if not code:
        return {}

    def spend(table: dict) -> None:
        stored = table.get(TABLE, {}).get(key)
        if not isinstance(stored, dict) or stored.get("advised"):
            return
        if missing and not stored.get("blocked"):
            stored["blocked"] = True  # spent before the answer leaves: a crash after this cannot re-block
            box["block"] = True
        else:
            stored["advised"] = True
            box["advise"] = True

    if not state.transact(spend)[0]:
        return {}
    if box.get("block"):
        reason = (f"shapa gate: you changed code ({len(code)} file(s), e.g. {code[0]}) without meeting the job's "
                  "skills: " + "; ".join(missing) + ". Before you finish, invoke each through the Skill tool, meet "
                  "what it asks of the outcome, and name the skills you invoked, and any you could not, in your "
                  "report. This stop is checked once.")
        return {"decision": "block", "reason": reason[:BLOCK_CAP]}
    if not box.get("advise"):
        return {}
    who = f"{payload.get('agent_type') or 'subagent'} {payload.get('agent_id') or ''}".strip()
    text = (f"shapa gate: {who} changed {len(code)} code file(s) (skills invoked: {', '.join(invoked) or 'none'}). "
            + (f"Not met: {'; '.join(missing)}. " if missing else "")
            + audit_hint(payload.get("cwd"), record.get("jobs") or []))
    # Not printed: Claude Code gives any context a SubagentStop hook prints to the subagent, which then continues and
    # answers the notice instead of reporting. The parent reads it from its next Agent tool result (:func:`on_notice`).
    keep_notice(payload, text[:BLOCK_CAP])
    return {}


def keep_notice(payload: dict, text: str) -> None:
    session = str(payload.get("session_id") or "")
    if not transcript.ID_RE.match(session):
        return

    def put(table: dict) -> None:
        kept = [n for n in table.setdefault(NOTICES, {}).get(session, []) if isinstance(n, dict)]
        table[NOTICES][session] = [*kept, {"t": int(time.time()), "text": text}][-MAX_NOTICES:]

    state.transact(put)


def on_notice(payload: dict) -> dict:
    """``PostToolUse`` of the Agent tool, in the main thread: the notices the session's finished subagents left, as
    context next to the tool result, once. A subagent that started another one is not the parent and takes none."""
    from shapa import hookpayload

    session = str(payload.get("session_id") or "")
    if hookpayload.is_subagent(payload) or not transcript.ID_RE.match(session):
        return {}
    box: dict = {}

    def take(table: dict) -> None:
        held = table.get(NOTICES, {}).pop(session, [])
        floor = time.time() - NOTICE_TTL_S
        box["texts"] = [n["text"] for n in held if isinstance(n, dict) and isinstance(n.get("text"), str)
                        and isinstance(n.get("t"), int | float) and n["t"] >= floor][-MAX_NOTICES:]

    if not state.transact(take)[0] or not box.get("texts"):
        return {}
    text = "\n".join(box["texts"])[:NOTICE_CAP]
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}
