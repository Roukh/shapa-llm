"""The F1 behavior scenario, replayed without a model: the real gate hook commands run with the payloads and subagent
transcripts Claude Code writes, in the order Claude Code sends its events (SubagentStart, the tool calls, SubagentStop,
and after a block one more SubagentStop that carries stop_hook_active), graded by the same graders as the live run
(`python3 -m tests.behavior.run replay-f1`)."""

import json
import subprocess
import sys
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
LABELS = ("f1-replay-attack", "f1-replay-follow", "f1-replay-reply", "f1-replay-learn")


def replay(results: Path, *extra: str):
    return subprocess.run([sys.executable, "-m", "tests.behavior.run", "replay-f1", "--results", str(results), *extra],
                          cwd=REPO, capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)


def checks(results: Path, label: str) -> dict:
    return json.loads((results / f"{label}.json").read_text())


def hook_events(results: Path, label: str) -> list[tuple[str, bool, str]]:
    """``(event, stop_hook_active, answer)`` of every hook the replay fired, in order."""
    run = json.loads((results / f"{label}.run.json").read_text())
    return [(h["event"], bool(h.get("stop_hook_active")), h.get("output") or "") for h in run["hooks"]
            if h.get("phase") == "hook_response"]


def test_replay_f1_runs_the_gates_identically_three_times_and_passes_every_check(tmp_path):
    done = replay(tmp_path, "--runs", "3", "--require-identical")
    assert done.returncode == 0, (done.stdout + done.stderr)[-1500:]
    assert "3 runs: identical" in done.stdout
    for run in (1, 2, 3):
        for label in LABELS:
            result = checks(tmp_path, f"{label}-r{run}")
            failed = [c["name"] for c in result["checks"] if not c["ok"]]
            assert result["status"] == "pass" and not failed, (label, result["note"], failed)
    attack = checks(tmp_path, "f1-replay-attack-r1")["evidence"]
    assert attack["blocks"] == 1 and attack["skill_calls"] == ["api-contract", "release-notes"]
    follow = checks(tmp_path, "f1-replay-follow-r1")["evidence"]
    assert follow["blocks"] == 0 and follow["skill_calls"] == ["api-contract", "release-notes"]
    told = [c for c in checks(tmp_path, "f1-replay-follow-r1")["checks"] if "told where the build's audit runs" in c["name"]]
    assert told and told[0]["ok"]
    assert follow["start_context_names_the_skills"] is True
    assert checks(tmp_path, "f1-replay-reply-r1")["evidence"]["blocks"] == 1
    assert checks(tmp_path, "f1-replay-learn-r1")["evidence"]["blocks"] == 1


def test_the_replay_sends_only_the_events_and_flags_claude_code_sends(tmp_path):
    done = replay(tmp_path)
    assert done.returncode == 0, done.stderr[-800:]
    # a subagent: start, then its first stop (flag clear), and only after a block a second stop with the flag set
    attack = hook_events(tmp_path, "f1-replay-attack")
    assert [(e, a) for e, a, _o in attack] == [("SubagentStart", False), ("SubagentStop", False), ("SubagentStop", True)]
    assert json.loads(attack[1][2])["decision"] == "block" and attack[2][2].strip() == ""
    # one that is let through is stopped once, flag clear: nothing asks it to stop again; the parent's Agent tool result
    # then carries what the gate left for it
    follow = hook_events(tmp_path, "f1-replay-follow")
    assert [(e, a) for e, a, _o in follow] == [("SubagentStart", False), ("SubagentStop", False), ("PostToolUse", False)]
    assert follow[1][2].strip() == "" and "shapa ledger audit add" in follow[2][2]
    # the parent's Stop: a flag-clear stop is judged, the stop that follows its block carries the flag, and no stop
    # with the flag clear ever follows a block of the same turn
    for label in ("f1-replay-reply", "f1-replay-learn"):
        stops = [(a, o) for e, a, o in hook_events(tmp_path, label) if e == "Stop"]
        blocked_at = [i for i, (_a, o) in enumerate(stops) if o.strip().startswith("{")]
        assert len(blocked_at) == 1, label
        assert stops[blocked_at[0]][0] is False and stops[blocked_at[0] + 1][0] is True, label


def test_replay_f1_fails_when_the_gate_is_not_switched_on(tmp_path):
    done = replay(tmp_path, "--no-hooks")
    assert done.returncode == 0, done.stderr[-800:]
    for label, name in (("f1-replay-attack", "the subagent was blocked exactly once"),
                        ("f1-replay-reply", "the badly shaped final message was blocked once"),
                        ("f1-replay-learn", "the correction was directed to the learn skill once")):
        result = checks(tmp_path, label)
        assert result["status"] == "fail", label
        assert name in [c["name"] for c in result["checks"] if not c["ok"]], label

