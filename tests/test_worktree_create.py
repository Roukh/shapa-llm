"""``shapa lifecycle worktree-create``: the WorktreeCreate hook places a harness worktree at
``<primary repo>/.worktrees/<name>``, reuses a free existing branch of that name, prints the absolute path on the
first stdout line, and fails loudly (non-zero, git's reason on stderr) when it cannot. Break-it cases: a hostile
name, a symlinked ``.worktrees``, a repeated name, a branch already checked out, a path with spaces, a call from
inside a linked worktree, a directory that is no repository."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def git(*args, cwd, check=True):
    return subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "user.email=t@example.com",
                           "-c", "user.name=t", *args], cwd=cwd, check=check, capture_output=True, text=True)


def hook(payload, cwd=None):
    return subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "worktree-create"], input=json.dumps(payload),
                          capture_output=True, text=True, cwd=cwd)


@pytest.fixture
def repo(tmp_path):
    path = (tmp_path / "my repo").resolve()          # a space on purpose
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=path)
    return path


def branches(repo):
    return git("branch", "--format=%(refname:short)", cwd=repo).stdout.split()


def test_places_the_worktree_under_dot_worktrees_and_prints_its_path(repo):
    out = hook({"parent_worktree_path": str(repo), "worktree_name": "feature-x"})
    assert out.returncode == 0, out.stderr
    path = Path(out.stdout.splitlines()[0])
    assert path == repo / ".worktrees" / "feature-x" and path.is_dir() and (path / ".git").exists()
    assert "feature-x" in branches(repo)


def test_an_existing_free_branch_is_reused(repo):
    git("branch", "reuse-me", cwd=repo)
    out = hook({"parent_worktree_path": str(repo), "worktree_name": "reuse-me"})
    assert out.returncode == 0, out.stderr
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=out.stdout.strip()).stdout.strip() == "reuse-me"
    assert branches(repo).count("reuse-me") == 1


def test_the_same_name_twice_gets_a_fresh_path_and_branch(repo):
    first = hook({"parent_worktree_path": str(repo), "worktree_name": "dup"})
    second = hook({"parent_worktree_path": str(repo), "worktree_name": "dup"})
    assert first.returncode == 0 and second.returncode == 0, second.stderr
    a, b = first.stdout.strip(), second.stdout.strip()
    assert a != b and Path(b) == repo / ".worktrees" / "dup-2"
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=b).stdout.strip() == "dup-2"


def test_a_branch_checked_out_elsewhere_is_not_taken_over(repo):
    git("worktree", "add", "-q", "-b", "busy", str(repo / "elsewhere"), cwd=repo)
    out = hook({"parent_worktree_path": str(repo), "worktree_name": "busy"})
    assert out.returncode == 0, out.stderr
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=out.stdout.strip()).stdout.strip() == "busy-2"
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=repo / "elsewhere").stdout.strip() == "busy"


@pytest.mark.parametrize("name", ["..", ".", "../escape", "a/../../b", "/abs/path", "", "--detach", "x" * 300,
                                  "a..b", "dot.", "name.lock", "sp ace\nnewline", "\x00"])
def test_hostile_names_stay_inside_dot_worktrees(repo, name):
    out = hook({"parent_worktree_path": str(repo), "worktree_name": name})
    assert out.returncode == 0, out.stderr
    path = Path(out.stdout.splitlines()[0]).resolve()
    assert path.parent == (repo / ".worktrees").resolve()
    assert not (repo.parent / "escape").exists()
    assert (path / ".git").exists()


def test_a_symlinked_dot_worktrees_is_refused(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / ".worktrees").symlink_to(outside)
    out = hook({"parent_worktree_path": str(repo), "worktree_name": "x"})
    assert out.returncode != 0 and "symlink" in out.stderr
    assert list(outside.iterdir()) == []


def test_called_from_a_linked_worktree_it_lands_in_the_primary_checkout(repo):
    first = hook({"parent_worktree_path": str(repo), "worktree_name": "one"}).stdout.strip()
    out = hook({"parent_worktree_path": first, "worktree_name": "two"})
    assert out.returncode == 0, out.stderr
    assert Path(out.stdout.strip()) == repo / ".worktrees" / "two"


def test_cwd_is_the_fallback_when_the_payload_has_no_parent_path(repo):
    (repo / "sub").mkdir()
    out = hook({"name": "from-cwd", "cwd": str(repo / "sub")})
    assert out.returncode == 0, out.stderr
    assert Path(out.stdout.strip()) == repo / ".worktrees" / "from-cwd"


def test_a_directory_that_is_no_repository_fails_with_a_reason(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    out = hook({"parent_worktree_path": str(plain), "worktree_name": "x"})
    assert out.returncode != 0 and out.stderr.strip()
    assert not (plain / ".worktrees").exists()


def test_garbage_input_fails_with_a_reason_and_prints_no_path(tmp_path):
    out = subprocess.run([sys.executable, "-m", "shapa", "lifecycle", "worktree-create"], input="not json",
                         capture_output=True, text=True, cwd=tmp_path)
    assert out.returncode != 0 and out.stdout == "" and out.stderr.strip()


def test_the_memory_commit_is_shapa_commit_not_a_lifecycle_command():
    from shapa.lifecycle import prune

    assert not hasattr(prune, "memlog_commit") and "memlog" not in Path(prune.__file__).read_text()
    out = subprocess.run([sys.executable, "-m", "shapa", "commit", "--help"], capture_output=True, text=True)
    assert out.returncode == 0 and "--hook" in out.stdout
