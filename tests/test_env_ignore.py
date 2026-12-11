"""`shapa env ignore`: the managed .gitignore block and the session-start hint."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from shapa import envignore

PYTHON = sys.executable


def shapa_env(*args, cwd=None, input=None):
    return subprocess.run([PYTHON, "-m", "shapa", "env", *args], cwd=cwd, capture_output=True, text=True,
                          input=input, timeout=30, check=False)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "my repo"  # a space on purpose
    root.mkdir()
    git(root, "init", "-q")
    return root


def block_text():
    return "\n".join(envignore.desired_lines())


class TestApply:
    def test_a_missing_file_gets_the_block(self, repo):
        assert shapa_env("ignore", cwd=repo).returncode == 0
        assert (repo / ".gitignore").read_text() == block_text() + "\n"

    def test_running_twice_changes_nothing(self, repo):
        (repo / ".gitignore").write_text("node_modules/\n")
        shapa_env("ignore", cwd=repo)
        first = (repo / ".gitignore").read_bytes()
        done = shapa_env("ignore", cwd=repo)
        assert done.returncode == 0 and "already up to date" in done.stdout
        assert (repo / ".gitignore").read_bytes() == first

    def test_existing_lines_are_kept_and_the_block_is_appended_after_a_blank_line(self, repo):
        (repo / ".gitignore").write_text("dist/\n*.log")
        shapa_env("ignore", cwd=repo)
        assert (repo / ".gitignore").read_text() == "dist/\n*.log\n\n" + block_text() + "\n"

    def test_a_stale_block_is_rewritten_in_place(self, repo):
        stale = f"before/\n{envignore.MARKER_START}\n.env\nold-line\n{envignore.MARKER_END}\nafter/\n"
        (repo / ".gitignore").write_text(stale)
        assert shapa_env("ignore", "--check", cwd=repo).returncode == 1
        assert shapa_env("ignore", cwd=repo).returncode == 0
        assert (repo / ".gitignore").read_text() == f"before/\n{block_text()}\nafter/\n"

    def test_crlf_files_keep_their_line_endings(self, repo):
        (repo / ".gitignore").write_bytes(b"dist/\r\n")
        shapa_env("ignore", cwd=repo)
        data = (repo / ".gitignore").read_bytes()
        assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")

    def test_mode_is_preserved(self, repo):
        path = repo / ".gitignore"
        path.write_text("x\n")
        os.chmod(path, 0o600)
        shapa_env("ignore", cwd=repo)
        assert path.stat().st_mode & 0o777 == 0o600

    def test_check_writes_nothing(self, repo):
        done = shapa_env("ignore", "--check", cwd=repo)
        assert done.returncode == 1 and not (repo / ".gitignore").exists()
        shapa_env("ignore", cwd=repo)
        assert shapa_env("ignore", "--check", cwd=repo).returncode == 0

    def test_dir_names_the_repo(self, repo, tmp_path):
        assert shapa_env("ignore", "--dir", str(repo), cwd=tmp_path).returncode == 0
        assert (repo / ".gitignore").exists()

    def test_git_ignores_secrets_but_not_templates(self, repo):
        shapa_env("ignore", cwd=repo)
        for name in (".env", ".env.local", ".env.production", ".envrc", ".dev.vars", "k.pem"):
            assert git(repo, "check-ignore", "-q", name).returncode == 0, name
        for name in (".env.example", ".env.sample", ".env.template", ".env.dist", "README.md"):
            assert git(repo, "check-ignore", "-q", name).returncode == 1, name


class TestDamagedBlock:
    @pytest.mark.parametrize("text", [
        f"a/\n{envignore.MARKER_START}\n.env\n",                                   # BEGIN without END
        f"a/\n{envignore.MARKER_END}\n",                                            # END without BEGIN
        f"{envignore.MARKER_END}\n.env\n{envignore.MARKER_START}\n",                # END before BEGIN
        "\n".join([*envignore.desired_lines(), "mine/", *envignore.desired_lines()]) + "\n",  # two blocks
    ], ids=["no-end", "no-begin", "reversed", "two"])
    def test_a_damaged_block_is_an_error_and_the_file_is_untouched(self, repo, text):
        (repo / ".gitignore").write_text(text)
        for args in ((), ("--check",)):
            done = shapa_env("ignore", *args, cwd=repo)
            assert done.returncode == 2 and "damaged" in done.stderr
        assert (repo / ".gitignore").read_text() == text

    def test_a_symlinked_gitignore_is_not_written_through(self, repo, tmp_path):
        target = tmp_path / "shared-ignore"
        target.write_text("keep\n")
        (repo / ".gitignore").symlink_to(target)
        done = shapa_env("ignore", cwd=repo)
        assert done.returncode == 2 and target.read_text() == "keep\n"

    def test_a_directory_named_gitignore_is_refused(self, repo):
        (repo / ".gitignore").mkdir()
        assert shapa_env("ignore", cwd=repo).returncode == 2

    def test_a_non_utf8_gitignore_is_refused_untouched(self, repo):
        (repo / ".gitignore").write_bytes(b"\xff\xfe\n")
        assert shapa_env("ignore", cwd=repo).returncode == 2
        assert (repo / ".gitignore").read_bytes() == b"\xff\xfe\n"


class TestSessionStart:
    def hint(self, cwd, payload=None):
        body = json.dumps(payload if payload is not None else {"cwd": str(cwd)})
        done = shapa_env("ignore", "--session-start", cwd=cwd, input=body)
        assert done.returncode == 0
        return done.stdout.strip()

    def test_an_uncovered_secret_file_gets_a_hint(self, repo):
        (repo / ".env").write_text("A=1\n")
        out = json.loads(self.hint(repo))
        context = out["hookSpecificOutput"]["additionalContext"]
        assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        assert ".env" in context and "shapa env ignore" in context

    def test_a_covered_secret_file_gets_none(self, repo):
        (repo / ".env").write_text("A=1\n")
        shapa_env("ignore", cwd=repo)
        assert self.hint(repo) == ""

    def test_a_template_is_not_a_secret(self, repo):
        (repo / ".env.example").write_text("A=\n")
        assert self.hint(repo) == ""

    def test_a_nested_secret_file_is_found_and_node_modules_is_skipped(self, repo):
        (repo / "app").mkdir()
        (repo / "app" / ".env.local").write_text("A=1\n")
        (repo / "node_modules").mkdir()
        (repo / "node_modules" / ".env").write_text("A=1\n")
        out = json.loads(self.hint(repo))
        assert ".env.local" in out["hookSpecificOutput"]["additionalContext"]

    def test_a_directory_that_is_not_a_repo_is_silent(self, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        (plain / ".env").write_text("A=1\n")
        assert self.hint(plain) == ""

    def test_bad_input_never_fails_the_hook(self, repo):
        for body in ("", "not json", "[]", "null"):
            done = shapa_env("ignore", "--session-start", cwd=repo, input=body)
            assert done.returncode == 0 and done.stdout == ""
