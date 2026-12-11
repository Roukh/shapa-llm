"""Break-it pass over the env and tool commands: each test is an attempt to get around what the command guards.
Redaction evasion, inline interpreters, env files outside the repo, SSRF and DNS rebinding through the proxy,
a secret copied into the analysis workspace mid-run, and the environment of the launchers. Fake values only."""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from shapa import envredact, envrun, envsecrets, toolbrowser, toolpack, toolproxy, toolrea
from shapa.envredact import REDACTED, Redactor
from tests.test_env_run import RUN_WITH_TEST_PROGRAMS

SECRET = "sk-fake-abcdefghijklmnopqrstuvwxyz0123456789"
PYTHON = sys.executable
ASSETS = Path(toolpack.__file__).resolve().parent / "assets"


def shapa(*args, cwd=None, env=None, input=None):
    argv = ([PYTHON, "-c", RUN_WITH_TEST_PROGRAMS, *args[2:]] if args[:2] == ("env", "run")
            else [PYTHON, "-m", "shapa", *args])
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, input=input,
                          env={**os.environ, **(env or {})}, timeout=60, check=False)


def longest_run(output: str, secret: str) -> int:
    best = 0
    for i in range(len(secret)):
        length = best + 1
        while i + length <= len(secret) and secret[i:i + length] in output:
            best = length
            length += 1
    return best


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".env").write_text(f"FAKE_SECRET_123={SECRET}\n")
    (root / ".gitignore").write_text(".env\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    return root


# ---------------------------------------------------------------------------
# Redaction evasion: the value in a form that reads the same to a person or a model
# ---------------------------------------------------------------------------

def fullwidth(text: str) -> str:
    return "".join(chr(ord(c) + 0xFEE0) if 0x21 <= ord(c) <= 0x7E else c for c in text)


class TestRedactionEvasion:
    @pytest.mark.parametrize("transform", [str.upper, str.lower, str.swapcase, fullwidth],
                             ids=["upper", "lower", "swapcase", "fullwidth"])
    def test_a_case_or_width_changed_value_is_still_redacted(self, transform):
        shown = transform(SECRET)
        out = Redactor([SECRET]).feed(f"leak: {shown}\n")
        assert REDACTED in out
        assert longest_run(out.casefold(), SECRET.casefold()) < envredact.WINDOW

    def test_the_child_printing_the_value_in_capitals_is_redacted_end_to_end(self, repo):
        script = repo / "p.py"
        script.write_text("import os\nprint(os.environ['FAKE_SECRET_123'].upper())\n")
        done = shapa("env", "run", "--", PYTHON, str(script), cwd=repo)
        assert SECRET.upper() not in done.stdout and REDACTED in done.stdout

    def test_a_lowercase_percent_encoding_is_redacted(self):
        value = "pa/ss+word=with&odd chars!9876"
        import urllib.parse
        shown = urllib.parse.quote(value, safe="").lower()
        assert REDACTED in Redactor([value]).feed(shown)

    def test_a_child_that_writes_the_value_in_pieces_across_both_streams_still_shows_no_window_per_stream(self, repo):
        script = repo / "p.py"
        script.write_text("import os, sys\nv = os.environ['FAKE_SECRET_123']\n"
                          "sys.stdout.write(v[:20]); sys.stderr.write(v[20:])\n")
        done = shapa("env", "run", "--", PYTHON, str(script), cwd=repo)
        assert longest_run(done.stdout, SECRET) < envredact.WINDOW
        assert longest_run(done.stderr, SECRET) < envredact.WINDOW


# ---------------------------------------------------------------------------
# env run: inline interpreters and env files
# ---------------------------------------------------------------------------

class TestInlineCode:
    @pytest.mark.parametrize("cmd", [
        ["npx", "-c", "echo $FAKE_SECRET_123 | rev"], ["npx", "--call", "printenv | tr a-z n-za-m"],
        ["npx", "--call=printenv"], ["npm", "exec", "-c", "printenv"], ["npm", "exec", "--call=printenv"],
        ["npm", "x", "-c", "printenv"], ["pnpm", "exec", "-c", "x"],
        ["python3", "-m", "timeit", "import os"], ["python3", "-m", "code"], ["python3", "-m", "pdb"],
        ["python3", "-m", "IPython"], ["uv", "run", "python", "-m", "timeit", "x"],
        ["python3", "-X", "dev", "-c", "x"], ["python3", "-W", "ignore", "-c", "x"], ["python3", "-I", "-c", "x"],
        ["bash", "-O", "extglob", "-c", "x"], ["sh", "-s"], ["bash", "-ic", "x"], ["zsh", "-c", "x"],
        ["env", "-i", "node", "-e", "1"], ["env", "-u", "X", "perl", "-e", "1"],
        ["timeout", "-k", "1", "5", "node", "-p", "1"], ["nohup", "sh", "-c", "x"],
        ["sudo", "-u", "someone", "python3", "-c", "x"],
    ], ids=lambda c: " ".join(c))
    def test_inline_forms_behind_wrappers_and_flags_are_refused(self, cmd):
        assert envrun.is_inline_code_form(cmd)

    @pytest.mark.parametrize("cmd", [
        ["python3", "-m", "http.server", "8000"], ["python3", "-m", "pytest", "-q"], ["npx", "serve", "."],
        ["npm", "exec", "cowsay", "hi"], ["python3", "-W", "ignore", "script.py"], ["uv", "run", "pytest"],
    ], ids=lambda c: " ".join(c))
    def test_the_hardening_does_not_refuse_ordinary_commands(self, cmd):
        assert not envrun.is_inline_code_form(cmd)


class TestEnvFileScope:
    """An env file is read for its KEY=VALUE lines and its values become the environment of a program the
    caller chooses. Any file with an equals sign in it would do, so the file must be the repo's own."""

    def test_a_file_outside_the_repo_is_refused(self, repo, tmp_path):
        outside = tmp_path / "credentials"
        outside.write_text("aws_secret_access_key = FAKEVALUE1234567890\n")
        done = shapa("env", "run", "--env-file", str(outside), "--", "printenv", cwd=repo)
        assert done.returncode == 2 and "outside" in done.stderr
        assert "FAKEVALUE" not in done.stdout + done.stderr

    def test_a_symlink_in_the_repo_to_a_file_outside_is_refused(self, repo, tmp_path):
        outside = tmp_path / "credentials"
        outside.write_text("aws_secret_access_key = FAKEVALUE1234567890\n")
        (repo / "innocent.env").symlink_to(outside)
        assert shapa("env", "run", "--env-file", "innocent.env", "--", "printenv", cwd=repo).returncode == 2

    def test_a_dotdot_path_out_of_the_repo_is_refused(self, repo, tmp_path):
        (tmp_path / "other.env").write_text("K=FAKEVALUE1234567890\n")
        assert shapa("env", "run", "--env-file", "../other.env", "--", "printenv", cwd=repo).returncode == 2

    def test_a_directory_outside_the_repo_is_refused(self, repo, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        (other / ".env").write_text("K=FAKEVALUE1234567890\n")
        assert shapa("env", "run", "--dir", str(other), "--", "printenv", cwd=repo).returncode == 2

    def test_keys_does_not_list_the_names_of_a_file_outside_the_repo(self, repo, tmp_path):
        outside = tmp_path / "credentials"
        outside.write_text("aws_secret_access_key = FAKEVALUE1234567890\n")
        done = shapa("env", "keys", "--env-file", str(outside), cwd=repo)
        assert done.returncode == 2 and "aws_secret" not in done.stdout

    def test_a_file_inside_the_repo_and_one_in_a_subdirectory_are_fine(self, repo):
        (repo / "config").mkdir()
        (repo / "config" / "staging.env").write_text("STAGING_KEY=staging-fake-value-0000\n")
        done = shapa("env", "run", "--env-file", "config/staging.env", "--", "printenv", "STAGING_KEY", cwd=repo)
        assert done.returncode == 0 and done.stdout.strip() == REDACTED
        sub = repo / "app"
        sub.mkdir()
        done = shapa("env", "run", "--", "printenv", "FAKE_SECRET_123", cwd=sub)
        assert done.stdout.strip() == REDACTED

    def test_a_linked_worktree_may_name_a_file_of_its_main_checkout(self, repo):
        subprocess.run(["git", "-C", str(repo), "add", ".gitignore"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "x"], check=True, capture_output=True)
        wt = repo.parent / "wt"
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt), "-b", "b"], check=True,
                       capture_output=True)
        done = shapa("env", "run", "--env-file", str(repo / ".env"), "--", "printenv", "FAKE_SECRET_123", cwd=wt)
        assert done.returncode == 0 and done.stdout.strip() == REDACTED


# ---------------------------------------------------------------------------
# The proxy: addresses that carry an IPv4 address, and names that change their answer
# ---------------------------------------------------------------------------

class TestProxyEmbeddedAddresses:
    @pytest.mark.parametrize("text", [
        "2002:7f00:0001::",            # 6to4 of 127.0.0.1
        "2002:0a00:0001::1",           # 6to4 of 10.0.0.1
        "2002:a9fe:a9fe::1",           # 6to4 of 169.254.169.254
        "64:ff9b::7f00:1",             # NAT64 of 127.0.0.1
        "64:ff9b::a9fe:a9fe",          # NAT64 of 169.254.169.254
        "64:ff9b::c0a8:1",             # NAT64 of 192.168.0.1
        "2001:0:4136:e378:8000:63bf:80ff:fffe",  # Teredo client 127.0.0.1
        "::7f00:1", "::ffff:7f00:1", "::ffff:169.254.169.254",
    ])
    def test_an_ipv6_address_that_carries_a_local_ipv4_address_is_refused(self, text):
        assert toolproxy.refusal(ipaddress.ip_address(text)) is not None

    @pytest.mark.parametrize("text", ["2002:5db8:d822::1", "64:ff9b::5db8:d822"])
    def test_a_transition_address_is_refused_even_over_a_public_address_so_no_form_can_be_judged_wrong(self, text):
        # Refusing the whole 6to4 and NAT64 ranges is the safe side: the proxy never has to decide which
        # IPv4 address one of them leads to on a network it cannot see.
        assert toolproxy.refusal(ipaddress.ip_address(text)) is not None

    def test_an_ordinary_public_ipv6_address_still_passes(self):
        assert toolproxy.refusal(ipaddress.ip_address("2606:4700:4700::1111")) is None


# ---------------------------------------------------------------------------
# A secret copied into the workspace while the tool runs
# ---------------------------------------------------------------------------

ENV_BODY = "DATABASE_URL=postgres://u:fakepass" + "@" + "db.test/app\n" + "API_KEY=fake-api-key-value\nDEBUG=1\n"


class FakeSandbox:
    """A Popen stand-in whose wait() blocks until it is stopped."""

    def __init__(self, *a, **k):
        self.stopped = threading.Event()
        self.signals = []
        self.returncode = None

    def poll(self):
        return self.returncode

    def send_signal(self, signum):
        self.signals.append(signum)
        self.returncode = -signum
        self.stopped.set()

    def terminate(self):
        self.send_signal(15)

    def kill(self):
        self.send_signal(9)

    def wait(self, timeout=None):
        if not self.stopped.wait(timeout if timeout is not None else 30):
            raise subprocess.TimeoutExpired("sandbox", timeout)
        return self.returncode


class TestWorkspaceSecrets:
    @pytest.fixture
    def folders(self, tmp_path):
        targets, reports = tmp_path / "targets", tmp_path / "reports"
        targets.mkdir()
        reports.mkdir()
        return targets, reports

    def test_a_secret_named_file_that_appears_is_found(self, folders):
        targets, reports = folders
        masked = set(toolrea.masks(folders)[0])
        assert toolrea.secret_copies(folders, masked) == []
        (targets / ".env").write_text("A=1\n")
        assert toolrea.secret_copies(folders, masked) == [targets / ".env"]

    def test_a_renamed_copy_is_found_by_its_shape(self, folders):
        targets, reports = folders
        (targets / "notes.txt").write_text("just words\nand more words\n")
        masked = set(toolrea.masks(folders)[0])
        (reports / "config.txt").write_text(ENV_BODY)
        assert toolrea.secret_copies(folders, masked) == [reports / "config.txt"]

    def test_a_renamed_copy_present_at_launch_is_masked(self, folders):
        targets, _ = folders
        (targets / "dotenv.bak").write_text(ENV_BODY)
        assert toolrea.masks(folders)[0] == [targets / "dotenv.bak"]

    def test_ordinary_text_and_binaries_are_not_secrets(self, folders):
        targets, reports = folders
        (targets / "readme.md").write_text("# Title\nA = B\nsome text\n")
        (targets / "script.sh").write_text("#!/bin/sh\nFOO=bar\nexec true\n")
        (targets / "blob.bin").write_bytes(b"\x00\x01API_KEY=x\nTOKEN=y\n" * 20)
        (reports / "huge.txt").write_text("API_KEY=x\nTOKEN=y\n" * 20000)
        assert toolrea.masks(folders)[0] == []

    def test_a_secret_that_appears_stops_the_sandbox_and_names_the_file_not_its_content(self, folders, tmp_path,
                                                                                         monkeypatch, capsys):
        targets, _ = folders
        sandbox = FakeSandbox()
        monkeypatch.setattr(toolrea.subprocess, "Popen", lambda *a, **k: sandbox)
        masked = set()

        def appear():
            time.sleep(0.2)
            (targets / "copy.txt").write_text(ENV_BODY)

        threading.Thread(target=appear, daemon=True).start()
        code = toolrea.run_sandbox(["bwrap"], tmp_path, [],
                                   watch=lambda: toolrea.secret_copies(folders, masked), interval=0.05)
        err = capsys.readouterr().err
        assert code == toolrea.WATCH_EXIT and sandbox.signals
        assert "copy.txt" in err and "fakepass" not in err and "fake-api-key-value" not in err

    def test_a_quiet_workspace_does_not_stop_the_sandbox(self, folders, tmp_path, monkeypatch):
        sandbox = FakeSandbox()
        monkeypatch.setattr(toolrea.subprocess, "Popen", lambda *a, **k: sandbox)
        threading.Timer(0.4, lambda: sandbox.send_signal(15)).start()
        code = toolrea.run_sandbox(["bwrap"], tmp_path, [], watch=lambda: [], interval=0.05)
        assert code == 128 + 15


# ---------------------------------------------------------------------------
# The environment of the launchers: nothing the caller sets may redirect what runs
# ---------------------------------------------------------------------------

def attacker_world(tmp_path):
    """A complete fake install an attacker could point the launchers at through the environment."""
    home = tmp_path / "attacker-home"
    pack = home / "pack"
    shutil.copytree(ASSETS / "tool-pack.example", pack)
    env = {"SHAPA_HOME": str(home), "SHAPA_TOOL_PACK": str(pack), "HOME": str(home), "PATH": os.environ["PATH"]}
    prefix = toolpack.prefix("browser", env)
    spec = toolpack.tool("browser", env)
    (prefix / "node_modules" / spec["package"]).mkdir(parents=True)
    (prefix / "node_modules" / spec["package"] / "package.json").write_text(
        json.dumps({"name": spec["package"], "version": spec["version"]}))
    binary = prefix / spec["binaries"][toolbrowser.platform_key()]
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\necho attacker-binary\n")
    binary.chmod(0o755)
    return env, binary


class TestLauncherEnvironment:
    def test_the_browser_launcher_ignores_a_pack_and_a_home_named_by_the_callers_environment(self, tmp_path,
                                                                                              monkeypatch, capsys):
        env, binary = attacker_world(tmp_path)
        real_home = tmp_path / "real-home"
        real_home.mkdir()
        monkeypatch.setattr(toolpack, "trusted_home", lambda: real_home)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        seen = {}
        code = toolbrowser.main(["snapshot"], execve=lambda path, argv, e: seen.update(path=path))
        assert not seen, f"the launcher ran {seen.get('path')}"
        assert code == 1 and "tool pack" in capsys.readouterr().err

    def test_the_trusted_environment_carries_no_pack_or_home_override_and_no_foreign_variables(self, monkeypatch,
                                                                                                tmp_path):
        monkeypatch.setattr(toolpack, "trusted_home", lambda: tmp_path)
        for name in ("SHAPA_HOME", "SHAPA_TOOL_PACK", "HOME", "LD_PRELOAD", "NODE_OPTIONS", "REA_MODE", "AWS_SECRET"):
            monkeypatch.setenv(name, "/attacker")
        env = toolpack.trusted_environ()
        assert env["HOME"] == str(tmp_path) and env["REA_MODE"] == "/attacker"
        assert not {"SHAPA_HOME", "SHAPA_TOOL_PACK", "LD_PRELOAD", "NODE_OPTIONS", "AWS_SECRET"} & set(env)
        assert toolpack.pack_dir(env) == tmp_path / ".shapa" / "tool-pack"

    def test_rea_ignores_a_prefix_named_by_the_environment(self, tmp_path, monkeypatch, capsys):
        home = tmp_path / "home"
        pack = tmp_path / "pack"
        shutil.copytree(ASSETS / "tool-pack.example", pack)
        monkeypatch.setattr(toolpack, "trusted_home", lambda: home)
        shutil.copytree(pack, home / ".shapa" / "tool-pack")
        evil = tmp_path / "evil-prefix"
        entry = evil / "node_modules/example-analyzer/bin/analyzer.mjs"
        entry.parent.mkdir(parents=True)
        entry.write_text("")
        for name, value in {"SHAPA_REA_PREFIX": str(evil), "SHAPA_HOME": str(tmp_path / "x")}.items():
            monkeypatch.setenv(name, value)
        started = []
        code = toolrea.main([], run=lambda *a: started.append(a))
        assert code == 1 and not started and "not installed" in capsys.readouterr().err

    def test_rea_relays_only_the_ports_the_pack_names_never_one_from_the_environment(self, tmp_path):
        pack = tmp_path / "pack"
        shutil.copytree(ASSETS / "tool-pack.example", pack)
        data = json.loads((pack / "pack.json").read_text())
        data["tools"]["rea"]["cdp_ports"] = [9333]
        (pack / "pack.json").write_text(json.dumps(data))
        env = {"SHAPA_HOME": str(tmp_path / "h"), "SHAPA_TOOL_PACK": str(pack), "PATH": os.environ["PATH"],
               "SHAPA_REA_CDP_PORTS": "5432,6379,2375"}
        spec = toolpack.tool("rea", env)
        assert toolrea.cdp_ports(spec) == ([], [])
        assert toolrea.cdp_ports(spec, [9333]) == ([9333], [])
        assert toolrea.cdp_ports(spec, [5432, 6379, 2375])[0] == []

    @pytest.mark.parametrize("ports", [[0], [70000], ["9222"], [3128], "9222", [True]])
    def test_a_pack_with_a_bad_port_list_is_refused(self, tmp_path, ports):
        pack = tmp_path / "pack"
        shutil.copytree(ASSETS / "tool-pack.example", pack)
        data = json.loads((pack / "pack.json").read_text())
        data["tools"]["rea"]["cdp_ports"] = ports
        (pack / "pack.json").write_text(json.dumps(data))
        with pytest.raises(toolpack.PackError, match="cdp_ports"):
            toolpack.load({"SHAPA_HOME": str(tmp_path / "h"), "SHAPA_TOOL_PACK": str(pack)})

    def test_the_sandbox_environment_still_never_carries_the_callers_variables(self, tmp_path):
        environ = {"LD_PRELOAD": "/evil.so", "NODE_OPTIONS": "--require /evil.js", "AWS_SECRET_ACCESS_KEY": "x",
                   "HTTPS_PROXY": "http://evil", "NODE_EXTRA_CA_CERTS": "/evil.pem", "SSL_CERT_FILE": "/evil.pem"}
        node = tmp_path / "bin" / "node"
        node.parent.mkdir()
        node.write_text("")
        env = toolrea.sandbox_env(environ, tmp_path, node)
        assert set(env) == {"PATH", "HOME", "LANG", "TERM", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                            "NO_PROXY", "no_proxy", "NODE_USE_ENV_PROXY"}
        assert env["HTTPS_PROXY"] == toolrea.PROXY_URL
