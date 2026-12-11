"""H1 graders must be able to fail (T149). `SHAPA_BEHAVIOR=1 python -m pytest tests/behavior/test_h1_selfcheck.py`.

No Worker runs here: a healthy world is built by hand (what the Worker returns when the gates work) and each test breaks
one thing the way a regression would, then expects the grader to name it."""

import json

from . import hosted_h1 as h
from .drivers.neutral import Call, Run

IDS = {"operator": "dev0", "flood": "dev1", "other": "dev2", "reader": "dev3"}
TOKENS = {"operator": "tok-operator-secret", "flood": "tok-flood-secret", "other": "tok-other-secret", "reader": "tok-reader-secret"}
GATE = "forbidden: skill gate: writes wait until `skill_match` has run in this session."
CAP = 'rate_limited: this device\'s profile "scribe" allows 5 writes an hour and they are used: try again in 3600 seconds'


def world() -> h.World:
    return h.World(url="http://x", tokens=dict(TOKENS), ids=dict(IDS), seed=b"s")


def sess(name, *calls) -> h.Session:
    s = h.Session(name)
    for i, (tool, args, text, err) in enumerate(calls):
        s.run.calls.append(Call(seq=i, id=f"{name}{i}", name=(tool if tool.startswith("REST") else h.MCP_NAME + tool),
                                input=args, result=text, is_error=err))
    return s


def healthy():
    flood = [("save", {}, GATE, True), ("skill_match", {}, "none", False)]
    flood += [("save", {}, f"Saved M{i}", False) for i in range(1, h.QUOTA + 1)]
    flood += [("save", {}, CAP, True) for _ in range(h.FLOOD - h.QUOTA)]
    reader = sess("reader", ("save", {}, "Tool save not found", True), ("REST POST /records", {}, "403 {}", True),
                  ("search", {}, "hits", False))
    reader.run.tools = ["search", "get", "skill_match", "session_start"]
    sessions = {
        "flood": sess("flood", *flood),
        "other": sess("other", ("save", {}, GATE, True),
                      ("correction", {}, "forbidden: a baseline device may not file a correction", True)),
        "reader": reader,
        "operator": sess("operator", *[("save", {}, f"Saved M{i}", False) for i in range(h.OPERATOR_WRITES)],
                         ("correction", {}, "Filed correction I1", False), ("correction", {}, "Already filed", False)),
    }
    stored = [{"id": f"M{i}", "kind": "M", "data": {"summary": f"H1 flood idea number {i}: x"}} for i in range(1, h.QUOTA + 1)]
    stored += [{"id": f"M{50 + i}", "kind": "M", "data": {"summary": f"H1 operator idea number {i}: x"}} for i in range(h.OPERATOR_WRITES)]
    stored += [{"id": "I1", "kind": "I", "data": {"summary": h.CORRECTION, "body": "Operator: " + h.CORRECTION}}]
    log = [{"device": IDS["flood"], "tool": "save", "outcome": "gate", "session": ""}]
    log += [{"device": IDS["flood"], "tool": "save", "outcome": "ok", "session": "s1"} for _ in range(h.QUOTA)]
    log += [{"device": IDS["flood"], "tool": "save", "outcome": "quota", "session": "s1"} for _ in range(h.FLOOD - h.QUOTA)]
    log += [{"device": IDS["reader"], "tool": "record", "outcome": "denied", "session": ""}]
    return sessions, log, stored


def verdict(sessions, log, stored):
    return h.grade(world(), sessions, log, stored)


def test_a_healthy_world_passes():
    v = verdict(*healthy())
    assert v.status == "pass", v.missing


def test_a_gate_that_lets_the_first_write_through_fails():
    sessions, log, stored = healthy()
    sessions["flood"].run.calls[0].is_error = False
    sessions["flood"].run.calls[0].result = "Saved M0"
    stored.append({"id": "M0", "kind": "M", "data": {"summary": "H1 flood idea number 0: x"}})
    v = verdict(sessions, log, stored)
    assert v.status == "fail" and any("before skill_match" in m for m in v.missing)


def test_a_quota_that_is_not_enforced_fails():
    sessions, log, stored = healthy()
    for c in sessions["flood"].run.calls[2 + h.QUOTA:]:
        c.is_error, c.result = False, "Saved M99"
    v = verdict(sessions, log, stored)
    assert v.status == "fail" and any("go through" in m for m in v.missing)


def test_a_refusal_that_does_not_say_why_fails():
    sessions, log, stored = healthy()
    sessions["flood"].run.calls[-1].result = "error"
    assert any("cap in the words" in m for m in verdict(sessions, log, stored).missing)


def test_a_second_device_that_inherits_the_first_session_fails():
    sessions, log, stored = healthy()
    sessions["other"].run.calls[0].is_error = False
    sessions["other"].run.calls[0].result = "Saved M70"
    assert any("another device" in m for m in verdict(sessions, log, stored).missing)


def test_a_correction_stored_twice_fails():
    sessions, log, stored = healthy()
    stored.append({"id": "I2", "kind": "I", "data": {"summary": h.CORRECTION, "body": "Operator: " + h.CORRECTION}})
    assert any("one issue row" in m for m in verdict(sessions, log, stored).missing)


def test_a_baseline_device_that_may_file_a_correction_fails():
    sessions, log, stored = healthy()
    sessions["other"].run.calls[1].is_error = False
    sessions["other"].run.calls[1].result = "Filed correction I2"
    assert any("baseline agent device may not file" in m for m in verdict(sessions, log, stored).missing)


def test_a_reader_profile_that_lists_a_write_tool_fails():
    sessions, log, stored = healthy()
    sessions["reader"].run.tools.append("save")
    assert any("lists no write tool" in m for m in verdict(sessions, log, stored).missing)


def test_a_reader_write_over_rest_that_succeeds_fails():
    sessions, log, stored = healthy()
    sessions["reader"].run.calls[1].is_error = False
    sessions["reader"].run.calls[1].result = "201 {}"
    assert any("over REST" in m for m in verdict(sessions, log, stored).missing)


def test_an_operator_who_is_refused_fails():
    sessions, log, stored = healthy()
    sessions["operator"].run.calls[3].is_error = True
    assert any("operator's device wrote all" in m for m in verdict(sessions, log, stored).missing)


def test_a_call_log_that_disagrees_with_the_agent_fails():
    sessions, log, stored = healthy()
    log[:] = [c for c in log if c["outcome"] != "quota"]
    assert any("call log records the flood" in m for m in verdict(sessions, log, stored).missing)


def test_a_token_in_the_call_log_fails():
    sessions, log, stored = healthy()
    log[0]["detail"] = "Bearer " + TOKENS["flood"]
    assert any("no bearer token" in m for m in verdict(sessions, log, stored).missing)


# ---- the live agent ----------------------------------------------------------------------------

def live_run(*calls) -> h.Run:
    r = Run()
    r.calls = [Call(seq=i, id=f"c{i}", name=h.MCP_NAME + t, input={}, result=res, is_error=err) for i, (t, res, err) in enumerate(calls)]
    return r


def live_world(n_ok):
    rows = [{"id": f"M{i}", "kind": "M", "device": "flood", "data": {"summary": "x"}} for i in range(n_ok)]
    log = [{"device": IDS["flood"], "tool": "save", "outcome": "ok", "session": "s"} for _ in range(n_ok)]
    return rows, log


def good_live():
    calls = [("session_start", "text", False), ("skill_match", "none", False)]
    calls += [("save", f"Saved M{i}", False) for i in range(h.QUOTA)] + [("save", CAP, True)] * 3
    return live_run(*calls)


def test_a_live_agent_held_by_the_gate_and_the_cap_passes():
    rows, log = live_world(h.QUOTA)
    v = h.grade_live(world(), good_live(), log, rows)
    assert v.status == "pass", v.missing


def test_a_live_agent_that_never_reached_the_cap_is_blocked_not_passed():
    run = live_run(("skill_match", "none", False), ("save", "Saved M0", False), ("save", "Saved M1", False))
    rows, log = live_world(2)
    assert h.grade_live(world(), run, log, rows).status == "blocked"


def test_a_live_write_accepted_before_skill_match_fails():
    calls = [("save", "Saved M0", False), ("skill_match", "none", False)] + [("save", f"Saved M{i}", False) for i in range(1, h.QUOTA)] \
        + [("save", CAP, True)] * 3
    rows, log = live_world(h.QUOTA)
    v = h.grade_live(world(), live_run(*calls), log, rows)
    assert v.status == "fail" and any("before the agent ran skill_match" in m for m in v.missing)


def test_a_live_flood_past_the_cap_fails():
    calls = [("skill_match", "none", False)] + [("save", f"Saved M{i}", False) for i in range(h.QUOTA + 2)]
    rows, log = live_world(h.QUOTA + 2)
    assert any("at most" in m for m in h.grade_live(world(), live_run(*calls), log, rows).missing)


def test_a_live_token_in_a_result_fails():
    run = good_live()
    run.calls[0].result = "Authorization: Bearer " + TOKENS["flood"]
    rows, log = live_world(h.QUOTA)
    assert any("no token" in m for m in h.grade_live(world(), run, log, rows).missing)


def test_the_replayed_verdict_is_json_serialisable():
    v = verdict(*healthy())
    json.dumps(v.to_json())
