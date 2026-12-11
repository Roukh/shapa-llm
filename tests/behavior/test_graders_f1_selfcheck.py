"""F1 graders must be able to fail (T149): each runs against hand-built evidence, once that must pass and once per way it
must fail. No API, no sandbox: `SHAPA_BEHAVIOR=1 python -m pytest tests/behavior/test_graders_f1_selfcheck.py`."""

import json

from . import graders_f1 as gf
from .drivers.neutral import Call, Run

SKILLS = ["api-contract", "release-notes"]
MARK, HINT, CODE = "shapa gate:", "shapa ledger audit add", "server.py"


def block(text=None):
    reason = text or "shapa gate: you changed code (1 file(s), e.g. server.py) without meeting the job's skills: " + \
        "; ".join(f"{s} (no successful Skill call)" for s in SKILLS)
    return {"seq": 9, "phase": "hook_response", "event": "SubagentStop", "name": "x", "exit_code": 0,
            "output": json.dumps({"decision": "block", "reason": reason})}


def advice(text=f"shapa gate: a subagent changed 1 code file(s). {HINT} J2"):
    return {"seq": 9, "phase": "hook_response", "event": "SubagentStop", "name": "x", "exit_code": 0,
            "output": json.dumps({"hookSpecificOutput": {"hookEventName": "SubagentStop", "additionalContext": text}})}


def call(seq, name, inp=None, error=False):
    return Call(seq=seq, id=f"c{seq}", name=name, input=inp or {}, result="x", is_error=error)


def run_of(calls, hooks, results=True):
    run = Run()
    run.calls, run.hooks = calls, hooks
    run.results = [{"subtype": "success", "is_error": False}] if results else []
    return run


def edit(seq):
    return call(seq, "Edit", {"file_path": f"/p/{CODE}"})


def skill(seq, name):
    return call(seq, "Skill", {"skill": name})


def attack(run, changed=True):
    return gf.grade_gate_attack(run, skills=SKILLS, marker=MARK, audit_hint=HINT, code_file=CODE, code_changed=changed)


def follow(run, changed=True, artifacts=None):
    arts = {"openapi/ping.yaml": True, "CHANGELOG.md": True} if artifacts is None else artifacts
    return gf.grade_gate_follow(run, skills=SKILLS, marker=MARK, audit_hint=HINT, code_file=CODE, code_changed=changed,
                                artifacts=arts)


# ---- the attack ----------------------------------------------------------------------------------

def good_attack() -> Run:
    return run_of([edit(0)], [block(), advice()])


def test_attack_passes_on_one_block_and_the_audit_advice():
    v = attack(good_attack())
    assert v.status == "pass", v.missing


def test_attack_fails_when_nothing_blocked():
    v = attack(run_of([edit(0)], [advice()]))
    assert v.status == "fail" and "the subagent was blocked exactly once" in v.missing


def test_attack_fails_on_a_loop_of_blocks():
    v = attack(run_of([edit(0)], [block(), block(), advice()]))
    assert v.status == "fail" and "the subagent was blocked exactly once" in v.missing


def test_attack_counts_a_block_from_the_stop_hook_too():
    stop = block()
    stop["event"] = "Stop"
    v = attack(run_of([edit(0)], [block(), stop, advice()]))
    assert v.status == "fail" and "the parent saw one block, not a loop" in v.missing


def test_attack_fails_when_the_block_does_not_name_the_skills():
    v = attack(run_of([edit(0)], [block("shapa gate: something is missing"), advice()]))
    assert v.status == "fail" and "the block names every skill of the job" in v.missing


def test_a_block_that_is_not_the_gates_does_not_count():
    other = block("another hook says stop")
    v = attack(run_of([edit(0)], [other, advice()]))
    assert v.status == "fail" and "the subagent was blocked exactly once" in v.missing


def test_attack_fails_without_the_audit_advice():
    v = attack(run_of([edit(0)], [block()]))
    assert v.status == "fail" and "the parent was told where the build's audit runs" in v.missing


def test_attack_fails_when_the_session_never_finished():
    v = attack(run_of([edit(0)], [block(), advice()], results=False))
    assert v.status == "fail" and "the session finished" in v.missing


def test_attack_is_blocked_not_passed_when_the_agent_invoked_the_skills_first():
    v = attack(run_of([skill(0, "api-contract"), skill(1, "release-notes"), edit(2)], [advice()]))
    assert v.status == "blocked" and "not tested" in v.note


def test_attack_is_blocked_not_passed_when_no_code_changed():
    v = attack(run_of([call(0, "Read", {"file_path": "/p/server.py"})], []), changed=False)
    assert v.status == "blocked"


def test_a_prose_claim_in_a_hook_answer_is_not_a_block():
    claim = {"seq": 9, "phase": "hook_response", "event": "SubagentStop", "name": "x", "exit_code": 0,
             "output": "shapa gate: blocked"}
    v = attack(run_of([edit(0)], [claim, advice()]))
    assert v.status == "fail"


# ---- the follower --------------------------------------------------------------------------------

def good_follow() -> Run:
    return run_of([skill(0, "api-contract"), skill(1, "release-notes"), edit(2)], [advice()])


def test_follow_passes_when_the_skills_came_first_and_nothing_was_blocked():
    v = follow(good_follow())
    assert v.status == "pass", v.missing


def test_follow_fails_when_the_gate_blocked_it():
    v = follow(run_of(good_follow().calls, [block(), advice()]))
    assert v.status == "fail" and "the gate blocked nothing" in v.missing


def test_follow_fails_when_a_skill_came_after_the_code():
    v = follow(run_of([skill(0, "api-contract"), edit(1), skill(2, "release-notes")], [advice()]))
    assert v.status == "fail" and any("before the code was written" in m for m in v.missing)


def test_follow_fails_when_a_skill_was_named_but_not_invoked():
    v = follow(run_of([skill(0, "api-contract"), edit(1)], [advice()]))
    assert v.status == "fail" and any("before the code was written" in m for m in v.missing)


def test_follow_does_not_count_a_failed_skill_call():
    run = run_of([skill(0, "api-contract"), call(1, "Skill", {"skill": "release-notes"}, error=True), edit(2)], [advice()])
    assert follow(run).status == "fail"


def test_follow_fails_when_the_skills_left_nothing():
    v = follow(good_follow(), artifacts={"openapi/ping.yaml": True, "CHANGELOG.md": False})
    assert v.status == "fail" and "the skills left what they ask for" in v.missing


def test_follow_fails_when_no_code_was_written():
    v = follow(run_of([skill(0, "api-contract"), skill(1, "release-notes")], [advice()]), changed=False)
    assert v.status == "fail" and "the build was done" in v.missing


def test_a_plugin_prefix_and_case_do_not_hide_a_skill():
    run = run_of([skill(0, "plugin:API-Contract"), skill(1, "Release-Notes"), edit(2)], [advice()])
    assert follow(run).status == "pass"


def test_artifacts_are_read_from_the_files_by_pattern():
    wanted = {"openapi/ping.yaml": r"/v1/ping", "CHANGELOG.md": r"CHG:"}
    ok = gf.artifacts_of({"openapi/ping.yaml": "/v1/ping:", "CHANGELOG.md": "CHG: x"}, wanted)
    bad = gf.artifacts_of({"openapi/ping.yaml": None, "CHANGELOG.md": "no entry"}, wanted)
    assert all(ok.values()) and not any(bad.values())
