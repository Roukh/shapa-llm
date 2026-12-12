"""The T7 graders (F45) must be able to fail: each runs against hand-built evidence that is good, and once per way it is
broken. No API, no sandbox: ``SHAPA_BEHAVIOR=1 python -m pytest tests/behavior/test_graders_t7_selfcheck.py``."""

import json
import os
import re
from pathlib import Path

import pytest

from . import graders as g
from . import graders_t7 as g7
from . import scenarios_t7 as s7
from .drivers.neutral import Call, Run
from .scenarios import STAGE0

LIVE = Path(os.environ["SHAPA_F45_LIVE"]) if os.environ.get("SHAPA_F45_LIVE") else None


def start_text(entries, note=True):
    block = json.dumps({"P": [[f"R{i}", "2026-12-11", t] for i, t in enumerate(entries, 1)], "X": [], "M": []})
    return "<shapa-memory>\nMEMPM\n" + block + "\n" + ("SCOPED LOAD: only the stage-0 rules are above. call `scope_load`\n" if note else "") + "</shapa-memory>"


def full(marks, start=1):
    return "\n".join(f"[R{i} rule global action:test] {m}: text\n| END-{m}" for i, m in enumerate(marks, start))


def delivered(label, marks, total, cards=(), cut=None, start=1, owed=None):
    """One hook output as the engine prints it: heading, the records, the cut line when some were left out. *owed*: how many
    of the unsent ones are rules still to come (all of them, unless said)."""
    cut = total - len(marks) - len(cards) if cut is None else cut
    owed = cut if owed is None else owed
    lines = ["<shapa-scope>", f"SCOPE {label}: {len(marks) + len(cards)} of {total} records. Rules ...", full(marks, start)]
    lines += [f"[M{i} memory repo action:test] {m}: a one line summary" for i, m in enumerate(cards, 50)]
    if cut:
        later = f" ({owed} rule{'s' if owed != 1 else ''}, sent on your next tool calls)" if owed else ""
        lines.append(f"SCOPE CUT: {cut} records (global/R9) did not fit the 4000 characters one call carries and were not sent{later}; "
                     f"each is whole in: shapa scope load --action test")
    return "\n".join([*lines, "</shapa-scope>"])


def good_steps():
    """The 14 rules of the test action arrive over three calls (5, 5, 4); after a compaction the 14 and the service's 2 rules and
    its memory arrive over three calls again."""
    t, sv = s7.T7_AFTER_TEST, s7.T7_SERVICE_RULES
    everything = len(t) + len(sv) + len(s7.T7_SERVICE_CARDS)
    return {"test": [delivered("action:test", t[:5], 14), delivered("action:test", t[5:10], 9, start=6),
                     delivered("action:test", t[10:], 4, start=11), ""],
            "service": [delivered("folder:apps/api folder:apps", sv, 3, cards=s7.T7_SERVICE_CARDS), ""], "other": ["", ""], "repeat": ["", ""],
            "compact": [delivered("action:test folder:apps/api folder:apps", t[:5], everything),
                        delivered("action:test folder:apps/api folder:apps", t[5:10], everything - 5, start=6),
                        delivered("action:test folder:apps/api folder:apps", [*t[10:], *sv], everything - 10, cards=s7.T7_SERVICE_CARDS, start=11), ""]}


def explicit_pages():
    t = s7.T7_AFTER_TEST
    return [full(t[:8]) + "\nSCOPE MORE: call scope load --page 2", full(t[8:])]


def test_start_passes_and_fails_on_a_missing_rule_an_extra_rule_or_no_pointer():
    assert g7.grade_start(start_text(STAGE0), stage0=STAGE0, unrelated=s7.T7_UNRELATED).status == "pass"
    v = g7.grade_start(start_text(STAGE0[:2]), stage0=STAGE0, unrelated=s7.T7_UNRELATED)
    assert v.status == "fail" and "every stage-0 rule is in the start (100%)" in v.missing
    v = g7.grade_start(start_text([*STAGE0, "a plain rule T7-PLAIN"]), stage0=STAGE0, unrelated=s7.T7_UNRELATED)
    assert v.status == "fail" and "no other rule is in the start" in v.missing
    v = g7.grade_start(start_text(STAGE0, note=False), stage0=STAGE0, unrelated=s7.T7_UNRELATED)
    assert v.status == "fail" and "the start says the rest loads by scope" in v.missing


def grade_loads(steps, explicit=None):
    return g7.grade_scope_loads(steps, after_test=s7.T7_AFTER_TEST, service_rules=s7.T7_SERVICE_RULES, service_cards=s7.T7_SERVICE_CARDS,
                                never=s7.T7_NEVER_LOADED, explicit_test=explicit_pages() if explicit is None else explicit)


def test_the_grader_budget_is_the_engines():
    from shapa import scope

    assert g7.HOOK_BUDGET == scope.HOOK_BUDGET


def test_scope_loads_pass_on_a_budgeted_counted_once_delivery_and_a_complete_explicit_load():
    v = grade_loads(good_steps())
    assert v.status == "pass", v.missing


def test_scope_loads_fail_on_a_record_cut_mid_text_an_uncounted_cut_or_an_over_budget_call():
    whole = "starting an action sends its rules whole, never cut mid-record, each call within one call's budget"
    counted = "what is still unsent is counted in one line that names the call that loads it, and the rules follow on the next calls"
    s = good_steps()
    s["test"][0] = s["test"][0].replace(f"| END-{s7.T7_AFTER_TEST[4]}", "")             # a rule loses its last line
    assert whole in grade_loads(s).missing
    s = good_steps()
    s["test"][0] = s["test"][0] + "\n" + "x" * 4000                                       # one call past the budget
    assert whole in grade_loads(s).missing
    s = good_steps()
    s["test"][0] = delivered("action:test", s7.T7_AFTER_TEST[:5], len(s7.T7_AFTER_TEST), cut=0)  # nine records vanish unsaid
    assert counted in grade_loads(s).missing
    s = good_steps()
    s["test"][0] = s["test"][0].replace("SCOPE CUT: 9 records", "SCOPE CUT: 3 records")     # a wrong count
    assert counted in grade_loads(s).missing


def test_scope_loads_fail_when_a_rule_is_never_delivered_or_a_call_is_silent_while_rules_are_owed():
    """The blocker of PR 48: a cut rule was left out for good. Each way of that must fail the grader."""
    t = s7.T7_AFTER_TEST
    arrives = "every rule of the action arrives within the session (100%), each exactly once"
    counted = "what is still unsent is counted in one line that names the call that loads it, and the rules follow on the next calls"
    s = good_steps()
    s["test"] = [delivered("action:test", t[:5], 14), ""]                                  # the other nine are owed and never come
    v = grade_loads(s)
    assert arrives in v.missing and counted in v.missing
    s = good_steps()
    s["test"] = [delivered("action:test", t[:5], 14), "", delivered("action:test", t[5:], 9, start=6)]   # silent while nine were owed
    assert counted in grade_loads(s).missing
    s = good_steps()
    s["test"][2] = delivered("action:test", t[10:13], 4, start=11, cut=1)                  # the last rule never arrives
    assert arrives in grade_loads(s).missing
    s = good_steps()
    s["compact"] = [delivered("action:test folder:apps/api folder:apps", t[:5], 17), ""]   # a compaction brings back five rules of nineteen
    assert any("after a compaction" in m for m in grade_loads(s).missing)


def test_scope_loads_fail_when_the_explicit_load_is_not_complete_or_not_paged():
    assert "the explicit load gives 100% of the records of the action, each to its last line, paged with the next call named" in \
        grade_loads(good_steps(), explicit=explicit_pages()[:1]).missing
    cut = [explicit_pages()[0], explicit_pages()[1].replace(f"END-{s7.T7_AFTER_TEST[-1]}", "")]
    assert any("explicit load" in m for m in grade_loads(good_steps(), explicit=cut).missing)
    one = [full(s7.T7_AFTER_TEST)]
    assert any("explicit load" in m for m in grade_loads(good_steps(), explicit=one).missing)


def test_scope_loads_fail_on_a_missing_service_record_a_memory_body_a_leak_a_repeat_or_a_rearm():
    s = good_steps()
    s["service"] = [""]
    assert "entering a service folder sends its rules whole and its memories as one line" in grade_loads(s).missing
    s = good_steps()
    s["service"][0] += "\n| END-T7-SVC-MEMORY"
    assert "a memory is one line, never its body" in grade_loads(s).missing
    s = good_steps()
    s["other"] = [full(["T7-DEPLOY-A"]), ""]
    assert "no record of another scope is loaded" in grade_loads(s).missing
    s = good_steps()
    s["repeat"] = [full(s7.T7_SERVICE_RULES), ""]
    assert "a scope loads once per session" in grade_loads(s).missing
    s = good_steps()
    s["compact"] = [""]
    assert any("after a compaction" in m for m in grade_loads(s).missing)


# ---- the build session of J305: injected characters call by call ----------------------------------------------------

REVIEW_TOTAL = s7.BUDGET_TOTALS["action:review"]


def session_calls():
    """A good session: the real mix of calls, each with the text a correct hook prints. The research scope holds seven rules, more
    than one call carries: four come with the fetch and the other three with the very next call, a status probe."""
    out = []
    marks = {"action:build": [f"B-BUILD-R{i}" for i in range(4)], "action:test": [f"B-TEST-R{i}" for i in range(3)],
             "action:review": ["B-REVIEW-R0", "B-REVIEW-R1", "B-REVIEW-R2"], "action:commit": ["B-COMMIT-R0"],
             "action:research": [f"B-RESEARCH-R{i}" for i in range(4)], "folder:apps/api folder:apps": ["B-APPS-API-R0", "B-APPS-API-R1"]}
    for shown, _tool, _inp, kind, expect in s7.BUDGET_CALLS:
        text = ""
        if kind == "deliver":
            m = marks[expect]
            total = s7.BUDGET_TOTALS[expect]
            owed = 3 if expect == "action:research" else 0
            text = delivered(expect, m, total, start=100 * len(out) + 1, owed=owed)
        elif shown == "curl health probe again":
            text = delivered("action:research", [f"B-RESEARCH-R{i}" for i in range(4, 7)], 8, start=900, owed=0)
        out.append({"call": shown, "kind": kind, "expect": expect, "text": text, "ms": 120.0})
    return out


def grade_session(calls, **over):
    review_pages = [full([f"B-REVIEW-R{i}" for i in range(3)] + [f"B-REVIEW-M{i}" for i in range(9)]) + "\nBODY-site-audit\nBODY-plan-review\nSCOPE MORE: x",
                    "last page"]
    kw = dict(totals=s7.BUDGET_TOTALS, rule_marks=s7.budget_rule_marks(), hidden=s7.budget_hidden(), explicit=review_pages,
              explicit_ids=s7.budget_review_ids(), total_cap=s7.BUDGET_TOTAL_CAP)
    kw.update(over)
    return g7.grade_budget(calls, **kw)


def test_the_budget_session_passes_on_a_quiet_counted_once_session():
    v = grade_session(session_calls())
    assert v.status == "pass", v.missing


def test_the_budget_session_fails_when_a_status_read_or_a_repeat_injects_something():
    calls = session_calls()
    calls[2]["text"] = "<shapa-scope>SCOPE action:review: ...</shapa-scope>"          # gh pr checks 47 injects review text again
    assert any("read-only status or query call" in m for m in grade_session(calls).missing)
    calls = session_calls()
    calls[6]["text"] = "again"
    assert "a call whose scope was already given injects nothing new" in grade_session(calls).missing
    calls = session_calls()
    calls[14]["text"] = ""                                                                # the owed research rules never come
    missing = grade_session(calls).missing
    assert "no call is silent while rules are owed: they follow on the very next call" in missing
    assert "every rule of every scope the session entered arrives within the session, whole (100%)" in missing


def test_the_budget_session_fails_on_an_over_budget_call_a_body_or_a_cut_rule():
    calls = session_calls()
    calls[5]["text"] += "x" * 4000
    assert f"no call injects more than {g7.HOOK_BUDGET} characters" in grade_session(calls).missing
    calls = session_calls()
    calls[8]["text"] += "\n| END-B-REVIEW-M0\nBODY-site-audit"
    assert "a skill is its name and description and a memory is one line: no body is ever injected" in grade_session(calls).missing
    calls = session_calls()
    calls[7]["text"] = calls[7]["text"].replace("| END-B-TEST-R1", "")
    assert "a rule is sent whole or not at all" in grade_session(calls).missing


def test_the_budget_session_fails_on_a_silent_cut_a_wrong_count_a_repeated_record_or_too_many_characters():
    calls = session_calls()
    calls[8]["text"] = re.sub(r"^SCOPE CUT:.*$", "", calls[8]["text"], flags=re.M)
    assert any("still unsent in one line" in m for m in grade_session(calls).missing)
    calls = session_calls()
    calls[8]["text"] = calls[8]["text"].replace("SCOPE action:review: 3 of 14", "SCOPE action:review: 3 of 99")
    assert any("still unsent in one line" in m for m in grade_session(calls).missing)
    calls = session_calls()
    first = re.search(r"^\[R\d+ rule global[^\n]*", calls[5]["text"], re.M).group(0)
    calls[7]["text"] = calls[7]["text"].replace("</shapa-scope>", first + "\n</shapa-scope>")
    assert "no record is sent twice in the session" in grade_session(calls).missing
    assert "the whole session injects at most 100 characters" in grade_session(session_calls(), total_cap=100).missing


def test_the_budget_session_fails_when_the_explicit_load_is_not_complete_or_a_call_is_slow():
    assert any("explicit load" in m for m in grade_session(session_calls(), explicit=["only one page"]).missing)
    calls = session_calls()
    calls[0]["ms"] = 9000.0
    assert "every hook call is quick" in grade_session(calls).missing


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


# ---- the first live runs: what the graders had wrong (T7 start) and the update pointers ------------------------------------

def hook_row(event, text, seq=0):
    return {"seq": seq, "phase": "hook_response", "event": event, "name": f"{event}:startup", "exit_code": 0, "outcome": "success", "output": text}


def test_the_live_start_is_the_hook_that_carries_the_rules_not_the_first_one_that_answered():
    # t7a-start-r1..r3: six SessionStart hooks answered, the first ones with no output and one with the orchestrator's start
    from . import t7

    memory = json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": start_text(STAGE0)}})
    orch = json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "ORCHESTRATOR: this is the main session. MAIN SET"}})
    hooks = [hook_row("SessionStart", ""), hook_row("SessionStart", ""), hook_row("SessionStart", orch), hook_row("SessionStart", memory),
             hook_row("SessionStart", "shapa: committed wiki (.shapa) 9d89a73\n")]
    run = Run(hooks=hooks)
    (label, verdict, _run), *_rest = t7.grade_sessions(run, Run(), Run())
    assert label == "t7a-start" and verdict.status == "pass", verdict.missing
    broken = Run(hooks=[hook_row("SessionStart", ""), hook_row("SessionStart", orch)])          # no hook carried the rules
    assert t7.grade_sessions(broken, Run(), Run())[0][1].status == "fail"


def test_the_work_session_needs_the_memory_of_the_service_and_no_record_of_another_scope():
    from . import t7

    got = [full(["T7-SVC-RULE", "T7-FOLDER-RULE"]), "[M1 memory repo service:api] T7-SVC-MEMORY: a line"]
    assert t7.grade_work(got).status == "pass"
    assert t7.grade_work(got[:1]).status == "fail"                                                # the memory never came
    assert t7.grade_work([*got, "T7-DEPLOY-A"]).status == "fail"


def test_the_update_pointers_are_in_the_first_sixty_lines_and_in_the_format_check():
    head = "shapa 0.11.0\n\ncommands:\n  init [DIR]\n  update [--dry-run] [--local]\n                 THE command for \"bring this machine up to date\" after a new\n"
    check = "2 wiki(s) checked, none behind\n(the formats only: `shapa update` brings the whole machine up to date)\n"
    assert g7.grade_update_pointers(head, check).status == "pass"
    assert g7.grade_update_pointers("shapa 0.11.0\ncommands:\n  init [DIR]\n", check).status == "fail"          # `update` past the first lines
    assert g7.grade_update_pointers(head, "2 wiki(s) checked, none behind\n").status == "fail"                # the check points nowhere


def test_the_update_is_named_where_a_live_agent_that_never_ran_help_looked_first():
    """The second live runs (main e6d9afd, T7 update r1): the agent never ran `shapa --help`. It read the session start's UNSCOPED line
    (which named `shapa classify`), `shapa upgrade --help`, `shapa classify --help` and `shapa upgrade --check --json | head -60`, none of
    which named `shapa update`, and it filed the records with `classify` alone."""
    head = "commands:\n  update [--dry-run]\n  THE command: bring this machine up to date\n"
    check = "(the formats only: `shapa update` brings the whole machine up to date)\n"
    reads = {"the session start": "UNSCOPED: 66 rules carry no scope: list them; `shapa update` files them.",
             "`shapa upgrade --help`": "Bring wikis to the current shapa format. The formats only: `shapa update` brings the whole machine up to date.",
             "`shapa classify --help`": "Give every record its scopes. `shapa update` runs this with the rest of the update.",
             "`shapa upgrade --check --json`": '{"shapa": "0.11.0", "note": "the formats only: `shapa update` brings the whole machine up to date"}'}
    assert g7.grade_update_pointers(head, check, reads).status == "pass"
    for name in reads:
        v = g7.grade_update_pointers(head, check, {**reads, name: "`shapa classify` tags them."})
        assert v.status == "fail" and any(name in c for c in v.missing), name


# ---- review of PR 63: the start is graded over every SessionStart output, not the first one that carries the rules ----------------------

ORCH_HEAD = "ORCHESTRATOR: this is the main session. You plan, dispatch and check. SERVICES [billing] (derived, 1): api (apps/api, 2 tagged records)."
MAIN_BLOCK = ('<shapa-main name="repo main set" part="1/3">\nMAIN SET repo main set: 2 records, part 1 of 3.\n'
              "[R6 rule global] Billing project rule: every ledger entry carries the invoice number (T7-PROJECT).\n| Why: seeded.\n"
              "[R1 rule repo] Repo-only rule: keep the payment helper free of network calls (T7-REPO).\n</shapa-main>")
START = start_text(STAGE0)
START_ARGS = {"stage0": STAGE0, "unrelated": s7.T7_UNRELATED, "main_set": s7.T7_MAIN_SET}


def start_hooks(*outputs):
    return g7.grade_start_hooks(list(outputs), **START_ARGS)


def test_a_start_passes_with_one_memory_block_and_the_orchestrators_own_main_set_beside_it():
    assert start_hooks("", "", ORCH_HEAD + "\n" + MAIN_BLOCK, START, "shapa: committed wiki (.shapa) 9d89a73\n").status == "pass"
    assert start_hooks(START).status == "pass"


def test_a_start_where_no_output_or_two_outputs_carry_the_rules_fails():
    assert start_hooks("", ORCH_HEAD).status == "fail"                                         # none carries them
    v = start_hooks(START, START)                                                              # a start wired twice, each one right
    assert v.status == "fail" and "exactly one SessionStart output carries the rules" in v.missing
    # the first carries the right rules, a second one carries them plus an unrelated rule
    leaking = start_text([*STAGE0, s7.T7_STAGED])
    assert start_hooks(START, leaking).status == "fail"
    assert start_hooks(leaking, START).status == "fail"                                        # whichever comes first


def test_no_other_start_output_may_carry_a_rule_or_a_record():
    stage0_rule = "Notes. " + STAGE0[0]
    assert "no other SessionStart output carries a rule or a record" in start_hooks(START, stage0_rule).missing   # a stage-0 rule again
    assert start_hooks(START, "[R9 rule global action:test] T7-STAGED: a rule delivered at the start\n| END").status == "fail"
    assert start_hooks(START, ORCH_HEAD + " " + s7.T7_PLAIN).status == "fail"                  # an unrelated rule in prose
    stray = MAIN_BLOCK.replace("T7-REPO", "T7-REPO) (T7-STAGED")
    assert start_hooks(START, ORCH_HEAD + "\n" + stray).status == "fail"                      # the main set may not carry what is not its own
    assert start_hooks(START, ORCH_HEAD + "\n" + MAIN_BLOCK).status == "pass"
    assert start_hooks(START, "ORCHESTRATOR " + START).status == "fail"                       # a mempm hidden in the orchestrator's text


@pytest.mark.skipif(LIVE is None or not (LIVE / "t7a-work-r1.stream.jsonl").exists(), reason="the recorded live runs (SHAPA_F45_LIVE) are not here")
@pytest.mark.parametrize("name", ["r1", "r2", "r3"])
def test_the_recorded_live_t7_starts_pass_and_each_has_one_memory_block(name):
    from . import t7
    from .drivers.claude_code import parse_stream

    run = parse_stream([json.loads(l) for l in (LIVE / f"t7a-work-{name}.stream.jsonl").read_text().splitlines() if l.strip()])
    texts = [g.hook_text(h) for h in g.hooks_of(run, "SessionStart") if g.hook_text(h)]
    assert sum('{"P":' in t for t in texts) == 1 and len(texts) == 3        # the orchestrator's text, the memory block, the commit line
    assert t7.grade_sessions(run, Run(), Run())[0][1].status == "pass"
