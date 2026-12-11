"""``shapa lifecycle sweep``: what each step deletes and keeps, the dry-run-first policy, and the break-it cases
(a symlinked build dir or cache leaving the checkout, a symlinked transcript project, a path with spaces, an
entry named like a wiki, a registry entry pointing at home, a directory a process is working in)."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from shapa.lifecycle import safe, sweep

NOW = 2_000_000_000.0
OLD = NOW - 10 * sweep.DAY
NEW = NOW - 3600


def make(path, mtime, content="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    os.utime(path, (mtime, mtime))
    return path


def age(path, mtime):
    for dirpath, dirnames, filenames in os.walk(path):
        for name in dirnames + filenames:
            os.utime(os.path.join(dirpath, name), (mtime, mtime), follow_symlinks=False)
    os.utime(path, (mtime, mtime), follow_symlinks=False)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = (tmp_path / "home dir").resolve()      # a space on purpose
    home.mkdir()
    config = home / "harness" / ".claude"
    config.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("SHAPA_HOME", str(home / ".shapa"))
    monkeypatch.setenv("SHAPA_REGISTRY", str(tmp_path / "wikis.json"))
    monkeypatch.delenv("SHAPA_LIFECYCLE_SWEEP", raising=False)
    e = type("Env", (), {})()
    e.tmp, e.home, e.config = tmp_path.resolve(), home, config.resolve()
    e.sweep = lambda dry=False: sweep.Sweep(dry_run=dry, now=NOW, busy=set())
    return e


def git_repo(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    return path


# --- what goes and what stays --------------------------------------------------------------------------

def test_transcripts_go_but_memory_and_fresh_sessions_stay(env):
    project = env.config / "projects" / "-home-u-repo"
    old = make(project / "old.jsonl", OLD)
    old_dir = project / "old"
    make(old_dir / "subagents" / "a.jsonl", OLD)
    age(old_dir, OLD)
    fresh = make(project / "live.jsonl", NEW)
    memory = make(project / "memory" / "MEMORY.md", OLD)
    s = env.sweep()
    sweep.sweep_transcripts(s)
    assert not old.exists() and not old_dir.exists()
    assert fresh.exists() and memory.exists()
    assert "Claude transcripts" in s.freed


def test_dry_run_deletes_nothing_but_reports(env):
    old = make(env.config / "projects" / "p" / "old.jsonl", OLD)
    s = env.sweep(dry=True)
    sweep.sweep_transcripts(s)
    assert old.exists() and s.freed["Claude transcripts"] > 0
    assert sweep.report(s).startswith("Would free")


def test_claude_data_and_tmp_follow_their_ttls(env):
    stale = make(env.config / "debug" / "a.log", OLD)
    fresh = make(env.config / "debug" / "b.log", NEW)
    s = env.sweep()
    sweep.sweep_claude_data(s)
    assert not stale.exists() and fresh.exists()
    base = env.tmp / "claude-tmp"
    base.mkdir()
    old, new = make(base / "old.out", OLD), make(base / "new.out", NEW)
    sweep.sweep_tmp(s, base)
    assert not old.exists() and new.exists()


def test_a_tmp_dir_that_is_a_symlink_is_never_entered(env):
    target = env.tmp / "elsewhere"
    victim = make(target / "old.out", OLD)
    link = env.tmp / "claude-link"
    link.symlink_to(target)
    sweep.sweep_tmp(env.sweep(), link)
    assert victim.exists()


def test_a_tmp_dir_owned_by_someone_else_is_never_swept(env, monkeypatch):
    base = env.tmp / "claude-other"
    victim = make(base / "old.out", OLD)
    monkeypatch.setattr(os, "getuid", lambda: base.stat().st_uid + 1)
    sweep.sweep_tmp(env.sweep(), base)
    assert victim.exists()


def test_browser_builds_keep_newest_per_family(env):
    cache = env.home / "ms-playwright"
    for name in ("chromium-1228", "chromium-1243", "chromium_headless_shell-1234", "firefox-1538"):
        make(cache / name / "bin", OLD)
    make(cache / "chromium-1243.zip", OLD)
    nested = env.home / "puppeteer" / "chrome"
    for name in ("linux-131.0.1", "linux-148.0.7778.97"):
        make(nested / name / "bin", OLD)
    sweep.sweep_browser_builds(env.sweep(), (cache, env.home / "puppeteer"))
    assert sorted(p.name for p in cache.iterdir()) == ["chromium-1243", "chromium_headless_shell-1234", "firefox-1538"]
    assert [p.name for p in nested.iterdir()] == ["linux-148.0.7778.97"]


def test_versions_keep_current_and_one_rollback(env):
    versions = env.home / ".local/share/claude/versions"
    for v in ("2.1.278", "2.1.281", "2.1.282", "2.1.99"):
        make(versions / v, OLD)
    launcher = env.home / ".local/bin/claude"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(versions / "2.1.282")
    sweep.sweep_versions(env.sweep())
    assert sorted(p.name for p in versions.iterdir()) == ["2.1.281", "2.1.282"]


def test_build_output_only_in_idle_unused_worktrees(env):
    repo = git_repo(env.tmp / "my repo")           # a space in the checkout path
    idle, busy, active = (repo / ".worktrees" / n for n in ("idle", "busy", "active"))
    for wt in (idle, busy, active):
        gitdir = repo / ".git" / "worktrees" / wt.name
        stamp = NEW if wt is active else OLD
        make(gitdir / "index", stamp)
        make(gitdir / "HEAD", stamp, "ref: refs/heads/x")
        make(wt / ".git", OLD, f"gitdir: {gitdir}")
        make(wt / "node_modules" / "pkg" / "index.js", OLD)
        make(wt / "src.ts", OLD)
    os.utime(repo / ".git" / "HEAD", (OLD, OLD))
    make(repo / "node_modules" / "pkg" / "index.js", OLD)
    s = sweep.Sweep(now=NOW, busy={busy})
    sweep.sweep_build_output(s, [safe.real(repo), safe.real(idle), safe.real(busy), safe.real(active)])
    assert not (idle / "node_modules").exists() and (idle / "src.ts").exists()
    assert (busy / "node_modules").exists() and (active / "node_modules").exists()
    assert (repo / "node_modules").exists()        # a primary checkout keeps its dependencies


def test_checkouts_come_from_the_registry_and_skip_home_and_slash(env, tmp_path):
    repo = git_repo(env.tmp / "reg repo")
    (repo / ".shapa").mkdir()
    registry = {"wikis": {str(repo / ".shapa"): {}, str(env.home / ".shapa"): {}, "/shapa": {}}}
    Path(os.environ["SHAPA_REGISTRY"]).write_text(json.dumps(registry))
    assert sweep.checkouts() == [safe.real(repo)]


# --- the daily dry-run-first policy --------------------------------------------------------------------

def test_the_first_run_is_a_dry_run_and_the_next_applies(env, monkeypatch):
    seen = []

    class Fake(sweep.Sweep):
        def __init__(self, dry_run=False, **kw):
            super().__init__(dry_run=dry_run, busy=set())
            seen.append(dry_run)

    monkeypatch.setattr(sweep, "Sweep", Fake)
    for step in ("sweep_transcripts", "sweep_claude_data", "sweep_tmp", "sweep_versions", "sweep_browser_builds",
                 "sweep_build_output", "sweep_package_caches"):
        monkeypatch.setattr(sweep, step, lambda s: None)
    first = sweep.sweep_now()
    assert seen == [True] and "first run only reported" in first
    assert sweep.load_state()["dry_run_done"] is True
    sweep.sweep_now()
    assert seen == [True, False]


@pytest.mark.parametrize("value,expect", [("off", "off"), ("dry", "dry"), ("apply", "apply"), ("garbage", "dry")])
def test_the_env_decides_the_policy(env, monkeypatch, value, expect):
    monkeypatch.setenv("SHAPA_LIFECYCLE_SWEEP", value)
    assert sweep.policy({}) == expect
    assert sweep.policy({"dry_run_done": True}) == ("apply" if expect == "dry" and value == "garbage" else expect)


def test_due_once_a_day(env):
    assert sweep.due(now=NOW, state={})
    assert not sweep.due(now=NOW, state={"last": NOW - 3600})
    assert sweep.due(now=NOW, state={"last": NOW - 2 * sweep.DAY})
    assert sweep.due(now=NOW, state={"last": "junk"})


def test_session_start_starts_one_detached_dry_run_and_says_so(env):
    out = subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "sweep", "--session-start"], input="{}",
                         capture_output=True, text=True)
    assert out.returncode == 0 and "first run only reports" in out.stdout
    state = sweep.load_state()
    assert state["last"] > 0
    log = sweep.state_dir() / "sweep.log"
    for _ in range(100):
        if log.exists() and log.read_text().strip():
            break
        time.sleep(0.1)
    assert log.read_text().startswith("Would free")          # the detached run was a dry run
    again = subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "sweep", "--session-start"], input="{}",
                           capture_output=True, text=True)
    assert again.stdout == ""                                 # not due again within a day


def test_off_starts_nothing(env, monkeypatch):
    monkeypatch.setenv("SHAPA_LIFECYCLE_SWEEP", "off")
    out = subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "sweep", "--session-start"], input="{}",
                         capture_output=True, text=True, env=os.environ.copy())
    assert out.returncode == 0 and out.stdout == "" and not sweep.state_path().exists()


def test_cli_dry_run_changes_no_state(env):
    make(env.config / "projects" / "p" / "old.jsonl", 1_000_000)
    out = subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "sweep", "--dry-run"],
                         capture_output=True, text=True)
    assert out.returncode == 0 and "Would free" in out.stdout
    assert (env.config / "projects" / "p" / "old.jsonl").exists() and not sweep.state_path().exists()


# --- break-it ------------------------------------------------------------------------------------------

def test_a_symlinked_transcript_project_is_never_entered(env):
    outside = env.tmp / "outside"
    victim = make(outside / "old.jsonl", OLD)
    projects = env.config / "projects"
    projects.mkdir()
    (projects / "linked").symlink_to(outside)
    sweep.sweep_transcripts(env.sweep())
    assert victim.exists()


def test_a_symlinked_projects_dir_is_never_entered(env):
    outside = env.tmp / "outside"
    victim = make(outside / "p" / "old.jsonl", OLD)
    (env.config / "projects").symlink_to(outside)
    sweep.sweep_transcripts(env.sweep())
    assert victim.exists()


def test_a_symlinked_entry_leaving_the_root_is_refused_not_followed(env):
    outside = env.tmp / "outside"
    victim = make(outside / "precious.txt", OLD)
    link = env.config / "debug" / "escape"
    link.parent.mkdir()
    link.symlink_to(outside)
    os.utime(link, (OLD, OLD), follow_symlinks=False)
    s = env.sweep()
    sweep.sweep_claude_data(s)
    assert victim.exists() and link.is_symlink()
    assert any(p == link for p, _ in s.refused)


def test_a_build_dir_or_cache_symlink_leaving_the_checkout_is_not_followed(env):
    repo = git_repo(env.tmp / "repo")
    outside = env.tmp / "outside"
    victim = make(outside / "cache" / "keep.bin", OLD)
    wt = repo / ".worktrees" / "wt"
    gitdir = repo / ".git" / "worktrees" / "wt"
    make(gitdir / "index", OLD)
    make(wt / ".git", OLD, f"gitdir: {gitdir}")
    (wt / "node_modules").symlink_to(outside)
    (wt / ".next").symlink_to(outside)                       # .next/cache would resolve to outside/cache
    sweep.sweep_build_output(env.sweep(), [safe.real(wt)])
    assert victim.exists() and (wt / "node_modules").is_symlink() and (wt / ".next").is_symlink()


def test_entries_named_like_a_wiki_are_never_deleted(env):
    db = make(env.config / "debug" / "shapa.db", OLD)
    wiki = env.config / "todos" / ".shapa"
    make(wiki / "notes.md", OLD)
    age(wiki, OLD)
    s = env.sweep()
    sweep.sweep_claude_data(s)
    assert db.exists() and (wiki / "notes.md").exists()
    assert len(s.refused) == 2


def test_the_guard_refuses_home_slash_and_the_root_itself(env):
    for victim, root in ((env.home, env.home.parent), (Path("/"), Path("/")), (env.config, env.config)):
        with pytest.raises(safe.Refused):
            safe.remove(victim, victim.parent, root)
    assert env.home.exists() and env.config.exists()


def test_a_directory_a_process_works_in_is_kept(env):
    work = env.config / "todos" / "live"
    make(work / "f", OLD)
    age(work, OLD)
    s = sweep.Sweep(now=NOW, busy={work})
    sweep.sweep_claude_data(s)
    assert work.exists()


def test_the_package_cache_commands_never_run_on_a_dry_run(env, monkeypatch):
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a))
    sweep.sweep_package_caches(env.sweep(dry=True))
    assert called == []


def test_the_package_cache_commands_are_argv_lists_without_a_shell(env, monkeypatch):
    called = []
    monkeypatch.setattr(sweep.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(sweep, "npm_running", lambda: False)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: called.append((cmd, k.get("shell"))))
    sweep.sweep_package_caches(sweep.Sweep(now=time.time(), busy=set()))
    assert [c[0][0] for c in called] == ["npm", "uv", "pnpm"] and all(c[1] is None for c in called)
    called.clear()
    sweep.sweep_package_caches(sweep.Sweep(now=time.time(), busy=set()))                  # the weekly npm stamp now blocks npm
    assert [c[0][0] for c in called] == ["uv", "pnpm"]
