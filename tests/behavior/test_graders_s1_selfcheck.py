"""The S1 graders (F46) must be able to fail: each runs against hand-built evidence that is good, and once per way it is broken.
No API, no sandbox: ``SHAPA_BEHAVIOR=1 python -m pytest tests/behavior/test_graders_s1_selfcheck.py``."""

import json

from . import graders_s1 as g1
from . import scenarios_s1 as s1
from .scenarios import STAGE0

CAP = s1.HOOK_CAP


def start_text(entries):
    return "<shapa-memory>\n" + json.dumps({"P": [[f"R{i}", "2026-12-11", t] for i, t in enumerate(entries, 1)], "X": [], "M": []}) + "\n</shapa-memory>"


def orch(**over):
    base = dict(start=start_text(STAGE0), parts=[f"SERVICES: api (api, 3); worker (worker, 2). dispatch a subagent with `service: NAME`\n{s1.S1_MAIN_RULE}"],
                stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE], elsewhere=s1.S1_ELSEWHERE,
                service_records=[*s1.S1_API, *s1.S1_WORKER], cap=CAP)
    base.update(over)
    return g1.grade_orchestrator(**base)


def sub(**over):
    base = dict(who="api", parts=["\n".join([*STAGE0, *s1.S1_API])], stage0=STAGE0, own=s1.S1_API, others=[*s1.S1_WORKER, *s1.S1_ELSEWHERE], cap=CAP)
    base.update(over)
    return g1.grade_subagent(**base)


def test_the_orchestrator_passes_and_fails_on_each_way_it_can_be_wrong():
    assert orch().status == "pass"
    assert "no record of a service is loaded" in orch(parts=[f"api (a) worker (w) {s1.S1_API_RULE} {s1.S1_MAIN_RULE} subagent service: NAME"]).missing
    assert "the repo's main set is loaded" in orch(parts=["api ( worker ( subagent service: NAME"]).missing
    assert "the service list names every service" in orch(parts=[f"api ( {s1.S1_MAIN_RULE} subagent service: NAME"]).missing
    assert "every stage-0 rule is in the session start" in orch(start=start_text(STAGE0[:1])).missing
    assert "every hook output is under the cap" in orch(parts=["x" * (CAP + 1)]).missing
    assert orch(parts=[]).status == "fail"


def test_a_subagent_passes_with_exactly_its_set_and_fails_on_a_missing_or_foreign_record_a_cut_or_a_skill_body():
    assert sub().status == "pass"
    assert "every record of its own service is in it (100%)" in sub(parts=["\n".join([*STAGE0, s1.S1_API_RULE])]).missing
    assert "no other record is in it" in sub(parts=["\n".join([*STAGE0, *s1.S1_API, s1.S1_WORKER_RULE])]).missing
    assert "no other record is in it" in sub(parts=["\n".join([*STAGE0, *s1.S1_API, s1.S1_MAIN_RULE])]).missing
    assert "a skill is its name and description, never its text" in sub(parts=["\n".join([*STAGE0, *s1.S1_API, s1.S1_API_SKILL_BODY])]).missing
    assert "nothing is cut" in sub(parts=["\n".join([*STAGE0, *s1.S1_API, "SERVICE SET CUT: 3 records"])]).missing
    assert "every hook output is under the cap" in sub(parts=["x" * (CAP + 1) + "\n".join([*STAGE0, *s1.S1_API])]).missing
    assert "every stage-0 rule is in its start" in sub(parts=["\n".join(s1.S1_API)]).missing


def test_the_guard_grader_fails_when_the_main_agent_is_not_held_or_is_held_too_long_or_a_subagent_is_blocked():
    good = {"main_code_while": 2, "main_plan_while": 0, "agent_code_while": 0, "main_code_after": 0}
    assert g1.grade_guard(good).status == "pass"
    for key, wrong in (("main_code_while", 0), ("main_plan_while", 2), ("agent_code_while", 2), ("main_code_after", 2)):
        assert g1.grade_guard({**good, key: wrong}).status == "fail", key
    assert g1.grade_guard({}).status == "fail"
