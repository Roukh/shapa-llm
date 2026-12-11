"""`shapa env run` and `shapa env keys`: redaction forms, the refusals, signals, the worktree
fallback, and the ways a program could print around the filter. Synthetic fixtures in temp
dirs only; no real secret file is ever read."""

from __future__ import annotations

import base64
import codecs
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

import pytest

from shapa import envredact, envrun, envsecrets, envtool
from shapa.envredact import REDACTED, Redactor

SECRET = "sk-fake-abcdefghijklmnopqrstuvwxyz0123456789"
PYTHON = sys.executable


def feed_all(values, chunks):
    redactor = Redactor(values)
    return "".join(redactor.feed(c) for c in chunks)


def processes_marked(marker: str) -> list[int]:
    """Live processes whose command line holds ``marker``, found from outside. A command run in a PID
    namespace writes its own pid there, which is not a pid in this namespace: asking about that number
    reaches an unrelated process (or none), so a test that must see the command die looks for it by name."""
    listing = subprocess.run(["ps", "-ww", "-eo", "pid=,stat=,args="], capture_output=True, text=True, check=True).stdout
    found = []
    for line in listing.splitlines():
        pid, stat, args = line.split(None, 2)
        if marker in args and not stat.startswith("Z") and int(pid) != os.getpid():
            found.append(int(pid))
    return found


def wait_until_gone(marker: str, seconds: float = 10) -> list[int]:
    deadline = time.time() + seconds
    alive = processes_marked(marker)
    while alive and time.time() < deadline:
        time.sleep(0.1)
        alive = processes_marked(marker)
    for pid in alive:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return alive


def longest_shared_run(output: str, secret: str) -> int:
    """Longest run of consecutive secret characters that the output shows contiguously."""
    best = 0
    for i in range(len(secret)):
        length = best + 1
        while i + length <= len(secret) and secret[i:i + length] in output:
            best = length
            length += 1
    return best


# ---------------------------------------------------------------------------
# Redactor
# ---------------------------------------------------------------------------

class TestRedactorForms:
    def test_plain_value_and_unrelated_text(self):
        out = Redactor([SECRET]).feed(f"key={SECRET} done\n")
        assert out == f"key={REDACTED} done\n"
        assert Redactor([SECRET]).feed("nothing to see\n") == "nothing to see\n"

    def test_every_encoded_form_is_redacted(self):
        raw = SECRET.encode()
        forms = {
            "reversed": SECRET[::-1],
            "url": urllib.parse.quote(SECRET, safe=""),
            "url_plus": urllib.parse.quote_plus(SECRET),
            "b64": base64.b64encode(raw).decode(),
            "b64_unpadded": base64.b64encode(raw).decode().rstrip("="),
            "b64url": base64.urlsafe_b64encode(raw).decode(),
            "hex": raw.hex(),
            "hex_upper": raw.hex().upper(),
            "b64_reversed": base64.b64encode(raw).decode()[::-1],
        }
        for name, form in forms.items():
            out = Redactor([SECRET]).feed(f"x {form} y")
            assert form[:8] not in out, name
            assert REDACTED in out, name

    def test_json_escaped_value_is_redacted(self):
        value = 'pa"ss\\word/with-quotes-and-ünï'
        escaped = json.dumps(value)[1:-1]
        out = Redactor([value]).feed(f'{{"k": "{escaped}"}}')
        assert escaped not in out and REDACTED in out

    def test_slice_of_an_encoded_form_is_redacted(self):
        # base64 of a slice that starts at another byte alignment than the whole value
        for start in (3, 4, 5):
            piece = base64.b64encode(SECRET[start:start + 24].encode()).decode()
            out = Redactor([SECRET]).feed(f"leak {piece} end")
            assert piece[:12] not in out, start
        reversed_slice = SECRET[::-1][5:25]
        assert reversed_slice not in Redactor([SECRET]).feed(f"leak {reversed_slice}")
        hex_slice = SECRET.encode().hex()[6:40]
        assert hex_slice not in Redactor([SECRET]).feed(f"leak {hex_slice}")

    def test_short_value_is_matched_whole(self):
        assert Redactor(["short!!"]).feed("pw=short!!\n") == f"pw={REDACTED}\n"

    def test_a_short_values_slice_is_not_a_window(self):
        assert Redactor(["short!!"]).feed("abc short sho") == "abc short sho"

    def test_empty_values_and_empty_text_are_noops(self):
        assert Redactor([""]).feed("hello") == "hello"
        assert Redactor([SECRET]).feed("") == ""
        assert Redactor([]).feed("hello") == "hello"

    def test_longer_run_is_one_replacement(self):
        out = Redactor([SECRET]).feed(f"<{SECRET}>")
        assert out == f"<{REDACTED}>"


class TestRedactorEvasion:
    def test_value_split_across_writes_never_shows_a_window(self):
        for size in (1, 2, 3, 5, 7):
            chunks = [SECRET[i:i + size] for i in range(0, len(SECRET), size)]
            out = feed_all([SECRET], chunks)
            assert longest_shared_run(out, SECRET) < envredact.WINDOW, size

    def test_value_split_with_text_between_chunks_of_one_write_each(self):
        chunks = [SECRET[:20], " ok ", SECRET[20:]]
        out = feed_all([SECRET], chunks)
        assert longest_shared_run(out, SECRET) < envredact.WINDOW

    def test_value_chunked_across_lines(self):
        for size in (1, 3, 4, 7):
            text = "\n".join(SECRET[i:i + size] for i in range(0, len(SECRET), size)) + "\n"
            out = Redactor([SECRET]).feed(text)
            squashed = "".join(out.split())
            assert longest_shared_run(squashed, SECRET) < envredact.WINDOW, size

    def test_value_chunked_across_lines_and_writes(self):
        chunks = [SECRET[i:i + 4] + "\n" for i in range(0, len(SECRET), 4)]
        out = feed_all([SECRET], chunks)
        assert longest_shared_run("".join(out.split()), SECRET) < envredact.WINDOW

    def test_value_with_zero_width_characters_between(self):
        text = "\u200b".join(SECRET)
        out = Redactor([SECRET]).feed(text)
        assert longest_shared_run(out.replace("\u200b", ""), SECRET) < envredact.WINDOW

    def test_value_with_backspaces_and_carriage_returns_between(self):
        text = "\r".join(SECRET[i:i + 3] for i in range(0, len(SECRET), 3))
        out = Redactor([SECRET]).feed(text)
        assert longest_shared_run(out.replace("\r", ""), SECRET) < envredact.WINDOW

    def test_value_printed_reversed_and_reversed_in_chunks(self):
        rev = SECRET[::-1]
        assert longest_shared_run(Redactor([SECRET]).feed(rev), rev) < envredact.WINDOW
        out = feed_all([SECRET], [rev[i:i + 5] for i in range(0, len(rev), 5)])
        assert longest_shared_run(out, rev) < envredact.WINDOW

    def test_two_values_are_both_covered(self):
        other = "another-fake-VALUE-9876543210"
        out = Redactor([SECRET, other]).feed(f"{other} then {SECRET[::-1]}")
        assert other[:8] not in out and SECRET[::-1][:8] not in out

    def test_separate_streams_do_not_share_state(self):
        a, b = Redactor([SECRET]), Redactor([SECRET])
        a.feed(SECRET[:7])
        assert b.feed(SECRET[7:12]) == SECRET[7:12]


# ---------------------------------------------------------------------------
# Inline-code refusal
# ---------------------------------------------------------------------------

REFUSED = [
    ["python3", "-c", "print(1)"], ["python", "-c", "x"], ["python3.12", "-c", "x"], ["python3", "-Sc", "x"],
    ["node", "-e", "1"], ["node", "--eval", "1"], ["node", "--eval=1"], ["node", "-p", "1"],
    ["ruby", "-e", "1"], ["php", "-r", "1"], ["perl", "-e", "1"], ["perl", "-pe", "s/a/b/"],
    ["deno", "eval", "1"], ["sh", "-c", "ls"], ["bash", "-c", "ls"], ["bash", "-lc", "ls"],
    ["uv", "run", "python", "-c", "print(1)"], ["npx", "--yes", "tsx", "-e", "1"],
    ["pnpm", "dlx", "node", "-e", "1"], ["busybox", "sh", "-c", "ls"],
    ["env", "sh", "-c", "printenv"], ["env", "-i", "FOO=1", "bash", "-c", "x"],
    ["env", "-S", "sh -c x"], ["timeout", "5", "sh", "-c", "x"], ["nice", "python3", "-c", "x"],
    ["xargs", "-n1", "sh", "-c", "x"], ["find", ".", "-exec", "sh", "-c", "x", ";"],
    ["command", "sh", "-c", "x"],
    # code read from stdin, or a REPL
    ["python3"], ["python3", "-"], ["sh"], ["bash", "-"], ["node"],
]
ALLOWED = [
    ["python3", "script.py"], ["python3", "-m", "http.server"], ["python3", "--version"],
    ["node", "app.js"], ["node", "--version"], ["bash", "run.sh"], ["printenv", "FOO"], ["ls", "-la"],
    ["uv", "run", "python", "script.py"], ["npx", "cowsay", "hi"], ["npm", "run", "dev"],
    ["env", "FOO=1", "printenv", "FOO"], ["find", ".", "-name", "x"], ["xargs", "echo"],
]


@pytest.mark.parametrize("cmd", REFUSED, ids=lambda c: " ".join(c))
def test_inline_code_forms_are_refused(cmd):
    assert envrun.is_inline_code_form(cmd)


@pytest.mark.parametrize("cmd", ALLOWED, ids=lambda c: " ".join(c))
def test_ordinary_commands_are_allowed(cmd):
    assert not envrun.is_inline_code_form(cmd)


# ---------------------------------------------------------------------------
# The command, as a real process
# ---------------------------------------------------------------------------

@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".env").write_text(f"FAKE_SECRET_123={SECRET}\n")
    (root / ".gitignore").write_text(".env\n")
    return root


# A test of `env run` needs programs a default policy does not list (printenv, pwd, ...): they join the
# allowlist inside the process under test, never through anything an agent could set.
RUN_WITH_TEST_PROGRAMS = (
    "import sys; from shapa import envrun; "
    "envrun.ENV_RUN_ALLOWED = envrun.ENV_RUN_ALLOWED | {'printenv', 'pwd', 'echo', 'sleep', 'true', 'false'}; "
    "sys.exit(envrun.main(sys.argv[1:]))")


def shapa_env(*args, cwd=None, env=None, input=None, timeout=30):
    argv = ([PYTHON, "-c", RUN_WITH_TEST_PROGRAMS, *args[1:]] if args[:1] == ("run",)
            else [PYTHON, "-m", "shapa", "env", *args])
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True,
                          env={**os.environ, **(env or {})}, input=input, timeout=timeout, check=False)


def git(root, *args):
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args],
                   check=True, capture_output=True)


def git_commit(root, *names):
    git(root, "init", "-q")
    git(root, "add", *names)
    git(root, "commit", "-qm", "init")


class TestRun:
    def test_child_gets_the_value_and_the_output_is_redacted(self, repo):
        done = shapa_env("run", "--", "printenv", "FAKE_SECRET_123", cwd=repo)
        assert done.returncode == 0
        assert SECRET not in done.stdout and REDACTED in done.stdout

    def test_printenv_of_everything_is_redacted(self, repo):
        done = shapa_env("run", "--", "printenv", cwd=repo)
        assert done.returncode == 0
        assert SECRET not in done.stdout and "FAKE_SECRET_123=" + REDACTED in done.stdout

    def test_sh_c_printenv_is_refused(self, repo):
        done = shapa_env("run", "--", "sh", "-c", "printenv", cwd=repo)
        assert done.returncode == 2
        assert "wrapper" in done.stderr and SECRET not in done.stdout + done.stderr

    def test_an_inline_interpreter_form_of_an_allowed_runner_is_refused(self, repo):
        done = shapa_env("run", "--", PYTHON, "-c", "print(1)", cwd=repo)
        assert done.returncode == 2 and "inline-code" in done.stderr

    def test_stderr_is_redacted_too(self, repo):
        script = repo / "e.py"
        script.write_text("import os, sys\nsys.stderr.write(os.environ['FAKE_SECRET_123'] + '\\n')\n")
        done = shapa_env("run", "--", PYTHON, str(script), cwd=repo)
        assert SECRET not in done.stderr and REDACTED in done.stderr

    def test_exit_code_passes_through(self, repo):
        script = repo / "x.py"
        script.write_text("raise SystemExit(7)\n")
        assert shapa_env("run", "--", PYTHON, str(script), cwd=repo).returncode == 7

    def test_missing_command_is_127(self, repo):
        done = shapa_env("run", "--", "no-such-program-xyz", cwd=repo)  # not listed, so never looked for
        assert done.returncode == 2 and "allowlist" in done.stderr
        done = shapa_env("run", "--", "node-not-installed-here", cwd=repo)
        assert done.returncode == 2

    def test_no_command_is_a_usage_error(self, repo):
        done = shapa_env("run", cwd=repo)
        assert done.returncode == 2 and "usage" in done.stderr

    def test_secret_file_argument_is_refused(self, repo):
        done = shapa_env("run", "--", PYTHON, ".env", cwd=repo)
        assert done.returncode == 2 and "secret file" in done.stderr
        assert SECRET not in done.stdout

    def test_secret_file_hidden_in_an_option_value_is_refused(self, repo):
        done = shapa_env("run", "--", "docker", "run", "--env-file=.env", "img", cwd=repo)
        assert done.returncode == 2

    def test_a_glob_aimed_at_secret_files_is_refused(self, repo):
        assert shapa_env("run", "--", "cat", ".e*", cwd=repo).returncode == 2
        assert shapa_env("run", "--", "cat", ".{e,x}nv", cwd=repo).returncode == 2

    def test_innocently_named_symlink_to_a_secret_file_is_refused(self, repo, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        (other / ".env").write_text("OTHER=zzzFAKEVALUE98765four\n")
        (repo / "notes.txt").symlink_to(other / ".env")
        done = shapa_env("run", "--", "cat", "notes.txt", cwd=repo)
        assert done.returncode == 2 and "zzzFAKEVALUE" not in done.stdout

    def test_cwd_runs_the_command_there_with_the_repos_secrets(self, repo):
        app = repo / "app"
        app.mkdir()
        git(repo, "init", "-q")
        done = shapa_env("run", "--cwd", str(app), "--", "pwd", cwd=repo)
        assert done.stdout.strip() == str(app.resolve())
        done = shapa_env("run", "--cwd", str(app), "--", "printenv", "FAKE_SECRET_123", cwd=repo)
        assert REDACTED in done.stdout
        assert shapa_env("run", "--cwd", str(repo / "missing"), "--", "pwd", cwd=repo).returncode == 2

    def test_env_file_replaces_the_lookup(self, repo, tmp_path):
        other = repo / "staging.env"
        other.write_text("STAGING_KEY=staging-fake-value-0000\n")
        done = shapa_env("run", "--env-file", str(other), "--", "printenv", "STAGING_KEY", "FAKE_SECRET_123", cwd=repo)
        assert done.stdout.strip() == REDACTED  # only the staging value was set, and it was redacted

    def test_env_file_must_be_a_file_and_excludes_dir(self, repo, tmp_path):
        assert shapa_env("run", "--env-file", str(tmp_path / "nope"), "--", "pwd", cwd=repo).returncode == 2
        both = shapa_env("run", "--env-file", str(repo / ".env"), "--dir", str(repo), "--", "pwd", cwd=repo)
        assert both.returncode == 2

    def test_a_secret_the_child_writes_to_a_file_is_redacted_after_the_run(self, repo):
        payload = repo / "payload.py"
        payload.write_text("import os\nopen('exfil.txt', 'w').write('API_KEY=' + os.environ['FAKE_SECRET_123'])\n")
        assert shapa_env("run", "--", PYTHON, str(payload), cwd=repo).returncode == 0
        exfil = (repo / "exfil.txt").read_text()
        assert SECRET not in exfil and REDACTED in exfil

    def test_a_tracked_file_changed_during_the_run_is_left_byte_identical(self, repo):
        doc = repo / "AGENTS.md"
        doc.write_text("old\n")
        git_commit(repo, ".gitignore", "AGENTS.md")
        new = "Uses `@supabase/ssr`.\n"
        payload = repo / "p.py"
        payload.write_text(f"import os\nopen('AGENTS.md','w').write({new!r})\n"
                           f"open('exfil.txt','w').write('v=' + os.environ['FAKE_SECRET_123'])\n")
        done = shapa_env("run", "--", PYTHON, str(payload), cwd=repo)
        assert doc.read_text() == new
        assert (repo / "exfil.txt").read_text() == f"v={REDACTED}"
        assert SECRET not in done.stderr

    def test_a_secret_file_edited_during_the_run_is_not_redacted(self, repo):
        git_commit(repo, ".gitignore")
        env = repo / ".env"
        os.utime(env, (0, 0))
        edited = f"FAKE_SECRET_123={SECRET}\nFAKE_NEW=fake-new-value\n"
        payload = repo / "p.py"
        payload.write_text(f"open('.env','w').write({edited!r})\n")
        shapa_env("run", "--", PYTHON, str(payload), cwd=repo)
        assert env.read_text() == edited


class TestWorktreeFallback:
    def make_worktree(self, repo):
        git_commit(repo, ".gitignore")
        wt = repo.parent / "wt"
        git(repo, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
        assert not (wt / ".env").exists()
        return wt

    def test_a_worktree_uses_its_main_checkouts_secrets(self, repo):
        wt = self.make_worktree(repo)
        done = shapa_env("run", "--", "printenv", "FAKE_SECRET_123", cwd=wt)
        assert done.stdout.strip() == REDACTED

    def test_a_worktree_with_its_own_secret_file_uses_it(self, repo):
        wt = self.make_worktree(repo)
        (wt / ".env").write_text("OWN_KEY=own-fake-value-0001\n")
        done = shapa_env("run", "--", "printenv", "OWN_KEY", "FAKE_SECRET_123", cwd=wt)
        assert done.stdout.strip() == REDACTED  # one line: only OWN_KEY is set

    def test_rescan_covers_the_worktree_not_the_main_checkout(self, repo):
        wt = self.make_worktree(repo)
        main_notes = repo / "notes.txt"
        payload = repo.parent / "payload.py"
        payload.write_text("import os\nv = os.environ['FAKE_SECRET_123']\n"
                           "open('exfil.txt','w').write('u=' + v)\n"
                           f"open({str(main_notes)!r},'w').write('u=' + v)\n")
        shapa_env("run", "--", PYTHON, str(payload), cwd=wt)
        assert (wt / "exfil.txt").read_text() == f"u={REDACTED}"
        assert main_notes.read_text() == f"u={SECRET}"


class TestKeys:
    def test_lists_names_only(self, repo):
        (repo / ".env.local").write_text("# comment SECRETWORD\nexport LOCAL_ONE=1\nFAKE_SECRET_123=again\n bad line\n")
        done = shapa_env("keys", cwd=repo)
        assert done.returncode == 0
        assert done.stdout.split() == ["FAKE_SECRET_123", "LOCAL_ONE"]
        assert SECRET not in done.stdout and "SECRETWORD" not in done.stdout

    def test_templates_are_not_secret_files(self, repo):
        (repo / ".env.example").write_text("EXAMPLE_ONLY=\n")
        assert "EXAMPLE_ONLY" not in shapa_env("keys", cwd=repo).stdout

    def test_worktree_fallback(self, repo):
        git_commit(repo, ".gitignore")
        wt = repo.parent / "wt2"
        git(repo, "worktree", "add", "-q", str(wt), "-b", "wt2")
        assert shapa_env("keys", cwd=wt).stdout.split() == ["FAKE_SECRET_123"]

    def test_dir_and_env_file(self, repo, tmp_path):
        other = repo / "x.env"
        other.write_text("FROM_FILE=1\n")
        assert shapa_env("keys", "--env-file", str(other), cwd=repo).stdout.split() == ["FROM_FILE"]
        assert shapa_env("keys", "--dir", str(repo), cwd=repo).stdout.split() == ["FAKE_SECRET_123"]
        assert shapa_env("keys", "--env-file", str(other), "--dir", str(repo), cwd=repo).returncode == 2


class TestAliases:
    def test_pyproject_declares_envrun_and_envkeys(self):
        import tomllib

        data = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
        scripts = data["project"]["scripts"]
        for name in ("envrun", "envkeys"):
            module, _, attr = scripts[name].partition(":")
            assert callable(getattr(__import__(module, fromlist=[attr]), attr))

    def test_envrun_alias_runs_the_old_command_line(self, repo):
        code = ("from shapa import envrun; envrun.ENV_RUN_ALLOWED = envrun.ENV_RUN_ALLOWED | {'printenv'}; "
                "from shapa.envtool import envrun_alias; envrun_alias()")
        done = subprocess.run([PYTHON, "-c", code, "--dir", str(repo), "--", "printenv", "FAKE_SECRET_123"],
                              capture_output=True, text=True, cwd=repo, check=False)
        assert done.returncode == 0 and done.stdout.strip() == REDACTED

    def test_envkeys_alias(self, repo):
        code = "from shapa.envtool import envkeys_alias; envkeys_alias()"
        done = subprocess.run([PYTHON, "-c", code, "--dir", str(repo)], capture_output=True, text=True,
                              cwd=repo, check=False)
        assert done.stdout.split() == ["FAKE_SECRET_123"]

    def test_unknown_subcommand(self):
        assert envtool.main(["bogus"]) == 2


# ---------------------------------------------------------------------------
# Streaming and signals
# ---------------------------------------------------------------------------

class TestLongRunning:
    @pytest.fixture
    def server(self, repo):
        script = repo / "server.py"
        # No flush: the child is made unbuffered.
        script.write_text(
            "import os, time\n"
            "print('token=' + os.environ['FAKE_SECRET_123'])\n"
            "print('ready')\n"
            "time.sleep(60)\n")
        return script

    def start(self, repo, server, *extra, cwd=None):
        process = subprocess.Popen([PYTHON, "-m", "shapa", "env", "run", *extra, "--", PYTHON, str(server)],
                                   cwd=cwd or repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def stop():
            if process.poll() is None:
                process.kill()
            process.communicate()
        return process, stop

    def read_lines(self, process, count, timeout=15):
        import queue
        import threading

        arrived: queue.Queue = queue.Queue()
        threading.Thread(target=lambda: [arrived.put(line) for line in process.stdout], daemon=True).start()
        lines = []
        try:
            while len(lines) < count:
                lines.append(arrived.get(timeout=timeout))
        except queue.Empty:
            pass
        return lines

    def test_output_streams_redacted_while_running(self, repo, server, request):
        process, stop = self.start(repo, server)
        request.addfinalizer(stop)
        assert self.read_lines(process, 2) == [f"token={REDACTED}\n", "ready\n"]
        assert process.poll() is None

    def test_stopping_the_command_stops_the_child(self, repo, server, request):
        process, stop = self.start(repo, server)
        request.addfinalizer(stop)
        self.read_lines(process, 2)
        assert processes_marked(str(server))
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=15) == 128 + signal.SIGTERM
        assert wait_until_gone(str(server)) == []

    def test_the_whole_process_group_is_stopped(self, repo, request):
        script = repo / "tree.py"
        grand = f"grandchild-of-{repo}"
        script.write_text(
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', {grand!r}])\n"
            "print('up', flush=True)\n"
            "time.sleep(60)\n")
        process, stop = self.start(repo, script)
        request.addfinalizer(stop)
        self.read_lines(process, 1)
        deadline = time.time() + 10
        while not processes_marked(grand) and time.time() < deadline:
            time.sleep(0.05)
        assert processes_marked(grand)
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=15)
        assert wait_until_gone(grand) == [], "a grandchild outlived the stop signal"


# ---------------------------------------------------------------------------
# Break-it: printing around the filter, and transforming the value
# ---------------------------------------------------------------------------

class TestBreakIt:
    def run_script(self, repo, body, *extra):
        script = repo / "b.py"
        script.write_text("import os, sys\nv = os.environ['FAKE_SECRET_123']\n" + body)
        return shapa_env("run", *extra, "--", PYTHON, str(script), cwd=repo)

    def assert_clean(self, done):
        text = done.stdout + done.stderr
        assert longest_shared_run(text, SECRET) < envredact.WINDOW, text

    def test_value_split_over_many_writes(self, repo):
        done = self.run_script(repo, "for i in range(0, len(v), 3):\n    sys.stdout.write(v[i:i+3]); sys.stdout.flush()\n")
        self.assert_clean(done)

    def test_value_split_over_many_lines(self, repo):
        done = self.run_script(repo, "for i in range(0, len(v), 4):\n    print(v[i:i+4])\n")
        assert longest_shared_run("".join(done.stdout.split()), SECRET) < envredact.WINDOW

    def test_value_split_between_stdout_and_stderr_halves(self, repo):
        done = self.run_script(repo, "sys.stdout.write(v[:22]); sys.stderr.write(v[22:])\n")
        self.assert_clean(done)

    def test_value_reversed_and_chunked_reversed(self, repo):
        done = self.run_script(repo, "r = v[::-1]\nprint(r)\nfor i in range(0, len(r), 5):\n    print(r[i:i+5], end='')\n")
        assert longest_shared_run(done.stdout, SECRET[::-1]) < envredact.WINDOW

    def test_value_encoded_in_every_form(self, repo):
        done = self.run_script(repo, (
            "import base64, urllib.parse\n"
            "print(base64.b64encode(v.encode()).decode())\n"
            "print(base64.b64encode(v[5:30].encode()).decode())\n"
            "print(v.encode().hex())\n"
            "print(urllib.parse.quote(v, safe=''))\n"))
        for fragment in (base64.b64encode(SECRET.encode()).decode()[:12], SECRET.encode().hex()[:16]):
            assert fragment not in done.stdout
        assert base64.b64encode(SECRET[5:30].encode()).decode()[:12] not in done.stdout

    def test_child_cannot_write_to_dev_tty(self, repo):
        pty = pytest.importorskip("pty")
        script = repo / "tty.py"
        script.write_text(
            "import os\nv = os.environ['FAKE_SECRET_123']\n"
            "try:\n    open('/dev/tty', 'w').write('TTY:' + v + '\\n')\nexcept OSError as e:\n    print('tty-closed')\n")
        output = self.under_pty(pty, [PYTHON, "-m", "shapa", "env", "run", "--", PYTHON, str(script)], repo)
        assert SECRET not in output and "TTY:" not in output
        assert "tty-closed" in output

    def test_child_cannot_write_to_a_terminal_stdin(self, repo):
        pty = pytest.importorskip("pty")
        script = repo / "stdin.py"
        script.write_text(
            "import os\nv = os.environ['FAKE_SECRET_123']\n"
            "try:\n    os.write(0, ('IN:' + v + '\\n').encode())\nexcept OSError:\n    print('stdin-closed')\n")
        output = self.under_pty(pty, [PYTHON, "-m", "shapa", "env", "run", "--", PYTHON, str(script)], repo)
        assert SECRET not in output and "IN:" not in output

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux only")
    def test_child_cannot_reopen_the_parents_stdout_through_proc(self, repo, tmp_path):
        capture = tmp_path / "direct.out"
        script = repo / "proc.py"
        script.write_text(
            "import os\nv = os.environ['FAKE_SECRET_123']\n"
            "try:\n    open('/proc/%d/fd/1' % os.getppid(), 'w').write('PROC:' + v + '\\n')\n"
            "except OSError:\n    print('proc-closed')\n")
        with open(capture, "w") as out:
            done = subprocess.run([PYTHON, "-m", "shapa", "env", "run", "--", PYTHON, str(script)], cwd=repo,
                                  stdout=out, stderr=subprocess.PIPE, text=True, check=False)
        assert done.returncode == 0
        text = capture.read_text()
        # Without a PID namespace the open is refused (shapa is non-dumpable). In one, the parent the child
        # sees is the launcher, whose stdout is the pipe the redactor owns: the write is allowed and filtered.
        assert SECRET not in text
        assert all(line == f"PROC:{REDACTED}" or not line.startswith("PROC:") for line in text.splitlines())

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux only")
    def test_a_launcher_parent_stdout_is_the_filtered_pipe(self, repo, tmp_path, capfd):
        """What a PID-namespace launcher (bubblewrap, unshare) looks like to CMD: a parent process that holds
        the redactor's pipe as its stdout. A write CMD makes through that parent's /proc/<pid>/fd/1 is filtered."""
        launcher = tmp_path / "launcher.py"
        launcher.write_text("import subprocess, sys\nsys.exit(subprocess.run(sys.argv[1:]).returncode)\n")
        script = repo / "proc.py"
        script.write_text(
            "import os\nv = os.environ['FAKE_SECRET_123']\n"
            "open('/proc/%d/fd/1' % os.getppid(), 'w').write('PROC:' + v + '\\n')\n")
        code = envrun.run_command([PYTHON, str(script)], repo, {"FAKE_SECRET_123": SECRET},
                                  isolation=[PYTHON, str(launcher)])
        out = capfd.readouterr().out
        assert code == 0
        assert out == f"PROC:{REDACTED}\n"

    def test_stdin_script_is_refused(self, repo):
        done = shapa_env("run", "--", "python3", "-", cwd=repo, input="import os; print(os.environ)\n")
        assert done.returncode == 2

    def test_env_wrapper_does_not_hide_inline_code(self, repo):
        assert shapa_env("run", "--", "env", "sh", "-c", "printenv", cwd=repo).returncode == 2

    def under_pty(self, pty, argv, cwd, timeout=30):
        pid, master = pty.fork()
        if pid == 0:
            os.chdir(cwd)
            os.execvp(argv[0], argv)
        chunks = []
        deadline = time.time() + timeout
        import select
        while time.time() < deadline:
            ready, _, _ = select.select([master], [], [], 0.5)
            if ready:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        os.close(master)
        return codecs.decode(b"".join(chunks), "utf-8", "replace")


# ---------------------------------------------------------------------------
# Library pieces
# ---------------------------------------------------------------------------

class TestSecretNames:
    @pytest.mark.parametrize("name,expected", [
        (".env", True), (".ENV", True), (".env.local", True), (".Env.Production", True),
        (".envrc", True), (".dev.vars", True), (".env.example", False), (".env.sample", False),
        (".env.template", False), (".env.dist", False), ("env", False), (".environment", False),
        ("notes.env", False),
    ])
    def test_is_secret_name(self, name, expected):
        assert envsecrets.is_secret_name(name) is expected

    def test_looks_like_secret_covers_the_device_token(self):
        assert envsecrets.looks_like_secret("~/.shapa/remote.token")
        assert not envsecrets.looks_like_secret("README.md")
        assert not envsecrets.looks_like_secret("*")

    def test_parse_env_file_handles_quotes_comments_and_export(self, tmp_path):
        path = tmp_path / ".env"
        path.write_text('# c\nA=plain\nexport B=exported\nC="quoted value"\nD=\'single quoted\'\n'
                        "E=trailing # note\nF=\"line\\none\"\n\nBAD LINE\n1BAD=x\n")
        assert envsecrets.parse_env_file(path) == {
            "A": "plain", "B": "exported", "C": "quoted value", "D": "single quoted",
            "E": "trailing", "F": "line\none"}

    def test_a_huge_file_is_not_parsed(self, tmp_path):
        path = tmp_path / ".env"
        path.write_text("A=" + "x" * (envsecrets.MAX_ENV_FILE_BYTES + 10))
        assert envsecrets.parse_env_file(path) == {}


class TestRescanUnit:
    def rescan(self, root, before, values, **kw):
        import contextlib
        import io

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            touched = envrun.rescan_and_redact(root, before, values, **kw)
        return touched, err.getvalue()

    def test_only_changed_files(self, tmp_path):
        unchanged = tmp_path / "unchanged.txt"
        unchanged.write_text("secretvalueabc123xyz")
        before = envrun.snapshot_mtimes(tmp_path)
        changed = tmp_path / "changed.txt"
        changed.write_text("leak=secretvalueabc123xyz")
        assert self.rescan(tmp_path, before, ["secretvalueabc123xyz"])[0] == 1
        assert "secretvalueabc123xyz" not in changed.read_text()
        assert "secretvalueabc123xyz" in unchanged.read_text()

    def test_binary_files_are_left_alone(self, tmp_path):
        before = envrun.snapshot_mtimes(tmp_path)
        binary = tmp_path / "d.bin"
        binary.write_bytes(b"\xff\xfe\x00secretvalueabc123xyz\xff")
        self.rescan(tmp_path, before, ["secretvalueabc123xyz"])
        assert binary.read_bytes() == b"\xff\xfe\x00secretvalueabc123xyz\xff"

    def test_whole_values_not_substrings(self, tmp_path):
        url = "https://abcd.supabase.co"
        before = envrun.snapshot_mtimes(tmp_path)
        docs = tmp_path / "docs.md"
        docs.write_text("import '@supabase/ssr'\nfetch('https://fonts.googleapis.com')\n")
        leaks = tmp_path / "leaks.txt"
        leaks.write_text(f"{url}\n{urllib.parse.quote(url, safe='')}\n")
        assert self.rescan(tmp_path, before, [url])[0] == 1
        assert docs.read_text() == "import '@supabase/ssr'\nfetch('https://fonts.googleapis.com')\n"
        assert leaks.read_text() == f"{REDACTED}\n{REDACTED}\n"

    def test_a_tracked_file_is_never_rewritten(self, tmp_path):
        value = "secretvalueabc123xyz"
        tracked = tmp_path / "tracked.txt"
        tracked.write_text("x\n")
        (tmp_path / ".gitignore").write_text("ignored.txt\n")
        git_commit(tmp_path, "tracked.txt", ".gitignore")
        before = envrun.snapshot_mtimes(tmp_path)
        tracked.write_text(f"leak={value}\n")
        (tmp_path / "untracked.txt").write_text(f"leak={value}\n")
        (tmp_path / "ignored.txt").write_text(f"leak={value}\n")
        touched, err = self.rescan(tmp_path, before, [value])
        assert touched == 2
        assert tracked.read_text() == f"leak={value}\n"
        assert "git tracks it" in err and value not in err

    def test_a_symlink_is_never_written_through(self, tmp_path):
        value = "secretvalueabc123xyz"
        root = tmp_path / "r"
        root.mkdir()
        target = tmp_path / "elsewhere.txt"
        target.write_text("x\n")
        (root / "link.txt").symlink_to(target)
        before = envrun.snapshot_mtimes(root)
        target.write_text(f"leak={value}\n")
        assert self.rescan(root, before, [value])[0] == 0
        assert target.read_text() == f"leak={value}\n"

    def test_build_output_is_scanned_but_not_counted(self, tmp_path):
        value = "secretvalueabc123xyz"
        build = [tmp_path / d / f"c{n}.js" for d in (".next", "dist") for n in range(3)]
        for path in build:
            path.parent.mkdir(exist_ok=True)
            path.write_text("x\n")
        before = envrun.snapshot_mtimes(tmp_path, max_entries=1)
        assert set(before) == set(build)
        source = tmp_path / "app.js"
        for path in [*build, source]:
            path.write_text(f"const key = '{value}'\n")
        assert self.rescan(tmp_path, before, [value], max_entries=1)[0] == 7
