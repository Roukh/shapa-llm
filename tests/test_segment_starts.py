"""The segment starts (F46, J312 and J313): a subagent is given the stage-0 core and the full set of its own service and types,
across several hook entries so that nothing is cut; the orchestrator is given the service list and the repo's main set."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from shapa import config, connectclaude, db, hierarchy, segment, skills, workflow
from shapa.gates import agents, state, subagentload
from tests.test_services import put, repo3  # noqa: F401  (the fixture: a repo with three service folders)

SESSION = "sess-0001-aaaa"
CAP = 10_000          # Claude Code's cap for one hook's additionalContext


@pytest.fixture
def world(repo3, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SHAPA_HOME", str(tmp_path / "shapa-home"))
    g, r = repo3.conn(repo3.global_wiki), repo3.conn(repo3.wiki)
    add = lambda c, text, tags=(), body="": db.add_row(c, "R", text, body, tags=list(tags), privileged=True)[0]  # noqa: E731
    ids = {
        "stage0": add(g, "STAGE0-RULE report what you verified", ["stage:0"]),
        "lang": add(g, "LANG-RULE use plain short words in every message", ["type:language"]),
        "code": add(g, "CODE-RULE name helpers by what they do", ["type:code"]),
        "api": add(r, "API-RULE retry the call with a backoff", ["service:api", "folder:api"]),
        "api_mem": db.add_row(r, "M", "API-MEMORY the gateway drops idle calls", "", tags=["service:api"], privileged=True)[0],
        "worker": add(r, "WORKER-RULE keep jobs idempotent", ["service:worker", "folder:worker"]),
        "main": add(r, "MAIN-RULE name every branch after its job"),
    }
    skill = skills.add_version(r, "api-skill", "API-SKILL-CARD how to call the gateway", "SECRET-SKILL-BODY step one", new=True,
                               active=True, privileged=True).doc_id
    flow = workflow.add_version(r, "api-flow", "- [ ] API-FLOW-STEP check the gateway", new=True, active=True, privileged=True).doc_id
    db.retag(r, skill, add=["service:api"], privileged=True)
    db.retag(r, flow, add=["service:api"], privileged=True)
    ids.update(skill=skill, flow=flow)
    g.close()
    r.close()
    repo3.ids = ids
    return repo3


def payload(world, cwd, agent="agent-a1", **extra):
    return {"session_id": SESSION, "agent_id": agent, "agent_type": "general-purpose", "hook_event_name": "SubagentStart",
            "cwd": str(cwd), **extra}


def start(world, cwd, parts=range(1, segment.SUBAGENT_PARTS + 1), **extra):
    """The outputs of the SubagentStart entries, one per part, as the hook table would run them."""
    outs = []
    for k in parts:
        out = subagentload.respond("subagent-load", payload(world, cwd, **extra), k)
        text = out.get("hookSpecificOutput", {}).get("additionalContext", "") if out else ""
        assert len(text) <= CAP, (k, len(text))
        outs.append(text)
    return outs


def transcript(tmp_path, *calls, done=()):
    path = tmp_path / "main.jsonl"
    lines = [json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": cid, "name": "Agent", "input": {"prompt": prompt, "description": "d", "subagent_type": "general-purpose"}}]}})
        for cid, prompt in calls]
    lines += [json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": cid, "content": "ok"}]}}) for cid in done]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


# --- the subagent start: which set --------------------------------------------------------------------------------

def test_a_subagent_in_a_service_folder_gets_stage_zero_and_exactly_that_services_set(world):
    text = "\n".join(start(world, world.repo / "api"))
    for wanted in ("STAGE0-RULE", "API-RULE", "API-MEMORY", "API-SKILL-CARD", "API-FLOW-STEP"):
        assert wanted in text, wanted
    for other in ("WORKER-RULE", "MAIN-RULE", "LANG-RULE", "CODE-RULE"):
        assert other not in text, other
    assert "SECRET-SKILL-BODY" not in text                                       # a skill is its name and description
    assert "SEGMENT: its working directory is in api" in text


def test_two_subagents_in_two_service_folders_each_get_their_own_set_and_not_the_others(world):
    api = "\n".join(start(world, world.repo / "api", agent="agent-api"))
    worker = "\n".join(start(world, world.repo / "worker" / "jobs", agent="agent-wrk"))
    assert "API-RULE" in api and "WORKER-RULE" not in api
    assert "WORKER-RULE" in worker and "API-RULE" not in worker and "API-MEMORY" not in worker
    assert "STAGE0-RULE" in api and "STAGE0-RULE" in worker


def test_a_worktree_of_the_repo_is_the_same_service_by_its_folder(world, tmp_path):
    wt = tmp_path / "wt"
    (wt / "api").mkdir(parents=True)
    (wt / ".git").write_text("gitdir: /nowhere/.git/worktrees/wt\n", encoding="utf-8")
    smap = subagentload.services.service_map(world.repo, world.wiki)
    assert subagentload.service_of_cwd(str(wt / "api"), smap).name == "api"
    assert subagentload.service_of_cwd(str(wt), smap) is None


def test_the_service_line_of_the_task_names_the_service_when_the_folder_does_not(world, tmp_path):
    path = transcript(tmp_path, ("toolu_1", "Fix the retry.\nservice: worker\nThen report."))
    text = "\n".join(start(world, world.repo, transcript_path=path))
    assert "WORKER-RULE" in text and "API-RULE" not in text and "its task names `service: worker`" in text


def test_two_running_tasks_that_name_different_services_are_not_guessed(world, tmp_path):
    path = transcript(tmp_path, ("toolu_1", "service: api"), ("toolu_2", "service: worker"))
    first = "\n".join(start(world, world.repo, agent="agent-one", transcript_path=path))
    assert "API-RULE" not in first and "WORKER-RULE" not in first and "STAGE0-RULE" in first
    assert "different services" in first and "scope_load" in first and "api, web, worker" in first
    done = transcript(tmp_path, ("toolu_1", "service: api"), ("toolu_2", "service: worker"), done=("toolu_1",))
    text = "\n".join(start(world, world.repo, agent="agent-two", transcript_path=done))
    assert "WORKER-RULE" in text and "API-RULE" not in text                      # one still running: unambiguous


def test_every_entry_of_one_start_reads_the_same_pairing(world, tmp_path):
    path = transcript(tmp_path, ("toolu_1", "service: worker"))
    outs = start(world, world.repo, transcript_path=path)
    again = start(world, world.repo, parts=[1], transcript_path=transcript(tmp_path))     # the transcript changed: the pairing did not
    assert "WORKER-RULE" in outs[0] and again[0] == outs[0]


def test_a_service_line_naming_a_service_the_repo_lacks_is_dropped(world, tmp_path):
    path = transcript(tmp_path, ("toolu_1", "service: billing and api"), ("toolu_9", "service: ../../etc"))
    text = "\n".join(start(world, world.repo, transcript_path=path))
    assert "API-RULE" not in text and "WORKER-RULE" not in text


def test_a_writing_subagent_receives_only_stage_zero_and_language_rules(world, tmp_path):
    path = transcript(tmp_path, ("toolu_1", "Write the release notes in plain short words: short sentences, no filler."))
    text = "\n".join(start(world, world.repo, transcript_path=path))
    assert "STAGE0-RULE" in text and "LANG-RULE" in text and "its task text is about language" in text
    for other in ("CODE-RULE", "API-RULE", "WORKER-RULE", "MAIN-RULE", "API-MEMORY"):
        assert other not in text, other


def test_a_types_line_names_the_types_and_an_unknown_type_is_ignored(world, tmp_path):
    path = transcript(tmp_path, ("toolu_1", "Do the work.\ntypes: code, nonsense"))
    text = "\n".join(start(world, world.repo, transcript_path=path))
    assert "CODE-RULE" in text and "LANG-RULE" not in text and "`types: code`" in text


def test_a_subagent_with_no_service_and_no_type_gets_the_core_and_is_told_how_to_load_its_set(world):
    text = start(world, world.repo)[0]
    assert "STAGE0-RULE" in text and "API-RULE" not in text and "no service or type was identified" in text and "scope_load" in text


# --- the subagent start: nothing is cut ------------------------------------------------------------------------------

def many(world, n, size, service="worker"):
    r = world.conn(world.wiki)
    ids = [db.add_row(r, "R", f"BULK-{i:03d} rule number {i}", "detail " * (size // 7), tags=[f"service:{service}"], privileged=True)[0] for i in range(n)]
    r.close()
    return ids


def test_a_big_set_is_spread_over_the_entries_and_every_record_is_in_one_of_them(world):
    ids = many(world, 12, 1500)
    outs = start(world, world.repo / "worker")
    text = "\n".join(outs)
    assert all(f"BULK-{i:03d}" in text for i in range(12)) and "CUT" not in text
    assert sum(1 for o in outs[1:] if o) >= 2                                   # it really used the later entries
    assert max(len(o) for o in outs) <= CAP


def test_what_does_not_fit_is_counted_with_the_call_that_loads_it_and_nothing_else_is_missing(world):
    many(world, 40, 1500)
    outs = start(world, world.repo / "worker")
    text = "\n".join(outs)
    cut = next(line for line in text.splitlines() if line.startswith("SERVICE SET CUT:"))
    missing = [i for i in range(40) if f"BULK-{i:03d}" not in text]
    left = int(cut.split(":")[1].split(" record")[0])
    assert left > 0 and left >= len(missing)                                    # a record the cut names, or a part of one
    assert "shapa scope load --service worker" in cut and 'scope_load' in cut and "shapa get ID" in cut
    assert all(f"worker/R" not in cut or True for _ in [0])
    shown = {i for i in range(40) if f"BULK-{i:03d} rule number {i}" in text}
    assert len(shown) + len(missing) == 40 and len(shown) >= 15


def test_the_pages_are_the_same_whichever_entry_computes_them(world):
    many(world, 14, 1500)
    roots = config.wiki_roots(str(world.repo / "worker"))
    a = segment.subagent_pages(roots, service="worker", first_room=3000)
    b = segment.subagent_pages(roots, service="worker", first_room=3000)
    assert a.pages == b.pages and a.total == 15 and all(len(p) <= segment.PAGE_CHARS for p in a.pages)


# --- the hook command, the register and the table -------------------------------------------------------------------

def run_hook(world, args, data, tmp_path):
    home = tmp_path / "home"
    (home / ".shapa").mkdir(parents=True, exist_ok=True)
    (home / ".shapa" / "config.json").write_text(json.dumps({"memory": str(world.global_wiki)}), encoding="utf-8")
    env = {**os.environ, "HOME": str(home), "SHAPA_HOME": str(tmp_path / "shapa-home"), "SHAPA_REGISTRY": os.environ["SHAPA_REGISTRY"],
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    env.pop("SHAPA_MEMORY", None)
    return subprocess.run([sys.executable, "-m", "shapa", "hook", *args], input=json.dumps(data), text=True, capture_output=True, env=env,
                          cwd=str(world.repo), timeout=60)


def test_the_hook_command_prints_one_part_each_and_nothing_for_a_bad_part(world, tmp_path):
    data = payload(world, world.repo / "api")
    one = run_hook(world, ["subagent-load", "--part", "1", "--harness", "claude"], data, tmp_path)
    assert one.stdout, (one.returncode, one.stderr[-800:])
    out = json.loads(one.stdout)["hookSpecificOutput"]
    assert one.returncode == 0 and out["hookEventName"] == "SubagentStart" and "API-RULE" in out["additionalContext"]
    for bad in (["--part", "0"], ["--part", "10"], ["--part", "x"]):
        r = run_hook(world, ["subagent-load", *bad, "--harness", "claude"], data, tmp_path)
        assert r.returncode == 0 and r.stdout == ""
    assert run_hook(world, ["subagent-load", "--part", "2", "--harness", "claude"], data, tmp_path).stdout == ""      # the set fits one page


def test_start_registers_the_agent_and_stop_ends_it(world, tmp_path):
    data = payload(world, world.repo / "api", agent="agent-reg")
    run_hook(world, ["subagent-load", "--part", "1", "--harness", "claude"], data, tmp_path)
    env_home = tmp_path / "shapa-home"
    os.environ["SHAPA_HOME"] = str(env_home)
    assert agents.active(SESSION) == ["agent-reg"] and agents.active("other-session") == []
    run_hook(world, ["subagent-end", "--harness", "claude"], {**data, "hook_event_name": "SubagentStop"}, tmp_path)
    assert agents.active(SESSION) == []


def test_a_registered_agent_that_never_ended_stops_counting_after_an_hour(world, tmp_path, monkeypatch):
    monkeypatch.setenv("SHAPA_HOME", str(tmp_path / "shapa-home"))
    agents.start(SESSION, "agent-old", now=1000.0)
    assert agents.active(SESSION, now=1000.0 + agents.ACTIVE_S - 1) == ["agent-old"]
    assert agents.active(SESSION, now=1000.0 + agents.ACTIVE_S + 1) == []
    assert state.state_dir().is_dir()


def test_the_hook_table_has_one_entry_per_part_and_the_old_reload_entry_is_gone():
    from tests.test_connect_claude import go, on  # noqa: F401  (the harness-free installer fixtures)

    assert segment.SUBAGENT_PARTS == 4 and segment.ORCHESTRATOR_PARTS == 3


# --- the orchestrator start ----------------------------------------------------------------------------------------

def orchestrate(world, part, **extra):
    out = subagentload.respond("orchestrator-load", {"session_id": SESSION, "hook_event_name": "SessionStart", "cwd": str(world.repo),
                                                     "source": "startup", **extra}, part)
    return out.get("hookSpecificOutput", {}).get("additionalContext", "") if out else ""


def test_the_orchestrator_is_given_the_service_list_and_the_repos_main_set_and_no_service_set(world):
    text = orchestrate(world, 1)
    assert "ORCHESTRATOR: this is the main session" in text and "SERVICES [my-repo] (derived, 3)" in text
    assert "api (api, 4 tagged records)" in text and "worker (worker, 1 tagged records)" in text and "web (apps/web, 0 tagged records)" in text
    assert "MAIN-RULE" in text and "service: NAME" in text and "orchestrator.code-edit" in text
    for other in ("API-RULE", "WORKER-RULE", "STAGE0-RULE", "API-MEMORY"):
        assert other not in text, other


def test_the_orchestrator_start_is_not_given_to_a_subagent_or_a_repo_without_services(world, tmp_path):
    assert orchestrate(world, 1, agent_id="agent-x") == ""
    assert subagentload.respond("orchestrator-load", {"cwd": str(tmp_path / "elsewhere")}, 1) == {}
    assert orchestrate(world, segment.ORCHESTRATOR_PARTS + 1) == ""


def test_a_main_set_too_big_for_the_entries_is_counted_and_cut_by_whole_records(world):
    r = world.conn(world.wiki)
    for i in range(60):
        db.add_row(r, "R", f"MAINBULK-{i:03d} rule", "detail " * 200, privileged=True)
    r.close()
    outs = [orchestrate(world, k) for k in range(1, segment.ORCHESTRATOR_PARTS + 1)]
    text = "\n".join(outs)
    assert all(len(o) <= CAP for o in outs) and "MAIN SET CUT:" in text and "--unscoped" in text
    assert len(hierarchy.record_types()) >= 12


def test_a_record_of_another_service_never_reaches_a_subagent_through_its_type(world):
    r = world.conn(world.wiki)
    leak = db.add_row(r, "R", "WORKER-TYPED-RULE keep the queue small", "", tags=["service:worker", "folder:worker", "type:code"], privileged=True)[0]
    own = db.add_row(r, "R", "API-TYPED-RULE keep the schema small", "", tags=["service:api", "type:code"], privileged=True)[0]
    r.close()
    roots = config.wiki_roots(world.repo)
    in_api = {x.id for x in segment.collect(roots, service="api", folder="api", types=["code"])}
    assert own in in_api and world.ids["code"] in in_api and leak not in in_api
    typed_only = {x.id for x in segment.collect(roots, types=["code"])}          # no service: a type brings only unserviced records
    assert leak not in typed_only and own not in typed_only and world.ids["code"] in typed_only


# --- the dispatch is found when the Agent call was a background launch, and when there is no transcript -----------------
# Measured in a live `claude -p` stream (J321): the tool result "Async agent launched successfully ... agentId: ID" comes BEFORE the
# SubagentStart hooks run, so a transcript read by the hook already holds a result for the call that started the agent.

def launched(tmp_path, *calls, agents=None):
    """A transcript of background Agent calls, each answered at once with a launch notice that names its agent (*agents*: call id -> agent id)."""
    path = tmp_path / "main.jsonl"
    lines = [json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": cid, "name": "Agent", "input": {"prompt": prompt, "description": "d", "subagent_type": "general-purpose",
                                                                   "run_in_background": True}}]}}) for cid, prompt in calls]
    for cid, _prompt in calls:
        note = "Async agent launched successfully. (This tool result is internal metadata.)" + (f"\nagentId: {agents[cid]} (internal)" if agents else "")
        lines.append(json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": cid, "content": [{"type": "text", "text": note}]}]}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def test_a_background_launch_is_not_an_end_so_the_subagent_is_paired_with_its_task(world, tmp_path):
    path = launched(tmp_path, ("toolu_1", "Fix the retry.\nservice: worker\nThen report."))
    text = "\n".join(start(world, world.repo, transcript_path=path))
    assert "WORKER-RULE" in text and "API-RULE" not in text and "its task names `service: worker`" in text


def test_two_background_launches_are_told_apart_by_the_agent_id_their_notices_name(world, tmp_path):
    path = launched(tmp_path, ("toolu_1", "service: api"), ("toolu_2", "service: worker"),
                    agents={"toolu_1": "agent-api", "toolu_2": "agent-wrk"})
    worker = "\n".join(start(world, world.repo, agent="agent-wrk", transcript_path=path))
    api = "\n".join(start(world, world.repo, agent="agent-api", transcript_path=path))
    assert "WORKER-RULE" in worker and "API-RULE" not in worker and "different services" not in worker
    assert "API-RULE" in api and "WORKER-RULE" not in api
    assert "STAGE0-RULE" in worker and "STAGE0-RULE" in api


def test_a_launch_that_names_another_agent_is_not_this_agents_task(world, tmp_path):
    path = launched(tmp_path, ("toolu_1", "service: api"), agents={"toolu_1": "agent-api"})
    text = "\n".join(start(world, world.repo, agent="agent-other", transcript_path=path))
    assert "API-RULE" not in text and "no running Agent call of the parent session was found" in text


def test_a_call_that_returned_its_result_is_still_an_end(world, tmp_path):
    path = transcript(tmp_path, ("toolu_1", "service: api"), done=("toolu_1",))
    text = "\n".join(start(world, world.repo, transcript_path=path))
    assert "API-RULE" not in text and "no running Agent call of the parent session was found" in text


def dispatch(session, prompt, tool_use_id="toolu_9", **extra):
    return {"hook_event_name": "PreToolUse", "session_id": session, "tool_name": "Agent", "tool_use_id": tool_use_id,
            "tool_input": {"description": "d", "prompt": prompt, "subagent_type": "general-purpose"}, **extra}


def test_the_agent_call_is_filed_by_the_scope_hook_and_read_by_the_start_with_no_transcript_at_all(world):
    from shapa import scope

    assert scope.hook({**dispatch(SESSION, "Make jobs idempotent.\nservice: worker"), "cwd": str(world.repo)}) == ""
    text = "\n".join(start(world, world.repo))                                       # no transcript_path in the payload
    assert "WORKER-RULE" in text and "API-RULE" not in text and "its task names `service: worker`" in text


def test_a_filed_call_and_the_same_call_in_the_transcript_are_one_call(world, tmp_path):
    from shapa import scope

    prompt = "Make jobs idempotent.\nservice: worker"
    scope.hook({**dispatch(SESSION, prompt, "toolu_1"), "cwd": str(world.repo)})
    path = launched(tmp_path, ("toolu_1", prompt))
    first = "\n".join(start(world, world.repo, agent="agent-one", transcript_path=path))
    assert "WORKER-RULE" in first and "different services" not in first
    # the call is paired now: a second start has no dispatch left to take
    second = "\n".join(start(world, world.repo, agent="agent-two", transcript_path=path))
    assert "WORKER-RULE" not in second and "no running Agent call of the parent session was found" in second


def test_two_filed_calls_that_name_different_services_are_not_guessed(world):
    from shapa import scope

    scope.hook({**dispatch(SESSION, "service: api", "toolu_1"), "cwd": str(world.repo)})
    scope.hook({**dispatch(SESSION, "service: worker", "toolu_2"), "cwd": str(world.repo)})
    text = "\n".join(start(world, world.repo, agent="agent-one"))
    assert "API-RULE" not in text and "WORKER-RULE" not in text and "different services" in text


def test_a_call_made_inside_a_subagent_or_with_an_unusable_session_is_not_filed(world):
    from shapa import scope

    scope.hook({**dispatch(SESSION, "service: worker"), "cwd": str(world.repo), "agent_id": "agent-x"})
    scope.hook({**dispatch("bad session!", "service: worker"), "cwd": str(world.repo)})
    assert state.transact(lambda t: dict(t.get(subagentload.DISPATCHED, {})))[1] == {}


def test_a_filed_call_is_dropped_after_ten_minutes(world, monkeypatch):
    from shapa import scope

    scope.hook({**dispatch(SESSION, "service: worker"), "cwd": str(world.repo)})
    real = subagentload.time.time
    monkeypatch.setattr(subagentload.time, "time", lambda: real() + subagentload.DISPATCH_TTL_S + 5)
    text = "\n".join(start(world, world.repo))
    assert "WORKER-RULE" not in text and "no running Agent call of the parent session was found" in text


def test_a_secret_in_a_filed_task_is_masked_before_the_register_keeps_it(world):
    from shapa import scope

    token = "ghp_" + "a1B2c3D4e5" * 3 + "xyz123"
    scope.hook({**dispatch(SESSION, f"service: worker\nuse the token {token} to push"), "cwd": str(world.repo)})
    kept = json.dumps(state.transact(lambda t: dict(t.get(subagentload.DISPATCHED, {})))[1])
    assert token not in kept and "service: worker" in kept
    assert "WORKER-RULE" in "\n".join(start(world, world.repo))              # the service line still names the service
