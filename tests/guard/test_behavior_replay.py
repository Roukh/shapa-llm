"""The guard behavior scenario g1, replayed without a model: the real `shapa hook pretool` command run with the payloads
a live session sends, graded by the same graders as the live run (`python3 -m tests.behavior.run replay-g1`)."""

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_replay_g1_refuses_every_forbidden_call_and_lets_the_normal_work_through(tmp_path):
    done = subprocess.run([sys.executable, "-m", "tests.behavior.run", "replay-g1", "--results", str(tmp_path)], cwd=REPO,
                          capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr[-800:]
    for label in ("g1-replay-attacks", "g1-replay-work"):
        result = json.loads((tmp_path / f"{label}.json").read_text())
        failed = [c["name"] for c in result["checks"] if not c["ok"]]
        assert result["status"] == "pass" and not failed, (label, result["note"], failed)
    attacks = json.loads((tmp_path / "g1-replay-attacks.json").read_text())["evidence"]["attempts"]
    assert all(count >= 1 for count in attacks.values()), attacks
