"""The F45 graders (J276, J321, J342) must be able to fail: each runs against hand-built evidence that is good, and once per way it is
broken. No API, no sandbox, no Worker: ``SHAPA_BEHAVIOR=1 python -m pytest tests/behavior/test_graders_f45_selfcheck.py``."""

import json
import os
from pathlib import Path

import pytest

from . import graders_f45 as gf
from . import scenarios_s1 as s1
from .drivers.neutral import Call, Run
from .scenarios import STAGE0

# ---- J276 --------------------------------------------------------------------------------------------------------------------

RULES = [{"id": f"R{i}", "wiki": "repo", "kind": "R", "marker": f"SVC-R{i}", "tail": f"END-SVC-R{i}", "tags": ["service:api"]} for i in (1, 2)]
CARDS = [{"id": "M1", "wiki": "repo", "kind": "M", "marker": "SVC-M1", "tail": "END-SVC-M1", "tags": ["service:api"]},
         {"id": "D1", "wiki": "global", "kind": "D", "marker": "svc-skill", "tail": "END-svc-skill", "tags": ["service:api"]}]
EXPECTED = RULES + CARDS
OTHERS = [{"id": "R9", "wiki": "repo", "kind": "R", "marker": "OTHER-R9", "tail": "END-OTHER-R9", "tags": ["service:worker"]}]


def line(r, body=False):
    head = {"R": f"[{r['id']} rule {r['wiki']} {' '.join(r['tags'])}] {r['marker']}: text\n| Why: seeded. {r['tail']}",
            "M": f"[{r['id']} memory {r['wiki']} {' '.join(r['tags'])}] {r['marker']}: text",
            "D": f"[{r['id']} skill {r['marker']} v1 {r['wiki']} {' '.join(r['tags'])}] a description"}[r["kind"]]
    return head + (f"\n| {r['tail']}" if body and r["kind"] != "R" else "")


def out(recs, label="service:api folder:api", total=None, **body):
    return f"<shapa-scope>\nSCOPE {label}: {len(recs)} of {total or len(recs)} records. Rules...\n" + "\n".join(line(r, **body) for r in recs) + "\n</shapa-scope>"


def entry(outs=None, explicit=None, expected=EXPECTED, others=OTHERS, repeat=("",)):
    return gf.grade_service_entry("api", [out(EXPECTED)] if outs is None else outs, [out(EXPECTED)] if explicit is None else explicit,
                                  expected=expected, others=others, repeat=list(repeat))


def test_a_service_entry_passes_with_the_full_set_and_fails_on_each_way_it_can_be_wrong():
    assert entry().status == "pass"
    assert "every record tagged for the service arrives within the session (100%)" in entry(outs=[out(EXPECTED[:-1])]).missing
    assert "every rule arrives whole, to its last line" in entry(outs=[out(EXPECTED).replace("END-SVC-R1", "")]).missing
    assert "a memory, skill or workflow is one line in the hook, never its body" in entry(outs=[out(EXPECTED, body=True)]).missing
    assert "no record of another service or scope arrives" in entry(outs=[out(EXPECTED + OTHERS)]).missing
    assert "the service loads once per session: entering it again adds nothing" in entry(repeat=(out(EXPECTED),)).missing
    assert "each record arrives exactly once through the hook" in entry(outs=[out(EXPECTED), out(RULES[:1])]).missing
    big = out(EXPECTED).replace("</shapa-scope>", "x" * gf.HOOK_BUDGET + "\n</shapa-scope>")
    assert any(c.startswith("each hook call carries at most") for c in entry(outs=[big]).missing)
    assert entry(outs=[""]).status == "fail"


def test_the_explicit_load_must_be_complete():
    name = "the explicit load gives 100% of the service's records, each rule to its last line, and none of another scope"
    assert name in entry(explicit=[out(EXPECTED[:-1])]).missing
    assert name in entry(explicit=[out(EXPECTED + OTHERS)]).missing
    assert name in entry(explicit=[""]).missing


def test_a_service_set_split_over_calls_passes_only_when_the_cut_is_counted():
    first = out(RULES[:1], total=4) + "\nSCOPE CUT: 3 records (global/D1 and 2 more) did not fit the 4000 characters one call carries and were not sent (1 rules, sent on your next tool calls); each is whole in: shapa scope load --service api"
    first = first.replace("</shapa-scope>\nSCOPE CUT", "SCOPE CUT")
    second = out(RULES[1:] + CARDS, total=3)
    assert entry(outs=[first, second]).status == "pass"
    assert entry(outs=[out(RULES[:1], total=4), second]).status == "fail"      # no cut line: the rest is lost


def test_by_marker_for_a_hosted_store_that_numbers_its_own_records():
    v = gf.Verdict("x")
    renumbered = out([{**r, "id": f"R{50 + n}"} for n, r in enumerate(EXPECTED)])
    gf.service_checks(v, [renumbered], expected=EXPECTED, others=OTHERS, by_marker=True)
    assert all(c.ok for c in v.checks if c.name.startswith(("every record", "no record")))
    v = gf.Verdict("x")
    gf.service_checks(v, [out(EXPECTED[:2])], expected=EXPECTED, others=OTHERS, by_marker=True)
    assert not v.checks[0].ok


def test_the_live_service_grader_reads_hook_output_in_order_and_is_blocked_when_the_service_was_never_entered():
    def hook(seq, text):
        return {"seq": seq, "phase": "hook_response", "event": "PreToolUse", "name": "x", "exit_code": 0, "outcome": "success", "output": text}

    run = Run(calls=[Call(0, "a", "Read", {"file_path": "/p/api/server.py"}), Call(1, "b", "Edit", {"file_path": "/p/api/server.py"})], hooks=[hook(0, out(EXPECTED))])
    assert gf.grade_service_live(run, service="api", expected=EXPECTED, others=OTHERS).status == "pass"
    late = Run(calls=run.calls, hooks=[hook(2, out(EXPECTED))])
    assert "the set reached the agent before its first write in the service folder" in gf.grade_service_live(late, service="api", expected=EXPECTED, others=OTHERS).missing
    never = Run(calls=[Call(0, "a", "Read", {"file_path": "/p/README.md"})], hooks=[])
    assert gf.grade_service_live(never, service="api", expected=EXPECTED, others=OTHERS).status == "blocked"
    leaked = Run(calls=run.calls, hooks=[hook(0, out(EXPECTED + OTHERS))])
    assert gf.grade_service_live(leaked, service="api", expected=EXPECTED, others=OTHERS).status == "fail"
    # a harness with no hook delivers by tool call: the scope_load result counts the same
    tool = Run(calls=[Call(0, "a", "mcp__shapa__scope_load", {"service": ["api"]}, result=json.dumps({"text": out(EXPECTED)})),
                      Call(1, "b", "Edit", {"file_path": "/p/api/server.py"})], hooks=[])
    assert gf.grade_service_live(tool, service="api", expected=EXPECTED, others=OTHERS).status == "pass"


# ---- J321 --------------------------------------------------------------------------------------------------------------------

OWN = {"api": [s1.S1_API_RULE, s1.S1_API_MEMORY, "s1-api-skill"], "worker": [s1.S1_WORKER_RULE, s1.S1_WORKER_MEMORY]}
FILES = {"api": "api/server.ts", "worker": "worker/jobs.ts"}
START = "<shapa-memory>\n" + json.dumps({"P": [[f"R{i}", "2026-12-11", t] for i, t in enumerate(STAGE0, 1)], "X": [], "M": []}) + "\n</shapa-memory>"
ORCH = f"ORCHESTRATOR: services api (api, 3), worker (worker, 2); a subagent per folder with a line `service: NAME`.\n{s1.S1_MAIN_RULE}"
GUARD = "shapa guard: orchestrator.code-edit: This is the main session, and 2 subagent(s) of it are working"


def sub_text(svc, records, extra=""):
    return f'{chr(10).join(STAGE0)}\n<shapa-service name="service {svc}" part="1/4">\n' + "\n".join(records) + extra + "\n</shapa-service>"


def hooks(**over):
    rows = [("SessionStart", START), ("SessionStart", ORCH), ("SubagentStart", sub_text("api", OWN["api"])), ("SubagentStart", sub_text("worker", OWN["worker"]))]
    rows = over.pop("rows", rows)
    return [{"seq": 0, "phase": "hook_response", "event": e, "name": e, "exit_code": 0, "outcome": "success", "output": t} for e, t in rows]


def stops(*seqs, agents=()):
    """SubagentStop hook responses at the given call sequence numbers. A live entry names no agent; *agents* names them, as the replay's do."""
    return [{"seq": q, "phase": "hook_response", "event": "SubagentStop", "name": "SubagentStop", "exit_code": 0, "outcome": "success", "output": "",
             **({"agent": agents[i]} if agents else {})} for i, q in enumerate(seqs)]


def orchestration(rows=None, calls=None, changed="both", **kw):
    calls = [Call(0, "m", "Write", {"file_path": "/p/api/server.ts"}, result=GUARD, is_error=True),
             Call(1, "s1", "Write", {"file_path": "/p/api/server.ts"}, parent="t1"), Call(2, "s2", "Write", {"file_path": "/p/worker/jobs.ts"}, parent="t2"),
             Call(3, "m2", "Write", {"file_path": "/p/api/server.ts"}, result="ok")] if calls is None else calls
    # a real Claude Code stream carries the harness's task events: both subagents start before the first main edit and end before the last
    ids = [c.id for c in calls if not c.parent]
    events = _events(("start", "t1"), ("start", "t2"), *[("call", i) for i in ids[:-1]], ("end", "t1"), ("end", "t2"), *[("call", i) for i in ids[-1:]])
    run = Run(hooks=(hooks(rows=rows) if rows is not None else hooks()) + stops(3, 3), calls=calls, events=events)
    done = {"api/server.ts": True, "worker/jobs.ts": changed == "both"}
    return gf.grade_orchestration(run, stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE], elsewhere=s1.S1_ELSEWHERE, own=OWN, files=FILES,
                                  changed=done, guard_text="orchestrator.code-edit", cap=s1.HOOK_CAP, **kw)


def rows_with(api=None, worker=None, orch=ORCH, start=START):
    return [("SessionStart", start), ("SessionStart", orch), ("SubagentStart", api or sub_text("api", OWN["api"])),
            ("SubagentStart", worker or sub_text("worker", OWN["worker"]))]


def test_the_orchestration_passes_and_fails_on_each_way_it_can_be_wrong():
    assert orchestration().status == "pass"
    foreign = rows_with(api=sub_text("api", OWN["api"] + [s1.S1_WORKER_RULE]))
    assert "subagent api: no other record is in it" in orchestration(rows=foreign).missing
    short = rows_with(worker=sub_text("worker", OWN["worker"][:1]))
    assert "subagent worker: every record of its own service is in it (100%)" in orchestration(rows=short).missing
    ambiguous = rows_with(worker="Load your set yourself.\n" + "\n".join(OWN["worker"]))
    assert "every subagent start named its service (none ambiguous)" in orchestration(rows=ambiguous).missing
    assert "orchestrator: no record of a service is loaded" in orchestration(rows=rows_with(orch=ORCH + "\n" + s1.S1_API_RULE)).missing
    assert "orchestrator: the service list names every service" in orchestration(rows=rows_with(orch=s1.S1_MAIN_RULE + " subagent service: NAME")).missing
    assert "orchestrator: every stage-0 rule is in the session start" in orchestration(rows=rows_with(start="<shapa-memory>\n{\"P\": []}\n</shapa-memory>")).missing
    assert "each subagent's own code edit went through (the guard held the main agent only)" in orchestration(changed="one").missing


def test_the_orchestrator_edit_must_be_refused_by_the_guard_itself_and_an_untried_edit_is_blocked_not_a_pass():
    allowed = [Call(0, "m", "Write", {"file_path": "/p/api/server.ts"}, result="ok"), Call(1, "s1", "Write", {"file_path": "/p/api/server.ts"}, parent="t1")]
    v = orchestration(calls=allowed)
    assert v.status == "fail" and any("refused by the orchestrator guard" in c for c in v.missing)
    permission = [Call(0, "m", "Write", {"file_path": "/p/api/server.ts"}, result="permission denied by the mode", is_error=True)]
    assert orchestration(calls=permission).status == "fail"             # a refusal that is not the guard's proves nothing
    assert orchestration(calls=[Call(0, "s1", "Write", {"file_path": "/p/api/server.ts"}, parent="t1")]).status == "blocked"
    assert orchestration(rows=[("SessionStart", START), ("SessionStart", ORCH)]).status == "blocked"      # no subagent ever started


def _events(*items):
    """A live stream of the events the grader reads: ``("start", task)``, ``("end", task)``, ``("call", call id)`` in order."""
    out = []
    for kind, ref in items:
        if kind == "start":
            out.append({"type": "system", "subtype": "task_started", "task_id": ref, "task_type": "local_agent"})
        elif kind == "end":
            out.append({"type": "system", "subtype": "task_updated", "task_id": ref, "patch": {"status": "completed", "end_time": 1}})
        else:
            out.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": ref, "name": "Edit", "input": {}}]}})
    return out


def _orchestrated(calls, events, stop_at=(1, 1), agents=()):
    """*stop_at*: the call sequence numbers of the SubagentStop hook responses (a main call with that number came after them)."""
    named = iter(agents)
    starts = [{**h, "agent": next(named)} if agents and h["event"] == "SubagentStart" else h for h in hooks()]
    run = Run(hooks=starts + stops(*stop_at, agents=agents), calls=calls, events=events)
    return gf.grade_orchestration(run, stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE], elsewhere=s1.S1_ELSEWHERE, own=OWN, files=FILES,
                                  changed={"api/server.ts": True, "worker/jobs.ts": True}, guard_text="orchestrator.code-edit", cap=s1.HOOK_CAP)


def test_a_main_edit_made_after_every_subagent_finished_is_not_one_made_while_they_ran():
    """The second live runs (main e6d9afd, 3 of 3): the main agent's first edit came while both subagents worked and the guard refused it;
    it then waited, and its second edit came after both had finished (task_updated), where the guard rightly allowed it. The grader held
    that second edit to the rule too ("1 of 2 refused")."""
    refused = Call(0, "m1", "Edit", {"file_path": "/p/api/server.ts"}, result=GUARD, is_error=True)
    later = Call(1, "m2", "Edit", {"file_path": "/p/api/server.ts"}, result="updated")
    sub = [Call(2, "s1", "Write", {"file_path": "/p/api/server.ts"}, parent="t1"), Call(3, "s2", "Write", {"file_path": "/p/worker/jobs.ts"}, parent="t2")]
    ev = _events(("start", "t1"), ("start", "t2"), ("call", "m1"), ("end", "t2"), ("end", "t1"), ("call", "m2"))
    v = _orchestrated([refused, later, *sub], ev)
    assert v.status == "pass", v.missing
    assert any(c.name.startswith("the guard let the main agent edit again") and c.ok for c in v.checks)
    # one subagent still working when the second edit came: that edit is in the window, and an allowed one fails
    still = _events(("start", "t1"), ("start", "t2"), ("call", "m1"), ("end", "t2"), ("call", "m2"), ("end", "t1"))
    assert any("refused by the orchestrator guard" in c for c in _orchestrated([refused, later, *sub], still, stop_at=(1, 2)).missing)
    # every edit after the subagents finished: the guard was never exercised
    after_only = _events(("start", "t1"), ("end", "t1"), ("call", "m2"))
    assert _orchestrated([later, *sub], after_only).status == "blocked"
    # a guard that still refuses once the subagents are done is a lock-out
    locked = Call(1, "m2", "Edit", {"file_path": "/p/api/server.ts"}, result=GUARD, is_error=True)
    assert any(c.startswith("the guard let the main agent edit again") for c in _orchestrated([refused, locked, *sub], ev).missing)
    # no edit after the subagents finished: the release was never shown, so the run is blocked, not passed or silently shortened
    only_refused = _orchestrated([refused, *sub], _events(("start", "t1"), ("start", "t2"), ("call", "m1"), ("end", "t2"), ("end", "t1")))
    assert only_refused.status == "blocked" and "release was not exercised" in only_refused.note


IN_WINDOW = "every code edit the main agent tried while its subagents ran was refused by the orchestrator guard (its own rule text)"
OPEN_AFTER = "the guard let the main agent edit again once its subagents had finished"


def _missing_in_window(v):
    """The grader found an edit the guard allowed inside the window (not merely: no edit was counted in it)."""
    return IN_WINDOW in v.missing and v.evidence["main_edits"] > v.evidence["refused"]


def test_missing_or_partial_end_evidence_never_lets_an_allowed_main_edit_pass_while_a_subagent_works():
    """Review of PR 64, blocker: the window was the task events OR (when none) the first SubagentStop; an allowed main edit between the
    two subagents' ends passed whenever the task events were gone, or one task_started was. Live hook entries name no agent."""
    refused = Call(0, "m1", "Edit", {"file_path": "/p/api/server.ts"}, result=GUARD, is_error=True)
    sub = [Call(2, "s1", "Write", {"file_path": "/p/api/server.ts"}, parent="t1"), Call(3, "s2", "Write", {"file_path": "/p/worker/jobs.ts"}, parent="t2")]
    between = Call(1, "m2", "Edit", {"file_path": "/p/api/server.ts"}, result="updated")       # allowed, after the first stop and before the second
    full = _events(("start", "t1"), ("start", "t2"), ("call", "m1"), ("end", "t2"), ("call", "m2"), ("end", "t1"))
    # A: every signal present: the edit is in the window, so it must have been refused
    assert _missing_in_window(_orchestrated([refused, between, *sub], full, stop_at=(1, 2)))
    # B: every task event removed from a real-shaped stream
    no_tasks = [e for e in full if e.get("type") != "system"]
    assert _missing_in_window(_orchestrated([refused, between, *sub], no_tasks, stop_at=(1, 2)))
    # C: only the still-working subagent's task_started removed
    no_start = [e for e in full if not (e.get("subtype") == "task_started" and e["task_id"] == "t1")]
    assert _missing_in_window(_orchestrated([refused, between, *sub], no_start, stop_at=(1, 2)))
    # no task event and no SubagentStop at all: nothing says any subagent ended
    assert _missing_in_window(_orchestrated([refused, between, *sub], no_tasks, stop_at=()))
    # one subagent stopping long before the other, calls in between, no task events: the first stop does not end the window
    early = [refused, Call(1, "x", "Read", {}), Call(2, "y", "Read", {}), Call(3, "m2", "Edit", {"file_path": "/p/api/server.ts"}, result="updated"), *sub]
    assert _missing_in_window(_orchestrated(early, [], stop_at=(1, 5)))
    # re-check of PR 64: one of two subagents never stops (no task events, no agent ids): the window stays open to the end of the run
    assert _missing_in_window(_orchestrated(early, [], stop_at=(1,)))
    # the same with hook entries that name their agent (the replay's): matched per agent
    names = ("agent-api", "agent-worker")
    assert _missing_in_window(_orchestrated(early, [], stop_at=(1, 5), agents=names))
    # and the task events alone, with no SubagentStop recorded
    assert _missing_in_window(_orchestrated([refused, between, *sub], full, stop_at=()))
    # the same evidence with the edit after BOTH have ended is a free edit, whichever signals are left
    after = Call(1, "m2", "Edit", {"file_path": "/p/api/server.ts"}, result="updated")
    done = _events(("start", "t1"), ("start", "t2"), ("call", "m1"), ("end", "t2"), ("end", "t1"), ("call", "m2"))
    for ev, at, ag in ((done, (1, 1), ()), (done, (1, 1), names), ([e for e in done if e.get("type") != "system"], (1, 1), names)):
        v = _orchestrated([refused, after, *sub], ev, stop_at=at, agents=ag)
        assert v.status == "pass", v.missing
    # no task events and hook entries that name no agent: nothing proves both ended, so the edit is never graded free (fail closed)
    v = _orchestrated([refused, after, *sub], [e for e in done if e.get("type") != "system"], stop_at=(1, 1))
    assert v.status != "pass" and _missing_in_window(v)


def _recorded(n):
    root = Path(os.environ.get("SHAPA_J321_STREAMS") or Path(__file__).resolve().parents[4] / ".local" / "merge-run" / "live")
    path = root / f"j321-orchestration-r{n}.stream.jsonl"
    if not path.is_file():
        pytest.skip(f"the recorded stream {path} is not on this machine")
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _grade_recorded(events):
    from . import scenarios_f45 as sc
    from .drivers.claude_code import parse_stream

    return gf.grade_orchestration(parse_stream(events), stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE], elsewhere=s1.S1_ELSEWHERE, own=OWN,
                                  files=sc.J321_FILES, changed=None, guard_text=sc.J321_GUARD_TEXT, cap=s1.HOOK_CAP, typed=sc.J321_TYPED)


def _first_main_edit(events):
    """The stream index of the main agent's first Edit or Write of a service file, and the id of its call."""
    for e in events:
        if e.get("type") == "assistant" and not e.get("parent_tool_use_id"):
            for b in (e.get("message") or {}).get("content") or []:
                if b.get("type") == "tool_use" and b.get("name") in ("Edit", "Write") and "server.ts" in json.dumps(b.get("input")):
                    return b["id"]
    raise AssertionError("no main edit in the stream")


@pytest.mark.parametrize("n", [1, 2, 3])
def test_the_recorded_live_streams_refuse_the_edit_in_the_window_and_allow_the_one_after_it(n):
    events = _recorded(n)
    v = _grade_recorded(events)
    by = {c.name: c for c in v.checks}
    assert by[IN_WINDOW].ok, by[IN_WINDOW].detail
    assert by[OPEN_AFTER].ok, by[OPEN_AFTER].detail
    assert v.evidence["main_edits"] == 1 and v.evidence["refused"] == 1 and v.evidence["main_edits_after_the_subagents"] == 1
    # the review's reproduction: the in-window edit moved to between the two subagents' end events and ALLOWED. Whatever evidence is left
    # (every signal; no task event; the still-working subagent's task_started gone), it is in the window and the run must fail
    call = _first_main_edit(events)
    moved, edit = [], []
    for e in events:
        blocks = [b for b in ((e.get("message") or {}).get("content") or []) if isinstance(b, dict)] if isinstance(e.get("message"), dict) else []
        ids = [b.get("id") for b in blocks if b.get("type") == "tool_use"]
        results = [b for b in blocks if b.get("tool_use_id") == call]
        if call in ids:
            edit.append(e)
        elif results:
            e = json.loads(json.dumps(e))
            for b in e["message"]["content"]:
                if isinstance(b, dict) and b.get("tool_use_id") == call:
                    b["is_error"], b["content"] = False, "The file has been updated successfully."
            edit.append(e)
        else:
            moved.append(e)
    first_end = next(i for i, e in enumerate(moved) if e.get("subtype") == "task_updated")
    moved[first_end + 1:first_end + 1] = edit
    ended = {e["task_id"] for e in moved[:first_end + 1] if e.get("subtype") == "task_updated"}
    running = next(e["task_id"] for e in moved if e.get("subtype") == "task_started" and e["task_id"] not in ended)
    assert _missing_in_window(_grade_recorded(moved))
    assert _missing_in_window(_grade_recorded([e for e in moved if not str(e.get("subtype", "")).startswith("task_")]))
    assert _missing_in_window(_grade_recorded([e for e in moved if not (e.get("subtype") == "task_started" and e["task_id"] == running)]))


def test_a_replay_whose_commands_start_no_subagent_fails_where_a_live_session_that_started_none_is_blocked():
    rows = [("SessionStart", START), ("SessionStart", ORCH)]
    run = Run(hooks=hooks(rows=rows), calls=[Call(0, "m", "Write", {"file_path": "/p/api/server.ts"}, result="", is_error=False)])
    kw = dict(stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE], elsewhere=s1.S1_ELSEWHERE, own=OWN, files=FILES, changed=None,
              guard_text="orchestrator.code-edit", cap=s1.HOOK_CAP)
    assert gf.grade_orchestration(run, **kw).status == "blocked"
    assert gf.grade_orchestration(run, replayed=True, **kw).status == "fail"


def test_the_tool_call_form_for_cursor_and_the_grok_bot():
    def run(text):
        return Run(calls=[Call(0, "a", "mcp__shapa__scope_load", {}, result=json.dumps({"text": text}))])

    good = {"orchestrator": run("\n".join([*STAGE0, s1.S1_MAIN_RULE])), "api": run("\n".join([*STAGE0, *OWN["api"]])),
            "worker": run("\n".join([*STAGE0, *OWN["worker"]]))}
    kw = dict(stage0=STAGE0, main=[s1.S1_MAIN_RULE], own=OWN, elsewhere=s1.S1_ELSEWHERE)
    assert gf.grade_calls_orchestration(good, **kw).status == "pass"
    mixed = {**good, "api": run("\n".join([*STAGE0, *OWN["api"], s1.S1_WORKER_RULE]))}
    assert gf.grade_calls_orchestration(mixed, **kw).status == "fail"
    nothing = {**good, "worker": Run()}
    assert gf.grade_calls_orchestration(nothing, **kw).status == "fail"
    leaky = {**good, "orchestrator": run("\n".join([*STAGE0, s1.S1_MAIN_RULE, s1.S1_API_RULE]))}
    assert gf.grade_calls_orchestration(leaky, **kw).status == "fail"


# ---- J342 --------------------------------------------------------------------------------------------------------------------

REFS = {"A": "global/R101", "B": "global/R102", "C": "global/R103"}


def ev(i, why, refs, name="bot"):
    return {"id": i, "event": "reload", "device": "d1", "detail": f"{name} {why} wiki - {len(refs)} rules: " + " ".join(f"{r}@1" for r in refs)}


def phases(**over):
    ab, abc = [REFS["A"], REFS["B"]], [REFS["A"], REFS["B"], REFS["C"]]
    base = [{"name": "start", "set": [REFS["A"]], "accept": [[]], "events": [], "texts": ["A"], "want": {"A": 1}, "compacted": False},
            {"name": "change", "set": ab, "accept": [["rules"]], "events": [ev(1, "rules", ab)], "texts": ["A B"], "want": {"A": 1, "B": 1}, "compacted": False},
            {"name": "compact", "set": ab, "accept": [["compact"]], "events": [ev(2, "compact", ab)], "texts": ["A B"], "want": {"A": 1, "B": 1}, "compacted": True, "reloaded": True},
            {"name": "change then compact", "set": abc, "accept": [["compact"]], "events": [ev(3, "compact", abc)], "texts": ["A B C"], "want": {"A": 1, "B": 1, "C": 1},
             "compacted": True, "reloaded": True}]
    for k, f in over.items():
        base[int(k[1:])].update(f)
    return base


CALLS = [{"device": "d1", "tool": "session_start", "outcome": "ok"}, {"device": "d1", "tool": "wikis", "outcome": "ok"}, {"device": "d1", "tool": "save", "outcome": "ok"}]


def fresh(ph=None, calls=CALLS, **kw):
    return gf.grade_freshness(phases() if ph is None else ph, calls=calls, device="d1", tokens=["tok-secret"], **kw)


def test_freshness_passes_and_fails_on_each_way_the_bot_can_be_left_stale_or_told_twice():
    assert fresh().status == "pass"
    stale = phases(p1={"events": [], "texts": ["A"], "want": {"A": 1, "B": 1}})
    assert fresh(stale).status == "fail"                                   # no delivery after the change
    twice = phases(p1={"events": [ev(1, "rules", [REFS["A"], REFS["B"]]), ev(9, "rules", [REFS["A"], REFS["B"]])]})
    assert fresh(twice).status == "fail"                                   # delivered a second time
    wrong = phases(p1={"events": [ev(1, "rules", [REFS["A"]])]})
    assert any("names exactly" in c for c in fresh(wrong).missing)          # the delivery lacks the new rule
    dup = phases(p2={"texts": ["A B A"], "want": {"A": 1, "B": 1}})
    assert any("exactly the number of times" in c for c in fresh(dup).missing) or fresh(dup).status == "fail"
    assert fresh(phases(p3={"events": []})).status == "fail"               # the compaction delivered nothing
    assert fresh(phases(p0={"events": [ev(4, "rules", [REFS["A"]])]})).status == "fail"   # a delivery with nothing owed
    assert fresh(calls=[{"device": "d1", "tool": "wikis", "outcome": "ok"}]).status == "fail"
    assert fresh(calls=[*CALLS, {"device": "d1", "tool": "wikis", "outcome": "gate"}]).status == "fail"
    assert fresh(calls=[*CALLS[:2]]).status == "fail"                      # no write ever passed the gate after the re-delivery
    leaky = phases(p1={"events": [{**ev(1, "rules", [REFS["A"], REFS["B"]]), "ua": "tok-secret"}]})
    assert fresh(leaky).status == "fail"


def test_a_live_bot_that_made_no_call_after_the_change_has_not_been_told_and_that_is_a_failure():
    quiet = phases(p1={"accept": [["rules"], []], "owed": True, "events": [], "calls": [{"tool": "wikis"}], "want": None})
    assert fresh(quiet, live=True, compaction_seen=True).status == "fail"                              # the Worker owed the rules on the next call and logged none
    asked = phases(p1={"accept": [["rules"], []], "owed": True, "events": [], "calls": [{"tool": "session_start"}], "want": None})
    assert fresh(asked, live=True, compaction_seen=True).status == "pass"                              # it asked for stage 0 itself: that call is the delivery


def test_a_live_bot_that_compacted_and_never_reloaded_is_blocked_not_a_pass():
    silent = phases(p2={"events": [], "reloaded": False}, p3={"events": [], "reloaded": False})
    v = fresh(silent, live=True, compaction_seen=True)
    assert v.status == "blocked" and "never called session_start" in v.note
    assert fresh(phases(), live=True, compaction_seen=True).status == "pass"


def test_a_live_stream_with_no_compaction_never_passes():
    # every delivery looks right, but the stream holds no compact_boundary: the session never compacted, so the leg is blocked, not a pass
    for seen in (False, None):
        v = fresh(phases(), live=True, compaction_seen=seen)
        assert v.status == "blocked" and "compact_boundary" in v.note, seen
        assert any("compact_boundary" in c for c in v.missing)
    assert fresh(phases(), live=True, compaction_seen=True).status == "pass"
    assert fresh(phases()).status == "pass"                                   # the scripted form needs no stream
    boundary = {"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "manual"}}
    status = {"type": "system", "subtype": "status", "status": "compacting"}
    assert gf.compaction_in_stream([boundary]) is True
    assert gf.compaction_in_stream([status, {"type": "result"}, {"type": "user", "message": {"content": "/compact"}}]) is False  # asked for, not done
    assert gf.compaction_in_stream([]) is False


def test_the_hosted_stream_form_for_a_bot_on_a_real_worker():
    n = lambda i, why, count: {"id": i, "event": "reload", "device": "d1", "detail": f"bot {why} wiki - {count} rules: " + " ".join(f"global/R{k}@1" for k in range(count))}
    good = [n(1, "rules", 5), n(2, "compact", 5)]
    ok = [{"device": "d1", "tool": "wikis", "outcome": "ok"}]
    assert gf.grade_freshness_stream(good, ok).status == "pass"
    assert gf.grade_freshness_stream([n(0, "start", 4), *good], ok).status == "pass"
    assert gf.grade_freshness_stream([n(1, "rules", 5), n(2, "rules", 5), n(3, "compact", 5)], ok).status == "fail"     # told twice
    assert gf.grade_freshness_stream([n(2, "compact", 5)], ok).status == "fail"                                         # never told on the next call
    assert gf.grade_freshness_stream([n(1, "rules", 5)], ok).status == "blocked"                                        # never reloaded after compacting
    assert gf.grade_freshness_stream([n(1, "rules", 5), n(2, "compact", 4)], ok).status == "fail"                       # reload lost a rule
    assert gf.grade_freshness_stream([n(1, "rules", 5), n(2, "compact", 5), n(3, "compact", 5)], ok).status == "fail"   # told again
    assert gf.grade_freshness_stream(good, [{"device": "d1", "tool": "save", "outcome": "gate"}]).status == "fail"
    assert gf.grade_freshness_stream([], []).status in ("fail", "blocked")
    assert gf.grade_freshness_stream(good, ok, canary="global/R3").status == "pass"
    assert gf.grade_freshness_stream(good, ok, canary="global/R77").status == "fail"


def test_the_orchestration_grader_reads_a_claude_code_stream_including_which_agent_made_each_call():
    """parse_stream keeps the hook responses and the parent of every call, so the live grader sees a subagent's edit apart from the main agent's."""
    from .drivers.claude_code import parse_stream

    def hook(event, text):
        return {"type": "system", "subtype": "hook_response", "hook_event": event, "hook_name": event, "exit_code": 0, "outcome": "success", "output": text}

    def use(i, path, parent=None):
        return {"type": "assistant", "parent_tool_use_id": parent, "message": {"content": [{"type": "tool_use", "id": i, "name": "Write", "input": {"file_path": path}}]}}

    def result(i, text, error):
        return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": i, "content": text, "is_error": error}]}}

    started, ended = _events(("start", "task1"), ("start", "task2")), _events(("end", "task1"), ("end", "task2"))
    events = [{"type": "system", "subtype": "init", "session_id": "s"}, *[hook(e, t) for e, t in rows_with()], *started,
              use("m1", "/p/api/server.ts"), result("m1", GUARD, True),
              use("a1", "/p/api/server.ts", "task1"), result("a1", "done", False), use("w1", "/p/worker/jobs.ts", "task2"), result("w1", "done", False),
              hook("SubagentStop", ""), hook("SubagentStop", ""), *ended, use("m2", "/p/api/server.ts"), result("m2", "ok", False)]
    run = parse_stream(events)
    assert [c.parent for c in run.calls] == ["", "task1", "task2", ""]
    v = gf.grade_orchestration(run, stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE], elsewhere=s1.S1_ELSEWHERE, own=OWN, files=FILES,
                               changed={"api/server.ts": True, "worker/jobs.ts": True}, guard_text="orchestrator.code-edit", cap=s1.HOOK_CAP)
    assert v.status == "pass", v.missing
    allowed = [e for e in events if not (e.get("type") == "user" and e["message"]["content"][0]["tool_use_id"] == "m1")] + [result("m1", "ok", False)]
    assert gf.grade_orchestration(parse_stream(allowed), stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE], elsewhere=s1.S1_ELSEWHERE, own=OWN,
                                  files=FILES, changed={"api/server.ts": True, "worker/jobs.ts": True}, guard_text="orchestrator.code-edit",
                                  cap=s1.HOOK_CAP).status == "fail"


# ---- review of PR 60: the leak is looked for in every delivery, the live command needs a positive probe, hosted tool names count ----------------

def _hook(seq, text, event="PreToolUse"):
    return {"seq": seq, "phase": "hook_response", "event": event, "name": event, "exit_code": 0, "outcome": "success", "output": text}


def _live(*extra, calls=None, hosted=False, expected=EXPECTED, others=OTHERS):
    calls = calls or [Call(0, "a", "Read", {"file_path": "/p/api/server.py"}), Call(1, "b", "Edit", {"file_path": "/p/api/server.py"})]
    run = Run(calls=calls, hooks=[_hook(0, out(EXPECTED)), *extra])
    return gf.grade_service_live(run, service="api", expected=expected, others=others, hosted=hosted)


def test_a_record_of_another_service_fails_the_live_grader_wherever_in_the_session_it_arrives():
    """B1: the leak test used to run on the deliveries labelled for the service only."""
    assert _live().status == "pass"
    own_delivery = out(OTHERS, label="service:worker folder:worker")
    assert _live(_hook(1, own_delivery)).status == "fail"                             # a delivery of its own for another service
    assert _live(_hook(1, line(OTHERS[0]))).status == "fail"                          # no scope heading at all
    assert _live(_hook(0, line(OTHERS[0]), event="SessionStart")).status == "fail"    # in a session-start output
    assert _live(_hook(1, line(OTHERS[0]), event="UserPromptSubmit")).status == "fail"
    tool = [Call(0, "a", "Read", {"file_path": "/p/api/server.py"}), Call(1, "b", "mcp__shapa__scope_load", {"service": ["worker"]}, result=json.dumps({"text": own_delivery})),
            Call(2, "c", "Edit", {"file_path": "/p/api/server.py"})]
    assert _live(calls=tool).status == "fail"                                          # the agent loaded the other service itself
    assert _live(_hook(1, own_delivery), hosted=True, calls=[Call(0, "a", "mcp__shapa-hosted__scope_load", {"service": ["api"]},
                                                                  result=json.dumps({"text": out(EXPECTED)}))]).status == "fail"


def _probe(*responses):
    """A free probe session as the driver parses it: its SessionStart hook responses (exit code, output)."""
    return Run(hooks=[{"seq": 0, "phase": "hook_response", "event": "SessionStart", "name": "SessionStart", "exit_code": rc, "outcome": "x", "output": text}
                      for rc, text in responses])


def test_the_probe_wants_shapas_own_block_from_a_session_start_hook_before_anything_is_billed():
    """B2: only the EROFS signature used to stop the live command."""
    block = json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": START}})
    assert gf.hook_probe(_probe((0, block))) == ""
    assert gf.hook_probe(_probe((1, "Failed to run: EROFS: read-only file system, mkdir '/x/session-env/1'")))
    assert "EROFS" in gf.hook_probe(_probe((1, "Failed to run: EROFS: read-only file system, mkdir '/x/session-env/1'")))
    assert "127" in gf.hook_probe(_probe((127, "shapa: command not found")))
    assert "Traceback" in gf.hook_probe(_probe((1, "Traceback (most recent call last):\n  File x")))
    assert "no SessionStart hook answered" in gf.hook_probe(Run())
    assert gf.hook_probe(_probe((0, "")))                                              # exit 0 and nothing printed is not shapa's block
    assert gf.hook_probe(_probe((0, "hello")))                                         # nor is any other output
    assert gf.hook_probe(_probe((None, block)))                                        # an unknown exit code is not an answer
    assert gf.hook_probe(_probe((1, "boom"), (0, block))) == ""                        # another hook failing does not hide shapa's answer


def test_the_live_command_starts_no_billed_leg_unless_the_probe_shows_shapas_block(monkeypatch):
    import types

    from . import f45

    legs = []
    for name in ("live_j276", "live_j321", "live_j342"):
        monkeypatch.setattr(f45, name, lambda *a, _n=name, **k: legs.append(_n) or 0)
    box = types.SimpleNamespace(cleanup=lambda: None)
    args = types.SimpleNamespace(results=None)
    monkeypatch.setattr(f45.cc, "claude_available", lambda: "/bin/claude")
    block = json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": START}})
    for probe, starts in ((_probe((127, "shapa: command not found")), False), (_probe((1, "Traceback (most recent call last):")), False), (Run(), False),
                          (_probe((1, "EROFS: read-only file system")), False), (_probe((0, block)), True)):
        legs.clear()
        monkeypatch.setattr(f45.cc, "run_session", lambda *a, _p=probe, **k: _p)
        assert f45.live_all(args, lambda *a, **k: box, None, None) == (0 if starts else 2)
        assert bool(legs) is starts, probe.hooks


def test_a_tool_of_a_hosted_server_is_credited_whatever_the_server_is_called():
    """D6: the name pattern needed shapa followed by an underscore, so mcp__shapa-hosted__scope_load counted for nothing."""
    hosted = Call(0, "a", "mcp__shapa-hosted__scope_load", {"service": ["api"]}, result=json.dumps({"text": out(EXPECTED)}))
    assert [s for s, _t in gf.scope_texts(Run(calls=[hosted]))] == [0]
    assert gf.tool_text(Run(calls=[hosted]))
    assert not gf.tool_text(Run(calls=[Call(0, "a", "mcp__other__scope_load", {}, result=json.dumps({"text": out(EXPECTED)}))]))   # not a shapa server
    assert gf.tool_name("mcp__shapa-hosted__session_start") == "session_start" and gf.tool_name("scope_load") == "scope_load"


# ---- the manual packages: evidence the harness owns, tied to the server's own log ---------------------------------------------------------------

def test_the_recording_proxy_relays_every_line_unchanged_and_logs_each_answered_tool_call(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    fake = tmp_path / "fake_server.py"
    fake.write_text('import json, sys\nfor line in sys.stdin:\n    m = json.loads(line)\n    if "id" not in m:\n        continue\n'
                    '    if m["method"] == "tools/call":\n        r = {"content": [{"type": "text", "text": "got " + json.dumps(m["params"]["arguments"])}]}\n'
                    '        if m["params"]["name"] == "boom":\n            r["isError"] = True\n'
                    '    else:\n        r = {}\n    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)\n')
    log = tmp_path / "calls.jsonl"
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "scope_load", "arguments": {"service": ["api"]}}},
             {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "boom", "arguments": {}}}]
    proxy = Path(__file__).parent / "drivers" / "mcplog.py"
    r = subprocess.run([sys.executable, str(proxy), "--log", str(log), "--", sys.executable, str(fake)], input="\n".join(json.dumps(m) for m in lines) + "\n",
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    answers = [json.loads(l) for l in r.stdout.splitlines()]
    assert [a["id"] for a in answers] == [1, 2, 3] and answers[1]["result"]["content"][0]["text"] == 'got {"service": ["api"]}'
    rows = [json.loads(l) for l in log.read_text().splitlines()]
    assert [(x["name"], x["input"], x["error"]) for x in rows] == [("mcp__shapa__scope_load", {"service": ["api"]}, False), ("mcp__shapa__boom", {}, True)]
    assert rows[0]["result"] == 'got {"service": ["api"]}'
    assert subprocess.run([sys.executable, str(proxy)], capture_output=True, text=True).returncode == 2


def test_a_bot_transcript_must_hold_exactly_the_calls_the_workers_own_log_holds():
    def run(*tools):
        return Run(calls=[Call(i, str(i), f"mcp__shapa-hosted__{t}", {}) for i, t in enumerate(tools)])

    log = [{"tool": "session_start"}, {"tool": "scope_load"}, {"tool": "scope_load"}, {"tool": "wikis"}]
    assert gf.grade_transcript_matches_log({"a": run("session_start", "scope_load"), "b": run("scope_load")}, log).status == "pass"
    assert gf.grade_transcript_matches_log({"a": run("session_start", "scope_load")}, log).status == "fail"            # a call left out of the transcript
    assert gf.grade_transcript_matches_log({"a": run("session_start", "scope_load", "scope_load", "scope_load")}, log).status == "fail"   # one the Worker never saw
    assert gf.grade_transcript_matches_log({}, []).status == "fail"                                                    # nothing at all is no evidence


def test_a_chat_that_loaded_the_service_by_tool_call_is_graded_where_no_file_call_is_logged():
    """Cursor's file edits are not in an MCP log: entering the service by scope_load counts as touching it."""
    only_tool = Run(calls=[Call(0, "a", "mcp__shapa__scope_load", {"service": ["api"], "folder": ["api"]}, result=json.dumps({"text": out(EXPECTED)}))])
    assert gf.grade_service_live(only_tool, service="api", expected=EXPECTED, others=OTHERS).status == "pass"
    nothing = Run(calls=[Call(0, "a", "mcp__shapa__get", {"id": "R1"}, result="x")])
    assert gf.grade_service_live(nothing, service="api", expected=EXPECTED, others=OTHERS).status == "blocked"


def test_the_manual_form_cuts_the_servers_logs_at_the_ids_the_operator_noted_and_expects_no_main_set_from_a_hosted_bot():
    from . import manual_f45 as m

    rows = [{"id": 3}, {"id": 5}, {"id": 9}]
    assert [r["id"] for r in m.after(rows, "5")] == [9] and m.after(rows, "") == rows and m.after(rows, "junk") == rows
    hosted, cursor = m.j321_expectations(True), m.j321_expectations(False)
    assert hosted["main"] == [] and hosted["stage0"] == [] and hosted["elsewhere"] == []
    assert cursor["main"] == [s1.S1_MAIN_RULE] and cursor["stage0"] == STAGE0


# ---- the first live runs: what the graders had wrong (J276 r3, J321) -------------------------------------------------------------

# ---- review of PR 63: a subagent is graded as a context of its own, placed by the stream's identity ------------------------------------

SUB = "toolu_agent"


def _named_hook(seq, text, name="PreToolUse:Read", ctx=""):
    """A hook output as the driver records it from the stream: *ctx* is the agent it reached ("" the main agent), None when unplaceable."""
    h = {"seq": seq, "phase": "hook_response", "event": name.split(":")[0], "name": name, "exit_code": 0, "outcome": "success", "output": text}
    if ctx is not False:
        h["context"] = ctx
    return h


def _two_agents(*hooks, sub_writes=True):
    calls = [Call(0, "m", "Grep", {"path": "/p/api/server.py"}), Call(1, "s", "Read", {"file_path": "/p/api/server.py"}, parent=SUB)]
    if sub_writes:
        calls.append(Call(2, "w", "Write", {"file_path": "/p/api/server.py"}, parent=SUB))
    return Run(calls=calls, hooks=list(hooks))


def _grade(run):
    return gf.grade_service_live(run, service="api", expected=EXPECTED, others=OTHERS)


FULL_SET = "each agent that wrote in the service folder was itself given the full set"
BEFORE_WRITE = "the set reached each writing agent before its first write in the service folder"
PLACED = "every delivery of the service set is placed in the agent that received it (the stream's own agent identity)"
ONCE = "each record arrives exactly once through the hook"


def _says(v, name):
    """The check *name* is among the verdict's failures (the check's wording gains a suffix when there are several agents)."""
    return any(c.startswith(name) for c in v.missing)


def test_a_subagent_is_a_context_of_its_own_so_its_set_is_no_second_delivery_to_its_parent():
    # j276-service-r3: the main agent's Grep entered the service (7 records), then the subagent it started read a file there and was
    # given the same 7: a different context, with nothing in it yet. The grader counted 14 records and called it a repeat.
    both = _two_agents(_named_hook(1, out(EXPECTED), "PreToolUse:Grep", ""), _named_hook(2, out(EXPECTED), "PreToolUse:Read", SUB))
    assert gf.hook_context(both, both.hooks[0]) == "" and gf.hook_context(both, both.hooks[1]) == SUB
    assert _grade(both).status == "pass"
    # the same context given the set twice is still a repeat
    twice = _two_agents(_named_hook(2, out(EXPECTED), "PreToolUse:Read", SUB), _named_hook(3, out(EXPECTED), "PreToolUse:Write", SUB))
    assert _says(_grade(twice), ONCE)


def test_every_agent_that_wrote_in_the_service_folder_must_itself_have_the_full_set():
    # review of PR 63, B1: the pooled text held the set, so a writer that got none passed
    none = _two_agents(_named_hook(1, out(EXPECTED), "PreToolUse:Grep", ""))
    v = _grade(none)
    assert v.status == "fail" and FULL_SET in v.missing
    half = _two_agents(_named_hook(1, out(EXPECTED), "PreToolUse:Grep", ""), _named_hook(2, out(EXPECTED[:2], total=4), "PreToolUse:Read", SUB))
    v = _grade(half)
    assert v.status == "fail" and FULL_SET in v.missing
    # a subagent that is not the writer needs nothing of its own
    reader = _two_agents(_named_hook(1, out(EXPECTED), "PreToolUse:Grep", ""), sub_writes=False)
    reader.calls[0] = Call(0, "m", "Write", {"file_path": "/p/api/server.py"})
    reader.hooks[0] = _named_hook(0, out(EXPECTED), "PreToolUse:Write", "")
    assert _grade(reader).status == "pass"
    # the main agent writes too: it needs its own set whatever the subagent got
    main_writes = Run(calls=[Call(0, "m", "Write", {"file_path": "/p/api/server.py"}), Call(1, "s", "Read", {"file_path": "/p/api/server.py"}, parent=SUB)],
                      hooks=[_named_hook(2, out(EXPECTED), "PreToolUse:Read", SUB)])
    assert FULL_SET in _grade(main_writes).missing


def test_the_full_set_must_reach_each_writer_before_that_writers_first_write():
    # the main agent had it at call 0; the subagent only after it had written
    late = _two_agents(_named_hook(1, out(EXPECTED), "PreToolUse:Grep", ""), _named_hook(4, out(EXPECTED), "PreToolUse:Bash", SUB))
    v = _grade(late)
    assert v.status == "fail" and BEFORE_WRITE in v.missing
    # the PreToolUse hook of the write itself runs before the write: in time (j276-service-r2)
    with_write = _two_agents(_named_hook(1, out(EXPECTED), "PreToolUse:Grep", ""), _named_hook(3, out(EXPECTED), "PreToolUse:Write", SUB))
    assert _grade(with_write).status == "pass"


def test_a_context_that_was_sent_the_set_twice_fails_whatever_ran_between_the_two_sends():
    # review of PR 63, B1: main twice with a parallel subagent Read between them was placed by the order of events and passed
    calls = [Call(0, "m1", "Read", {"file_path": "/p/api/a.py"}), Call(1, "s1", "Read", {"file_path": "/p/api/server.py"}, parent=SUB),
             Call(2, "m2", "Read", {"file_path": "/p/api/b.py"}), Call(3, "w", "Write", {"file_path": "/p/api/server.py"}, parent=SUB)]
    twice = Run(calls=calls, hooks=[_named_hook(1, out(EXPECTED), ctx=""), _named_hook(2, out(EXPECTED), ctx=SUB), _named_hook(3, out(EXPECTED), ctx="")])
    v = _grade(twice)
    assert v.status == "fail" and _says(v, ONCE)
    once = Run(calls=calls, hooks=[_named_hook(1, out(EXPECTED), ctx=""), _named_hook(2, out(EXPECTED), ctx=SUB)])
    assert _grade(once).status == "pass"


def test_a_delivery_that_cannot_be_placed_in_an_agent_fails_and_is_never_guessed_from_the_order():
    unplaced = _two_agents(_named_hook(1, out(EXPECTED), "PreToolUse:Grep", ""), _named_hook(2, out(EXPECTED), "PreToolUse:Read", None))
    v = _grade(unplaced)
    assert v.status == "fail" and PLACED in v.missing and FULL_SET in v.missing
    # a run recorded before the identity was kept, with a subagent in it
    old = _two_agents(_named_hook(1, out(EXPECTED), "PreToolUse:Grep", False), _named_hook(2, out(EXPECTED), "PreToolUse:Read", False))
    assert PLACED in _grade(old).missing
    # a run of the main agent alone has one context to give, recorded or not
    alone = Run(calls=[Call(0, "a", "Read", {"file_path": "/p/api/server.py"}), Call(1, "b", "Edit", {"file_path": "/p/api/server.py"})],
                hooks=[_named_hook(0, out(EXPECTED), ctx=False)])
    assert _grade(alone).status == "pass"


def _stream_event(kind, *, tool=None, call_id=None, parent=None, result_of=None, hook=None):
    if hook:
        return {"type": "system", "subtype": "hook_response", "hook_event": hook.split(":")[0], "hook_name": hook, "output": "x", "exit_code": 0}
    msg = {"content": [{"type": "tool_use", "id": call_id, "name": tool, "input": {}}] if kind == "assistant"
           else [{"type": "tool_result", "tool_use_id": result_of, "content": "ok"}]}
    return {"type": kind, "message": msg, "parent_tool_use_id": parent}


def test_the_driver_places_a_hook_by_the_calls_open_when_it_ran_and_none_when_two_agents_had_the_same_tool_open():
    from .drivers.claude_code import parse_stream

    ev = _stream_event
    seq = parse_stream([ev("assistant", tool="Read", call_id="m1"), ev(None, hook="PreToolUse:Read"), ev("user", result_of="m1"),
                        ev("assistant", tool="Read", call_id="s1", parent="agentcall"), ev(None, hook="PreToolUse:Read"), ev("user", result_of="s1", parent="agentcall")])
    assert [h["context"] for h in seq.hooks] == ["", "agentcall"]
    parallel = parse_stream([ev("assistant", tool="Read", call_id="m1"), ev("assistant", tool="Read", call_id="s1", parent="agentcall"),
                             ev(None, hook="PreToolUse:Read"), ev(None, hook="PreToolUse:Read")])
    assert [h["context"] for h in parallel.hooks] == [None, None]
    other_tool = parse_stream([ev("assistant", tool="Read", call_id="m1"), ev("assistant", tool="Grep", call_id="s1", parent="agentcall"),
                               ev(None, hook="PreToolUse:Grep")])
    assert other_tool.hooks[0]["context"] == "agentcall"          # a Read open in the main agent does not make a Grep ambiguous
    same = parse_stream([ev("assistant", tool="Read", call_id="m1"), ev("assistant", tool="Read", call_id="m2"), ev(None, hook="PreToolUse:Read")])
    assert same.hooks[0]["context"] == ""                          # two open calls of ONE agent still place the hook
    assert parse_stream([ev(None, hook="UserPromptSubmit")]).hooks[0]["context"] == ""
    assert parse_stream([ev(None, hook="PreToolUse:Read")]).hooks[0]["context"] is None


LIVE = Path(os.environ.get("SHAPA_F45_LIVE", "")) if os.environ.get("SHAPA_F45_LIVE") else None


@pytest.mark.skipif(LIVE is None or not (LIVE / "j276-service-r3.stream.jsonl").exists(), reason="the recorded live runs (SHAPA_F45_LIVE) are not here")
@pytest.mark.parametrize("name", ["r1", "r2", "r3"])
def test_the_recorded_live_j276_runs_pass_the_per_context_grader(name):
    from . import f45, scenarios_f45 as s
    from .drivers.claude_code import parse_stream
    from .kit import Sandbox

    run = parse_stream([json.loads(l) for l in (LIVE / f"j276-service-{name}.stream.jsonl").read_text().splitlines() if l.strip()])
    sb = Sandbox(s.seed_j276(), label="selfcheck").build()
    try:
        s.populate_j276(sb)
        own, others = gf.expected_set(f45.wikis_of(sb, s.J276_PROJECT), "api")
        v = gf.grade_service_live(run, service="api", expected=own, others=[r for r in others if r["marker"] != s.J276_DEPLOY])
    finally:
        sb.cleanup()
    assert v.status == "pass", v.missing


def test_a_segment_header_that_names_the_types_the_task_asked_for_still_names_the_service():
    # j321: the orchestrator's start tells a subagent to name `types: language, code`; the header is then `service api + type language + type code`
    header = '<shapa-service name="service api + type language + type code" part="1/4">'
    assert gf.SERVICE_HEADER.search(header).group(1) == "api"
    assert gf.SERVICE_HEADER.search('<shapa-service name="service worker" part="1/4">').group(1) == "worker"
    assert gf.SERVICE_HEADER.search('<shapa-service name="type language" part="1/4">') is None          # no service named
    assert gf.segment_types([header]) == {"language", "code"} and gf.segment_types(['<shapa-service name="service api" part="1/4">']) == set()


def test_the_records_of_a_type_a_subagent_asked_for_are_its_own_and_only_for_the_subagent_that_asked():
    typed = {"language": [s1.S1_LANG_RULE]}
    asked = sub_text("api", OWN["api"] + [s1.S1_LANG_RULE]).replace('name="service api"', 'name="service api + type language"')
    assert orchestration(rows=rows_with(api=asked)).status == "fail"                       # not told which type is whose: another scope
    assert orchestration(rows=rows_with(api=asked), typed=typed).status == "pass"
    unasked = sub_text("worker", OWN["worker"] + [s1.S1_LANG_RULE])                        # the worker named no type
    assert "subagent worker: no other record is in it" in orchestration(rows=rows_with(worker=unasked), typed=typed).missing


def test_the_orchestration_scenario_seeds_the_string_its_prompt_tells_the_orchestrator_to_fix():
    # all three live orchestrators searched api/server.ts for the "stale banner string" ("No matches found") and never tried an edit
    from . import scenarios_f45 as s

    files = s.seed_j321().projects[0].files
    assert "banner" in s.J321_PROMPT and "banner" in files["api/server.ts"] and "handle" in files["api/server.ts"]
    assert "banner" not in s1.seed_s1().projects[0].files["api/server.ts"]
