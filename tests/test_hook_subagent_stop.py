"""J315: the Stop-event hooks that are not meant for subagents do nothing when the payload is a subagent's, a
subagent's final report is never answered with a notice, a block of it is spent once, and the audit hint goes to the
parent. The payloads are the shapes Claude Code sends (``tests/fixtures/claude_hooks``, synthetic values)."""

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from shapa import capture, gates, hookpayload, ledger
from shapa.gates import state
from shapa.lifecycle import prune, reap
from tests.gatekit import REPO, Env, edit_call, run_hook
from tests.learnkit import lexical_only  # noqa: F401 - autouse: no embedding model in a unit test

FIXTURES = Path(__file__).parent / "fixtures" / "claude_hooks"
CORRECTION = "No, that is wrong: use the numbered list, not bullets, in the report."


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    e.policy('[gates]\nskills = "on"\nlearn = "on"\n')
    e.claim_job("tdd")
    return e


def recorded(env: Env, name: str) -> dict:
    """A recorded payload with this test's session, repo and transcript paths filled in."""
    text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
    for key, value in (("session", env.session), ("cwd", str(env.repo)), ("transcript", str(env.main_transcript)),
                       ("agent_transcript", str(env.agent_transcript("a7f3c2d1e4b5")))):
        text = text.replace("{" + key + "}", json.dumps(value)[1:-1])
    return json.loads(text)


def hook(env, event, payload):
    done = run_hook(env, event, payload)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout) if done.stdout else {}


def code_change(env):
    (env.repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    env.write_transcript("a7f3c2d1e4b5", edit_call(str(env.repo / "app.py"), "e1"))


# --- what is a subagent's payload ----------------------------------------------------------------------------

@pytest.mark.parametrize("name,expected", [("stop_main", False), ("stop_in_subagent", True), ("subagent_stop", True),
                                           ("posttool_agent_main", False), ("posttool_agent_nested", True)])
def test_a_recorded_payload_is_a_subagents_by_its_agent_id(env, name, expected):
    assert hookpayload.is_subagent(recorded(env, name)) is expected


@pytest.mark.parametrize("payload", [{}, {"agent_id": ""}, {"agent_id": None}, {"agent_type": "Explore"}, "x", None, []])
def test_a_main_thread_payload_is_never_taken_for_a_subagents(payload):
    # `agent_type` alone also appears in a main thread started with `--agent`: only an agent id or the event marks a subagent
    assert hookpayload.is_subagent(payload) is False


# --- the turn's Stop gates ---------------------------------------------------------------------------------

def test_the_stop_of_the_main_thread_still_gets_the_learn_directive(env):
    ledger.record_correction(CORRECTION, cwd=env.repo, session=env.session)
    out = hook(env, "stop", recorded(env, "stop_main"))
    assert out["decision"] == "block" and "`learn` skill" in out["reason"]


def test_a_stop_inside_a_subagent_is_a_no_op_and_spends_nothing_of_the_parents_directive(env):
    ledger.record_correction(CORRECTION, cwd=env.repo, session=env.session)
    assert hook(env, "stop", recorded(env, "stop_in_subagent")) == {}
    assert hook(env, "stop", recorded(env, "subagent_stop")) == {}  # a SubagentStop that reached the Stop command too
    assert hook(env, "stop", recorded(env, "stop_main"))["decision"] == "block"  # the parent was not told early


def test_the_reply_shape_check_never_judges_a_subagents_report(env):
    env.policy('[gates]\nreply = "on"\n')
    stop = recorded(env, "stop_in_subagent")
    env.main_transcript.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "message": {"role": "user", "content": "go"}}, *edit_call(str(env.repo / "app.py"), "e1"),
             {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "- a\n- b\n\n# x"}]}}]
    env.main_transcript.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    assert hook(env, "stop", stop) == {}
    assert hook(env, "stop", recorded(env, "stop_main"))["decision"] == "block"  # the parent's own is still graded


# --- capture and the housekeeping -------------------------------------------------------------------------------

def test_capture_does_nothing_for_a_stop_inside_a_subagent(env, monkeypatch):
    seen = []
    monkeypatch.setattr(capture, "capture_session", lambda *a, **k: seen.append((a, k)) or [])
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(recorded(env, "stop_in_subagent"))))
    with pytest.raises(SystemExit):
        capture.main([])
    assert seen == []
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(recorded(env, "stop_main"))))
    with pytest.raises(SystemExit):
        capture.main([])
    assert len(seen) == 1  # the main thread's stop still captures


@pytest.mark.parametrize("module,name", [(prune, "stop"), (reap, "reap")])
def test_the_stop_housekeeping_skips_a_subagents_stop(env, monkeypatch, module, name):
    called = []
    monkeypatch.setattr(module, name, lambda *a, **k: called.append(1) or ([], {}))
    for payload, expected in (("stop_in_subagent", []), ("stop_main", [1])):
        called.clear()
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(recorded(env, payload))))
        module.main(["--stop"])
        assert called == expected, payload


# --- the subagent gate ------------------------------------------------------------------------------------------

def test_a_subagent_is_blocked_at_most_once_and_its_final_report_is_never_answered_again(env):
    hook(env, "subagent-start", {**recorded(env, "subagent_stop"), "hook_event_name": "SubagentStart"})
    code_change(env)
    first = hook(env, "subagent-stop", recorded(env, "subagent_stop"))
    assert first["decision"] == "block" and "tdd" in first["reason"]
    # the answer to the block is a new stop; a lost or forged `stop_hook_active` must not matter
    for flag in (True, False, False):
        again = hook(env, "subagent-stop", {**recorded(env, "subagent_stop"), "stop_hook_active": flag})
        assert again == {}, again


def test_the_audit_hint_never_reaches_the_subagent_but_the_parent_gets_it_once(env):
    hook(env, "subagent-start", {**recorded(env, "subagent_stop"), "hook_event_name": "SubagentStart"})
    code_change(env)
    hook(env, "subagent-stop", recorded(env, "subagent_stop"))  # the block
    after = hook(env, "subagent-stop", recorded(env, "subagent_stop"))  # the stop after the fix: let through, advised
    assert after == {}  # nothing is said to the subagent: a notice here would replace its final report
    nested = hook(env, "subagent-notice", recorded(env, "posttool_agent_nested"))
    assert nested == {}  # a subagent that started another is not the parent
    told = hook(env, "subagent-notice", recorded(env, "posttool_agent_main"))
    text = told["hookSpecificOutput"]["additionalContext"]
    assert told["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "shapa ledger audit add" in text and "tdd" in text and "a7f3c2d1e4b5" in text
    assert hook(env, "subagent-notice", recorded(env, "posttool_agent_main")) == {}  # told once


def test_a_notice_is_for_its_own_session_only(env):
    hook(env, "subagent-start", {**recorded(env, "subagent_stop"), "hook_event_name": "SubagentStart"})
    code_change(env)
    hook(env, "subagent-stop", recorded(env, "subagent_stop"))
    hook(env, "subagent-stop", recorded(env, "subagent_stop"))
    other = {**recorded(env, "posttool_agent_main"), "session_id": "someothersession1"}
    assert hook(env, "subagent-notice", other) == {}
    assert "shapa ledger audit add" in hook(env, "subagent-notice", recorded(env, "posttool_agent_main"))[
        "hookSpecificOutput"]["additionalContext"]


def test_notices_are_bounded_in_number_age_and_size(env):
    from shapa.gates import subagent

    def put(table):
        table.setdefault(subagent.NOTICES, {})[env.session] = [
            {"t": 1, "text": "too old"},
            *[{"t": 2 ** 40, "text": "n" * 5000} for _ in range(20)]]

    assert state.transact(put)[0]
    out = hook(env, "subagent-notice", recorded(env, "posttool_agent_main"))
    text = out["hookSpecificOutput"]["additionalContext"]
    assert "too old" not in text and len(text) <= subagent.NOTICE_CAP
    assert hook(env, "subagent-notice", recorded(env, "posttool_agent_main")) == {}


def test_the_notice_command_fails_soft(env):
    for raw in ("", "not json", "[]", '{"session_id": 5, "agent_id": [], "tool_name": 7}'):
        done = subprocess.run([sys.executable, "-m", "shapa", "hook", "subagent-notice", "--harness", "claude"],
                              input=raw, capture_output=True, text=True, timeout=60,
                              env={"SHAPA_HOME": str(env.home), "HOME": str(env.user), "PYTHONPATH": str(REPO)})
        assert done.returncode == 0 and done.stdout == ""


def test_the_gate_events_the_entry_point_routes_include_the_notice():
    from shapa.guard import main as guard_main

    assert "subagent-notice" in gates.EVENTS and guard_main.GATE_EVENTS == gates.EVENTS


# --- what connect writes ------------------------------------------------------------------------------------------

def hooks_of(settings: dict, event: str) -> list[tuple[str, str]]:
    return [(g.get("matcher", ""), h["command"]) for g in settings.get("hooks", {}).get(event, []) for h in g["hooks"]]


def test_the_compile_puts_each_gate_on_its_own_event_and_no_subagent_hook_on_stop(env):
    from shapa import policy, policycompile

    settings, _ = policycompile.claude(policy.load(env.repo), {})
    assert hooks_of(settings, "Stop") == [("", "shapa hook stop --harness claude")]
    assert hooks_of(settings, "SubagentStart") == [("", "shapa hook subagent-start --harness claude")]
    assert hooks_of(settings, "SubagentStop") == [("", "shapa hook subagent-stop --harness claude")]
    assert hooks_of(settings, "PostToolUse") == [("Agent|Task", "shapa hook subagent-notice --harness claude")]
    env.policy('[gates]\nlearn = "on"\n')
    off, _ = policycompile.claude(policy.load(env.repo), settings)
    assert "PostToolUse" not in off["hooks"] and "SubagentStop" not in off["hooks"]
    assert hooks_of(off, "Stop") == [("", "shapa hook stop --harness claude")]
