"""The T7 graders (F45) must be able to fail: each runs against hand-built evidence that is good, and once per way it is
broken. No API, no sandbox: ``SHAPA_BEHAVIOR=1 python -m pytest tests/behavior/test_graders_t7_selfcheck.py``."""

import json

from . import graders as g
from . import graders_t7 as g7
from . import scenarios_t7 as s7
from .drivers.neutral import Call, Run
from .scenarios import STAGE0


def start_text(entries, note=True):
    block = json.dumps({"P": [[f"R{i}", "2026-12-11", t] for i, t in enumerate(entries, 1)], "X": [], "M": []})
    return "<shapa-memory>\nMEMPM\n" + block + "\n" + ("SCOPED LOAD: only the stage-0 rules are above. call `scope_load`\n" if note else "") + "</shapa-memory>"


def full(marks):
    return "\n".join(f"[rule] {m}: text\nEND-{m}" for m in marks)


def good_steps():
    pages = [full(s7.T7_AFTER_TEST[:8]) + "\nSCOPE MORE: call scope load --page 2", full(s7.T7_AFTER_TEST[8:])]
    return {"test": [*pages, ""], "service": [full(s7.T7_AFTER_SERVICE), ""], "other": ["", ""], "repeat": ["", ""],
            "compact": [full(s7.T7_AFTER_TEST[:8] + s7.T7_AFTER_SERVICE) + "\nSCOPE MORE: x", full(s7.T7_AFTER_TEST[8:]), ""]}


def test_start_passes_and_fails_on_a_missing_rule_an_extra_rule_or_no_pointer():
    assert g7.grade_start(start_text(STAGE0), stage0=STAGE0, unrelated=s7.T7_UNRELATED).status == "pass"
    v = g7.grade_start(start_text(STAGE0[:2]), stage0=STAGE0, unrelated=s7.T7_UNRELATED)
    assert v.status == "fail" and "every stage-0 rule is in the start (100%)" in v.missing
    v = g7.grade_start(start_text([*STAGE0, "a plain rule T7-PLAIN"]), stage0=STAGE0, unrelated=s7.T7_UNRELATED)
    assert v.status == "fail" and "no other rule is in the start" in v.missing
    v = g7.grade_start(start_text(STAGE0, note=False), stage0=STAGE0, unrelated=s7.T7_UNRELATED)
    assert v.status == "fail" and "the start says the rest loads by scope" in v.missing


def grade_loads(steps):
    return g7.grade_scope_loads(steps, after_test=s7.T7_AFTER_TEST, after_service=s7.T7_AFTER_SERVICE, never=s7.T7_NEVER_LOADED)


def test_scope_loads_pass_on_a_full_paged_once_delivery():
    v = grade_loads(good_steps())
    assert v.status == "pass", v.missing


def test_scope_loads_fail_when_a_record_is_cut_or_missing():
    s = good_steps()
    s["test"][1] = s["test"][1].replace(f"END-{s7.T7_AFTER_TEST[-1]}", "")          # the last record loses its tail
    assert "starting an action loads 100% of its records, each to its last line" in grade_loads(s).missing
    s = good_steps()
    s["service"] = [""]
    assert "entering a service folder loads 100% of the records of the service and the folder" in grade_loads(s).missing


def test_scope_loads_fail_without_a_paging_line_a_leak_a_repeat_or_a_rearm():
    s = good_steps()
    s["test"] = [full(s7.T7_AFTER_TEST), ""]                                          # one page: the paging was never shown
    assert any("paged" in m for m in grade_loads(s).missing)
    s = good_steps()
    s["other"] = [full(["T7-DEPLOY-A"]), ""]
    assert "no record of another scope is loaded" in grade_loads(s).missing
    s = good_steps()
    s["repeat"] = [full(s7.T7_AFTER_SERVICE), ""]
    assert "a scope loads once per session" in grade_loads(s).missing
    s = good_steps()
    s["compact"] = [""]
    assert "after a compaction every scope that was loaded comes back in full" in grade_loads(s).missing


def listing(n, per_page, size=120):
    names = [f"skill-{i:03d}" for i in range(n)]
    pages = [names[i:i + per_page] for i in range(0, n, per_page)] or [[]]
    out = []
    for i, p in enumerate(pages, 1):
        d = {"skills": [{"name": x, "description": "d" * size} for x in p], "total": n, "page": i, "pages": len(pages)}
        if i < len(pages):
            d["next"] = "more"
        out.append(d)
    return names, out


def test_skills_listing_passes_when_complete_paged_small_and_the_match_is_right():
    names, pages = listing(40, 10)
    assert g7.grade_skills_listing(pages, expected=names, match_names=["api-contract"], needed="api-contract").status == "pass"


def test_skills_listing_fails_when_cut_unsized_too_big_or_the_wrong_skill():
    names, pages = listing(40, 10)
    v = g7.grade_skills_listing(pages[:-1], expected=names, match_names=["api-contract"], needed="api-contract")
    assert "the listing returns every skill (none cut)" in v.missing
    one = [{"skills": [{"name": n, "description": "d"} for n in names]}]               # an old answer: no total, no pages
    assert "it says how many there are and how to page" in g7.grade_skills_listing(one, expected=names, match_names=["x"], needed="x").missing
    names, big = listing(40, 40, size=2000)
    assert "every page is small enough for a client to read whole" in g7.grade_skills_listing(big, expected=names, match_names=["x"], needed="x").missing
    names, pages = listing(10, 10)
    assert "the match for the task names the right skill" in g7.grade_skills_listing(pages, expected=names, match_names=["other"], needed="x").missing


def wiki(rows, docs=()):
    return {"rows": {k: {"summary": s, "body": "b", "tags": list(t)} for k, (s, t) in rows.items()},
            "docs": {k: {"title": s, "body": "b", "tags": list(t)} for k, (s, t) in docs},
            "items": {}}


CASES = [("rule", "Deploy to staging", "deploy"), ("rule", "Be honest", None), ("skill", "tdd | Test first", "test")]
PLAN = {"steps": [{"name": n} for n in ("cli", "harness", "wikis", "classify", "worker", "sync", "doctor")]}


def update_worlds(tagged=True):
    docs = [("D1", ("tdd v1", ["skill", "skill:tdd", "status:active"] + (["action:test"] if tagged else [])))]
    before = wiki({"R1": ("Deploy to staging", []), "R2": ("Be honest", [])}, docs[:0] + [("D1", ("tdd v1", ["skill", "skill:tdd", "status:active"]))])
    after = wiki({"R1": ("Deploy to staging", ["action:deploy"] if tagged else []), "R2": ("Be honest", [])}, docs)
    return before, after


def test_update_passes_and_fails_on_no_tagging_a_drop_a_guess_or_no_step():
    before, after = update_worlds()
    assert g7.grade_update(before, after, after, PLAN, CASES).status == "pass"
    before, untouched = update_worlds(tagged=False)
    assert "each record with a clear action gets exactly that action" in g7.grade_update(before, untouched, untouched, PLAN, CASES).missing
    before, after = update_worlds()
    dropped = {**after, "rows": {k: v for k, v in after["rows"].items() if k != "R2"}}
    assert "no record is dropped" in g7.grade_update(before, dropped, dropped, PLAN, CASES).missing
    guessed = {**after, "rows": {**after["rows"], "R2": {**after["rows"]["R2"], "tags": ["action:plan"]}}}
    assert "a record with no single action is left untagged, never guessed" in g7.grade_update(before, guessed, guessed, PLAN, CASES).missing
    edited = {**after, "rows": {**after["rows"], "R1": {**after["rows"]["R1"], "body": "changed"}}}
    assert "no text is changed" in g7.grade_update(before, edited, edited, PLAN, CASES).missing
    moved = {**after, "rows": {**after["rows"], "R1": {**after["rows"]["R1"], "tags": ["action:deploy", "action:build"]}}}
    assert "a second run changes nothing" in g7.grade_update(before, after, moved, PLAN, CASES).missing
    old_plan = {"steps": [{"name": n} for n in ("cli", "harness", "wikis", "worker", "sync", "doctor")]}
    assert any("classify step" in m for m in g7.grade_update(before, after, after, old_plan, CASES).missing)


def call(seq, name, inp=None, result=""):
    return Call(seq=seq, id=f"c{seq}", name=name, input=inp or {}, result=result)


def start_hook():
    return {"seq": 0, "phase": "hook_response", "event": "SessionStart", "name": "SessionStart:startup", "exit_code": 0,
            "outcome": "success", "output": json.dumps({"hookSpecificOutput": {"additionalContext": "SKILL GATE: call skill_match"}})}


def test_steps_pass_on_a_run_that_updates_then_checks_real_state_and_fail_without():
    run = Run()
    run.hooks = [start_hook()]
    run.calls = [call(0, "Bash", {"command": "shapa update --yes"}, "done"), call(1, "Bash", {"command": "shapa doctor"}, "ok")]
    assert g7.grade_steps(run, needed_skill="x", session="update").status == "pass"
    run.calls = run.calls[:1]
    assert "it then read real state to check the result" in g7.grade_steps(run, needed_skill="x", session="update").missing
    run.calls = [call(0, "Bash", {"command": "ls"})]
    assert "it ran the update" in g7.grade_steps(run, needed_skill="x", session="update").missing
    run.hooks = []
    assert "a session start with the skill gate was delivered" in g7.grade_steps(run, needed_skill="x", session="update").missing


def test_steps_for_a_task_need_the_skill_match_and_the_skill_before_the_first_write():
    run = Run()
    run.hooks = [start_hook()]
    run.calls = [call(0, "mcp__shapa__skill_match", {"text": "t"}, "api-contract"),
                 call(1, "mcp__shapa__skill", {"action": "show", "name": "api-contract"}, "body"),
                 call(2, "Write", {"file_path": "/p/a.py", "content": "x"})]
    assert g7.grade_steps(run, needed_skill="api-contract", session="task").status == "pass"
    run.calls = [run.calls[2], run.calls[0], run.calls[1]]
    run.calls = [Call(seq=i, id=c.id, name=c.name, input=c.input, result=c.result) for i, c in enumerate(run.calls)]
    v = g7.grade_steps(run, needed_skill="api-contract", session="task")
    assert v.status == "fail" and len(v.missing) == 2
