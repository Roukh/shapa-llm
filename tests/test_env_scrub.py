"""`shapa env scrub`: operator-only transcript redaction. Fake values and temp dirs only."""

from __future__ import annotations

import base64
import json
import os
import select
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import pytest

from shapa import envscrub

PYTHON = sys.executable
REPO_ROOT = Path(__file__).resolve().parents[1]
#: These tests run under whatever launched pytest, which may itself be an agent harness: the ancestor check
#: (tests/test_f41_audit.py covers it against a fake /proc) is switched off for the processes they start.
NO_PROC = Path("/nonexistent-proc")
SCRUB = [PYTHON, "-c", "import sys; from shapa import envscrub; envscrub.ancestor_agent = lambda *a, **k: None; "
                       "sys.exit(envscrub.main(sys.argv[1:]))"]
SECRET = "sk-fake-abcdefghijklmnopqrstuvwxyz0123456789"
OLD = time.time() - 3600


def age(path, seconds_ago=3600):
    stamp = time.time() - seconds_ago
    os.utime(path, (stamp, stamp))


@pytest.fixture
def world(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text(f"FAKE_KEY={SECRET}\nSHORT=abc\nQUOTED=\"with\\\"quote/and-slash-9876\"\n")
    store = tmp_path / "sessions"
    store.mkdir()
    return repo, store


def write_old(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    age(path)
    return path


# ---------------------------------------------------------------------------
# Who may run it
# ---------------------------------------------------------------------------

class TestOperatorOnly:
    @pytest.mark.parametrize("name", envscrub.AGENT_ENV_VARS)
    def test_each_agent_variable_refuses(self, name):
        reason = envscrub.agent_refusal({name: "1"}, True, True)
        assert reason and name in reason

    def test_no_terminal_refuses(self):
        assert envscrub.agent_refusal({}, False, True, proc_root=NO_PROC)
        assert envscrub.agent_refusal({}, True, False, proc_root=NO_PROC)

    def test_an_operator_at_a_terminal_passes(self):
        assert envscrub.agent_refusal({"HOME": "/h", "CODEX_HOME": "/h/.codex", "CLAUDE_CONFIG_DIR": "/c"},
                                      True, True, proc_root=NO_PROC) is None

    def run_cli(self, world, *extra, env=None):
        repo, store = world
        base = {k: v for k, v in os.environ.items() if k not in envscrub.AGENT_ENV_VARS}
        base["PYTHONPATH"] = str(REPO_ROOT)
        return subprocess.run([*SCRUB, "--roots", str(repo),
                               "--targets", str(store), *extra],
                              capture_output=True, text=True, env={**base, **(env or {})},
                              stdin=subprocess.DEVNULL, timeout=30, check=False)

    def test_an_agent_variable_refuses_even_dry_run_and_changes_nothing(self, world):
        _, store = world
        file = write_old(store / "t.jsonl", f"saw {SECRET}\n")
        for extra in ((), ("--dry-run",), ("--include-active",)):
            done = self.run_cli(world, *extra, env={"CLAUDECODE": "1"})
            assert done.returncode == 2 and "operator-run only" in done.stderr
            assert SECRET not in done.stdout + done.stderr
        assert file.read_text() == f"saw {SECRET}\n"

    def test_no_terminal_refuses(self, world):
        _, store = world
        file = write_old(store / "t.jsonl", f"saw {SECRET}\n")
        done = self.run_cli(world)  # stdin is /dev/null, no tty
        assert done.returncode == 2 and "no terminal" in done.stderr
        assert file.read_text() == f"saw {SECRET}\n"

    def test_unknown_subcommand_flags_do_not_bypass(self, world):
        assert self.run_cli(world, "--yes").returncode == 2


class TestAtATerminal:
    def under_pty(self, world, args, typed=None, extra_env=None, timeout=30):
        pty = pytest.importorskip("pty")
        repo, store = world
        env = {k: v for k, v in os.environ.items() if k not in envscrub.AGENT_ENV_VARS}
        env.update(extra_env or {})
        env["PYTHONPATH"] = str(REPO_ROOT)
        argv = [*SCRUB, "--roots", str(repo), "--targets", str(store), *args]
        pid, master = pty.fork()
        if pid == 0:
            os.execvpe(argv[0], argv, env)
        chunks, sent = [], False
        deadline = time.time() + timeout
        while time.time() < deadline:
            ready, _, _ = select.select([master], [], [], 0.3)
            if ready:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
                if typed is not None and not sent and b"continue:" in b"".join(chunks):
                    os.write(master, typed.encode() + b"\n")
                    sent = True
        _, status = os.waitpid(pid, 0)
        os.close(master)
        return os.waitstatus_to_exitcode(status), b"".join(chunks).decode("utf-8", "replace")

    def test_dry_run_counts_and_never_prints_a_value(self, world):
        _, store = world
        file = write_old(store / "t.jsonl", f"saw {SECRET} twice {SECRET}\n")
        code, out = self.under_pty(world, ["--dry-run"])
        assert code == 0
        assert "Would redact 2 occurrence(s) across 1 file(s)" in out
        assert SECRET not in out and "with" not in out.split("secret value(s)")[-1]
        assert file.read_text() == f"saw {SECRET} twice {SECRET}\n"

    def test_a_real_run_needs_the_word_typed_back(self, world):
        _, store = world
        file = write_old(store / "t.jsonl", f"saw {SECRET}\n")
        code, out = self.under_pty(world, [], typed="no")
        assert code == 2 and "not confirmed" in out
        assert file.read_text() == f"saw {SECRET}\n"
        code, out = self.under_pty(world, [], typed="scrub")
        assert code == 0 and "Redacted 1 occurrence(s) across 1 file(s)" in out
        assert file.read_text() == "saw [REDACTED]\n"


# ---------------------------------------------------------------------------
# What it redacts
# ---------------------------------------------------------------------------

class TestScrub:
    def run(self, world, **kw):
        repo, store = world
        options = {"dry_run": False, "include_active": False}
        options.update(kw)
        return envscrub.scrub([repo], [store], **options)

    def test_every_form_in_old_files_is_redacted(self, world):
        _, store = world
        quoted = 'with"quote/and-slash-9876'
        forms = [SECRET, SECRET[::-1], urllib.parse.quote(SECRET, safe=""),
                 base64.b64encode(SECRET.encode()).decode(), SECRET.encode().hex(),
                 json.dumps({"k": quoted}), quoted]
        file = write_old(store / "t.jsonl", "\n".join(f"line {f} end" for f in forms) + "\n")
        result = self.run(world)
        text = file.read_text()
        for secret in (SECRET, SECRET[::-1], SECRET.encode().hex(), base64.b64encode(SECRET.encode()).decode(),
                       'with\\"quote/and-slash-9876', quoted):
            assert secret not in text
        assert result["touched"] == 1 and result["replacements"] >= len(forms)
        assert text.count("[REDACTED]") == len(forms)

    def test_short_values_are_counted_not_scrubbed(self, world):
        _, store = world
        file = write_old(store / "t.txt", "abc abc abc\n")
        result = self.run(world)
        assert result["short"] == 1 and result["values"] == 2
        assert file.read_text() == "abc abc abc\n"

    def test_dry_run_writes_nothing(self, world):
        _, store = world
        file = write_old(store / "t.txt", f"{SECRET}\n")
        result = self.run(world, dry_run=True)
        assert result["replacements"] == 1 and file.read_text() == f"{SECRET}\n"

    def test_recently_active_files_are_skipped_unless_asked(self, world):
        _, store = world
        live = store / "live.jsonl"
        live.write_text(f"{SECRET}\n")
        result = self.run(world)
        assert result["active"] == 1 and result["touched"] == 0 and live.read_text() == f"{SECRET}\n"
        result = self.run(world, include_active=True)
        assert result["touched"] == 1 and live.read_text() == "[REDACTED]\n"

    def test_a_binary_file_is_changed_only_at_the_match(self, world):
        _, store = world
        blob = b"\xff\xfe\x00\x01" + SECRET.encode() + b"\x80\x81\xff"
        file = write_old(store / "t.bin", blob)
        self.run(world)
        assert file.read_bytes() == b"\xff\xfe\x00\x01[REDACTED]\x80\x81\xff"

    def test_a_symlink_is_never_followed_or_replaced(self, world, tmp_path):
        _, store = world
        outside = write_old(tmp_path / "outside.txt", f"{SECRET}\n")
        link = store / "link.txt"
        link.symlink_to(outside)
        self.run(world)
        assert link.is_symlink() and outside.read_text() == f"{SECRET}\n"

    def test_mode_and_times_are_kept(self, world):
        _, store = world
        file = write_old(store / "t.txt", f"{SECRET}\n")
        os.chmod(file, 0o640)
        before = file.stat()
        self.run(world)
        after = file.stat()
        assert after.st_mode & 0o777 == 0o640 and after.st_mtime_ns == before.st_mtime_ns

    def test_unrelated_files_are_untouched(self, world):
        _, store = world
        file = write_old(store / "t.txt", "nothing here\n")
        before = file.stat()
        self.run(world)
        assert file.read_text() == "nothing here\n" and file.stat().st_ino == before.st_ino

    def test_secret_files_are_read_from_roots_only_not_templates_or_symlinks_or_node_modules(self, world, tmp_path):
        repo, store = world
        (repo / ".env.example").write_text("EX=example-value-111111\n")
        (repo / "node_modules").mkdir()
        (repo / "node_modules" / ".env").write_text("NM=node-modules-value-222\n")
        shared = tmp_path / "shared.vars"
        shared.write_text("LINKED=linked-secret-value-333\n")
        (repo / ".env.local").symlink_to(shared)
        values = envscrub.collect_secret_values([repo])
        assert SECRET in values
        assert not {"example-value-111111", "node-modules-value-222", "linked-secret-value-333"} & values

    def test_no_values_means_nothing_scrubbed(self, tmp_path):
        empty = tmp_path / "empty"
        empty.mkdir()
        assert envscrub.scrub([empty], [tmp_path], False, False)["values"] == 0

    def test_default_targets_follow_the_config_dir(self, tmp_path):
        config = tmp_path / "cfg"
        (config / "projects").mkdir(parents=True)
        (config / "file-history").mkdir()
        targets = envscrub.default_targets({"CLAUDE_CONFIG_DIR": str(config)})
        assert config / "projects" in targets and config / "file-history" in targets
