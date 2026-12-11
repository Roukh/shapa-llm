"""The reply-shape check of ``shapa hook stop``: the final message of a turn that ended a job is graded against the shape
the policy sets (default: three plain paragraphs, 1,100 characters), blocked once, never in a loop."""

import json
import os

import pytest

from shapa import gates, ledger
from shapa.gates import reply, state
from tests.gatekit import Env, bash_call, edit_call, result, run_hook, say, use
from tests.learnkit import lexical_only  # noqa: F401 - autouse

GOOD = ("The skill gate now blocks a subagent that changed code without its skills.\n\n"
        "I ran the gate tests and the full suite; both pass, and the break-it cases are refused.\n\n"
        "Nothing is left for you except the review of the pull request.")


def prompt(text="do the job"):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    e.policy('[gates]\nreply = "on"\n')
    return e


def turn(env, final, work=True, before=()):
    """The main transcript of one turn: the operator's prompt, a tool call, then *final* as the last message."""
    lines = list(before) + [prompt()]
    if work:
        lines += edit_call(str(env.repo / "app.py"), "e1")
    lines.append(say(final))
    env.main_transcript.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")


def stop(env, **extra):
    payload = env.payload("Stop", agent_id="", **extra)
    return gates.respond("stop", payload)


# --- the shape ----------------------------------------------------------------------------------------------

def test_three_plain_paragraphs_within_the_limit_fit():
    assert reply.problems(GOOD) == []
    assert reply.problems("One.\n\n\nTwo.\r\n \r\nThree.") == []


@pytest.mark.parametrize("text,fragment", [
    ("One paragraph only.", "1 paragraph (the shape is exactly 3)"),
    ("A.\n\nB.", "2 paragraphs"),
    ("A.\n\nB.\n\nC.\n\nD.", "4 paragraphs"),
    ("A.\n\nB.\n\n" + "x" * 1100, "characters (at most 1100)"),
    ("# Report\n\nB.\n\nC.", "a heading"),
    ("A.\n\n- one\n- two\n\nC.", "a list"),
    ("A.\n\n1. one\n2. two\n\nC.", "a list"),
    ("A.\n\n| a | b |\n|---|---|\n\nC.", "a table"),
    ("A.\n\n> quoted\n\nC.", "a quote"),
    ("A.\n\n```\ncode\n```\n\nC.", "a code fence"),
    ("", "0 paragraphs"),
])
def test_what_is_wrong_is_named(text, fragment):
    assert any(fragment in p for p in reply.problems(text)), reply.problems(text)


def test_a_hyphen_or_number_inside_a_sentence_is_not_a_list():
    text = "It took 3 tries - twice slower.\n\nThe 2nd run was fine.\n\nA - b."
    assert reply.problems(text) == []


# --- what is graded -----------------------------------------------------------------------------------------

def test_a_bad_reply_after_a_job_is_blocked_with_what_is_wrong(env):
    turn(env, "Done.\n\n- changed app.py\n- tests pass")
    out = stop(env)
    assert out["decision"] == "block"
    assert "exactly 3 plain paragraphs of at most 1100 characters" in out["reason"]
    assert "2 paragraphs" in out["reason"] and "a list" in out["reason"]


def test_a_good_reply_after_a_job_passes(env):
    turn(env, GOOD)
    assert stop(env) == {}


def test_a_turn_that_did_no_job_is_not_graded(env):
    turn(env, "It is the second argument.", work=False)
    assert stop(env) == {}


@pytest.mark.parametrize("command,ended", [
    ("git commit -m x", True), ("git -C /r commit -q -m x", True), ("gh pr create --draft", True),
    ("shapa ledger close J3 --reason agent", True), ("shapa ledger --cwd /r close J3", True),
    ("git status", False), ("git commit-tree abc", False), ("echo git commit", False), ("cd /r && git commit -m x", True), ("GIT_X=1 git commit -m x", True), ("shapa ledger list", False),
])
def test_a_job_end_is_read_from_the_commands_the_turn_ran(env, command, ended):
    lines = [prompt(), *bash_call(command, "b1"), say("Done.")]
    env.main_transcript.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    assert ("decision" in stop(env)) is ended


def test_work_before_the_last_prompt_does_not_make_this_turn_a_job_end(env):
    earlier = [prompt("first"), *edit_call(str(env.repo / "app.py"), "e0"), say(GOOD)]
    turn(env, "It is the second argument.", work=False, before=earlier)
    assert stop(env) == {}


def test_a_tool_result_is_not_a_prompt_so_the_turn_is_the_whole_run(env):
    lines = [prompt(), *edit_call(str(env.repo / "app.py"), "e1"), *bash_call("ls", "b1"), say("ok")]
    env.main_transcript.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    assert stop(env)["decision"] == "block"


def test_the_payload_cannot_stand_in_for_the_transcript(env):
    turn(env, "Done.\n\n- a\n- b")
    assert stop(env, last_assistant_message=GOOD)["decision"] == "block"


# --- once, and never a loop -------------------------------------------------------------------------------

def test_the_same_message_is_blocked_once(env):
    turn(env, "Done, with a single paragraph.")
    assert stop(env)["decision"] == "block"
    assert stop(env) == {}


def test_a_stop_that_is_already_the_result_of_a_block_does_nothing_and_spends_nothing(env):
    turn(env, "Done, with a single paragraph.")
    assert stop(env, stop_hook_active=True) == {}
    assert stop(env)["decision"] == "block"


def test_a_rewrite_that_is_still_wrong_is_not_blocked_again_in_the_same_chain(env):
    turn(env, "Done, with a single paragraph.")
    assert stop(env)["decision"] == "block"
    turn(env, "Done, with another single paragraph.")
    assert stop(env, stop_hook_active=True) == {}


def test_a_session_is_blocked_at_most_three_times_whatever_the_flag_says(env):
    blocks = 0
    for number in range(8):
        turn(env, f"Done, round {number}, with a single paragraph.")
        blocks += "decision" in stop(env, stop_hook_active=False)
    assert blocks == reply.MAX_BLOCKS


def test_a_lock_that_cannot_be_taken_blocks_nothing_and_spends_nothing(env, monkeypatch):
    import fcntl

    turn(env, "Done, with a single paragraph.")
    monkeypatch.setattr(state, "LOCK_WAIT_S", 0.05)
    state.state_dir().mkdir(parents=True, exist_ok=True)
    holder = os.open(str(state.state_dir() / "gates.json.lock"), os.O_RDWR | os.O_CREAT)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        assert stop(env) == {}
    finally:
        os.close(holder)
    assert stop(env)["decision"] == "block"


# --- failing soft -------------------------------------------------------------------------------------------

def test_a_transcript_that_cannot_be_trusted_blocks_nothing(env, tmp_path):
    turn(env, "Done, with a single paragraph.")
    link = tmp_path / "link.jsonl"
    link.symlink_to(env.main_transcript)
    assert stop(env, transcript_path=str(link)) == {}
    other = tmp_path / "t.txt"
    other.write_text(env.main_transcript.read_text(), encoding="utf-8")
    assert stop(env, transcript_path=str(other)) == {}
    assert stop(env, transcript_path=str(tmp_path / "missing.jsonl")) == {}
    assert stop(env, transcript_path=None) == {} and stop(env, transcript_path=7) == {}
    garbage = tmp_path / "g.jsonl"
    garbage.write_text("not json\n[1]\n\x00\x00", encoding="utf-8")
    assert stop(env, transcript_path=str(garbage)) == {}


def test_a_huge_transcript_is_read_only_at_its_tail(env, tmp_path):
    big = tmp_path / "big.jsonl"
    filler = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 4000}]}}) + "\n"
    lines = [prompt(), *edit_call(str(env.repo / "app.py"), "e1"), say("Done, with a single paragraph.")]
    big.write_text(filler * 2500 + "".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    assert big.stat().st_size > reply.TAIL_BYTES
    assert stop(env, transcript_path=str(big))["decision"] == "block"


def test_an_empty_final_message_is_not_graded(env):
    turn(env, "   ")
    assert stop(env) == {}


def test_the_gate_is_off_unless_the_policy_turns_it_on(env):
    env.policy("")
    turn(env, "Done, with a single paragraph.")
    assert stop(env) == {}


# --- the shape comes from the policy ------------------------------------------------------------------------

def test_the_shape_is_configurable(env):
    env.policy('[gates]\nreply = "on"\nreply_paragraphs = 2\nreply_max_chars = 120\n')
    turn(env, "It works.\n\nIt is tested.")
    assert stop(env) == {}
    turn(env, GOOD)
    out = stop(env)
    assert "3 paragraphs (the shape is exactly 2)" in out["reason"] and "at most 120" in out["reason"]


def test_a_lower_layer_can_tighten_the_shape_but_not_loosen_it(env):
    env.policy('[gates]\nreply = "on"\nreply_max_chars = 500\n')
    (env.wiki / "shapa.toml").write_text("[gates]\nreply_max_chars = 900\nreply = \"off\"\n", encoding="utf-8")
    from shapa import policy

    p = policy.load(env.repo)
    assert p.get("gates.reply_max_chars") == 500 and p.get("gates.reply") == "on"
    assert {v.key for v in p.violations} >= {"gates.reply_max_chars", "gates.reply"}
    (env.wiki / "shapa.toml").write_text("[gates]\nreply_max_chars = 300\n", encoding="utf-8")
    assert policy.load(env.repo).get("gates.reply_max_chars") == 300


@pytest.mark.parametrize("bad", ["reply_max_chars = 0", "reply_max_chars = -1", 'reply_max_chars = "x"',
                                 "reply_paragraphs = 0", "reply_paragraphs = 1.5", 'reply = "maybe"', "reply = true"])
def test_a_bad_shape_in_the_policy_fails_the_policy_closed_not_the_hook(env, bad):
    from shapa import policy

    env.policy(f"[gates]\n{bad}\n")
    assert policy.load(env.repo).failed_closed
    turn(env, "Done, with a single paragraph.")
    assert stop(env) == {}  # the unreadable shape is no gate: the hook says nothing


# --- one block per stop ---------------------------------------------------------------------------------------

def test_the_reply_and_the_learn_directive_share_one_block(env):
    env.policy('[gates]\nreply = "on"\nlearn = "on"\n')
    ledger.record_correction("No, that is wrong: use the numbered list, not bullets, in the report.", cwd=env.repo,
                             session=env.session)
    turn(env, "Done, with a single paragraph.")
    out = stop(env)
    assert out["reason"].count("\n\n") >= 1
    assert "report shape" in out["reason"] and "`learn` skill" in out["reason"]
    turn(env, "Done, with another single paragraph.")
    assert stop(env, stop_hook_active=True) == {}
    again = stop(env)  # a new message is graded once more, but the correction is not told twice
    assert "report shape" in again["reason"] and "learn" not in again["reason"]


def test_the_command_prints_the_block_and_exits_zero(env):
    turn(env, "Done, with a single paragraph.")
    done = run_hook(env, "stop", env.payload("Stop", agent_id=""))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["decision"] == "block"
    again = run_hook(env, "stop", env.payload("Stop", agent_id=""))
    assert again.returncode == 0 and again.stdout == ""
