"""``shapa lifecycle reap``: which agent-started processes each hook event stops, and the break-it cases (another
user's process, a live session's process, an empty session id, a reused pid, a second agent with the same
session id, an owner that is alive under another user)."""

import io
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from shapa.lifecycle import reap

NOW = 1_000_000.0
CLAUDE = ["/home/u/.local/share/claude/versions/2.1.282"]
OPENCODE = ["/home/u/.opencode/bin/opencode", "serve", "--service"]


def proc(pid, ppid, argv, claude_pid=None, session=None, age=60, opencode_pid=None, opencode_session=None):
    return {"pid": pid, "ppid": ppid, "started": NOW - age, "claude_pid": claude_pid, "session": session,
            "argv": argv, "rss": 1024 * 1024, "opencode_pid": opencode_pid, "opencode_session": opencode_session}


def table(*procs):
    return {p["pid"]: p for p in procs}


@pytest.fixture
def t():
    # Session A: claude 100 (alive), shell 101, dev server 102 in its tree, headless browser 103, MCP server 104.
    # Session B: claude 200 (alive), a detached dev server 201 (old) and 202 (young). Session C: claude 300 is
    # gone; its leftover 301 is an orphan. The operator's own Chrome 400 carries no agent environment.
    return table(
        proc(100, 1, CLAUDE),
        proc(101, 100, ["/bin/bash", "-c", "x"], 100, "A"),
        proc(102, 101, ["node", "vite", "dev"], 100, "A"),
        proc(103, 102, ["/home/u/.cache/ms-playwright/chromium-1243/chrome-linux/chrome", "--type=renderer"], 100, "A"),
        proc(104, 100, ["node", "/x/node_modules/@playwright/mcp/cli.js"], 100, "A"),
        proc(200, 1, ["claude", "--resume", "b"]),
        proc(201, 1, ["node", "vite", "dev", "--port", "4420"], 200, "B", age=5 * 3600),
        proc(202, 1, ["node", "wrangler", "dev"], 200, "B", age=600),
        proc(301, 1, ["workerd", "serve"], 300, "C"),
        proc(400, 1, ["/opt/google/chrome/chrome"]),
        proc(500, 101, ["python3", "reap", "--stop"], 100, "A"),
    )


def test_session_start_takes_orphans_and_old_detached_only(t):
    assert reap.targets(t, "session-start", "A", 500, NOW) == {301: "orphan", 201: "detached leftover"}


def test_stop_adds_this_sessions_browsers_not_their_mcp_server(t):
    chosen = reap.targets(t, "stop", "A", 500, NOW)
    assert chosen.get(103) == "browser after use"
    assert 104 not in chosen and 102 not in chosen


def test_session_end_takes_the_whole_session_but_not_the_hook_chain(t):
    chosen = reap.targets(t, "session-end", "A", 500, NOW)
    assert {102, 103, 104} <= set(chosen)
    assert 101 not in chosen and 500 not in chosen


@pytest.mark.parametrize("mode", ["session-start", "stop", "session-end"])
def test_never_touches_agents_or_processes_without_the_agent_environment(t, mode):
    chosen = reap.targets(t, mode, "A", 500, NOW)
    assert not {100, 200, 400} & set(chosen)


def test_a_young_detached_process_of_a_live_session_stays(t):
    assert 202 not in reap.targets(t, "session-start", "A", 500, NOW)


def test_a_reused_agent_pid_counts_as_gone():
    t2 = table(proc(600, 1, ["/usr/bin/python3", "app.py"]), proc(601, 1, ["node", "x"], 600, "D"))
    assert reap.targets(t2, "session-start", "Z", 999, NOW) == {601: "orphan"}


# --- OpenCode ------------------------------------------------------------------------------------------

@pytest.fixture
def oc():
    return table(
        proc(700, 1, OPENCODE),
        proc(701, 700, ["/bin/bash", "-c", "x"], opencode_pid=700, opencode_session="S"),
        proc(702, 701, ["node", "vite", "dev"], opencode_pid=700, opencode_session="S"),
        proc(703, 702, ["/opt/google/chrome/chrome", "--headless=new"], opencode_pid=700, opencode_session="S"),
        proc(704, 700, ["node", "chrome-devtools-mcp"]),
        proc(705, 1, ["node", "next", "dev"], opencode_pid=700, opencode_session="S", age=5 * 3600),
        proc(801, 1, ["workerd", "serve"], opencode_pid=800, opencode_session="T"),
        proc(900, 701, CLAUDE, opencode_pid=700, opencode_session="S"),
        proc(901, 900, ["node", "x"], 900, "C", opencode_pid=700, opencode_session="S"),
        proc(950, 1, ["python3", "reap"]),
    )


def test_opencode_session_start(oc):
    assert reap.targets(oc, "session-start", "S", 950, NOW) == {801: "orphan", 705: "detached leftover"}


def test_opencode_stop_takes_the_browser(oc):
    chosen = reap.targets(oc, "stop", "S", 950, NOW)
    assert chosen.get(703) == "browser after use" and 702 not in chosen


def test_opencode_session_end_takes_the_session_not_the_server(oc):
    chosen = reap.targets(oc, "session-end", "S", 950, NOW)
    assert {701, 702, 703, 705} <= set(chosen)
    assert 700 not in chosen and 704 not in chosen
    assert 900 not in chosen and 901 not in chosen    # a claude launched in the shell owns its own tools


def test_an_opencode_tag_naming_a_non_opencode_process_counts_as_gone():
    t2 = table(proc(600, 1, ["/usr/bin/python3", "app.py"]), proc(601, 1, ["node", "x"], opencode_pid=600, opencode_session="S"))
    assert reap.targets(t2, "session-start", "Z", 999, NOW) == {601: "orphan"}


# --- browsers ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    ["/home/u/.agent-browser/browsers/chrome-152.0/chrome"],
    ["/home/u/.cache/ms-playwright/chromium_headless_shell-1234/x/chrome-headless-shell"],
    ["/opt/google/chrome/chrome", "--headless=new"],
    ["/opt/google/chrome/chrome", "--user-data-dir=/home/u/.cache/chrome-devtools-mcp/p"],
])
def test_browsers(argv):
    assert reap.is_browser(proc(1, 1, argv))


@pytest.mark.parametrize("argv", [
    ["/opt/google/chrome/chrome", "--type=renderer"],
    ["node", "/x/playwright/cli.js", "screenshot"],
    ["agent-browser", "open", "https://example.com"],
    [],
])
def test_not_browsers(argv):
    assert not reap.is_browser(proc(1, 1, argv))


# --- break-it ------------------------------------------------------------------------------------------

def test_another_users_processes_never_enter_the_table(tmp_path, monkeypatch):
    (tmp_path / "stat").write_text("btime 1\n")
    p = tmp_path / "4242"
    p.mkdir()
    (p / "stat").write_text("4242 (x) " + " ".join(["S"] + ["0"] * 18 + ["1"] + ["0"] * 5))
    (p / "environ").write_bytes(b"CLAUDE_PID=999\0CLAUDE_CODE_SESSION_ID=A\0")
    (p / "cmdline").write_bytes(b"node\0x\0")
    (p / "statm").write_text("10 10 0 0 0 0 0")
    assert 4242 in reap.snapshot(tmp_path)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(p).st_uid + 1)
    assert reap.snapshot(tmp_path) == {}


def test_an_owner_alive_under_another_user_is_not_an_orphan(t):
    # 301's owner (300) is not in this user's table but runs a claude binary for someone else
    gone = reap.targets(t, "session-start", "A", 500, NOW, foreign=lambda pid, check: pid == 300)
    assert 301 not in gone and 201 in gone


@pytest.mark.parametrize("session", ["", None, "..", "a/b", "x" * 200, "A\n"])
@pytest.mark.parametrize("mode", ["stop", "session-end"])
def test_an_empty_or_malformed_session_id_selects_nothing_by_session(t, mode, session):
    t[900] = proc(900, 1, ["node", "vite"], 100, "")           # a process whose session variable is empty
    t[901] = proc(901, 1, ["node", "vite"], 100, "A\n")
    chosen = reap.targets(t, mode, session, 500, NOW)
    assert set(chosen) <= {301, 201}               # orphans and old detached ones only, nothing by session
    assert 900 not in chosen and 901 not in chosen and 102 not in chosen


def test_a_second_agent_with_the_same_session_id_keeps_its_processes(t):
    t[210] = proc(210, 1, CLAUDE)                              # another claude resumed session id A
    t[211] = proc(211, 210, ["node", "vite", "dev"], 210, "A")
    chosen = reap.targets(t, "session-end", "A", 500, NOW)
    assert {102, 103, 104} <= set(chosen)
    assert 211 not in chosen and 210 not in chosen


def spawn():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    return child


def wait_gone(child, timeout=3):
    try:
        child.wait(timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def test_stop_all_stops_the_selected_process():
    child = spawn()
    try:
        snap = reap.snapshot()
        reap.stop_all([child.pid], snap, grace=1)
        assert wait_gone(child) and child.returncode in (-signal.SIGTERM, -signal.SIGKILL)
    finally:
        child.kill()
        child.wait()


def test_a_pid_reused_since_the_snapshot_is_never_signalled():
    child = spawn()
    try:
        snap = reap.snapshot()
        snap[child.pid]["started"] -= 1000          # as if the snapshot saw another, earlier process under this pid
        reap.stop_all([child.pid], snap, grace=0.5)
        assert child.poll() is None                 # neither SIGTERM nor SIGKILL reached it
        assert reap.send(child.pid, signal.SIGTERM, snap[child.pid]["started"]) is False
    finally:
        child.kill()
        child.wait()


def test_send_refuses_pid_one_and_itself():
    assert reap.send(1, signal.SIGTERM, 0) is False
    assert reap.send(os.getpid(), signal.SIGTERM, 0) is False


def test_send_refuses_a_process_that_is_no_longer_this_users(monkeypatch):
    child = spawn()
    try:
        started = reap.snapshot()[child.pid]["started"]
        monkeypatch.setattr(os, "getuid", lambda: os.stat("/proc/%d" % child.pid).st_uid + 1)
        assert reap.send(child.pid, signal.SIGTERM, started) is False
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize("mode", ["--session-start", "--stop", "--session-end"])
def test_the_hook_survives_garbage_and_a_failing_reap_and_exits_zero(mode, monkeypatch, capsys):
    # reap() is replaced: the real one would stop this machine's own orphans
    seen = []
    monkeypatch.setattr(reap, "reap", lambda m, s: (seen.append((m, s)), 1 / 0)[1])
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("OPENCODE_SESSION_ID", raising=False)
    assert reap.main([mode]) == 0
    assert seen and seen[0][1] == ""
    assert "division by zero" in capsys.readouterr().err


def test_dry_run_lists_and_stops_nothing():
    out = subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "reap", "--dry-run"],
                         capture_output=True, text=True)
    assert out.returncode == 0
    assert out.stdout.strip().splitlines()[-1].startswith(("Nothing to stop", "Would stop"))


def test_snapshot_reads_this_process():
    me = reap.snapshot()[os.getpid()]
    assert me["pid"] == os.getpid() and me["rss"] > 0


# --- scoping to one tree (SHAPA_REAP_WITHIN) -----------------------------------------------------------

def with_cwd(p, cwd):
    p["cwd"] = cwd
    return p


def test_within_limits_the_reaper_to_processes_started_in_that_tree():
    t = table(with_cwd(proc(301, 1, ["workerd"], 300, "C"), "/ws/proj"),
              with_cwd(proc(302, 1, ["workerd"], 300, "C"), "/ws-evil/proj"),
              with_cwd(proc(303, 1, ["workerd"], 300, "C"), "/other"),
              with_cwd(proc(304, 1, ["workerd"], 300, "C"), None),
              with_cwd(proc(900, 1, ["python3", "reap"]), "/ws"))
    assert set(reap.targets(t, "session-start", "", 900, NOW)) == {301, 302, 303, 304}
    assert set(reap.targets(t, "session-start", "", 900, NOW, within="/ws")) == {301}


def dead_pid():
    pid = 4_000_000
    while os.path.exists(f"/proc/{pid}"):
        pid += 1
    return pid


def test_the_env_scope_reaches_only_a_tree_and_a_scoped_run_cannot_touch_other_orphans(tmp_path, monkeypatch):
    scope = tmp_path.resolve()
    monkeypatch.setenv("SHAPA_REAP_WITHIN", str(scope))
    env = {**os.environ, "CLAUDE_PID": str(dead_pid()), "CLAUDE_CODE_SESSION_ID": "scope-session"}
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    inside = subprocess.Popen(sleeper, cwd=scope, env=env, start_new_session=True)
    outside = subprocess.Popen(sleeper, cwd="/", env=env, start_new_session=True)
    try:
        chosen, table_now = reap.reap("session-start", "", kill=lambda pids, table: None)
        assert chosen.get(inside.pid) == "orphan" and outside.pid not in chosen
        assert all(Path(table_now[pid]["cwd"]).is_relative_to(scope) for pid in chosen)
    finally:
        for child in (inside, outside):
            child.kill()
            child.wait()
