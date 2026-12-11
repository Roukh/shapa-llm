"""The orchestrator rule: the main agent does not edit code while its subagents work (F46, J313).

The operator's rule is that the main session plans, dispatches and checks, and that one subagent per service folder does the
build work. This analyzer turns it into a fact, ``agent.main_edit``, which the public pack ``orchestrator`` denies
(``orchestrator.code-edit``; ``[guard.severity] "orchestrator.code-edit" = "ask"`` or ``"off"`` in the policy relaxes it).

THE MAIN SESSION IS TOLD FROM A SUBAGENT by the hook payload: Claude Code adds ``agent_id`` (and ``agent_type``) to every hook
input that fires inside a subagent (hooks reference, checked 2026-12-11: "Unique identifier for the subagent ... the hook fires
in"), and the main session's payload has no ``agent_id``. A call with an ``agent_id`` is a subagent's and is never judged here.
The harness sets the field, so the agent cannot drop it from its own calls.

WHILE SUBAGENTS WORK is the register of ``shapa.gates.agents``: a subagent is registered when its start hooks run and ended when
its stop hook runs, per session, and counts at most an hour. Nothing registered, or a register that cannot be read, means the
main agent may edit: this is a working rule, not a security boundary, and it must never lock the operator out of his own session.

WHAT STAYS ALLOWED: a write or shell write whose repo-relative path matches the pack's ``orchestrator_plan`` globs (planning and
notes files: ``*.md``, ``.shapa/``, ``docs/``, ``plans/``, the harnesses' own folders ...), and every call that writes no file: shapa
commands, read-only git, reads and searches. Only Claude Code sends the field; the other harnesses are never judged.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache

from shapa.guard.event import Event
from shapa.guard.facts import Budget, Fact

WRITE_FACTS = ("file.write", "shell.write")


@lru_cache(maxsize=256)
def _regex(pattern: str) -> re.Pattern:
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(rel: str, patterns) -> bool:
    return any(_regex(str(p)).match(rel) for p in patterns)


def is_plan(rel: str, table: dict) -> bool:
    """*rel* is a file the main session may write: the wiki or a folder of a harness, or a prose planning file that is not code."""
    if matches(rel, table.get("globs", ())):
        return True
    return os.path.splitext(rel)[1].lower() not in set(table.get("code_ext", ())) and matches(rel, table.get("prose", ()))


def analyze(event: Event, found: list, budget: Budget) -> list[Fact]:
    """``agent.main_edit`` facts for what the main session's call writes while a subagent of the session runs: one for each written
    path that is no planning file, and one for each command that rewrites files it does not name (``shell.repo_write``)."""
    if event.harness != "claude" or event.agent or not event.session or event.kind not in ("write", "shell"):
        return []
    paths = [f.attrs.get("path") for f in found if f.kind in WRITE_FACTS and isinstance(f.attrs.get("path"), str)]
    unnamed = [f.attrs.get("tool") for f in found if f.kind == "shell.repo_write"]
    if not (paths or unnamed) or not event.roots:
        return []
    from shapa.gates import agents

    working = agents.active(event.session)
    if not working:
        return []
    table = (budget.tables or {}).get("orchestrator_plan", {})
    root = event.roots[0].rstrip(os.sep)
    out: list[Fact] = []
    for path in dict.fromkeys(paths):
        if not path.startswith(root + os.sep):
            continue                       # outside the launch folder: the write-roots rule judges it
        rel = path[len(root) + 1:]
        if not is_plan(rel, table):
            out.append(Fact("agent.main_edit", {"path": rel, "agents": str(len(working))}))
    for tool in dict.fromkeys(unnamed):
        out.append(Fact("agent.main_edit", {"path": f"the files `{tool}` changes", "agents": str(len(working))}))
    return out
