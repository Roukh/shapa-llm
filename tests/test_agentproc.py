"""Is this process under an agent harness, or not an operator's terminal at all? Read from a fake /proc: a process
wrapped in `script` or `env -u` has lost the harness variable but not the harness above it."""

from pathlib import Path

import pytest

from shapa import agentproc, policycmd


def proc(tmp_path, tree, environ=None, leader=None):
    """tree: {pid: (comm, ppid)}; environ: {pid: [NAME, ...]}; leader: {pid: session leader pid}."""
    root = tmp_path / "proc"
    for pid, (comm, ppid) in tree.items():
        d = root / str(pid)
        d.mkdir(parents=True)
        (d / "comm").write_text(comm + "\n")
        sid = (leader or {}).get(pid, pid)
        (d / "stat").write_text(f"{pid} ({comm}) S {ppid} {pid} {sid} 0 -1 0\n")
        names = (environ or {}).get(pid, [])
        (d / "environ").write_bytes(b"\0".join(f"{n}=1".encode() for n in names) + (b"\0" if names else b""))
    return root


def test_a_terminal_under_a_login_is_an_operator(tmp_path):
    root = proc(tmp_path, {100: ("shapa", 90), 90: ("bash", 80), 80: ("tmux: server", 70), 70: ("sshd", 1)})
    assert agentproc.ancestor_agent(root, 100) is None


def test_a_harness_among_the_parents_is_refused_by_its_program_name(tmp_path):
    root = proc(tmp_path, {100: ("shapa", 90), 90: ("bash", 80), 80: ("claude", 70), 70: ("tmux", 1)})
    assert "claude" in agentproc.ancestor_agent(root, 100)


def test_a_parent_that_still_has_the_harness_variable_is_refused_when_this_process_unset_it(tmp_path):
    # `env -u CLAUDECODE shapa policy set ...`: this process has no variable, its grandparent has
    root = proc(tmp_path, {100: ("shapa", 90), 90: ("bash", 80), 80: ("node", 70), 70: ("tmux", 1)},
                environ={80: ["PATH", "CLAUDECODE"]})
    assert "CLAUDECODE" in agentproc.ancestor_agent(root, 100)


def test_the_session_leader_is_read_too(tmp_path):
    root = proc(tmp_path, {100: ("shapa", 90), 90: ("bash", 1), 50: ("node", 1)}, environ={50: ["CODEX_SANDBOX"]},
                leader={100: 50, 90: 50})
    assert "CODEX_SANDBOX" in agentproc.ancestor_agent(root, 100)


def test_a_pseudo_terminal_wrapper_is_refused(tmp_path):
    # `script -qec "shapa policy set ..." /dev/null` gives the process a terminal of its own
    root = proc(tmp_path, {100: ("shapa", 90), 90: ("sh", 80), 80: ("script", 70), 70: ("bash", 60), 60: ("tmux", 1)})
    assert "script" in agentproc.ancestor_agent(root, 100)


def test_a_process_with_no_login_or_terminal_emulator_above_it_cannot_be_shown_to_be_an_operator(tmp_path):
    root = proc(tmp_path, {100: ("shapa", 90), 90: ("bash", 1)})
    assert "operator's terminal" in agentproc.ancestor_agent(root, 100)


def test_without_a_proc_filesystem_the_terminal_checks_decide(tmp_path):
    assert agentproc.ancestor_agent(tmp_path / "nothing", 100) is None


def test_the_environment_variable_list_is_the_one_the_policy_command_uses():
    assert policycmd.AGENT_ENV is agentproc.AGENT_ENV_VARS
    assert {"CLAUDECODE", "CODEX_SANDBOX", "OPENCODE", "GEMINI_CLI", "CURSOR_AGENT"} <= set(agentproc.AGENT_ENV_VARS)


@pytest.fixture
def at_a_terminal(monkeypatch):
    for name in agentproc.AGENT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(policycmd, "terminal", lambda: True)


def test_policy_set_is_refused_when_an_agent_is_above_this_process_even_at_a_terminal(at_a_terminal, monkeypatch):
    monkeypatch.setattr(policycmd, "agent_above", lambda: "an ancestor process is claude")
    with pytest.raises(policycmd.CommandError, match="agent session"):
        policycmd.refuse_unless_operator()


def test_policy_set_is_allowed_when_nothing_above_it_is_an_agent(at_a_terminal, monkeypatch):
    monkeypatch.setattr(policycmd, "agent_above", lambda: None)
    policycmd.refuse_unless_operator()


import os
import shutil
import subprocess
import sys


@pytest.mark.skipif(shutil.which("script") is None or sys.platform == "win32", reason="needs script(1)")
def test_script_and_env_u_do_not_get_an_agent_past_policy_set(wikis, tmp_path):
    """The attack of the audit: `script -qec` gives the process a terminal, `env -u` drops the harness variable."""
    target = wikis.global_wiki / "shapa.toml"
    target.write_text('preset = "strict"\n', encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "SHAPA_MEMORY": str(wikis.global_wiki),
           "PYTHONPATH": str(root), "CLAUDECODE": "1", "SHAPA_REGISTRY": str(tmp_path / "wikis.json")}
    inner = f"env -u CLAUDECODE {sys.executable} -m shapa policy set preset off --layer global"
    run = subprocess.run(["script", "-qec", inner, "/dev/null"], env=env, cwd=wikis.repo, stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, timeout=60)
    out = run.stdout + run.stderr
    if "policy set" not in out:
        pytest.skip(f"script could not run the command here: {out[:200]!r}")
    assert target.read_text(encoding="utf-8") == 'preset = "strict"\n'
    assert "operator's" in out or "terminal" in out
