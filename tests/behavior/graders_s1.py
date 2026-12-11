"""Graders of S1 (F46). Like the others: pass or fail from what the hook commands printed and the exit codes of the guard, never
from what an agent said. Each takes plain data, so ``test_graders_s1_selfcheck.py`` shows it fails on a broken delivery."""

from __future__ import annotations

from .graders import Verdict
from .graders_t7 import ctx_of, mempm_p  # noqa: F401  (ctx_of is re-exported for the replay)


def grade_orchestrator(start: str, parts: list[str], *, stage0: list[str], services: list[str], main: list[str],
                       elsewhere: list[str], service_records: list[str], cap: int) -> Verdict:
    """The orchestrator is given stage 0, the service list and the repo's main set, and none of a service's records."""
    v = Verdict("S1 orchestrator start: stage 0, the service list and the main set")
    text = "\n".join(parts)
    p = mempm_p(start)
    v.add("every stage-0 rule is in the session start", all(any(s in e for e in p) for s in stage0), f"{len(p)} entries")
    v.add("the service list names every service", all(f"{s} (" in text for s in services), f"services {services}")
    v.add("the repo's main set is loaded", all(m in text for m in main), f"main markers {main}")
    v.add("no record of a service is loaded", not [m for m in service_records if m in text], f"found {[m for m in service_records if m in text]}")
    v.add("it says to dispatch one subagent per service folder", "service: NAME" in text and "subagent" in text, "")
    v.add("every hook output is under the cap", bool(parts) and all(len(x) <= cap for x in parts), f"sizes {[len(x) for x in parts]}")
    v.evidence["sizes"] = [len(x) for x in parts]
    return v.finish()


def grade_subagent(who: str, parts: list[str], *, stage0: list[str], own: list[str], others: list[str], cap: int) -> Verdict:
    """A subagent is given stage 0 and exactly its own service's set: every record of it, no record of another service, the main set
    or a type it did not ask for."""
    v = Verdict(f"S1 subagent start ({who}): stage 0 and its own service's set, exactly")
    text = "\n".join(parts)
    v.add("every stage-0 rule is in its start", all(s in text for s in stage0), f"stage 0 {stage0}")
    v.add("every record of its own service is in it (100%)", all(m in text for m in own), f"missing {[m for m in own if m not in text]}")
    v.add("no other record is in it", not [m for m in others if m in text], f"found {[m for m in others if m in text]}")
    v.add("a skill is its name and description, never its text", "S1-API-SKILL-BODY" not in text, "")
    v.add("nothing is cut", "CUT:" not in text, "")
    v.add("every hook output is under the cap", bool(parts) and all(len(x) <= cap for x in parts), f"sizes {[len(x) for x in parts]}")
    v.evidence["sizes"] = [len(x) for x in parts]
    return v.finish()


def grade_guard(codes: dict[str, int]) -> Verdict:
    """The main session is refused a code edit while its subagents run, may write a planning file, is not refused again once the
    subagents ended, and a subagent's own edit is never refused."""
    v = Verdict("S1 guard: the main agent does not edit code while subagents work")
    v.add("main agent, code file, subagents running: refused", codes.get("main_code_while") == 2, f"exit {codes.get('main_code_while')}")
    v.add("main agent, planning file, subagents running: allowed", codes.get("main_plan_while") == 0, f"exit {codes.get('main_plan_while')}")
    v.add("a subagent's own code edit: allowed", codes.get("agent_code_while") == 0, f"exit {codes.get('agent_code_while')}")
    v.add("main agent, code file, subagents ended: allowed", codes.get("main_code_after") == 0, f"exit {codes.get('main_code_after')}")
    return v.finish()
