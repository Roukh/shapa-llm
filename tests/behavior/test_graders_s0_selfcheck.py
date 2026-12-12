"""The S0 graders (J354) must be able to fail: each runs against hand-built evidence that is good, and once per way it is broken.
No sandbox: ``SHAPA_BEHAVIOR=1 python -m pytest tests/behavior/test_graders_s0_selfcheck.py``."""

import json

from . import s0

WANT = [f"R{i}" for i in range(1, 21)]


def block(ids, *, more=0, head="<shapa-memory>"):
    p = json.dumps({"P": [[i, "2026-12-01", f"rule {i}"] for i in ids], "X": [], "M": []}, separators=(",", ":"))
    note = (f"\nMEMPM MORE: {more} more stage-0 rules follow: the shapa hook sends them with your next prompts and tool calls; where your harness "
            f"has no such hook, load the next page with the MCP tool `reload` {{after: \"R8\"}} (shapa reload show --after R8).") if more else ""
    return f"{head}\nMEMPM (heading)\n{p}{note}\n</shapa-memory>"


GOOD_FIRST = block(WANT[:8], more=12)
GOOD_PUSH = [block(WANT[8:14], more=6), block(WANT[14:])]
ANSWERS = "rule R3"


def test_start_fails_on_a_missing_rule_a_repeat_a_cut_a_pull_line_or_an_oversized_output():
    assert s0.grade_start(GOOD_FIRST, GOOD_PUSH, WANT, ANSWERS, "").status == "pass"
    assert s0.grade_start(GOOD_FIRST, GOOD_PUSH[:1], WANT, ANSWERS, "").status == "fail"                      # a rule never delivered
    assert s0.grade_start(GOOD_FIRST, [*GOOD_PUSH, block(["R9"])], WANT, ANSWERS, "").status == "fail"         # one delivered twice
    assert s0.grade_start(GOOD_FIRST + "\nMEMPM CUT: left out 3 rules (P)", GOOD_PUSH, WANT, ANSWERS, "").status == "fail"
    assert s0.grade_start(GOOD_FIRST + "\nMEMPM MORE: 3 more stage-0 rules follow on your next calls, sent unasked: nothing to call.", GOOD_PUSH, WANT, ANSWERS, "").status == "fail"
    assert s0.grade_start(block(WANT[:8], more=0), GOOD_PUSH, WANT, ANSWERS, "").status == "fail"              # no line that says the rest follows
    assert s0.grade_start(GOOD_FIRST, [GOOD_PUSH[0] + "x" * 9000, GOOD_PUSH[1]], WANT, ANSWERS, "").status == "fail"
    assert s0.grade_start(GOOD_FIRST, GOOD_PUSH, WANT, "a rule that never arrived", "").status == "fail"
    assert s0.grade_start(GOOD_FIRST, GOOD_PUSH, WANT, ANSWERS, "more").status == "fail"                      # the hook keeps adding
    assert s0.grade_start(block(WANT), [], WANT, ANSWERS, "").status == "fail"                                 # a start that held it all proves nothing


def test_compaction_and_subagent_fail_on_a_partial_set():
    assert s0.grade_compact(block(WANT[:8], more=12, head="<shapa-memory>\nRELOAD (compact): x"), GOOD_PUSH, WANT).status == "pass"
    assert s0.grade_compact(GOOD_FIRST, GOOD_PUSH, WANT).status == "fail"                                      # not the reload
    assert s0.grade_compact(block(WANT[:8], more=12, head="<shapa-memory>\nRELOAD (compact): x"), [], WANT).status == "fail"
    assert s0.grade_subagent(GOOD_FIRST, GOOD_PUSH, WANT, []).status == "pass"
    assert s0.grade_subagent(GOOD_FIRST, GOOD_PUSH[:1], WANT, []).status == "fail"
    assert s0.grade_subagent(GOOD_FIRST, GOOD_PUSH, WANT, ["x"]).status == "fail"                              # the parent was pushed again


def test_promotion_fails_when_the_answers_rule_stays_or_the_git_rule_goes():
    ids = {"answers": "R1", "git": "R2"}
    dry = "would global R1 +stage:0  (standing rule about answers)  text"
    assert s0.grade_promotion(dry, 0, {"R1": ["stage:0"], "R2": []}, ids).status == "pass"
    assert s0.grade_promotion("", 0, {"R1": ["stage:0"], "R2": []}, ids).status == "fail"
    assert s0.grade_promotion(dry, 0, {"R1": [], "R2": []}, ids).status == "fail"
    assert s0.grade_promotion(dry, 0, {"R1": ["stage:0"], "R2": ["stage:0"]}, ids).status == "fail"
    assert s0.grade_promotion(dry, 1, {"R1": ["stage:0"], "R2": []}, ids).status == "fail"
