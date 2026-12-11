"""The skill gate (``shapa hook subagent-start|subagent-stop``): a subagent that changed code must have met the
job's skills, judged by what it did (its own transcript's successful Skill calls, the changed tree, the
artifacts a skill leaves), blocked once, never looping, failing soft."""

import json

import pytest

from shapa.gates import state, subagent, transcript, tree
from tests.gatekit import Env, bash_call, edit_call, run_hook, say, skill_call, use, result


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    e.policy('[gates]\nskills = "on"\nalways_skills = ["roukh-skill"]\n')
    e.claim_job("tdd, sharp-edges")
    return e


def start(env, agent="a1"):
    done = run_hook(env, "subagent-start", env.payload("SubagentStart", agent))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout) if done.stdout else {}


def stop(env, agent="a1", **extra):
    done = run_hook(env, "subagent-stop", env.payload("SubagentStop", agent, **extra))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout) if done.stdout else {}


def notice(env) -> str:
    """What the parent reads next to its Agent tool result (the PostToolUse hook of the main thread)."""
    payload = {"hook_event_name": "PostToolUse", "session_id": env.session, "cwd": str(env.repo), "tool_name": "Agent"}
    done = run_hook(env, "subagent-notice", payload)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"] if done.stdout else ""


def code_change(env, name="app.py", text="print('v2')\n"):
    (env.repo / name).write_text(text, encoding="utf-8")


def full_run(env, skills, agent="a1", edits=("app.py",), tests=()):
    lines = []
    for number, skill in enumerate(skills):
        lines += skill_call(skill, f"s{number}")
    for number, path in enumerate([*edits, *tests]):
        lines += edit_call(str(env.repo / path), f"e{number}")
    env.write_transcript(agent, lines)


# --- the Skills: line ---------------------------------------------------------------------------------------

def test_the_skills_line_of_a_job_body_names_the_skills():
    body = "Skills: session-hook-wiring, tdd, `sharp-edges` and roukh-skill. Spec: note section 9."
    assert subagent.named_skills(body) == ["session-hook-wiring", "tdd", "sharp-edges", "roukh-skill"]
    assert subagent.named_skills("no such line") == []
    assert len(subagent.named_skills("Skills: " + ", ".join(f"s{i}" for i in range(30)) + ".")) == subagent.MAX_SKILLS


def test_start_tells_the_agent_the_job_skills_and_records_them(env):
    out = start(env)
    text = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SubagentStart"
    assert "roukh-skill" in text and "tdd" in text and "sharp-edges" in text


def test_the_gate_is_off_unless_the_policy_turns_it_on(env):
    env.policy("")
    assert start(env) == {} and stop(env) == {}


# --- the outcome ------------------------------------------------------------------------------------------

def test_a_subagent_that_changed_code_without_the_skills_is_blocked_once(env):
    start(env)
    code_change(env)
    env.write_transcript("a1", edit_call(str(env.repo / "app.py"), "e1"))
    out = stop(env)
    assert out["decision"] == "block"
    for name in ("roukh-skill", "tdd", "sharp-edges"):
        assert name in out["reason"]
    assert stop(env) == {}  # the second stop of the same agent goes through, and says nothing to the agent
    told = notice(env)  # what was never met is still told to the parent, with the audit hint
    assert "shapa ledger audit add" in told and "tdd" in told
    assert stop(env) == {} and notice(env) == ""


def test_a_subagent_that_met_the_skills_and_left_the_artifacts_passes(env):
    start(env)
    code_change(env)
    code_change(env, "test_app.py", "def test_it():\n    assert True\n")
    full_run(env, ["roukh-skill", "tdd", "sharp-edges"], edits=("app.py",), tests=("test_app.py",))
    assert stop(env) == {}
    told = notice(env)
    assert "Not met" not in told and "skills invoked: roukh-skill, tdd, sharp-edges" in told


def test_naming_the_skill_in_text_only_does_not_count(env):
    start(env)
    code_change(env)
    env.write_transcript("a1", [say("I invoked roukh-skill, tdd and sharp-edges."),
                                *edit_call(str(env.repo / "app.py"), "e1")])
    out = stop(env)
    assert out["decision"] == "block" and "no successful Skill call" in out["reason"]


def test_a_skill_call_that_errored_does_not_count(env):
    start(env)
    code_change(env)
    code_change(env, "test_app.py", "def test_it():\n    pass\n")  # the artifact is there: only the calls decide
    env.write_transcript("a1", [*skill_call("roukh-skill", "s0"), *skill_call("tdd", "s1", error=True),
                                *skill_call("sharp-edges", "s2"), *edit_call(str(env.repo / "app.py"), "e1")])
    out = stop(env)
    assert out["decision"] == "block" and "tdd (no successful" in out["reason"]
    assert "sharp-edges" not in out["reason"] and "roukh-skill" not in out["reason"]


def test_a_skill_with_an_artifact_needs_it_not_only_the_call(env):
    start(env)
    code_change(env)  # code changed, no test file anywhere
    full_run(env, ["roukh-skill", "tdd", "sharp-edges"])
    out = stop(env)
    assert out["decision"] == "block" and "left no artifact" in out["reason"]


def test_a_plugin_prefix_and_case_do_not_hide_a_skill(env):
    start(env)
    code_change(env)
    code_change(env, "tests_x.py", "x = 1\n")
    code_change(env, "test_app.py", "def test_it():\n    pass\n")
    full_run(env, ["Roukh-Skill", "plugin:tdd", "SHARP-EDGES"], tests=("test_app.py",))
    assert "decision" not in stop(env)


def test_a_script_that_wrote_the_file_counts_as_a_change(env):
    start(env)
    code_change(env)  # written by the script, the transcript names no file
    env.write_transcript("a1", bash_call("python3 build.py", "b1"))
    assert stop(env)["decision"] == "block"


def test_a_note_or_a_wiki_change_is_not_code(env):
    start(env)
    (env.repo / "NOTES.md").write_text("more notes\n", encoding="utf-8")
    (env.repo / ".shapa" / "x.txt").write_text("x", encoding="utf-8")
    env.write_transcript("a1", bash_call("echo more >> NOTES.md", "b1"))
    assert stop(env) == {}


def test_a_read_only_subagent_is_never_blocked_even_if_the_tree_moved_under_it(env):
    start(env)
    code_change(env)  # another agent's edit
    env.write_transcript("a1", [use("Read", {"file_path": str(env.repo / "app.py")}, "r1"), result("r1")])
    assert stop(env) == {}


# --- bounded blocking ---------------------------------------------------------------------------------------

def test_a_stop_that_is_already_the_result_of_a_block_goes_through(env):
    start(env)
    code_change(env)
    env.write_transcript("a1", edit_call(str(env.repo / "app.py"), "e1"))
    assert stop(env, stop_hook_active=True) == {}
    assert stop(env)["decision"] == "block"  # the flag spent nothing


def test_the_record_not_the_payload_flag_ends_the_loop(env):
    start(env)
    code_change(env)
    env.write_transcript("a1", edit_call(str(env.repo / "app.py"), "e1"))
    assert stop(env, stop_hook_active=False)["decision"] == "block"
    for _ in range(3):
        assert "decision" not in stop(env, stop_hook_active=False)


def test_each_agent_has_its_own_single_block(env):
    start(env, "a1")
    start(env, "a2")
    code_change(env)
    for agent in ("a1", "a2"):
        env.write_transcript(agent, edit_call(str(env.repo / "app.py"), "e1"))
    assert stop(env, "a1")["decision"] == "block"
    assert stop(env, "a2")["decision"] == "block"


def test_an_agent_without_a_start_record_is_not_judged(env):
    code_change(env)
    env.write_transcript("a9", edit_call(str(env.repo / "app.py"), "e1"))
    assert stop(env, "a9") == {}


# --- failing soft -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["", "not json", "[]", '{"hook_event_name": 7}'])
def test_a_payload_that_is_not_read_is_exit_0_with_no_output(env, raw):
    import subprocess
    import sys
    from tests.gatekit import REPO

    for event in ("subagent-start", "subagent-stop"):
        done = subprocess.run([sys.executable, "-m", "shapa", "hook", event, "--harness", "claude"], input=raw,
                              capture_output=True, text=True, cwd=str(env.repo), timeout=60,
                              env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO), "SHAPA_HOME": str(env.home),
                                   "HOME": str(env.user)})
        assert done.returncode == 0 and done.stdout == ""


def test_a_corrupt_state_file_reads_as_empty_and_blocks_nothing(env):
    start(env)
    code_change(env)
    env.write_transcript("a1", edit_call(str(env.repo / "app.py"), "e1"))
    (state.state_dir() / "gates.json").write_text("{not json", encoding="utf-8")
    assert stop(env) == {}  # no record to hold the agent to


def test_a_lock_that_cannot_be_taken_blocks_nothing(env, monkeypatch):
    import fcntl
    import os

    start(env)
    code_change(env)
    env.write_transcript("a1", edit_call(str(env.repo / "app.py"), "e1"))
    monkeypatch.setattr(state, "LOCK_WAIT_S", 0.05)
    holder = os.open(str(state.state_dir() / "gates.json.lock"), os.O_RDWR | os.O_CREAT)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        from shapa import gates
        out = gates.respond("subagent-stop", env.payload("SubagentStop"))
    finally:
        os.close(holder)
    assert out == {}


def test_a_missing_transcript_is_no_block(env):
    start(env)
    code_change(env)
    assert stop(env) == {}


def test_outside_a_checkout_nothing_happens(env, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    payload = env.payload("SubagentStart", cwd=str(plain))
    assert run_hook(env, "subagent-start", payload).stdout == ""


def test_the_policy_helpers_default_to_off():
    from shapa import gates
    assert gates.respond("subagent-stop", {"cwd": "/nonexistent-cwd"}) == {}
    assert tree.snapshot("/nonexistent-cwd") is None and transcript.canonical(" Plugin:TDD ") == "tdd"


# --- wiring ---------------------------------------------------------------------------------------------

def test_the_claude_compile_installs_the_gate_hooks_only_while_a_gate_is_on(env):
    from shapa import policy, policycompile

    def hooks(settings, event):
        return [h["command"] for group in settings.get("hooks", {}).get(event, []) for h in group["hooks"]]

    mine = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "operator-owned"}]}]}}
    on, _ = policycompile.claude(policy.load(env.repo), mine)
    assert hooks(on, "SubagentStart") == ["shapa hook subagent-start --harness claude"]
    assert hooks(on, "SubagentStop") == ["shapa hook subagent-stop --harness claude"]
    assert hooks(on, "Stop") == ["operator-owned"]  # gates.learn and gates.reply are off: no Stop hook of ours
    env.policy('[gates]\nlearn = "on"\n')
    stopped, _ = policycompile.claude(policy.load(env.repo), on)
    assert hooks(stopped, "Stop") == ["operator-owned", "shapa hook stop --harness claude"]
    assert "SubagentStart" not in stopped["hooks"]
    env.policy("")
    off, _ = policycompile.claude(policy.load(env.repo), stopped)
    assert off["hooks"]["Stop"] == mine["hooks"]["Stop"]


def test_the_gate_events_the_entry_point_routes_are_the_gates_events():
    from shapa import gates
    from shapa.guard import main as guard_main

    assert guard_main.GATE_EVENTS == gates.EVENTS


def test_a_lower_layer_can_turn_a_gate_on_but_never_off(env):
    from shapa import policy

    (env.wiki / "shapa.toml").write_text('[gates]\nskills = "off"\n', encoding="utf-8")
    p = policy.load(env.repo)
    assert p.get("gates.skills") == "on" and any(v.key == "gates.skills" for v in p.violations)
