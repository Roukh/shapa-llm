"""``decide(event)``: analyzers turn the event into facts, the policy packs turn facts into a verdict.

Fail closed: whatever goes wrong while checking (an analyzer bug, a broken pack, a command too large to read,
the deadline) is a deny that says why. ``decide`` never raises and never returns an allow it did not earn.
"""

from __future__ import annotations

from shapa.guard import files, packs as packmod, protect, web
from shapa.guard.event import ASK, DENY, ALLOW, Decision, Event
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


def _evaluate(event: Event, loaded: packmod.PackSet, budget: Budget) -> Decision:
    if event.kind == "shell" and event.command is not None and len(event.command) > MAX_COMMAND:
        return Decision(DENY, f"The command is too large to check ({len(event.command)} characters, "
                              f"limit {MAX_COMMAND}); write it to a file inside the workspace and run that file.",
                        "engine.too-large")
    analyzer = ANALYZERS.get(event.kind)
    found = analyzer(event, budget) if analyzer else []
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


def decide(event: Event, *, packs: packmod.PackSet | None = None, deadline_s: float = DEADLINE_S) -> Decision:
    budget = Budget(deadline_s)
    try:
        loaded = packs if packs is not None else packmod.load_default()
        budget.tables = loaded.tables
        return _evaluate(event, loaded, budget)
    except DeadlineExceeded as error:
        return Decision(DENY, str(error) or "The policy check ran past its deadline, so the call is refused.", "engine.deadline")
    except packmod.PackError as error:
        return Decision(DENY, f"The policy pack is invalid, so every call is refused until it is fixed: {error}",
                        "engine.pack")
    except Exception as error:  # RecursionError and MemoryError included
        return Decision(DENY, f"The policy check failed ({type(error).__name__}), so the call is refused.",
                        "engine.error")
