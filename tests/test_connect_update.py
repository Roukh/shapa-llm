"""The entry points of connect: `install.sh` and `bootstrap.sh` as thin callers, a machine with no global wiki, and the
SYNC line a session start shows from the last sync (J126), and its output a valid envelope. `shapa update` step 2 is in
tests/test_update.py."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time

import pytest

from shapa import connect, remote
from tests.connectkit import REPO, box, hook_commands  # noqa: F401  (fixture)


def logging_shapa(path, code=0):
    path.write_text(f'#!/bin/sh\necho "$@" >> "$SHAPA_STUB_LOG"\nexit {code}\n')
    path.chmod(0o755)


@pytest.fixture
def stubbed(box):  # noqa: F811
    box.log = box.root / "stub.log"
    logging_shapa(box.bin / "shapa")
    return box


def sh(box, script, *args, **extra):
    env = box.env(SHAPA_STUB_LOG=str(box.log), **extra)
    return subprocess.run(["/bin/sh", str(REPO / script), *args], env=env, text=True, capture_output=True, timeout=60,
                          stdin=subprocess.DEVNULL, cwd=str(box.root))


def calls(box):
    return box.log.read_text().splitlines() if box.log.exists() else []


# --- install.sh -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("given,wanted", [
    (["--harness", "all"], ["--all"]),
    (["--harness", "codex"], ["--harness", "codex"]),
    (["--no-prompt"], ["--prompt-mode", "skip"]),
    (["--prompt-mode", "replace", "--memory", "/m w/x"], ["--prompt-mode", "replace", "--memory", "/m w/x"]),
    (["--mcp", "--no-obsidian"], []),
    (["--no-mcp", "--no-auto-commit", "--dry-run"], ["--no-mcp", "--no-auto-commit", "--dry-run"]),
])
def test_install_sh_maps_its_flags_onto_connect(stubbed, given, wanted):
    r = sh(stubbed, "install.sh", *given)
    assert r.returncode == 0, r.stderr
    first = calls(stubbed)[0]
    assert first.startswith("connect ") and all(w in first for w in wanted)
    assert "--shapa shapa" in first and "--repo " in first


def test_install_sh_refuses_what_connect_cannot_take_and_says_why(stubbed):
    r = sh(stubbed, "install.sh", "--settings", "/x/settings.json")
    assert r.returncode == 2 and "CLAUDE_CONFIG_DIR" in r.stderr and calls(stubbed) == []
    r = sh(stubbed, "install.sh", "--frobnicate")
    assert r.returncode == 2 and "unknown argument" in r.stderr and calls(stubbed) == []


def test_install_sh_passes_connects_exit_status_on_and_checks_the_wikis_only_after_a_real_run(stubbed):
    logging_shapa(stubbed.bin / "shapa", code=1)
    r = sh(stubbed, "install.sh")
    assert r.returncode == 1 and calls(stubbed)[0].startswith("connect") and any(c.startswith("upgrade --all --check") for c in calls(stubbed))
    stubbed.log.unlink()
    logging_shapa(stubbed.bin / "shapa", code=0)
    sh(stubbed, "install.sh", "--uninstall")
    assert [c.split()[0] for c in calls(stubbed)] == ["connect"]


def test_neither_script_runs_jq(stubbed):
    for name in ("install.sh", "bootstrap.sh"):
        code = [ln for ln in (REPO / name).read_text().splitlines() if not ln.lstrip().startswith("#")]
        assert not [ln for ln in code if "jq" in ln], name


# --- bootstrap.sh ----------------------------------------------------------------------------------------------

@pytest.fixture
def bootstrap_box(stubbed):
    """A PATH of stubs only: no jq, no network, no real installer."""
    for name in ("python3", "curl", "pipx"):
        p = stubbed.bin / name
        p.write_text('#!/bin/sh\nexit 0\n')
        p.chmod(0o755)
    shutil.copy("/usr/bin/cat", stubbed.bin / "cat") if os.path.exists("/usr/bin/cat") else None
    return stubbed


def run_bootstrap(box, *args, **extra):
    env = box.env(SHAPA_STUB_LOG=str(box.log), **extra)
    env["PATH"] = str(box.bin)
    return subprocess.run(["/bin/sh", str(REPO / "bootstrap.sh"), *args], env=env, text=True, capture_output=True, timeout=60,
                          stdin=subprocess.DEVNULL, cwd=str(box.root))


def test_bootstrap_runs_connect_for_every_detected_harness_with_no_jq_and_no_install_script(bootstrap_box):
    r = run_bootstrap(bootstrap_box, SHAPA_MEMORY="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls(bootstrap_box)[0] == "connect --all" and "shapa connect --check" in r.stdout


def test_bootstrap_forwards_the_harness_prompt_mode_memory_and_no_mcp(bootstrap_box):
    r = run_bootstrap(bootstrap_box, "--harness", "codex", "--prompt-mode", "replace", "--no-mcp", SHAPA_MEMORY="/some where/mem")
    assert r.returncode == 0, r.stderr
    assert calls(bootstrap_box)[0] == "connect --memory /some where/mem --no-mcp --harness codex --prompt-mode replace"
    bootstrap_box.log.unlink()
    run_bootstrap(bootstrap_box, "--harness", "all", SHAPA_MEMORY="")
    assert calls(bootstrap_box)[0] == "connect --all"


def test_bootstrap_with_no_hooks_installs_only_the_tool(bootstrap_box):
    r = run_bootstrap(bootstrap_box, SHAPA_NO_HOOKS="1")
    assert r.returncode == 0 and not [c for c in calls(bootstrap_box) if c.startswith("connect")]


def test_a_connect_that_reports_a_problem_does_not_fail_the_install_of_the_tool(bootstrap_box):
    logging_shapa(bootstrap_box.bin / "shapa", code=1)
    r = run_bootstrap(bootstrap_box)
    assert r.returncode == 0 and "reported a problem" in r.stdout


# --- a machine with no global wiki ----------------------------------------------------------------------------------

def test_a_machine_without_a_global_wiki_gets_one_and_an_uninstall_leaves_it(box):  # noqa: F811
    shutil.rmtree(box.shapa)
    box.shapa_bin()
    box.claude.mkdir()
    r = box.connect("--harness", "claude", "--prompt-mode", "skip", "--no-mcp", "--no-host")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box.shapa / "memory" / "AGENTS.md").is_file() and "create the global wiki" in r.stdout
    r = box.connect("--uninstall", "--harness", "claude")
    assert r.returncode == 0 and (box.shapa / "memory" / "AGENTS.md").is_file() and not (box.claude / "settings.json").exists()


def test_a_check_and_a_dry_run_do_not_create_the_wiki(box):  # noqa: F811
    shutil.rmtree(box.shapa)
    box.shapa_bin()
    box.claude.mkdir()
    for flag in ("--check", "--dry-run"):
        box.connect("--harness", "claude", "--prompt-mode", "skip", "--no-mcp", "--no-host", flag)
    assert not (box.shapa / "memory").exists()
    box.connect("--harness", "claude", "--prompt-mode", "skip", "--no-mcp", "--no-host", "--no-wiki")
    assert not (box.shapa / "memory").exists()


# --- the SYNC line, and a session start output that is one envelope ---------------------------------------------------------------------

def test_the_session_start_command_shows_the_sync_line_of_the_hook_that_ran_before_it(box, monkeypatch):  # noqa: F811
    monkeypatch.setattr(remote, "hosted_mcp_url", lambda: None)
    box.shapa_bin()
    rdir = box.root / "remote"
    rdir.mkdir()
    (rdir / "last-hook.json").write_text(json.dumps({"at": int(time.time()), "line": "sent 2, received 1 (my-repo)"}))
    reports, status = connect.run(connect.Opts(harnesses=["claude-code"], prompt_mode="skip", no_mcp=True, no_host=True, no_install=True))
    assert status == 0
    start = hook_commands(box.settings(), "SessionStart")[0]
    r = subprocess.run(["sh", "-c", start], input="{}", text=True, capture_output=True, timeout=60, cwd=str(box.root),
                       env=box.env(SHAPA_REMOTE_DIR=str(rdir)))
    assert r.returncode == 0, r.stderr
    assert "SYNC: sent 2, received 1 (my-repo)" in r.stdout  # in the hook output the session reads, not in a discarded stream


def test_a_sync_that_prints_a_line_leaves_the_session_start_output_one_valid_envelope(box, monkeypatch):  # noqa: F811
    """`shapa remote sync --hook` says what it did (sent, received, or why it could not) on stdout; ahead of bootstrap's JSON
    that makes the whole output text, which Claude Code reads as plain text and not as the session context."""
    monkeypatch.setattr(remote, "hosted_mcp_url", lambda: None)
    shim = box.shapa_bin()
    real = shim.read_text()
    shim.write_text("#!/bin/sh\ncase \"$1 $2\" in\n  \"remote sync\") echo 'shapa remote: sync skipped - the stored login cannot be read'; exit 0;;\nesac\n"
                    + real.split("\n", 1)[1])
    box.claude.mkdir()
    reports, status = connect.run(connect.Opts(harnesses=["claude-code"], prompt_mode="skip", no_mcp=True, no_host=True, no_install=True))
    assert status == 0
    command = hook_commands(box.settings(), "SessionStart")[0]
    r = subprocess.run(["sh", "-c", command], input="{}", text=True, capture_output=True, timeout=60, cwd=str(box.root), env=box.env())
    assert r.returncode == 0, r.stderr
    envelope = json.loads(r.stdout)  # the whole output parses: nothing is printed ahead of the envelope
    assert "additionalContext" in json.dumps(envelope)
    assert "sync skipped" not in r.stdout
