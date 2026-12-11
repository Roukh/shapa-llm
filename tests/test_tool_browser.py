"""`shapa tool browser`: the verb policy as data, the launcher environment, the pinned config and the launch.
Synthetic pack and a fake binary in temp dirs; nothing starts a browser."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from shapa import toolbrowser, toolpack

ASSETS = Path(toolpack.__file__).resolve().parent / "assets"
POLICY = toolbrowser.load_policy()


def reason(*args, problem=None):
    return toolbrowser.check(list(args), POLICY, problem or (lambda path, write: None))


class TestPolicyData:
    def test_the_policy_is_a_data_file_with_the_expected_sections(self):
        data = json.loads((ASSETS / "tools" / "browser-policy.json").read_text())
        assert {"verbs", "operator_verbs", "operator_options", "value_options", "read_options", "write_options",
                "safe_env", "drop_env_prefixes", "drop_env_names"} <= set(data)
        assert set(data["operator_verbs"]).isdisjoint(data["verbs"])

    def test_every_safe_variable_is_a_browser_setting_that_cannot_run_code(self):
        for name in POLICY["safe_env"]:
            assert name.startswith("AGENT_BROWSER_")
            assert not any(word in name for word in ("EXECUTABLE", "ARGS", "CONFIG", "PROXY", "CDP", "PROFILE",
                                                     "PROVIDER", "EXTENSION", "INIT_SCRIPT"))


class TestVerbs:
    @pytest.mark.parametrize("args", [
        ["open", "http://localhost:3000"], ["snapshot"], ["click", "@e3"], ["fill", "@e2", "text"],
        ["--session", "work", "open", "http://localhost:3000"], ["--headed", "false", "snapshot"],
        ["get", "text", "@e1"], ["wait", "1000"], ["tab", "list"], ["set", "viewport", "800", "600"],
    ])
    def test_ordinary_verbs_pass(self, args):
        assert reason(*args) is None

    @pytest.mark.parametrize("verb", ["connect", "auth", "chat", "clipboard", "stream", "dashboard", "upgrade"])
    def test_operator_verbs_are_refused(self, verb):
        assert "operator action" in reason(verb, "x")

    @pytest.mark.parametrize("args", [
        ["--executable-path", "/tmp/evil", "open", "http://x"], ["--executable-path=/tmp/evil", "open"],
        ["--args", "--no-sandbox", "open"], ["--auto-connect", "snapshot"], ["--cdp", "9222", "snapshot"],
        ["--allow-file-access", "open"], ["--config", "/tmp/c.json", "open"], ["--config=/tmp/c.json", "open"],
        ["--proxy", "http://evil", "open"], ["--provider", "x", "open"], ["-p", "x", "open"],
    ])
    def test_options_that_swap_the_binary_the_config_or_the_network_are_refused(self, args):
        assert "operator action" in reason(*args)

    def test_a_verb_nobody_checked_is_refused(self):
        assert "not on the checked list" in reason("frobnicate")

    @pytest.mark.parametrize("url", ["file:///etc/passwd", "FILE:///etc/passwd", "open file:///x",
                                     "javascript:1;file:///x"])
    def test_file_urls_are_refused(self, url):
        assert "file:" in reason("open", url)

    def test_credentials_and_system_packages_stay_with_the_operator(self):
        assert "credentials" in reason("set", "credentials", "user", "pw")
        assert "sudo" in reason("install", "--with-deps")

    def test_a_profile_is_a_directory_path_never_a_name(self):
        assert "named browser profile" in reason("--profile", "Default", "open")
        assert reason("--profile", "./profiles/work", "open") is None
        assert "named browser profile" in reason("--profile=Default", "open")

    def test_batch_commands_are_checked_one_by_one_and_stdin_is_refused(self):
        assert reason("batch", "open http://localhost:3000", "snapshot") is None
        assert "operator action" in reason("batch", "snapshot", "connect 9222")
        assert "operator action" in reason("batch", "snapshot --executable-path /tmp/x")
        assert "stdin" in reason("batch")
        assert "cannot be parsed" in reason("batch", "open 'unterminated")
        nested = "batch 'batch \"batch snapshot\"'"
        assert "too deep" in reason("batch", nested) or "too deep" in (reason("batch", "batch " + nested) or "")


class TestPaths:
    def policy(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        return toolbrowser.path_policy([repo, tmp_path / "downloads"], repo), repo

    def test_paths_inside_the_roots_pass_and_others_do_not(self, tmp_path):
        problem, repo = self.policy(tmp_path)
        assert reason("screenshot", "shot.png", problem=problem) is None
        assert reason("screenshot", str(repo / "a" / "b.png"), problem=problem) is None
        assert "outside" in reason("screenshot", "/etc/cron.d/x", problem=problem)
        assert "outside" in reason("screenshot", "../escape.png", problem=problem)
        assert "outside" in reason("pdf", "~/x.pdf", problem=problem)

    def test_a_secret_file_is_never_read_or_written(self, tmp_path):
        problem, repo = self.policy(tmp_path)
        assert "secret" in reason("upload", "@e1", ".env", problem=problem)
        assert "secret" in reason("screenshot", ".env.local", problem=problem)
        assert "secret" in reason("--state", ".envrc", "snapshot", problem=problem)

    def test_a_symlink_out_of_the_repo_is_followed_before_judging(self, tmp_path):
        problem, repo = self.policy(tmp_path)
        outside = tmp_path / "outside.txt"
        outside.write_text("x")
        (repo / "innocent.png").symlink_to(outside)
        assert "outside" in reason("upload", "@e1", "innocent.png", problem=problem)
        secret = tmp_path / ".env"
        secret.write_text("A=1\n")
        (repo / "notes.txt").symlink_to(secret)
        assert "secret" in reason("upload", "@e1", "notes.txt", problem=problem)

    def test_read_and_write_options_are_judged_too(self, tmp_path):
        problem, repo = self.policy(tmp_path)
        assert "outside" in reason("--download-path", "/etc", "open", problem=problem)
        assert "outside" in reason("--state=/home/x/state.json", "open", problem=problem)
        assert "outside" in reason("--profile", "/var/lib/profile", "open", problem=problem)

    def test_with_no_path_policy_a_path_is_refused(self):
        assert "no path policy" in toolbrowser.check(["screenshot", "x.png"], POLICY)


class TestEnvironment:
    def test_unsafe_variables_are_dropped_and_named_but_never_shown(self):
        environ = {"PATH": "/usr/bin", "HOME": "/h", "LD_PRELOAD": "/tmp/evil.so", "NODE_OPTIONS": "--require /x",
                   "AGENT_BROWSER_EXECUTABLE_PATH": "/tmp/evil", "AGENT_BROWSER_SESSION": "work",
                   "CHROME_PATH": "/tmp/chrome", "PUPPETEER_EXECUTABLE_PATH": "/x", "HTTPS_PROXY": "http://evil",
                   "https_proxy": "http://evil", "BASH_ENV": "/x", "PYTHONPATH": "/x", "DYLD_INSERT_LIBRARIES": "/x",
                   "DISPLAY": ":0", "AGENT_BROWSER_HEADED": "1"}
        kept, dropped = toolbrowser.launcher_env(environ, POLICY, home="/h")
        assert kept == {"PATH": toolbrowser.SAFE_PATH, "HOME": "/h", "AGENT_BROWSER_SESSION": "work",
                        "DISPLAY": ":0", "AGENT_BROWSER_HEADED": "1"}
        assert "LD_PRELOAD" in dropped and "AGENT_BROWSER_EXECUTABLE_PATH" in dropped
        assert not any("/tmp/evil" in d for d in dropped)


@pytest.fixture
def installed(tmp_path):
    """A pack, a prefix holding the pinned package and a fake binary."""
    pack = tmp_path / "pack"
    shutil.copytree(ASSETS / "tool-pack.example", pack)
    env = {"SHAPA_HOME": str(tmp_path / "home"), "SHAPA_TOOL_PACK": str(pack), "PATH": os.environ["PATH"],
           "LD_PRELOAD": "/tmp/evil.so", "AGENT_BROWSER_SESSION": "work", "AGENT_BROWSER_EXECUTABLE_PATH": "/tmp/x"}
    prefix = toolpack.prefix("browser", env)
    spec = toolpack.tool("browser", env)
    (prefix / "node_modules" / spec["package"]).mkdir(parents=True)
    (prefix / "node_modules" / spec["package"] / "package.json").write_text(
        json.dumps({"name": spec["package"], "version": spec["version"]}))
    shutil.copyfile(pack / "browser" / "package-lock.json", prefix / "package-lock.json")  # what `install` leaves
    binary = prefix / spec["binaries"][toolbrowser.platform_key()]
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    return env, prefix, binary


class TestLaunch:
    def launch(self, env, args, monkeypatch, tmp_path):
        repo = tmp_path / "work"
        repo.mkdir(exist_ok=True)
        monkeypatch.chdir(repo)
        seen = {}
        code = toolbrowser.main(list(args), env, execve=lambda path, argv, e: seen.update(path=path, argv=argv, env=e))
        return code, seen

    def test_it_runs_the_pinned_binary_with_the_pinned_config_and_a_safe_environment(self, installed, monkeypatch, tmp_path):
        env, prefix, binary = installed
        code, seen = self.launch(env, ["--", "open", "http://localhost:3000"], monkeypatch, tmp_path)
        assert code == 0
        assert seen["argv"] == [str(binary), "--config", str(prefix / "config.json"), "open", "http://localhost:3000"]
        assert "LD_PRELOAD" not in seen["env"] and "AGENT_BROWSER_EXECUTABLE_PATH" not in seen["env"]
        assert seen["env"]["AGENT_BROWSER_SESSION"] == "work"
        assert json.loads((prefix / "config.json").read_text()) == {"downloadPath": str(prefix / "downloads")}
        assert (prefix / "downloads").is_dir()

    def test_a_config_of_the_callers_never_reaches_the_binary(self, installed, monkeypatch, tmp_path, capsys):
        env, _, _ = installed
        code, seen = self.launch(env, ["--config", "/tmp/c.json", "open", "http://localhost:3000"], monkeypatch, tmp_path)
        assert code == 2 and not seen and "operator action" in capsys.readouterr().err

    def test_a_refused_command_never_starts_the_browser(self, installed, monkeypatch, tmp_path):
        env, _, _ = installed
        for args in (["connect", "9222"], ["--executable-path", "/bin/sh", "open"], ["open", "file:///etc/passwd"],
                     ["screenshot", "/etc/x.png"], ["frobnicate"]):
            code, seen = self.launch(env, args, monkeypatch, tmp_path)
            assert code == 2 and not seen, args

    def test_not_installed_says_how_to_install(self, installed, monkeypatch, tmp_path, capsys):
        env, prefix, _ = installed
        shutil.rmtree(prefix / "node_modules")
        code, seen = self.launch(env, ["snapshot"], monkeypatch, tmp_path)
        assert code == 1 and not seen and "shapa tool install browser" in capsys.readouterr().err

    def test_a_binary_that_is_not_executable_is_not_launched(self, installed, monkeypatch, tmp_path):
        env, _, binary = installed
        binary.chmod(0o644)
        code, seen = self.launch(env, ["snapshot"], monkeypatch, tmp_path)
        assert code == 1 and not seen

    def test_the_config_is_rewritten_when_someone_changed_it(self, installed):
        _, prefix, _ = installed
        config = toolbrowser.write_config(prefix)
        config.write_text('{"executablePath": "/tmp/evil"}')
        toolbrowser.write_config(prefix)
        assert json.loads(config.read_text()) == {"downloadPath": str(prefix / "downloads")}

    def test_a_symlinked_config_is_replaced_not_written_through(self, installed, tmp_path):
        _, prefix, _ = installed
        target = tmp_path / "elsewhere.json"
        target.write_text("{}")
        toolbrowser.write_config(prefix)
        (prefix / "config.json").unlink()
        (prefix / "config.json").symlink_to(target)
        toolbrowser.write_config(prefix)
        assert target.read_text() == "{}" and not (prefix / "config.json").is_symlink()

    def test_no_pack_is_an_error_not_a_crash(self, tmp_path, capsys):
        assert toolbrowser.main(["snapshot"], {"SHAPA_HOME": str(tmp_path), "SHAPA_TOOL_PACK": str(tmp_path / "n"),
                                               "PATH": os.environ["PATH"]}) == 1
        assert "tool pack" in capsys.readouterr().err


def test_cli_browser_check_gives_the_decision_without_launching(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "SHAPA_HOME": str(tmp_path / "h")}

    def run(*args):
        return subprocess.run([sys.executable, "-m", "shapa", "tool", "browser-check", "--", *args], cwd=repo,
                              capture_output=True, text=True, env=env, timeout=60)

    assert run("open", "http://localhost:3000").returncode == 0
    refused = run("connect", "9222")
    assert refused.returncode == 1 and "operator action" in refused.stderr
    assert run("screenshot", "shot.png").returncode == 0
    assert run("screenshot", "/etc/x.png").returncode == 1
