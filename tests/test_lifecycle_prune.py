"""``shapa lifecycle prune``: scratch, stubs, orphan worktree dirs, and the break-it cases (symlink traversal,
a path with spaces, a live sandbox mount, a wiki inside a candidate, a hostile session id, a refused root)."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from shapa.lifecycle import prune, safe

DAY = 86400


def git(*args, cwd):
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "work space"          # a space on purpose: every path must survive it
    (root / ".local" / "tmp").mkdir(parents=True)
    config = tmp_path / "harness" / ".claude"
    (config / "skills").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setattr(prune, "STUB_MIN_AGE", 0)
    env = type("Env", (), {})()
    env.tmp, env.home, env.root, env.config = tmp_path, home, root.resolve(), config.resolve()
    env.base = env.root / ".local" / "tmp"
    return env


def age(path, seconds):
    stamp = time.time() - seconds
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            os.utime(os.path.join(dirpath, name), (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def trash_names(root):
    trash = root / ".local" / "trash"
    return sorted(p.name for b in trash.iterdir() for p in b.iterdir()) if trash.is_dir() else []


# --- scratch -------------------------------------------------------------------------------------------

def test_session_end_moves_only_its_own_scratch_to_the_trash(env):
    mine, other = env.base / "s1", env.base / "s2"
    for d in (mine, other):
        (d / "shots").mkdir(parents=True)
        (d / "shots" / "a.png").write_bytes(b"x")
    prune.session_end({"session_id": "s1"}, live=set())
    assert not mine.exists() and other.exists()
    assert trash_names(env.root) == ["s1"]      # recoverable, not deleted


def test_stale_scratch_is_swept_recent_and_kept_local_are_not(env):
    stale, fresh = env.base / "old", env.base / "new"
    for d in (stale, fresh):
        d.mkdir()
        (d / "f.txt").write_text("x")
    age(stale, 3 * DAY)
    kept = env.root / ".local" / "backups"
    kept.mkdir()
    (kept / "data.bin").write_bytes(b"y")
    age(kept, 30 * DAY)
    run = prune.Run(env.root)
    assert prune.sweep_scratch(run, set()) == ["old"]
    assert fresh.exists() and kept.exists()


def test_a_recent_file_inside_an_old_dir_keeps_it(env):
    d = env.base / "long-task"
    d.mkdir()
    (d / "old.txt").write_text("x")
    age(d, 5 * DAY)
    (d / "new.txt").write_text("y")
    assert prune.sweep_scratch(prune.Run(env.root), set()) == []


def test_trash_is_purged_after_48_hours_and_only_the_trash(env):
    (env.base / "s1").mkdir()
    prune.session_end({"session_id": "s1"}, live=set())
    batch = next((env.root / ".local" / "trash").iterdir())
    outside = env.root / ".local" / "backups"
    outside.mkdir()
    assert safe.purge_trash(env.root, now=time.time()) == 0 and batch.exists()
    assert safe.purge_trash(env.root, now=time.time() + 3 * DAY) == 1
    assert not batch.exists() and outside.exists()


def test_a_symlink_to_outside_is_refused_and_never_followed(env):
    outside = env.tmp / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    link = env.base / "s9"
    link.symlink_to(outside)
    report = prune.session_end({"session_id": "s9"}, live=set())
    assert (outside / "precious.txt").read_text() == "keep"
    assert link.is_symlink()                    # refused: left exactly as found
    assert any(p == link for p, _ in report.refused)


def test_a_symlink_staying_inside_the_root_moves_as_a_link(env):
    target = env.root / "src"
    target.mkdir()
    (target / "a.txt").write_text("keep")
    (env.base / "s8").symlink_to(target)
    prune.session_end({"session_id": "s8"}, live=set())
    assert not (env.base / "s8").is_symlink()
    assert (target / "a.txt").read_text() == "keep"


def test_a_symlinked_tmp_base_is_never_entered(env):
    elsewhere = env.tmp / "elsewhere"
    (elsewhere / "s1").mkdir(parents=True)
    env.base.rmdir()
    env.base.symlink_to(elsewhere)
    prune.session_end({"session_id": "s1"}, live=set())
    assert (elsewhere / "s1").exists()


def test_a_symlinked_local_dir_is_never_entered(env):
    elsewhere = env.tmp / "elsewhere"
    (elsewhere / "tmp" / "s1").mkdir(parents=True)
    (env.root / ".local" / "tmp").rmdir()
    (env.root / ".local").rmdir()
    (env.root / ".local").symlink_to(elsewhere)
    prune.session_end({"session_id": "s1"}, live=set())
    assert (elsewhere / "tmp" / "s1").exists()


@pytest.mark.parametrize("sid", ["../keep", "..", ".", "", "a/b", "x" * 200, "ok\n", ".hidden", "a\0b"])
def test_hostile_session_ids_touch_nothing(env, sid):
    victim = env.root / ".local" / "keep"
    victim.mkdir()
    (env.base / "other").mkdir()
    prune.session_end({"session_id": sid}, live=set())
    assert victim.exists() and (env.base / "other").exists()


def test_scratch_holding_a_wiki_is_never_moved(env):
    scratch = env.base / "s1"
    (scratch / "copy" / ".shapa").mkdir(parents=True)
    (scratch / "copy" / ".shapa" / "shapa.db").write_bytes(b"db")
    (env.base / "s2").mkdir()
    (env.base / "s2" / "shapa.db").write_bytes(b"db")
    report = prune.session_end({"session_id": "s1"}, live=set())
    assert (scratch / "copy" / ".shapa" / "shapa.db").exists()
    assert any("wiki" in why for _, why in report.refused)
    age(env.base / "s2", 3 * DAY)
    prune.sweep_scratch(prune.Run(env.root), set())
    assert (env.base / "s2" / "shapa.db").exists()


@pytest.mark.parametrize("bad", ["/", "HOME", "PARENT_OF_HOME"])
def test_a_root_that_is_slash_home_or_above_it_is_a_no_op(env, bad, monkeypatch):
    target = {"/": Path("/"), "HOME": env.home, "PARENT_OF_HOME": env.home.parent}[bad]
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(target))
    with pytest.raises(safe.Refused):
        prune.Run(target)
    # the hook entry swallows it and exits 0
    assert prune.main.__name__ == "main"
    proc = subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "prune", "--session-end"], input="{}",
                          capture_output=True, text=True, env={**os.environ, "CLAUDE_PROJECT_DIR": str(target)})
    assert proc.returncode == 0


def test_guard_refuses_root_home_and_slash_as_targets(env):
    for victim in (env.root, env.home, Path("/")):
        with pytest.raises(safe.Refused):
            safe.guard(victim, victim.parent, env.root)


# --- stubs ---------------------------------------------------------------------------------------------

def test_sandbox_stubs_go_and_real_content_stays(env):
    repo = env.root / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo / ".claude" / ".cc-writes").mkdir(parents=True)
    (repo / "sub" / ".claude" / ".cc-writes").mkdir(parents=True)
    (env.root / ".git").mkdir()
    (env.root / ".git" / "config.worktree").write_text("")
    (env.root / "!.").mkdir()
    (env.root / "!." / ".env.example").write_text("")
    (env.root / "!.env.dist").write_text("")
    real = env.root / "other" / ".claude"
    real.mkdir(parents=True)
    (real / "notes.md").write_text("keep me")
    (env.root / "!important.txt").write_text("not a stub")
    report = prune.session_end({"session_id": "x"}, live=set())
    for gone in (repo / ".claude", repo / "sub" / ".claude", env.root / ".git", env.root / "!.",
                 env.root / "!.env.dist"):
        assert not gone.exists(), gone
    assert (repo / ".git" / "HEAD").exists() and (real / "notes.md").exists()
    assert (env.root / "!important.txt").exists()
    assert real in report.stray and env.config.exists()


def test_stubs_inside_scratch_trees_are_pruned_at_stop(env):
    scratch = env.root / "repo" / ".local" / "tmp" / "s9" / "proj" / "ui"
    (scratch / ".claude" / ".cc-writes").mkdir(parents=True)
    (env.root / "repo" / ".local" / "tmp" / "s9" / "shot.png").write_bytes(b"x")
    prune.stop({"session_id": "abc"}, live=set())
    assert not (scratch / ".claude").exists()
    assert (env.root / "repo" / ".local" / "tmp" / "s9" / "shot.png").exists()


def fake_proc(tmp, pid, starttime):
    proc = tmp / "proc"
    (proc / str(pid)).mkdir(parents=True, exist_ok=True)
    fields = ["S"] + ["0"] * 18 + [str(starttime)] + ["0"] * 5
    (proc / str(pid) / "stat").write_text(f"{pid} (claude) {' '.join(fields)}\n")
    return proc


def write_lock(claude, pid, started):
    claude.mkdir(parents=True, exist_ok=True)
    (claude / ".cc-writes").mkdir(exist_ok=True)
    (claude / "scheduled_tasks.lock").write_text(json.dumps({"sessionId": "s", "pid": pid, "procStart": str(started)}))


def test_a_dead_sessions_scheduler_lock_is_a_stub_a_live_one_is_not(env, monkeypatch):
    dead, reused, alive = (env.root / n / ".claude" for n in ("gone", "reused", "busy"))
    write_lock(dead, 4242, 100)
    write_lock(reused, 777, 100)
    write_lock(alive, 555, 300)
    proc = fake_proc(env.tmp, 777, 900)
    fake_proc(env.tmp, 555, 300)
    monkeypatch.setattr(prune, "PROC", proc)
    report = prune.session_end({"session_id": "x"}, live=set())
    assert not dead.exists() and not reused.exists()
    assert (alive / "scheduled_tasks.lock").exists() and alive in report.stray


def test_an_unreadable_lock_is_kept(env, monkeypatch):
    claude = env.root / "odd" / ".claude"
    claude.mkdir(parents=True)
    (claude / "scheduled_tasks.lock").write_text("not json")
    monkeypatch.setattr(prune, "PROC", env.tmp / "empty-proc")
    prune.session_end({"session_id": "x"}, live=set())
    assert (claude / "scheduled_tasks.lock").exists()


def test_the_config_dir_is_never_pruned_but_its_nested_stubs_are(env):
    (env.config / "skills").rmdir()
    (env.config / ".claude" / ".cc-writes").mkdir(parents=True)
    (env.config / "keep").mkdir()
    (env.config / "keep" / "SKILL.md").write_text("real")
    (env.config / "keep" / ".claude").mkdir()
    prune.stop({"session_id": "x"}, live=set())
    assert env.config.exists() and not (env.config / ".claude").exists()
    assert not (env.config / "keep" / ".claude").exists()
    assert (env.config / "keep" / "SKILL.md").exists()


def test_a_stub_a_live_sandbox_has_mounted_is_kept_until_it_ends(env, monkeypatch):
    busy = env.root / ".claude"
    busy.mkdir()
    (busy / "settings.json").write_text("")
    bang = env.root / "!.env.dist"
    bang.write_text("")
    idle = env.root / "repo" / ".claude" / ".cc-writes"
    idle.mkdir(parents=True)
    mounts = {str(busy / "settings.json"), str(bang)}
    monkeypatch.setattr(prune, "live_mount_points", lambda proc=None: mounts)
    report = prune.session_end({"session_id": "x"})
    assert (busy / "settings.json").exists() and bang.exists()
    assert busy not in report.stray                 # a mounted stub is not "real content"
    assert not idle.parent.exists()
    mounts.clear()                                  # the sandboxed command ended
    prune.session_end({"session_id": "x"})
    assert not busy.exists() and not bang.exists()


def test_mount_table_is_read_again_before_a_stub_is_deleted(env):
    stub = env.root / "repo" / ".claude"
    (stub / ".cc-writes").mkdir(parents=True)
    run = prune.Run(env.root)
    # empty at the first read, a sandbox mounts the stub before the delete
    prune.remove_stubs(run, [env.root / "repo"], set(), env.root, fresh=lambda: {str(stub / ".cc-writes")})
    assert stub.exists() and run.report.stubs == []
    prune.remove_stubs(run, [env.root / "repo"], set(), env.root, fresh=lambda: set())
    assert not stub.exists()


def test_a_mounted_stub_stays_and_is_not_reported_stray(env):
    busy = env.root / ".claude"
    busy.mkdir()
    (busy / "settings.json").write_text("")
    live = {str(busy / "settings.json")}
    run = prune.Run(env.root)
    prune.remove_stubs(run, [env.root], live, env.root, fresh=lambda: live)
    assert (busy / "settings.json").exists()
    assert prune.stub_entries(env.root, live) == []


def test_unknown_mounts_keep_every_stub(env, tmp_path, monkeypatch):
    stub = env.root / "repo" / ".claude" / ".cc-writes"
    stub.mkdir(parents=True)
    monkeypatch.setattr(prune, "live_mount_points", lambda proc=None: None)
    report = prune.session_end({"session_id": "x"})
    assert stub.exists() and report.stubs == []
    empty = tmp_path / "proc"
    empty.mkdir()
    monkeypatch.undo()
    assert prune.live_mount_points(empty) is None
    assert prune.live_mount_points(tmp_path / "no-proc") is None


def test_recently_touched_stubs_wait_and_a_write_mid_delete_aborts(env, monkeypatch):
    stub = env.root / "repo" / ".claude"
    (stub / ".cc-writes").mkdir(parents=True)
    monkeypatch.setattr(prune, "STUB_MIN_AGE", 30)
    prune.stop({"session_id": "x"}, live=set())
    assert stub.exists()
    age(stub, 60)
    prune.stop({"session_id": "x"}, live=set())
    assert not stub.exists()
    (stub / ".cc-writes").mkdir(parents=True)
    (stub / ".cc-writes" / "tmp").write_text("")
    age(stub, 60)
    real_unlink = Path.unlink

    def write_then_unlink(path, *a, **kw):
        if path.name == "tmp" and not path.read_text():
            path.write_text("staged by another session")
            raise OSError("raced")
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(Path, "unlink", write_then_unlink)
    prune.stop({"session_id": "x"}, live=set())
    assert (stub / ".cc-writes" / "tmp").read_text() == "staged by another session"


def test_stop_prunes_stubs_only_and_prints_nothing(env, capsys):
    (env.root / "repo" / ".claude" / ".cc-writes").mkdir(parents=True)
    orphan = env.root / "proj" / ".worktrees" / "gone"
    orphan.mkdir(parents=True)
    git("init", "-q", cwd=env.root / "proj")
    age(orphan, 2 * 3600)
    prune.stop({"session_id": "abc"}, live=set())
    assert capsys.readouterr().out == ""
    assert not (env.root / "repo" / ".claude").exists()
    assert orphan.exists()


def test_live_mount_points_reads_each_namespace_once_and_unescapes(tmp_path):
    proc = tmp_path / "proc"
    line = "1335 1334 0:7 /null {} ro,nosuid - devtmpfs devtmpfs rw\n"
    for pid, ns, point in (("10", "mnt:[1]", "/w/.claude/settings.json"), ("11", "mnt:[1]", "/w/never-read"),
                           ("12", "mnt:[2]", "/w/a\\040b/.claude")):
        (proc / pid / "ns").mkdir(parents=True)
        (proc / pid / "ns" / "mnt").symlink_to(ns)
        (proc / pid / "mountinfo").write_text(line.format(point))
    (proc / "self").mkdir()
    points = prune.live_mount_points(proc)
    assert len({"/w/.claude/settings.json", "/w/never-read"} & points) == 1
    assert "/w/a b/.claude" in points
    assert prune.mounted(Path("/w/a b"), points) and not prune.mounted(Path("/w/.cla"), points)


# --- orphan worktrees ----------------------------------------------------------------------------------

def make_repo(path):
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init", cwd=path)


def test_orphan_worktree_dirs_move_to_the_trash_registered_and_unsafe_ones_stay(env):
    repo = env.root / "repo"
    make_repo(repo)
    live = repo / ".worktrees" / "live"
    git("worktree", "add", "-q", "-b", "live", str(live), cwd=repo)
    leftover = repo / ".worktrees" / "leftover"
    (leftover / ".local" / "fixtures").mkdir(parents=True)
    (leftover / ".local" / "fixtures" / "harness.py").write_text("x")
    pruned = repo / ".worktrees" / "pruned"
    pruned.mkdir()
    (pruned / ".git").write_text("gitdir: /nonexistent\n")
    (pruned / "wip.py").write_text("uncommitted")
    fresh = repo / ".worktrees" / "being-created"
    fresh.mkdir()
    for path in (leftover, pruned):
        age(path, 2 * 3600)
    report = prune.session_end({"session_id": "x"}, live=set())
    assert not leftover.exists() and live.exists() and fresh.exists()
    assert (pruned / "wip.py").exists() and pruned in report.kept
    assert "leftover" in trash_names(env.root)


def test_an_orphan_with_a_nested_clone_or_a_wiki_is_kept(env):
    repo = env.root / "repo"
    make_repo(repo)
    parked = repo / ".worktrees" / "parked"
    (parked / "deep" / "clone" / ".git").mkdir(parents=True)
    (parked / "deep" / "clone" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (parked / "deep" / "clone" / "work.py").write_text("unpushed")
    wiki = repo / ".worktrees" / "wiki"
    (wiki / ".shapa").mkdir(parents=True)
    (wiki / ".shapa" / "shapa.db").write_bytes(b"db")
    for path in (parked, wiki):
        age(path, 2 * 3600)
    report = prune.session_end({"session_id": "x"}, live=set())
    assert (parked / "deep" / "clone" / "work.py").exists() and parked in report.kept
    assert (wiki / ".shapa" / "shapa.db").exists()


def test_an_orphan_that_is_a_symlink_leaving_the_root_is_refused(env):
    repo = env.root / "repo"
    make_repo(repo)
    outside = env.tmp / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    link = repo / ".worktrees" / "escape"
    link.parent.mkdir()
    link.symlink_to(outside)
    age(link.parent, 2 * 3600)
    os.utime(link, (time.time() - 7200,) * 2, follow_symlinks=False)
    prune.session_end({"session_id": "x"}, live=set())
    assert (outside / "precious.txt").read_text() == "keep" and link.is_symlink()


def test_a_mounted_orphan_stays(env):
    repo = env.root / "repo"
    make_repo(repo)
    orphan = repo / ".worktrees" / "mounted"
    (orphan / "x").mkdir(parents=True)
    age(orphan, 2 * 3600)
    prune.session_end({"session_id": "x"}, live={str(orphan / "x")})
    assert orphan.exists()


# --- reporting and the command -------------------------------------------------------------------------

def test_session_start_announces_the_scratch_dir_and_reports_large_kept_local(env, monkeypatch):
    big = env.root / ".local" / "lab"
    big.mkdir()
    (big / "blob.bin").write_bytes(b"0" * 1024)
    monkeypatch.setattr(prune, "REPORT_BYTES", 512)
    lines = prune.session_start({"session_id": "abc"}, live=set())
    text = "\n".join(lines)
    assert str(env.base / "abc") in text and "lab" in text


def test_missing_local_is_quiet_and_safe(env, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(empty))
    assert prune.session_start({"session_id": ""}, live=set()) == []
    prune.session_end({"session_id": "s1"}, live=set())


def test_dry_run_changes_nothing_and_lists_what_would_go(env):
    (env.base / "s1").mkdir()
    age(env.base / "s1", 3 * DAY)
    (env.root / "repo" / ".claude" / ".cc-writes").mkdir(parents=True)
    proc = subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "prune", "--dry-run", "--root", str(env.root)],
                          capture_output=True, text=True)
    assert proc.returncode == 0
    assert "would remove" in proc.stdout and "s1" in proc.stdout
    assert (env.base / "s1").exists() and (env.root / "repo" / ".claude").exists()


def test_the_hook_exits_zero_on_garbage_input(env):
    for mode in ("--session-start", "--stop", "--session-end"):
        proc = subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "prune", mode], input="not json",
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
