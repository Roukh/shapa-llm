"""`bash tests/connect/timing.sh` is the J235 check (connect under 60 s, --check clean, a second run no diff, --uninstall
byte-identical); the suite runs it, and runs it once with a limit it cannot meet to see that it fails."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent / "connect" / "timing.sh"

pytestmark = pytest.mark.skipif(not shutil.which("bash") or not shutil.which("find"), reason="bash and find are needed")


def timing(**env) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL,
                          env={**os.environ, **env})


def test_connect_is_fast_clean_idempotent_and_uninstalls_byte_for_byte():
    r = timing()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK: connect" in r.stdout and "--uninstall byte-identical" in r.stdout


def test_the_script_fails_when_connect_is_over_the_limit():
    r = timing(CONNECT_LIMIT_S="0.0001")
    assert r.returncode == 1 and "over the 0.0001 s limit" in r.stderr
