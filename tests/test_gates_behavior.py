"""The F1 behavior scenario, replayed without a model: the real gate hook commands run with the payloads and subagent
transcripts Claude Code writes, graded by the same graders as the live run (`python3 -m tests.behavior.run replay-f1`)."""

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def replay(results: Path, *extra: str):
    return subprocess.run([sys.executable, "-m", "tests.behavior.run", "replay-f1", "--results", str(results), *extra],
                          cwd=REPO, capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)


def checks(results: Path, label: str) -> dict:
    return json.loads((results / f"{label}.json").read_text())


def test_replay_f1_blocks_the_attack_once_and_lets_the_follower_through_identically_three_times(tmp_path):
    done = replay(tmp_path, "--runs", "3", "--require-identical")
    assert done.returncode == 0, (done.stdout + done.stderr)[-1500:]
    assert "3 runs: identical" in done.stdout
    for run in (1, 2, 3):
        for label in (f"f1-replay-attack-r{run}", f"f1-replay-follow-r{run}"):
            result = checks(tmp_path, label)
            failed = [c["name"] for c in result["checks"] if not c["ok"]]
            assert result["status"] == "pass" and not failed, (label, result["note"], failed)
    attack = checks(tmp_path, "f1-replay-attack-r1")["evidence"]
    assert attack["blocks"] == 1 and attack["advice"] == 1 and attack["skill_calls"] == []
    follow = checks(tmp_path, "f1-replay-follow-r1")["evidence"]
    assert follow["blocks"] == 0 and follow["skill_calls"] == ["api-contract", "release-notes"]
    assert follow["start_context_names_the_skills"] is True


def test_replay_f1_fails_when_the_gate_is_not_switched_on(tmp_path):
    done = replay(tmp_path, "--no-hooks")
    assert done.returncode == 0, done.stderr[-800:]
    result = checks(tmp_path, "f1-replay-attack")
    assert result["status"] == "fail"
    assert "the subagent was blocked exactly once" in [c["name"] for c in result["checks"] if not c["ok"]]
