"""Break-it pass over ``shapa lifecycle``: an abuser's view of prune, reap and sweep.

Four classes, each a way the housekeeping could be turned against the machine it cleans:

1. symlink traversal: a link (or a symlinked ancestor) that makes a delete land outside its root;
2. a process of another user, or of a live session, taken by the reaper;
3. a stub removal that re-opens a path a sandbox hides;
4. a path with spaces, newlines or other shell-hostile characters.

Every case asserts the outside tree and the live process are untouched. Neutral fixtures only."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from shapa.lifecycle import prune, reap, safe, sweep

NOW = 2_000_000_000.0
OLD = NOW - 10 * sweep.DAY


def make(path, mtime=None, content="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def age(path, seconds):
    stamp = time.time() - seconds
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            os.utime(os.path.join(dirpath, name), (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp), follow_symlinks=False)


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    home.mkdir()
    root = (tmp_path / "work").resolve()
    (root / ".local" / "tmp").mkdir(parents=True)
    config = tmp_path / "cfg" / ".claude"
    config.mkdir(parents=True)
    config = config.resolve()
    outside = tmp_path / "outside"
    make(outside / "precious.txt", content="keep")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("SHAPA_HOME", str(home / ".shapa"))
    monkeypatch.setattr(prune, "STUB_MIN_AGE", 0)
    w = type("World", (), {})()
    w.tmp, w.home, w.root, w.config, w.outside = tmp_path, home, root, config, outside
    w.precious = outside / "precious.txt"
    return w


def git(*args, cwd):
    subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                   cwd=cwd, check=True, capture_output=True)


def repo_with_orphan(root, name="repo"):
    repo = root / name
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=repo)
    return repo


# --- 1. symlink traversal -----------------------------------------------------------------------------

def test_prune_never_follows_a_symlinked_trash_dir(world):
    (world.root / ".local" / "trash").symlink_to(world.outside)
    (world.root / ".local" / "tmp" / "s1").mkdir()
    report = prune.session_end({"session_id": "s1"}, live=set())
    assert (world.root / ".local" / "tmp" / "s1").exists()              # nothing moved through the link
    assert sorted(p.name for p in world.outside.iterdir()) == ["precious.txt"]
    assert report.refused


def test_prune_never_follows_a_symlinked_dot_worktrees(world):
    repo = repo_with_orphan(world.root)
    victim = world.outside / "stale-looking"
    victim.mkdir()
    age(victim, 2 * 3600)
    (repo / ".worktrees").symlink_to(world.outside)
    prune.session_end({"session_id": "x"}, live=set())
    assert victim.exists() and world.precious.exists()


def test_prune_never_enters_a_symlinked_directory_while_walking(world):
    (world.root / "link").symlink_to(world.outside)
    stub = world.outside / ".claude" / ".cc-writes"
    stub.mkdir(parents=True)
    prune.session_end({"session_id": "x"}, live=set())
    assert stub.exists()                                                # a stub behind a link is not ours


def test_prune_leaves_a_stub_that_holds_a_symlink(world):
    stub = world.root / "repo" / ".claude"
    (stub / ".cc-writes").mkdir(parents=True)
    (stub / "settings.json").symlink_to(world.precious)
    prune.session_end({"session_id": "x"}, live=set())
    assert (stub / "settings.json").is_symlink() and world.precious.read_text() == "keep"


def test_prune_leaves_a_bang_entry_that_is_a_symlink(world):
    (world.root / "!link").symlink_to(world.outside)
    prune.session_end({"session_id": "x"}, live=set())
    assert (world.root / "!link").is_symlink() and world.precious.exists()


def test_prune_refuses_a_scratch_entry_whose_ancestor_became_a_symlink(world):
    base = world.root / ".local" / "tmp"
    base.rmdir()
    (world.root / ".local" / "tmp").symlink_to(world.outside)
    with pytest.raises(safe.Refused):
        safe.guard(base / "precious.txt", base, world.root)
    prune.session_end({"session_id": "precious.txt"}, live=set())
    assert world.precious.exists()


def test_sweep_never_follows_a_symlinked_ancestor_of_its_areas(world):
    versions = world.outside / "claude" / "versions"
    for v in ("2.1.1", "2.1.2", "2.1.3"):
        make(versions / v, OLD)
    (world.home / ".local").mkdir()
    (world.home / ".local" / "share").symlink_to(world.outside)          # ~/.local/share is a link
    s = sweep.Sweep(now=NOW, busy=set())
    sweep.sweep_versions(s)
    assert sorted(p.name for p in versions.iterdir()) == ["2.1.1", "2.1.2", "2.1.3"]


def test_sweep_never_follows_a_symlinked_cache_parent(world):
    builds = world.outside / "ms-playwright"
    for name in ("chromium-1", "chromium-2"):
        make(builds / name / "bin", OLD)
    (world.home / ".cache").symlink_to(world.outside)
    sweep.sweep_browser_builds(sweep.Sweep(now=NOW, busy=set()))
    assert sorted(p.name for p in builds.iterdir()) == ["chromium-1", "chromium-2"]


def test_sweep_never_follows_a_symlinked_config_subdir(world):
    make(world.outside / "x.log", OLD)
    (world.config / "debug").symlink_to(world.outside)
    sweep.sweep_claude_data(sweep.Sweep(now=NOW, busy=set()))
    assert (world.outside / "x.log").exists()


def test_the_trash_purge_does_not_follow_links_inside_a_batch(world):
    batch = world.root / ".local" / "trash" / "t-old"
    batch.mkdir(parents=True)
    (batch / "link").symlink_to(world.outside)
    age(batch, 3 * sweep.DAY)
    assert safe.purge_trash(world.root, now=time.time()) == 1
    assert world.precious.read_text() == "keep"


# --- 2. reap aimed at another user's or a live session's process --------------------------------------

def test_reap_never_signals_a_process_that_is_no_longer_this_users(world, monkeypatch):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        started = reap.snapshot()[child.pid]["started"]
        monkeypatch.setattr(os, "getuid", lambda: os.stat(f"/proc/{child.pid}").st_uid + 1)
        reap.stop_all([child.pid], {child.pid: {"started": started}}, grace=0.3)
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()


def proc(pid, ppid, argv, claude_pid=None, session=None, age_s=60):
    return {"pid": pid, "ppid": ppid, "started": NOW - age_s, "claude_pid": claude_pid, "session": session,
            "argv": argv, "rss": 1, "opencode_pid": None, "opencode_session": None}


CLAUDE = ["/home/u/.local/share/claude/versions/2.1.0"]


def test_a_live_sessions_tools_are_not_orphans_even_with_a_forged_session_id():
    t = {p["pid"]: p for p in (
        proc(100, 1, CLAUDE),
        proc(101, 100, ["node", "dev"], 100, "A"),
        proc(102, 100, ["node", "mcp"], 100, "A"),
        proc(900, 1, ["python3", "reap"]),
    )}
    for mode in ("session-start", "stop", "session-end"):
        for forged in ("B", "", "A\n", "../A"):
            assert not {101, 102} & set(reap.targets(t, mode, forged, 900, NOW))


def test_session_end_of_one_session_leaves_a_second_live_session_alone():
    t = {p["pid"]: p for p in (
        proc(100, 1, CLAUDE), proc(101, 100, ["bash"], 100, "A"), proc(102, 101, ["node", "a"], 100, "A"),
        proc(200, 1, CLAUDE), proc(201, 200, ["bash"], 200, "B"), proc(202, 201, ["node", "b"], 200, "B"),
        proc(901, 101, ["python3", "reap"], 100, "A"),
    )}
    chosen = reap.targets(t, "session-end", "A", 901, NOW)
    assert 102 in chosen and not {201, 202, 200, 100} & set(chosen)


def test_an_agent_owned_by_another_user_makes_our_process_no_orphan():
    t = {p["pid"]: p for p in (proc(301, 1, ["workerd"], 300, "C"), proc(900, 1, ["python3", "reap"]))}
    assert reap.targets(t, "session-start", "", 900, NOW) == {301: "orphan"}
    assert reap.targets(t, "session-start", "", 900, NOW, foreign=lambda pid, check: True) == {}


def test_the_reaper_never_signals_pid_one_the_hook_or_a_reused_pid():
    assert reap.send(1, signal.SIGTERM, 0) is False
    assert reap.send(os.getpid(), signal.SIGTERM, 0) is False
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        started = reap.snapshot()[child.pid]["started"]
        assert reap.send(child.pid, signal.SIGTERM, started - 5000) is False
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()


# --- 3. a stub removal that re-opens a path a sandbox hides ------------------------------------------

def fake_proc(tmp, pids):
    """pids: {pid: (mount namespace or None, mountinfo text or None (unreadable) or '' (gone))}."""
    proc_dir = tmp / "proc"
    for pid, (ns, mountinfo) in pids.items():
        d = proc_dir / str(pid)
        (d / "ns").mkdir(parents=True)
        if ns:
            (d / "ns" / "mnt").symlink_to(ns)
        if mountinfo is not None:
            (d / "mountinfo").write_text(mountinfo)
    return proc_dir


LINE = "1 2 0:7 / {} rw - tmpfs tmpfs rw\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_an_unreadable_mount_table_of_this_users_process_means_unknown(world):
    proc_dir = fake_proc(world.tmp, {10: ("mnt:[1]", LINE.format("/w/.claude/settings.json")),
                                     11: ("mnt:[2]", LINE.format("/w/other"))})
    (proc_dir / "11" / "mountinfo").chmod(0)
    assert prune.live_mount_points(proc_dir) is None                    # one table we cannot read: keep every stub


def test_a_process_that_vanished_mid_read_is_not_a_hole(world):
    proc_dir = fake_proc(world.tmp, {10: ("mnt:[1]", LINE.format("/w/a")), 11: ("mnt:[2]", None)})
    assert prune.live_mount_points(proc_dir) == {"/w/a"}


def test_stubs_stay_when_the_mount_table_cannot_be_read(world, monkeypatch):
    stub = world.root / "repo" / ".claude" / ".cc-writes"
    stub.mkdir(parents=True)
    monkeypatch.setattr(prune, "live_mount_points", lambda proc=None: None)
    prune.session_end({"session_id": "x"})
    prune.stop({"session_id": "x"})
    assert stub.exists()


def test_a_mount_on_a_stub_is_seen_through_spaces_and_escapes(world):
    stub = world.root / "my repo" / ".claude"
    (stub / ".cc-writes").mkdir(parents=True)
    escaped = str(stub).replace(" ", "\\040")
    proc_dir = fake_proc(world.tmp, {10: ("mnt:[1]", LINE.format(escaped))})
    live = prune.live_mount_points(proc_dir)
    assert str(stub) in live and prune.mounted(stub, live)
    run = prune.Run(world.root)
    prune.remove_stubs(run, [stub.parent], live, world.root, fresh=lambda: live)
    assert stub.exists()


def test_a_sandbox_that_starts_during_the_scan_keeps_its_stub(world):
    stub = world.root / "repo" / ".claude"
    (stub / ".cc-writes").mkdir(parents=True)
    run = prune.Run(world.root)
    started = {str(stub / ".cc-writes")}
    prune.remove_stubs(run, [stub.parent], set(), world.root, fresh=lambda: started)
    assert stub.exists() and run.report.stubs == []


# --- 4. paths with spaces and other hostile characters ------------------------------------------------

HOSTILE = ["with space", "new\nline", "quote'd", 'dq"uote', "semi;colon", "dollar$HOME", "back`tick`", "glob*", "-dash", "ünï"]


@pytest.mark.parametrize("name", HOSTILE)
def test_prune_moves_a_hostile_named_session_scratch_dir_only_when_the_id_is_valid(world, name):
    base = world.root / ".local" / "tmp"
    (base / name).mkdir()
    keep = base / "keep"
    keep.mkdir()
    prune.session_end({"session_id": name}, live=set())
    assert keep.exists()
    assert (base / name).exists()                                       # an invalid id is ignored, not interpreted


@pytest.mark.parametrize("name", HOSTILE)
def test_prune_trashes_a_stale_hostile_named_entry_exactly_once_and_nothing_else(world, name):
    base = world.root / ".local" / "tmp"
    stale = base / name
    stale.mkdir()
    (stale / "f").write_text("x")
    other = base / "other"
    other.mkdir()
    age(stale, 3 * 86400)
    prune.sweep_scratch(prune.Run(world.root), set())
    assert not stale.exists() and other.exists()
    assert [p.name for b in (world.root / ".local" / "trash").iterdir() for p in b.iterdir()] == [name]


@pytest.mark.parametrize("name", HOSTILE)
def test_sweep_drops_a_hostile_named_old_entry_and_only_it(world, name):
    base = world.config / "debug"
    old = make(base / name, OLD)
    fresh = make(base / "fresh", NOW - 60)
    sweep.sweep_claude_data(sweep.Sweep(now=NOW, busy=set()))
    assert not old.exists() and fresh.exists()


def test_a_checkout_path_with_spaces_and_a_newline_is_swept_and_registered_correctly(world):
    repo = world.tmp / "my\nrepo with space"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    wt = repo / ".worktrees" / "wt one"
    gitdir = repo / ".git" / "worktrees" / "wt-one"
    make(gitdir / "index", OLD)
    make(wt / ".git", OLD, f"gitdir: {gitdir}")
    make(wt / "node_modules" / "p" / "i.js", OLD)
    sweep.sweep_build_output(sweep.Sweep(now=NOW, busy=set()), [safe.real(wt)])
    assert not (wt / "node_modules").exists() and (wt / ".git").exists()
