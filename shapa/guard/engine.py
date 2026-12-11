"""``decide(event)``: analyzers turn the event into facts, the policy packs turn facts into a verdict.

The policy decides what runs: ``guard.mode`` (``off`` allows, ``warn`` allows and says what would have been refused,
``enforce`` refuses), ``guard.packs``, ``guard.severity`` and ``guard.ask`` (through the one pack loader,
``shapa/policypacks.py``), ``mcp.unlisted = deny`` with ``mcp.allow``, ``mcp.deny_tools`` and a device's
``deny_tools``, and ``hooks.fail`` for what a failing check means.

Fail closed: whatever goes wrong while checking (an analyzer bug, a broken pack, a command too large to read,
the deadline) is a deny that says why, unless the policy says ``hooks.fail = "open"``. ``decide`` never raises and
never returns an allow it did not earn.
"""

from __future__ import annotations

import dataclasses
import fnmatch

from shapa import policy as policymod
from shapa import policypacks as packmod
from shapa.guard import files, orchestrator, protect, scope, web
from shapa.guard.event import ALLOW, DENY, MCP_PREFIX, Decision, Event
from shapa.guard.facts import Budget, DeadlineExceeded, Fact, inside

#: Seconds a check may take before it is a deny. The hook's alarm uses the same figure; harness hook
#: timeouts are 5 s (Grok) to 60 s, so this leaves room under the shortest.
DEADLINE_S = 2.0
#: Characters of one shell command this engine will read. A larger one is denied, not skimmed.
MAX_COMMAND = 256 * 1024

#: event kind -> analyzer(event, budget) -> list[Fact]. Looked up at call time, so a test (or a later pack
#: of analyzers) replaces an entry rather than patching the engine.
ANALYZERS = {"write": protect.analyze_write, "shell": protect.analyze_shell, "read": files.analyze_reads, "search": files.analyze_reads,
             "mcp": protect.analyze_mcp, "web": web.analyze,
             "other": protect.analyze_mcp}


def _matches(rule: packmod.Rule, event: Event, fact: Fact) -> bool:
    for attr, wanted in rule.where.items():
        if fact.attrs.get(attr) not in wanted:
            return False
    if rule.outside_roots is not None:
        value = fact.attrs.get(rule.outside_roots)
        return not (isinstance(value, str) and inside(value, event.roots))
    return True


def _server(event: Event) -> str:
    """The MCP server a tool call names (``mcp__server__tool`` or ``mcp_server_tool``), lower case."""
    rest = event.tool[len(MCP_PREFIX.get(event.harness, "mcp__")):]
    return (rest.split("__", 1)[0] if "__" in rest else rest.split("_", 1)[0]).lower()


def _policy_verdict(event: Event, effective) -> Decision | None:
    """What the policy's MCP keys refuse before any pack is read: a tool on ``mcp.deny_tools`` or on the harness's
    own ``deny_tools``, and, under ``mcp.unlisted = deny``, a server ``mcp.allow`` does not name. ``unlisted = ask``
    is the harness's own prompt (the compiled settings leave an unnamed server asking), not this engine's."""
    denied = [*effective.get("mcp.deny_tools"), *effective.device(event.harness).get("deny_tools", ())]
    name = event.tool.lower()
    for pattern in denied:
        if fnmatch.fnmatchcase(name, pattern.lower()):
            return Decision(DENY, f"The policy denies the tool {event.tool} (mcp.deny_tools or the deny_tools of "
                                  f"{event.harness}).", "policy.deny-tools")
    if event.kind == "mcp" and effective.get("mcp.unlisted") == "deny":
        server = _server(event)
        if server not in {s.lower() for s in effective.get("mcp.allow")}:
            return Decision(DENY, f"The policy refuses MCP servers it does not list, and {server or 'this one'} is "
                                  "not in mcp.allow.", "policy.mcp-unlisted")
    return None


def _evaluate(event: Event, loaded: packmod.PackSet, budget: Budget, effective=None) -> Decision:
    if event.kind == "shell" and event.command is not None and len(event.command) > MAX_COMMAND:
        return Decision(DENY, f"The command is too large to check ({len(event.command)} characters, "
                              f"limit {MAX_COMMAND}); write it to a file inside the workspace and run that file.",
                        "engine.too-large")
    if effective is not None:
        refused = _policy_verdict(event, effective)
        if refused is not None:
            return refused
    extra = scope.table_protected(loaded.tables)
    if extra:
        event = dataclasses.replace(event, protected=tuple(dict.fromkeys((*event.protected, *extra))))
    analyzer = ANALYZERS.get(event.kind)
    found = analyzer(event, budget) if analyzer else []
    found = [*found, *orchestrator.analyze(event, found, budget)]
    winner = None
    for rule in loaded.rules:
        budget.check()
        if rule.kinds and event.kind not in rule.kinds:
            continue
        if rule.tools and event.tool.lower() not in rule.tools:
            continue
        if rule.fact is None:
            hits = [{}]
        else:
            hits = [fact.attrs for fact in found if fact.kind == rule.fact and _matches(rule, event, fact)]
        if not hits:
            continue
        verdict = Decision(rule.decision, packmod.render_reason(rule, {"root": event.roots[0], "roots": ", ".join(event.roots), **hits[0]}), rule.id)
        if verdict.verdict == DENY:
            return verdict
        winner = winner or verdict
    return winner or Decision(ALLOW)


def _by_mode(verdict: Decision, mode: str) -> Decision:
    """``guard.mode``: ``warn`` lets the call run and says what ``enforce`` would have refused."""
    if mode == "warn" and verdict.verdict != ALLOW:
        return Decision(ALLOW, f"warn only (guard.mode = warn): {verdict.reason}", verdict.rule)
    return verdict


def decide(event: Event, *, packs: packmod.PackSet | None = None, deadline_s: float = DEADLINE_S) -> Decision:
    budget = Budget(deadline_s)
    effective = event.policy
    failure: Decision | None = None
    try:
        if effective is None:
            effective = policymod.load(event.roots[0] if event.roots else event.cwd)
        if effective.get("guard.mode") == "off":
            return Decision(ALLOW)
        loaded = packs if packs is not None else packmod.load_default(policy=effective)
        budget.tables = loaded.tables
        return _by_mode(_evaluate(event, loaded, budget, effective), effective.get("guard.mode"))
    except DeadlineExceeded as error:
        failure = Decision(DENY, str(error) or "The policy check ran past its deadline, so the call is refused.", "engine.deadline")
    except packmod.PackError as error:
        failure = Decision(DENY, f"The policy pack is invalid, so every call is refused until it is fixed: {error}",
                           "engine.pack")
    except Exception as error:  # RecursionError and MemoryError included
        failure = Decision(DENY, f"The policy check failed ({type(error).__name__}), so the call is refused.",
                           "engine.error")
    if effective is not None and effective.get("hooks.fail") == "open" and not effective.failed_closed:
        return Decision(ALLOW, f"{failure.reason} (hooks.fail = open lets the call run)", failure.rule)
    return failure
