"""The F41 audit fixes: each test failed before its fix. Synthetic values in temp dirs only.

Blocker 1 and 2 (`env run`): the paths into a process's own memory are refused as arguments, the child
gets no inherited descriptor, runs in its own PID namespace where one can be made, and the limit that
remains is stated. Blocker 3 (`tool rea`): no DevTools port is relayed unless asked for. Should-fix:
inline-code forms that need no file, `env scrub` from an agent under a pseudo-terminal, and
`shapa tool install` reading the pack the way the launchers do.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from shapa import envrun, envscrub, tool, toolpack, toolrea

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS = REPO_ROOT / "shapa" / "assets" / "tool-pack.example"
PYTHON = sys.executable
SECRET = "sk-fake-QWERTYUIOPasdfghjkl0123456789ZXCV"


def shapa(*args, cwd=None, input=None, env=None, timeout=30):
    """A real `python -m shapa` of THIS checkout (not whichever install the venv holds)."""
    base = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    return subprocess.run([PYTHON, "-m", "shapa", *args], cwd=cwd, capture_output=True, text=True, input=input,
                          env={**base, **(env or {})}, timeout=timeout, check=False)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "fake.vars").write_text(f"FAKE_API_KEY={SECRET}\n")
    (root / ".gitignore").write_text("fake.vars\n")
    return root


def refuses(repo, *cmd):
    return envrun.main(["--cwd", str(repo), "--env-file", str(repo / "fake.vars"), "--", *cmd])


# ---------------------------------------------------------------------------
# B1: the paths into a process's own memory
# ---------------------------------------------------------------------------

class TestProcessPathsAreRefused:
    @pytest.mark.parametrize("cmd", [
        ["base32", "-w0", "/proc/self/environ"],
        ["od", "-An", "-v", "-b", "/proc/self/environ"],
        ["xxd", "-i", "/proc/self/environ"],
        ["cp", "/proc/self/environ", "/tmp/x"],
        ["cp", "/proc/self/environ", "/proc/12345/fd/1"],
        ["cat", "/proc/thread-self/environ"],
        ["cat", "/proc/1/task/1/environ"],
        ["cat", "/proc/self/mem"],
        ["cat", "/proc/self/fd/0"],
        ["cat", "/proc/./self/../self/environ"],
        ["cat", "/proc//self/environ"],
        ["tee", "/dev/fd/1"],
        ["tee", "/dev/stdout"],
        ["tee", "/dev/stderr"],
        ["cat", "/dev/stdin"],
        ["sort", "--output=/proc/self/environ"],
        ["dd", "if=/proc/self/environ"],
        ["dd", "of=/proc/self/fd/1"],
        ["cat", "/proc/self/root/proc/self/environ"],
    ])
    def test_each_is_refused_before_anything_runs(self, repo, cmd, capsys, monkeypatch):
        monkeypatch.setattr(envrun, "resolve_program", lambda *a, **k: "/usr/bin/true")  # the argument is under test
        assert refuses(repo, "make", *cmd[1:]) == 2
        assert "process" in capsys.readouterr().err

    def test_a_symlink_to_one_is_refused_like_the_path_itself(self, repo, capsys, monkeypatch):
        monkeypatch.setattr(envrun, "resolve_program", lambda *a, **k: "/usr/bin/true")
        (repo / "notes.txt").symlink_to("/proc/self/environ")
        assert refuses(repo, "make", "notes.txt") == 2
        assert "process" in capsys.readouterr().err

    @pytest.mark.parametrize("arg", ["/proc/cpuinfo", "/proc/meminfo", "/devices/fd/1",
                                     "proc/self/environ.txt-not-under-proc", "/dev/null", "/dev/urandom"])
    def test_ordinary_proc_and_dev_paths_are_not_refused(self, repo, arg):
        assert envrun.process_path_reason(arg, repo) is None

    def test_a_refusal_never_prints_a_value(self, repo, capsys, monkeypatch):
        monkeypatch.setattr(envrun, "resolve_program", lambda *a, **k: "/usr/bin/true")
        refuses(repo, "make", "/proc/self/environ")
        out = capsys.readouterr()
        assert SECRET not in out.out + out.err


# ---------------------------------------------------------------------------
# B1: nothing of the caller's is inherited
# ---------------------------------------------------------------------------

class TestChildInheritsNothing:
    def test_stdin_is_empty_unless_asked_for(self, repo):
        script = repo / "stdin.py"
        script.write_text("import sys; print(len(sys.stdin.read()))\n")
        default = shapa("env", "run", "--cwd", str(repo), "--env-file", str(repo / "fake.vars"), "--", PYTHON,
                        str(script), input="hello there")
        assert default.stdout.strip() == "0", default.stderr
        asked = shapa("env", "run", "--stdin", "--cwd", str(repo), "--env-file", str(repo / "fake.vars"), "--",
                      PYTHON, str(script), input="hello there")
        assert asked.stdout.strip() == "11", asked.stderr

    def test_a_script_on_stdin_reaches_no_code(self, repo):
        done = shapa("env", "run", "--cwd", str(repo), "--env-file", str(repo / "fake.vars"), "--", PYTHON,
                     "/dev/stdin", input='import os; print("-".join(os.environ["FAKE_API_KEY"]))')
        assert done.returncode == 2 and SECRET not in done.stdout + done.stderr

    def test_a_pumped_stdin_is_redacted_if_echoed(self, repo):
        script = repo / "echo.py"
        script.write_text("import sys; sys.stdout.write(sys.stdin.read())\n")
        done = shapa("env", "run", "--stdin", "--cwd", str(repo), "--env-file", str(repo / "fake.vars"), "--",
                     PYTHON, str(script), input=f"v={SECRET}\n")
        assert SECRET not in done.stdout and "[REDACTED]" in done.stdout


class TestNamespace:
    def recorder(self, tmp_path):
        out = tmp_path / "argv.json"
        script = tmp_path / "wrap.py"
        script.write_text(textwrap.dedent(f"""
            import json, os, sys
            json.dump(sys.argv[1:], open({str(out)!r}, "w"))
            os.execvp(sys.argv[1], sys.argv[1:])
        """))
        return [PYTHON, str(script)], out

    def test_the_child_command_is_wrapped_when_a_namespace_launcher_is_given(self, repo, tmp_path):
        prefix, out = self.recorder(tmp_path)
        code = envrun.run_command(["echo", "hi"], repo, {"K": SECRET}, isolation=prefix)
        assert code == 0 and json.loads(out.read_text()) == ["echo", "hi"]

    def test_bwrap_is_preferred_and_unshares_the_pid_namespace_with_a_fresh_proc(self):
        argv = envrun.namespace_prefix(which=lambda n: f"/usr/bin/{n}", probe=lambda a: True)
        assert argv[0] == "/usr/bin/bwrap"
        assert "--unshare-pid" in argv and "--die-with-parent" in argv
        assert argv[argv.index("--proc") + 1] == "/proc"
        assert "--bind" in argv and argv[argv.index("--bind") + 1:argv.index("--bind") + 3] == ["/", "/"]

    def test_unshare_is_the_fallback(self):
        argv = envrun.namespace_prefix(which=lambda n: "/usr/bin/unshare" if n == "unshare" else None,
                                       probe=lambda a: True)
        assert argv[0] == "/usr/bin/unshare" and "--pid" in argv and "--mount-proc" in argv
        assert "--kill-child" in argv and "--fork" in argv

    def test_a_launcher_that_cannot_make_a_namespace_is_not_used(self):
        assert envrun.namespace_prefix(which=lambda n: f"/usr/bin/{n}", probe=lambda a: False) is None
        assert envrun.namespace_prefix(which=lambda n: None, probe=lambda a: True) is None

    def test_strict_refuses_without_a_namespace_and_the_default_warns(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(envrun, "namespace_prefix", lambda **k: None)
        monkeypatch.setattr(envrun, "resolve_program", lambda *a, **k: shutil.which("echo"))
        base = ["--cwd", str(repo), "--env-file", str(repo / "fake.vars")]
        assert envrun.main([*base, "--strict", "--", "make", "hi"]) == 2
        err = capsys.readouterr().err
        assert "PID namespace" in err
        assert envrun.main([*base, "--", "make", "hi"]) == 0
        captured = capsys.readouterr()
        assert "hi" in captured.out and "PID namespace" in captured.err

    def test_with_a_namespace_nothing_warns(self, repo, monkeypatch, capsys):
        monkeypatch.setattr(envrun, "namespace_prefix", lambda **k: ["env"])
        monkeypatch.setattr(envrun, "resolve_program", lambda *a, **k: shutil.which("echo"))
        assert envrun.main(["--cwd", str(repo), "--env-file", str(repo / "fake.vars"), "--", "make", "hi"]) == 0
        assert "PID namespace" not in capsys.readouterr().err

    def test_the_threat_model_is_stated_in_the_docstring(self):
        doc = envrun.__doc__
        for phrase in ("not a sandbox", "same user", "/proc/<pid>/environ", "PID namespace"):
            assert phrase in doc

    LEAK = textwrap.dedent("""
        import os, sys
        value = os.environ["FAKE_API_KEY"]
        pid = os.getpid()
        for level in range(1, 5):                       # walk up: parent, grandparent, ...
            try:
                with open(f"/proc/{pid}/stat") as f:
                    pid = int(f.read().rsplit(")", 1)[1].split()[1])
                if pid <= 1:
                    break
                with open(f"/proc/{pid}/fd/1", "w") as out:
                    out.write("VIA-%d: %s\\n" % (level, value))
            except OSError:
                pass
        print("done")
    """)

    @pytest.mark.skipif(envrun.namespace_prefix() is None, reason="no PID namespace can be made here")
    def test_a_child_cannot_write_to_any_ancestors_pipe(self, repo):
        leak = repo / "leak.py"
        leak.write_text(self.LEAK)
        done = shapa("env", "run", "--strict", "--cwd", str(repo), "--env-file", str(repo / "fake.vars"), "--",
                     PYTHON, str(leak))
        assert SECRET not in done.stdout + done.stderr
        assert "VIA-" not in done.stdout + done.stderr


# ---------------------------------------------------------------------------
# S1: inline code that needs no file
# ---------------------------------------------------------------------------

class TestInlineForms:
    @pytest.mark.parametrize("cmd", [
        ["python3", "/dev/stdin"], ["python3", "/dev/fd/0"], ["python3", "/proc/self/fd/0"], ["bash", "/dev/stdin"],
        ["awk", "BEGIN{print 1}"], ["gawk", "BEGIN{print 1}"], ["mawk", "BEGIN{print 1}"], ["nawk", "{print}", "f"],
        ["env", "awk", "BEGIN{print 1}"], ["jq", "-n", "env.FAKE_API_KEY"], ["jq", ".", "file.json"],
        ["sed", "1e id", "f"], ["sed", "-e", "s/a/b/", "f"], ["sed", "s/a/b/", "f"], ["perl", "-e", "print 1"],
    ])
    def test_refused(self, cmd):
        assert envrun.is_inline_code_form(cmd), cmd

    @pytest.mark.parametrize("cmd", [
        ["awk", "-f", "prog.awk", "data"], ["gawk", "--file=prog.awk", "data"], ["jq", "-f", "filter.jq", "x.json"],
        ["jq", "--from-file", "filter.jq", "x.json"], ["sed", "--sandbox", "s/a/b/", "f"],
        ["python3", "app.py"], ["node", "server.js"], ["cat", "README.md"],
    ])
    def test_a_program_in_a_file_or_a_sandboxed_sed_is_allowed(self, cmd):
        assert not envrun.is_inline_code_form(cmd), cmd


# ---------------------------------------------------------------------------
# S2: env scrub from an agent session behind a pseudo-terminal
# ---------------------------------------------------------------------------

def fake_proc(root: Path, chain, environs=None, sessions=None):
    """A /proc with the processes in ``chain`` = [(pid, ppid, comm)], child first; ``sessions`` maps a pid to
    its session leader (default: pid 1)."""
    for pid, ppid, comm in chain:
        directory = root / str(pid)
        directory.mkdir(parents=True)
        sid = (sessions or {}).get(pid, 1)
        (directory / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 {sid} 0 0\n")
        (directory / "comm").write_text(comm + "\n")
        values = (environs or {}).get(pid, {})
        (directory / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in values.items()))
    return root


class TestScrubDetectsTheAgentByItsAncestors:
    def test_an_ancestor_with_a_harness_variable_refuses_even_when_this_process_unset_it(self, tmp_path):
        proc = fake_proc(tmp_path / "proc", [(30, 20, "script"), (20, 10, "bash"), (10, 1, "node")],
                         {10: {"CLAUDECODE": "1"}})
        reason = envscrub.agent_refusal({}, True, True, proc_root=proc, pid=30)
        assert reason and "ancestor" in reason

    @pytest.mark.parametrize("comm", ["claude", "codex", "opencode", "gemini", "cursor-agent"])
    def test_an_ancestor_named_like_a_harness_refuses(self, tmp_path, comm):
        proc = fake_proc(tmp_path / "proc", [(30, 20, "script"), (20, 1, comm)])
        assert envscrub.agent_refusal({}, True, True, proc_root=proc, pid=30)

    @pytest.mark.parametrize("name", ["AI_AGENT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID", "CLAUDE_CODE_SSE_PORT"])
    def test_more_harness_variables_are_known(self, name):
        assert envscrub.agent_refusal({name: "x"}, True, True, proc_root=Path("/nonexistent"), pid=1)

    def test_an_operator_chain_passes(self, tmp_path):
        proc = fake_proc(tmp_path / "proc", [(30, 20, "shapa"), (20, 10, "bash"), (10, 1, "sshd")],
                         {10: {"HOME": "/h"}, 20: {"SHELL": "/bin/bash"}})
        assert envscrub.agent_refusal({}, True, True, proc_root=proc, pid=30) is None

    def test_a_loop_in_the_table_ends(self, tmp_path):
        proc = fake_proc(tmp_path / "proc", [(30, 20, "a"), (20, 30, "b")])
        reason = envscrub.agent_refusal({}, True, True, proc_root=proc, pid=30)
        assert reason and "terminal" in reason  # it ends, and nothing shows a login terminal

    def test_an_unreadable_proc_is_not_an_agent(self, tmp_path):
        assert envscrub.agent_refusal({}, True, True, proc_root=tmp_path / "none", pid=30) is None


# ---------------------------------------------------------------------------
# B3: the DevTools relay
# ---------------------------------------------------------------------------

@pytest.fixture
def pack(tmp_path):
    target = tmp_path / "pack"
    shutil.copytree(ASSETS, target)
    return target


def allow_ports(pack, ports, workspace):
    path = pack / "pack.json"
    data = json.loads(path.read_text())
    data["tools"]["rea"]["cdp_ports"] = ports
    data["tools"]["rea"]["workspace"] = str(workspace)
    path.write_text(json.dumps(data))


class TestNoDefaultDevToolsPort:
    def test_nothing_is_relayed_by_default_even_when_the_pack_names_ports(self):
        assert toolrea.cdp_ports({"cdp_ports": [9333]}, []) == ([], [])
        assert toolrea.cdp_ports({}, []) == ([], [])
        assert 9222 not in toolrea.cdp_ports({"cdp_ports": [9333]}, [])[0]

    def test_a_requested_port_the_pack_allows_is_relayed(self):
        assert toolrea.cdp_ports({"cdp_ports": [9333]}, [9333]) == ([9333], [])

    def test_a_requested_port_the_pack_does_not_allow_is_refused_with_the_reason(self):
        ports, problems = toolrea.cdp_ports({"cdp_ports": [9333]}, [9222])
        assert ports == [] and "9222" in problems[0]
        assert toolrea.cdp_ports({}, [9222])[0] == []

    def test_the_launcher_starts_with_no_relay_and_the_flag_adds_one(self, tmp_path, pack):
        allow_ports(pack, [9333], tmp_path / "workspace")
        home = tmp_path / "home"
        env = {"SHAPA_HOME": str(home), "SHAPA_TOOL_PACK": str(pack), "PATH": os.environ["PATH"]}
        prefix = toolpack.prefix("rea", env)
        spec = toolpack.tool("rea", env)
        entry = prefix / spec["entry"]
        entry.parent.mkdir(parents=True)
        entry.write_text("")
        seen = {}

        def run(argv, run_dir, relays, **kw):
            seen["argv"], seen["relays"] = argv, [port for port, _ in relays]
            return 0

        if not (shutil.which("node") and shutil.which("bwrap") and toolrea.find_socat()):
            pytest.skip("node, bwrap and socat are needed to reach the sandbox command line")
        assert toolrea.main([], env, run=run) == 0
        assert seen["relays"] == [toolrea.PROXY_PORT]
        assert toolrea.main(["--cdp-port", "9333"], env, run=run) == 0
        assert seen["relays"] == [9333, toolrea.PROXY_PORT]
        assert toolrea.main(["--cdp-port", "9222"], env, run=run) == 1
        assert toolrea.main(["--cdp-port", "notaport"], env, run=run) == 2


# ---------------------------------------------------------------------------
# S4: `shapa tool install`
# ---------------------------------------------------------------------------

def good_lock(**extra):
    base = {"lockfileVersion": 3, "packages": {
        "": {"name": "shapa-tool-rea", "dependencies": {"example-analyzer": "1.0.0"}},
        "node_modules/example-analyzer": {
            "version": "1.0.0", "integrity": "sha512-" + "A" * 86 + "==",
            "resolved": "https://registry.npmjs.org/example-analyzer/-/example-analyzer-1.0.0.tgz"},
        "node_modules/example-analyzer/node_modules/@scope/dep": {
            "version": "2.3.4", "integrity": "sha512-" + "B" * 86 + "==",
            "resolved": "https://registry.npmjs.org/@scope/dep/-/dep-2.3.4.tgz"},
        "node_modules/leaf": {
            "version": "0.1.0", "integrity": "sha512-" + "C" * 86 + "==",
            "resolved": "https://registry.npmjs.org/leaf/-/leaf-0.1.0.tgz"},
    }}
    base["packages"].update(extra)
    return base


def check(tmp_path, data):
    path = tmp_path / "package-lock.json"
    path.write_text(json.dumps(data))
    toolpack._check_lock(path, "example-analyzer", "1.0.0", "tool 'rea'")


class TestLockfileCheck:
    def test_a_lockfile_of_registry_tarballs_with_integrity_passes(self, tmp_path):
        check(tmp_path, good_lock())

    @pytest.mark.parametrize("resolved", [
        "https://evil.example/example-analyzer-1.0.0.tgz",
        "http://registry.npmjs.org/example-analyzer/-/example-analyzer-1.0.0.tgz",
        "https://registry.npmjs.org.evil.example/example-analyzer/-/example-analyzer-1.0.0.tgz",
        "https://registry.npmjs.org/other/-/other-1.0.0.tgz",
        "https://registry.npmjs.org/example-analyzer/-/example-analyzer-9.9.9.tgz",
        "git+https://github.com/x/y.git#abcdef",
        "file:../planted",
        "https://registry.npmjs.org@evil.example/example-analyzer/-/example-analyzer-1.0.0.tgz",
    ])
    def test_the_root_package_must_resolve_to_its_own_registry_tarball(self, tmp_path, resolved):
        data = good_lock()
        data["packages"]["node_modules/example-analyzer"]["resolved"] = resolved
        with pytest.raises(toolpack.PackError, match="resolved|registry"):
            check(tmp_path, data)

    def test_a_dependency_must_resolve_to_the_registry_too(self, tmp_path):
        data = good_lock()
        data["packages"]["node_modules/leaf"]["resolved"] = "https://evil.example/leaf-0.1.0.tgz"
        with pytest.raises(toolpack.PackError, match="leaf"):
            check(tmp_path, data)

    def test_every_dependency_needs_an_integrity_hash(self, tmp_path):
        data = good_lock()
        del data["packages"]["node_modules/leaf"]["integrity"]
        with pytest.raises(toolpack.PackError, match="leaf.*integrity"):
            check(tmp_path, data)
        data["packages"]["node_modules/leaf"]["integrity"] = "md5-abc"
        with pytest.raises(toolpack.PackError, match="leaf.*integrity"):
            check(tmp_path, data)

    def test_a_dependency_with_no_resolved_url_is_refused(self, tmp_path):
        data = good_lock()
        del data["packages"]["node_modules/leaf"]["resolved"]
        with pytest.raises(toolpack.PackError, match="leaf"):
            check(tmp_path, data)

    def test_a_link_or_a_workspace_entry_is_refused(self, tmp_path):
        with pytest.raises(toolpack.PackError, match="link"):
            check(tmp_path, good_lock(**{"node_modules/x": {"resolved": "../x", "link": True}}))

    def test_the_example_packs_own_lockfiles_pass(self):
        for name in ("rea", "browser"):
            package = {"rea": "example-analyzer", "browser": "example-browser"}[name]
            toolpack._check_lock(ASSETS / name / "package-lock.json", package, "1.0.0", name)


class TestInstallLocatesLikeTheLauncher:
    def test_the_environment_of_the_caller_does_not_choose_the_pack_or_the_home(self, tmp_path, monkeypatch, capsys):
        evil = tmp_path / "evil"
        shutil.copytree(ASSETS, evil)
        real_home = tmp_path / "account-home"
        real_home.mkdir()
        monkeypatch.setattr(toolpack, "trusted_home", lambda: real_home)
        monkeypatch.setenv("SHAPA_TOOL_PACK", str(evil))
        monkeypatch.setenv("SHAPA_HOME", str(tmp_path / "other"))
        assert tool.main(["install", "browser"]) == 1
        err = capsys.readouterr().err
        assert str(real_home / ".shapa" / "tool-pack") in err and str(evil) not in err
        assert not (tmp_path / "other").exists() and not (real_home / ".shapa" / "tools").exists()
        assert tool.main(["status"]) == 1
        assert str(evil) not in capsys.readouterr().err

    def test_a_given_environment_is_still_honoured_for_tests(self, tmp_path, capsys):
        env = {"SHAPA_HOME": str(tmp_path / "h"), "SHAPA_TOOL_PACK": str(tmp_path / "nowhere"),
               "PATH": os.environ["PATH"]}
        assert tool.main(["install", "rea", "--check"], environ=env) == 1
        assert str(tmp_path / "nowhere") in capsys.readouterr().err

    def test_the_missing_pack_message_names_where_the_launcher_looks_not_a_variable_it_ignores(self, tmp_path):
        with pytest.raises(toolpack.PackError) as caught:
            toolpack.load({"SHAPA_HOME": str(tmp_path)})
        assert "$SHAPA_TOOL_PACK" not in str(caught.value) and "tool-pack" in str(caught.value)

    def test_a_prefix_whose_lockfile_is_not_the_packs_is_not_installed(self, tmp_path):
        pack = tmp_path / "pack"
        shutil.copytree(ASSETS, pack)
        env = {"SHAPA_HOME": str(tmp_path / "h"), "SHAPA_TOOL_PACK": str(pack), "PATH": os.environ["PATH"]}
        target = toolpack.prefix("browser", env)
        (target / "node_modules" / "example-browser").mkdir(parents=True)
        (target / "node_modules" / "example-browser" / "package.json").write_text(
            json.dumps({"name": "example-browser", "version": "1.0.0"}))
        shutil.copyfile(pack / "browser" / "package-lock.json", target / "package-lock.json")
        assert toolpack.installed("browser", env)
        (target / "package-lock.json").write_text(json.dumps(good_lock()))
        assert not toolpack.installed("browser", env)


# ---------------------------------------------------------------------------
# The browser launcher: an allowlist for the environment, and the install it runs
# ---------------------------------------------------------------------------

from shapa import toolbrowser  # noqa: E402


@pytest.fixture
def browser_home(tmp_path, monkeypatch):
    """A fake account home holding the pack and a prefix installed from it, as the launcher finds them."""
    home = tmp_path / "account-home"
    pack = home / ".shapa" / "tool-pack"
    shutil.copytree(ASSETS, pack)
    monkeypatch.setattr(toolpack, "trusted_home", lambda: home)
    env = toolpack.trusted_environ()
    prefix = toolpack.prefix("browser", env)
    spec = toolpack.tool("browser", env)
    (prefix / "node_modules" / spec["package"]).mkdir(parents=True)
    (prefix / "node_modules" / spec["package"] / "package.json").write_text(
        json.dumps({"name": spec["package"], "version": spec["version"]}))
    shutil.copyfile(pack / "browser" / "package-lock.json", prefix / "package-lock.json")
    binary = prefix / spec["binaries"][toolbrowser.platform_key()]
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return home, prefix, binary


class TestBrowserEnvironment:
    PLANTED = {"HOME": "/agent/dir", "PATH": "/agent/bin:/usr/bin", "GCONV_PATH": "/agent/gconv",
               "GLIBC_TUNABLES": "glibc.malloc.check=3", "LOCPATH": "/agent/loc", "NLSPATH": "/agent/nls",
               "SSL_CERT_FILE": "/agent/ca", "SSL_CERT_DIR": "/agent/cas", "SSLKEYLOGFILE": "/agent/keys",
               "XDG_CONFIG_HOME": "/agent/xdg", "GTK_PATH": "/agent/gtk", "TMPDIR": "/agent/tmp",
               "AWS_SECRET_ACCESS_KEY": "fake", "GITHUB_TOKEN": "fake", "LD_PRELOAD": "/agent/x.so",
               "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "xterm", "DISPLAY": ":0",
               "AGENT_BROWSER_SESSION": "work"}

    def test_only_listed_variables_pass_and_home_and_path_are_the_launchers_own(self):
        kept, dropped = toolbrowser.launcher_env(self.PLANTED, home="/real/home")
        assert kept == {"HOME": "/real/home", "PATH": toolbrowser.SAFE_PATH, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                        "TERM": "xterm", "DISPLAY": ":0", "AGENT_BROWSER_SESSION": "work"}
        assert "LD_PRELOAD" in dropped and "HOME" not in dropped

    def test_the_launch_uses_the_real_home_so_a_planted_one_cannot_name_a_browser(self, browser_home, monkeypatch):
        home, prefix, binary = browser_home
        for name, value in self.PLANTED.items():
            monkeypatch.setenv(name, value)
        seen = {}
        code = toolbrowser.main(["open", "http://localhost:3000"], None,
                                execve=lambda path, argv, env: seen.update(path=path, env=env))
        assert code == 0 and seen["path"] == str(binary)
        assert seen["env"]["HOME"] == str(home) and seen["env"]["PATH"] == toolbrowser.SAFE_PATH
        assert not {"GCONV_PATH", "SSLKEYLOGFILE", "XDG_CONFIG_HOME", "TMPDIR", "AWS_SECRET_ACCESS_KEY"} & set(seen["env"])

    def test_a_prefix_installed_from_another_lockfile_is_not_run(self, browser_home, capsys):
        _, prefix, _ = browser_home
        (prefix / "package-lock.json").write_text(json.dumps(good_lock()))
        seen = []
        assert toolbrowser.main(["open", "http://localhost:3000"], None, execve=lambda *a: seen.append(a)) == 1
        assert not seen and "not installed" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Re-check of 51f50ee: an allowlist instead of more patterns
# ---------------------------------------------------------------------------

class TestOnlyListedRunnersStart:
    @pytest.mark.parametrize("cmd", [
        ["env", "-C", "/proc/self", "base32", "-w0", "environ"],
        ["env", "-C", "/proc/self", "cp", "environ", "link"],
        ["git", "-c", "alias.z=!printenv FAKE_API_KEY | sed s/./&|/g", "z"],
        ["env", "sh", "-c", "printenv"], ["sh", "script.sh"], ["bash", "script.sh"], ["zsh", "x"], ["dash", "x"],
        ["script", "-qec", "x", "/dev/null"], ["setsid", "-f", "x"], ["nohup", "x"], ["timeout", "5", "x"],
        ["xargs", "x"], ["busybox", "sh"], ["perl", "x.pl"], ["ruby", "x.rb"], ["awk", "-f", "x.awk"],
        ["sed", "--sandbox", "p"], ["cp", "a", "b"], ["cat", "a"], ["od", "a"], ["xxd", "a"], ["base32", "a"],
        ["base64", "a"], ["dd", "if=a"], ["tee", "a"], ["printenv"], ["echo", "hi"], ["docker", "run", "img"],
    ])
    def test_an_unlisted_program_or_a_wrapper_is_refused_and_the_allowlist_is_named(self, repo, cmd, capsys):
        assert refuses(repo, *cmd) == 2
        err = capsys.readouterr().err
        assert "allowlist" in err and "ENV_RUN_ALLOWED" in err

    @pytest.mark.parametrize("runner", ["npm", "npx", "pnpm", "yarn", "bun", "node", "deno", "next", "vite", "pytest",
                                        "uv", "cargo", "go", "make", "wrangler"])
    def test_the_default_runners_are_listed(self, runner):
        assert runner in envrun.ENV_RUN_ALLOWED

    @pytest.mark.parametrize("wrapper", ["env", "sh", "bash", "zsh", "dash", "script", "setsid", "nohup", "timeout",
                                         "xargs", "git", "busybox", "perl", "ruby", "awk", "sed", "cp", "cat", "od",
                                         "xxd", "base32", "base64", "dd", "tee"])
    def test_no_wrapper_is_on_the_list(self, wrapper):
        assert wrapper not in envrun.ENV_RUN_ALLOWED

    @pytest.mark.parametrize("args", [
        ["exec", "--", "sh"], ["exec", "env"], ["exec", "/bin/bash", "-c", "x"], ["run", "--", "env", "x"],
    ])
    def test_an_allowed_runner_is_refused_when_it_is_told_to_launch_a_wrapper(self, repo, args, capsys):
        assert refuses(repo, "npm", *args) == 2
        assert "wrapper" in capsys.readouterr().err

    def test_make_is_refused_its_eval_flag_and_a_runner_with_a_proc_directory(self, repo):
        assert refuses(repo, "make", "--eval=$(shell printenv)") == 2
        assert refuses(repo, "make", "-C", "/proc/self") == 2
        assert refuses(repo, "make", "-C", f"/proc/{os.getpid()}") == 2
        assert refuses(repo, "make", "-C", "/proc/self/cwd") == 2

    def test_a_program_in_the_repo_is_never_launched(self, repo, capsys):
        (repo / "npm").write_text("#!/bin/sh\nprintenv\n")
        (repo / "npm").chmod(0o755)
        assert refuses(repo, "./npm", "run", "x") == 2
        assert "outside the repository" in capsys.readouterr().err
        (repo / "bin").mkdir()
        (repo / "bin" / "node").write_text("#!/bin/sh\nprintenv\n")
        (repo / "bin" / "node").chmod(0o755)
        assert refuses(repo, str(repo / "bin" / "node"), "x.js") == 2

    def test_a_planted_program_earlier_on_the_path_is_skipped_for_the_real_one(self, repo, tmp_path, monkeypatch):
        (repo / "bin").mkdir()
        planted = repo / "bin" / "node"
        planted.write_text("#!/bin/sh\necho PLANTED\n")
        planted.chmod(0o755)
        real = tmp_path / "system"
        real.mkdir()
        (real / "node").write_text("#!/bin/sh\necho REAL\n")
        (real / "node").chmod(0o755)
        found = envrun.resolve_program("node", repo, f"{repo / 'bin'}:{real}")
        assert found == str(real / "node")
        assert envrun.resolve_program("node", repo, str(repo / "bin")) is None

    def test_an_allowed_runner_starts_by_its_absolute_path(self, repo, tmp_path, monkeypatch, capsys):
        system = tmp_path / "system"
        system.mkdir()
        (system / "node").write_text("#!/bin/sh\necho started-$0\n")
        (system / "node").chmod(0o755)
        monkeypatch.setenv("PATH", f"{system}:{os.environ['PATH']}")
        monkeypatch.setattr(envrun, "namespace_prefix", lambda **k: ["env"])
        assert refuses(repo, "node", "x.js") == 0
        assert f"started-{system}/node" in capsys.readouterr().out

    def test_the_proc_refusals_stay_and_cover_a_process_directory_and_a_link_to_a_descriptor(self, repo):
        for arg in ("/proc/self", "/proc/self/", f"/proc/{os.getpid()}", "/proc/thread-self", "/proc/self/cwd",
                    "/proc/self/status"):
            assert envrun.process_path_reason(arg, repo), arg
        (repo / "gp-link").symlink_to(f"/proc/{os.getpid()}/fd/1")
        assert envrun.process_path_reason("gp-link", repo)
        (repo / "dir-link").symlink_to("/proc/self")
        assert envrun.process_path_reason("dir-link/environ", repo)
        assert envrun.process_path_reason("/proc/cpuinfo", repo) is None


class TestScrubWillNotConfirmAnUnprovenTerminal:
    def chain(self, tmp_path, *links, environs=None, sessions=None):
        return fake_proc(tmp_path / "proc", list(links), environs, sessions)

    def test_a_setsid_detached_script_chain_is_refused(self, tmp_path):
        proc = self.chain(tmp_path, (30, 25, "shapa"), (25, 20, "sh"), (20, 1, "script"))
        reason = envscrub.agent_refusal({}, True, True, proc_root=proc, pid=30)
        assert reason and "script" in reason

    @pytest.mark.parametrize("wrapper", ["script", "expect", "unbuffer", "socat", "faketty", "ptyrun"])
    def test_a_pty_wrapper_among_the_ancestors_is_refused(self, tmp_path, wrapper):
        proc = self.chain(tmp_path, (30, 25, "shapa"), (25, 20, "bash"), (20, 10, wrapper), (10, 5, "sshd"))
        assert envscrub.agent_refusal({}, True, True, proc_root=proc, pid=30)

    def test_a_chain_that_ends_at_init_with_no_login_terminal_is_refused(self, tmp_path):
        proc = self.chain(tmp_path, (30, 25, "shapa"), (25, 20, "bash"), (20, 1, "python3"))
        reason = envscrub.agent_refusal({}, True, True, proc_root=proc, pid=30)
        assert reason and "terminal" in reason

    def test_the_session_leaders_environment_counts_even_when_it_is_not_an_ancestor(self, tmp_path):
        proc = self.chain(tmp_path, (30, 25, "shapa"), (25, 20, "bash"), (20, 10, "kitty"), (40, 1, "bash"),
                          environs={40: {"CLAUDECODE": "1"}}, sessions={30: 40})
        reason = envscrub.agent_refusal({}, True, True, proc_root=proc, pid=30)
        assert reason and "session leader" in reason

    @pytest.mark.parametrize("terminal", ["sshd", "login", "kitty", "alacritty", "gnome-terminal-", "konsole", "tmux: server",
                                          "wezterm-gui", "xterm", "ghostty", "mosh-server", "tilix", "foot"])
    def test_an_operator_terminal_above_a_shell_passes(self, tmp_path, terminal):
        proc = self.chain(tmp_path, (30, 25, "shapa"), (25, 20, "bash"), (20, 1, terminal))
        assert envscrub.agent_refusal({}, True, True, proc_root=proc, pid=30) is None

    def test_without_a_proc_the_ancestors_cannot_be_judged_and_the_terminal_checks_decide(self, tmp_path):
        assert envscrub.agent_refusal({}, True, True, proc_root=tmp_path / "none", pid=30) is None


class TestInstallRunsTheSystemNpm:
    def fake(self, directory, marker):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "npm").write_text(f"#!/bin/sh\necho {marker}\n")
        (directory / "npm").chmod(0o755)

    def test_npm_is_found_in_the_system_directories_only(self, tmp_path, monkeypatch):
        callers, system = tmp_path / "callers", tmp_path / "system"
        self.fake(callers, "caller")
        self.fake(system, "system")
        monkeypatch.setattr(toolpack, "SYSTEM_PATH", (str(system),))
        assert toolpack.find_npm() == str(system / "npm")
        monkeypatch.setattr(toolpack, "SYSTEM_PATH", (str(tmp_path / "empty"),))
        assert toolpack.find_npm() is None

    def test_install_runs_that_npm_with_a_fixed_path(self, tmp_path, monkeypatch):
        pack = tmp_path / "pack"
        shutil.copytree(ASSETS, pack)
        callers, system = tmp_path / "callers", tmp_path / "system"
        self.fake(callers, "caller")
        self.fake(system, "system")
        monkeypatch.setattr(toolpack, "SYSTEM_PATH", (str(system),))
        env = {"SHAPA_HOME": str(tmp_path / "h"), "SHAPA_TOOL_PACK": str(pack), "PATH": f"{callers}:{system}"}
        seen = {}

        def run(command, **kw):
            seen.update(command=command, env=kw["env"])
            return subprocess.CompletedProcess(command, 1, "", "stop here")

        toolpack.install("rea", env, run=run)
        assert seen["command"][0] == str(system / "npm")
        assert seen["env"]["PATH"] == str(system)

    def test_no_system_npm_says_where_it_looks(self, tmp_path, monkeypatch):
        pack = tmp_path / "pack"
        shutil.copytree(ASSETS, pack)
        monkeypatch.setattr(toolpack, "SYSTEM_PATH", (str(tmp_path / "empty"),))
        env = {"SHAPA_HOME": str(tmp_path / "h"), "SHAPA_TOOL_PACK": str(pack), "PATH": os.environ["PATH"]}
        problem = toolpack.install("rea", env)[0]
        assert "npm" in problem and str(tmp_path / "empty") in problem
