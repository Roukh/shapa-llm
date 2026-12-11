"""`shapa tool install` and `shapa tool rea`: the pack loader, the pinned install, the bubblewrap command line,
the relays and the public-only proxy. Synthetic packs and fake binaries in temp dirs; the one live sandbox test
skips where bubblewrap cannot create a namespace."""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from shapa import tool as tool_cli
from shapa import toolpack, toolproxy, toolrea

ASSETS = Path(toolpack.__file__).resolve().parent / "assets" / "tool-pack.example"


# ---------------------------------------------------------------------------
# Pack and install
# ---------------------------------------------------------------------------

@pytest.fixture
def pack(tmp_path):
    """A copy of the synthetic example pack, writable."""
    target = tmp_path / "pack"
    shutil.copytree(ASSETS, target)
    return target


@pytest.fixture
def env(tmp_path, pack):
    return {**os.environ, "SHAPA_HOME": str(tmp_path / "home"), "SHAPA_TOOL_PACK": str(pack),
            "PATH": os.environ["PATH"]}


def edit_pack(pack, fn):
    path = pack / "pack.json"
    data = json.loads(path.read_text())
    fn(data)
    path.write_text(json.dumps(data))


def make_fake_npm(directory: Path, fail=False) -> Path:
    """An `npm` that records its arguments and creates the package a `ci` would have installed."""
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "npm"
    script.write_text(f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
open(os.path.join(os.path.dirname(__file__), "calls.jsonl"), "a").write(json.dumps(args) + "\\n")
if {fail!r}:
    sys.stderr.write("npm ERR! fake failure\\n"); sys.exit(1)
prefix = args[args.index("--prefix") + 1]
deps = json.load(open(os.path.join(prefix, "package.json")))["dependencies"]
lock = json.load(open(os.path.join(prefix, "package-lock.json")))
for name, version in deps.items():
    entry = lock["packages"]["node_modules/" + name]
    assert entry["version"] == version
    target = os.path.join(prefix, "node_modules", name)
    os.makedirs(target, exist_ok=True)
    json.dump({{"name": name, "version": version}}, open(os.path.join(target, "package.json"), "w"))
""")
    script.chmod(0o755)
    return script


def calls(npm: Path):
    log = npm.parent / "calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


class TestPack:
    def test_the_example_pack_loads(self, env):
        tools = toolpack.load(env)
        assert set(tools) == {"rea", "browser"}
        assert tools["rea"]["package"] == "example-analyzer" and tools["rea"]["version"] == "1.0.0"

    def test_a_missing_pack_names_where_to_look(self, tmp_path):
        with pytest.raises(toolpack.PackError, match="tool-pack"):
            toolpack.load({"SHAPA_HOME": str(tmp_path)})

    @pytest.mark.parametrize("version", ["^1.0.0", "~1.0.0", "latest", "1.x", ">=1.0.0", "1.0", "1.0.0 || 2.0.0", ""])
    def test_a_range_or_tag_is_not_a_pin(self, env, pack, version):
        edit_pack(pack, lambda d: d["tools"]["rea"].update(version=version))
        with pytest.raises(toolpack.PackError, match="exact version"):
            toolpack.load(env)

    @pytest.mark.parametrize("package", ["../evil", "a b", "Example", "git+https://example.test/x.git",
                                         "https://example.test/x.tgz", "-g", "file:../x", ""])
    def test_a_package_that_is_not_a_registry_name_is_refused(self, env, pack, package):
        edit_pack(pack, lambda d: d["tools"]["rea"].update(package=package))
        with pytest.raises(toolpack.PackError, match="package"):
            toolpack.load(env)

    @pytest.mark.parametrize("lock", ["/etc/passwd", "../outside.json", "a/../../b.json", "", None])
    def test_a_lockfile_outside_the_pack_is_refused(self, env, pack, lock):
        edit_pack(pack, lambda d: d["tools"]["rea"].update(lockfile=lock))
        with pytest.raises(toolpack.PackError):
            toolpack.load(env)

    def test_a_symlinked_lockfile_is_refused(self, env, pack, tmp_path):
        real = tmp_path / "elsewhere.json"
        shutil.copy(pack / "rea" / "package-lock.json", real)
        (pack / "rea" / "package-lock.json").unlink()
        (pack / "rea" / "package-lock.json").symlink_to(real)
        with pytest.raises(toolpack.PackError, match="symlink"):
            toolpack.load(env)

    def test_a_lockfile_that_resolves_another_version_is_refused(self, env, pack):
        lock = json.loads((pack / "rea" / "package-lock.json").read_text())
        lock["packages"]["node_modules/example-analyzer"]["version"] = "1.0.1"
        (pack / "rea" / "package-lock.json").write_text(json.dumps(lock))
        with pytest.raises(toolpack.PackError, match="exactly 1.0.0"):
            toolpack.load(env)

    def test_a_lockfile_without_an_integrity_hash_is_refused(self, env, pack):
        lock = json.loads((pack / "rea" / "package-lock.json").read_text())
        del lock["packages"]["node_modules/example-analyzer"]["integrity"]
        (pack / "rea" / "package-lock.json").write_text(json.dumps(lock))
        with pytest.raises(toolpack.PackError, match="integrity"):
            toolpack.load(env)

    def test_entry_and_binaries_cannot_climb_out_of_the_prefix(self, env, pack):
        edit_pack(pack, lambda d: d["tools"]["rea"].update(entry="../../bin/sh"))
        with pytest.raises(toolpack.PackError):
            toolpack.load(env)
        edit_pack(pack, lambda d: (d["tools"]["rea"].update(entry="node_modules/x.mjs"),
                                   d["tools"]["browser"]["binaries"].update({"linux-x64": "/usr/bin/id"})))
        with pytest.raises(toolpack.PackError):
            toolpack.load(env)

    def test_garbage_is_a_pack_error_not_a_crash(self, env, pack):
        (pack / "pack.json").write_text("{not json")
        with pytest.raises(toolpack.PackError):
            toolpack.load(env)
        (pack / "pack.json").write_text(json.dumps({"format": 2, "tools": {}}))
        with pytest.raises(toolpack.PackError):
            toolpack.load(env)


@pytest.fixture(autouse=True)
def fake_npm_dir_is_a_system_dir(tmp_path, monkeypatch):
    """npm is found in the system directories only: the fake one lives in one of them."""
    monkeypatch.setattr(toolpack, "SYSTEM_PATH", (str(tmp_path / "bin"), *toolpack.SYSTEM_PATH))


class TestInstall:
    def test_install_runs_npm_ci_with_scripts_off_under_its_own_prefix(self, env, tmp_path):
        npm = make_fake_npm(tmp_path / "bin")
        env["PATH"] = f"{npm.parent}:{env['PATH']}"
        assert toolpack.install("rea", env) == []
        prefix = toolpack.prefix("rea", env)
        [call] = calls(npm)
        assert call[0] == "ci" and "--ignore-scripts" in call and call[call.index("--prefix") + 1] == str(prefix)
        assert "-g" not in call and "--global" not in call and "install" not in call
        assert json.loads((prefix / "package.json").read_text())["dependencies"] == {"example-analyzer": "1.0.0"}
        assert (prefix / "package-lock.json").read_bytes() == (ASSETS / "rea" / "package-lock.json").read_bytes()
        assert toolpack.installed("rea", env)

    def test_installing_twice_does_not_run_npm_again(self, env, tmp_path):
        npm = make_fake_npm(tmp_path / "bin")
        env["PATH"] = f"{npm.parent}:{env['PATH']}"
        toolpack.install("rea", env)
        assert toolpack.install("rea", env) == []
        assert len(calls(npm)) == 1

    def test_check_reports_and_changes_nothing(self, env, tmp_path):
        npm = make_fake_npm(tmp_path / "bin")
        env["PATH"] = f"{npm.parent}:{env['PATH']}"
        problems = toolpack.install("rea", env, check=True)
        assert problems and "not installed" in problems[0]
        assert not toolpack.prefix("rea", env).exists() and calls(npm) == []

    def test_a_failing_npm_is_reported(self, env, tmp_path):
        npm = make_fake_npm(tmp_path / "bin", fail=True)
        env["PATH"] = f"{npm.parent}:{env['PATH']}"
        problems = toolpack.install("rea", env)
        assert problems and "fake failure" in problems[0]
        assert not toolpack.installed("rea", env)

    def test_no_npm_is_reported_not_raised(self, env, tmp_path, monkeypatch):
        monkeypatch.setattr(toolpack, "SYSTEM_PATH", (str(tmp_path / "empty"),))
        env["PATH"] = str(tmp_path / "empty")
        assert "npm was not found" in toolpack.install("rea", env)[0]

    def test_a_symlinked_prefix_is_not_installed_through(self, env, tmp_path):
        npm = make_fake_npm(tmp_path / "bin")
        env["PATH"] = f"{npm.parent}:{env['PATH']}"
        target = toolpack.prefix("rea", env)
        target.parent.mkdir(parents=True)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        target.symlink_to(elsewhere)
        assert "symlink" in toolpack.install("rea", env)[0]
        assert list(elsewhere.iterdir()) == []

    def test_cli_install_status_and_usage(self, env, tmp_path, capsys):
        npm = make_fake_npm(tmp_path / "bin")
        env["PATH"] = f"{npm.parent}:{env['PATH']}"

        def run(*args):
            # In process with the environment given: the command line itself ignores SHAPA_HOME and
            # SHAPA_TOOL_PACK, like the launchers (tests/test_f41_audit.py checks that).
            code = tool_cli.main(list(args), environ=env)
            captured = capsys.readouterr()
            return subprocess.CompletedProcess(args, code, captured.out, captured.err)

        assert run("status").stdout.count("not installed") == 2
        assert run("install", "rea").returncode == 0
        assert "rea: example-analyzer 1.0.0: installed" in run("status").stdout
        assert run("install", "bogus").returncode == 2
        assert run("install", "rea", "--force").returncode == 2
        assert run("bogus").returncode == 2


# ---------------------------------------------------------------------------
# The sandbox command line
# ---------------------------------------------------------------------------

@pytest.fixture
def box(tmp_path):
    workspace = tmp_path / "ws"
    targets, reports = workspace / "targets", workspace / "reports"
    targets.mkdir(parents=True)
    reports.mkdir()
    prefix = tmp_path / "prefix"
    (prefix / "node_modules" / "x").mkdir(parents=True)
    (prefix / "node_modules" / "x" / "run.mjs").write_text("")
    home = tmp_path / "home"
    home.mkdir()
    node = tmp_path / "nodedir" / "bin" / "node"
    node.parent.mkdir(parents=True)
    node.write_text("")
    return {"targets": targets.resolve(), "reports": reports.resolve(), "prefix": prefix.resolve(),
            "home": home.resolve(), "node": node.resolve(), "run_dir": tmp_path / "run"}


def argv_for(box, environ=None, ports=(), **kw):
    return toolrea.sandbox_argv(box["targets"], box["reports"], box["prefix"], box["home"], box["node"],
                                environ or {}, "node_modules/x/run.mjs", ("mcp",), ports, box["run_dir"], **kw)


def pairs(argv, flag):
    return [(argv[i + 1], argv[i + 2]) for i, a in enumerate(argv) if a == flag]


class TestSandboxArgv:
    def test_every_namespace_including_the_network_is_private(self, box):
        argv = argv_for(box)
        for flag in ("--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net", "--die-with-parent",
                     "--new-session"):
            assert flag in argv

    def test_targets_are_read_only_and_reports_writable_and_nothing_else_from_home(self, box):
        argv = argv_for(box)
        assert (str(box["targets"]),) * 2 in pairs(argv, "--ro-bind")
        assert (str(box["reports"]),) * 2 in pairs(argv, "--bind")
        bound = [p[1] for p in pairs(argv, "--ro-bind") + pairs(argv, "--bind")]
        assert str(Path.home()) not in bound
        assert argv[argv.index("--chdir") + 1] == str(box["reports"])

    def test_the_command_is_node_on_the_entry_with_the_pinned_args(self, box):
        argv = argv_for(box)
        assert argv[argv.index("--") + 1:] == [str(box["node"]), str(box["prefix"] / "node_modules/x/run.mjs"), "mcp"]

    def test_the_environment_is_cleared_to_a_short_list(self, box):
        environ = {"SECRET_TOKEN": "x", "AWS_SECRET_ACCESS_KEY": "y", "REA_MODE": "fast", "HTTP_PROXY": "http://evil",
                   "LANG": "en_US.UTF-8", "TERM": "xterm"}
        argv = argv_for(box, environ)
        assert "--clearenv" in argv
        env = dict(pairs(argv, "--setenv"))
        assert set(env) == {"PATH", "HOME", "LANG", "TERM", "REA_MODE", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy",
                            "https_proxy", "NO_PROXY", "no_proxy", "NODE_USE_ENV_PROXY"}
        assert env["HTTP_PROXY"] == toolrea.PROXY_URL  # the caller's own proxy never wins

    def test_secret_files_in_the_workspace_are_masked_and_git_dirs_read_only(self, box):
        (box["targets"] / ".env").write_text("A=1\n")
        (box["reports"] / "sub").mkdir()
        (box["reports"] / "sub" / ".env.local").write_text("A=1\n")
        (box["targets"] / ".env.example").write_text("A=\n")
        (box["targets"] / "node_modules").mkdir()
        (box["targets"] / "node_modules" / ".env").write_text("A=1\n")
        (box["targets"] / "repo" / ".git").mkdir(parents=True)
        argv = argv_for(box)
        masked = [dest for src, dest in pairs(argv, "--ro-bind") if src == "/dev/null"]
        assert sorted(masked) == sorted([str(box["targets"] / ".env"), str(box["reports"] / "sub" / ".env.local")])
        assert (str(box["targets"] / "repo" / ".git"),) * 2 in pairs(argv, "--ro-bind")
        assert argv.index("/dev/null") > argv.index(str(box["reports"]))  # after both folder binds

    def test_a_secret_link_is_masked_at_its_target_inside_the_workspace(self, box, tmp_path):
        (box["targets"] / "real.txt").write_text("A=1\n")
        (box["targets"] / ".env").symlink_to(box["targets"] / "real.txt")
        outside = tmp_path / "outside.txt"
        outside.write_text("x")
        (box["reports"] / ".env.local").symlink_to(outside)
        secrets, _ = toolrea.masks((box["targets"], box["reports"]))
        assert secrets == [box["targets"] / "real.txt"]

    def test_ports_bind_the_socket_dir_and_run_the_inner_stage(self, box):
        argv = argv_for(box, ports=[9222, 3128])
        assert (str(box["run_dir"]),) * 2 in pairs(argv, "--ro-bind")
        assert (str(toolrea.MODULE),) * 2 in pairs(argv, "--ro-bind")
        command = argv[argv.index("--") + 1:]
        assert command[:6] == [toolrea.INNER_PYTHON, "-I", str(toolrea.MODULE), "--inner", str(box["run_dir"]), "9222"]
        assert command[command.index("--") + 1] == str(box["node"])

    def test_tmp_is_mounted_before_any_bind_so_it_hides_none(self, box):
        argv = argv_for(box)
        assert argv.index("--tmpfs") < argv.index(str(box["targets"]))

    def test_system_dirs_are_read_only_and_symlinks_recreated(self, box, tmp_path):
        real, link = tmp_path / "usr", tmp_path / "bin"
        real.mkdir()
        link.symlink_to("usr/bin")
        argv = argv_for(box, system=(str(real), str(link), str(tmp_path / "missing")))
        assert (str(real),) * 2 in pairs(argv, "--ro-bind")
        assert ("usr/bin", str(link)) in pairs(argv, "--symlink")
        assert str(tmp_path / "missing") not in argv

    def test_nodes_install_dir_is_bound_when_outside_the_system_dirs_but_never_a_tree_holding_home(self, box):
        assert (str(box["node"].parent.parent),) * 2 in pairs(argv_for(box), "--ro-bind")
        assert toolrea.node_install_dir(Path("/usr/bin/node")) is None
        holds_home = Path.home().resolve().parent / "bin" / "node"  # <parent of home>/bin/node: the tree holds home
        assert toolrea.node_install_dir(holds_home) == holds_home
        assert toolrea.node_install_dir(Path.home() / ".local" / "bin" / "node") == Path.home() / ".local"


class TestPorts:
    def test_a_port_is_relayed_only_when_the_pack_allows_it_and_it_is_asked_for(self):
        assert toolrea.cdp_ports({}) == ([], [])
        assert toolrea.cdp_ports({"cdp_ports": [9333, 9222, 9444]}) == ([], [])
        assert toolrea.cdp_ports({"cdp_ports": [9333, 9222, 9444]}, [9444, 9333]) == ([9444, 9333], [])


class TestLauncher:
    def test_a_missing_prerequisite_fails_before_anything_starts(self, env, tmp_path, capsys):
        started = []
        assert toolrea.main([], env, run=lambda *a, **k: started.append(a)) == 1  # pack ok, not installed
        assert "not installed" in capsys.readouterr().err and not started
        no_pack = {**env, "SHAPA_TOOL_PACK": str(tmp_path / "nope")}
        assert toolrea.main([], no_pack, run=lambda *a, **k: started.append(a)) == 1 and not started

    def test_relays_run_exactly_as_long_as_the_sandbox(self, monkeypatch, tmp_path):
        events = []

        class Proc:
            def __init__(self, cmd, **kw):
                self.cmd, self.code = cmd, None
                events.append(("start", cmd[0]))

            def poll(self):
                return self.code

            def terminate(self):
                events.append(("terminate", self.cmd[0]))
                self.code = 0

            def wait(self, timeout=None):
                return 0

        def popen(cmd, **kw):
            proc = Proc(cmd, **kw)
            if cmd[0] == "bwrap":
                proc.wait = lambda timeout=None: (events.append(("sandbox-ran", None)), 7)[1]
            return proc

        monkeypatch.setattr(toolrea.subprocess, "Popen", popen)
        monkeypatch.setattr(toolrea, "start_relay",
                            lambda port, command, ready, where: popen(command))
        run_dir = tmp_path
        code = toolrea.run_sandbox(["bwrap", "x"], run_dir, [(9222, ["socat-out"]), (3128, ["proxy"])])
        assert code == 7
        kinds = [e[0] for e in events]
        assert kinds.index("sandbox-ran") > kinds.index("start")
        assert [e for e in events if e[0] == "terminate"] == [("terminate", "socat-out"), ("terminate", "proxy")]

    def test_a_relay_that_does_not_start_keeps_the_sandbox_from_starting(self, monkeypatch, tmp_path):
        started = []
        monkeypatch.setattr(toolrea, "start_relay", lambda *a: None)
        monkeypatch.setattr(toolrea.subprocess, "Popen", lambda *a, **k: started.append(a))
        assert toolrea.run_sandbox(["bwrap"], tmp_path, [(9222, ["x"])]) == 1
        assert not started

    def test_the_inner_stage_starts_each_relay_then_execs_node(self, monkeypatch, tmp_path):
        order = []
        monkeypatch.setattr(toolrea, "find_socat", lambda: "/usr/bin/socat")
        monkeypatch.setattr(toolrea, "start_relay", lambda port, cmd, ready, where: order.append(("relay", port, cmd)) or True)
        toolrea.inner([str(tmp_path), "9222", "3128", "--", "/n/node", "e.mjs", "mcp"],
                      execv=lambda path, argv: order.append(("exec", path, argv)))
        assert [o[:2] for o in order] == [("relay", 9222), ("relay", 3128), ("exec", "/n/node")]
        assert order[0][2][:2] == ["/usr/bin/socat", "TCP-LISTEN:9222,bind=127.0.0.1,fork,reuseaddr"]

    def test_the_inner_stage_never_starts_node_without_its_relays(self, monkeypatch, tmp_path):
        monkeypatch.setattr(toolrea, "find_socat", lambda: "/usr/bin/socat")
        monkeypatch.setattr(toolrea, "start_relay", lambda *a: None)
        ran = []
        assert toolrea.inner([str(tmp_path), "9222", "--", "/n/node"], execv=lambda *a: ran.append(a)) == 1
        assert not ran
        assert toolrea.inner(["nonsense"], execv=lambda *a: ran.append(a)) == 1

    def test_listening_reads_loopback_listeners_from_proc(self, tmp_path):
        table = tmp_path / "tcp"
        table.write_text("  sl  local_address rem_address   st\n"
                         f"   0: {toolrea.LOOPBACK_HEX}:2406 00000000:0000 0A\n"
                         f"   1: {toolrea.LOOPBACK_HEX}:0050 00000000:0000 01\n")
        assert toolrea.listening(0x2406, str(table)) and not toolrea.listening(0x50, str(table))
        assert not toolrea.listening(1, str(tmp_path / "missing"))

    def test_each_launch_gets_its_own_private_run_dir(self, env):
        first, second = toolrea.new_run_dir(env), toolrea.new_run_dir(env)
        assert first != second and stat.S_IMODE(first.stat().st_mode) == 0o700

    def test_relay_command_lines(self, tmp_path):
        out = toolrea.outside_relay("/usr/bin/socat", tmp_path, 9222)
        assert out[1].startswith("UNIX-LISTEN:") and out[2] == "TCP:127.0.0.1:9222"
        proxy = toolrea.proxy_command(tmp_path)
        assert proxy[1] == "-I" and proxy[2].endswith("toolproxy.py")


def bwrap_works():
    if not shutil.which("bwrap"):
        return False
    probe = subprocess.run(["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink",
                            "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin", "--unshare-net", "true"],
                           capture_output=True)
    return probe.returncode == 0


@pytest.mark.skipif(not bwrap_works() or not shutil.which("node") or not shutil.which("socat"),
                    reason="bubblewrap cannot create a namespace here, or node or socat is missing")
def test_a_live_sandbox_sees_only_the_workspace(box, tmp_path):
    (box["targets"] / "sample.txt").write_text("target")
    (box["targets"] / ".env").write_text("A=hidden-value\n")
    entry = box["prefix"] / "node_modules/x/run.mjs"
    entry.write_text(
        "import fs from 'node:fs';\n"
        "const out = {};\n"
        "const t = (k, f) => { try { out[k] = f(); } catch (e) { out[k] = 'ERR:' + e.code; } };\n"
        f"t('read', () => fs.readFileSync({str(box['targets'] / 'sample.txt')!r}, 'utf8'));\n"
        f"t('write_targets', () => fs.writeFileSync({str(box['targets'] / 'x')!r}, '1'));\n"
        "t('write_reports', () => fs.writeFileSync('out.txt', '1'));\n"
        f"t('env_file', () => fs.readFileSync({str(box['targets'] / '.env')!r}, 'utf8'));\n"
        "t('env_keys', () => Object.keys(process.env).sort().join(','));\n"
        "console.log(JSON.stringify(out));\n")
    argv = argv_for(box)
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result["read"] == "target" and result["write_targets"].startswith("ERR:")
    assert result["write_reports"] is None and not result["env_file"].startswith("A=")
    assert "SECRET" not in result["env_keys"]


# ---------------------------------------------------------------------------
# The proxy
# ---------------------------------------------------------------------------

PUBLIC = "93.184.216.34"


def ip(text):
    return ipaddress.ip_address(text)


class TestProxyClassifier:
    @pytest.mark.parametrize("text,reason", [
        ("127.0.0.1", "loopback"), ("127.8.9.10", "loopback"), ("::1", "loopback"), ("::ffff:127.0.0.1", "loopback"),
        ("10.0.0.1", "private"), ("172.16.5.4", "private"), ("192.168.1.1", "private"), ("fd12:3456::1", "private"),
        ("169.254.169.254", "link-local"), ("fe80::1", "link-local"), ("224.0.0.251", "multicast"),
        ("0.0.0.0", "unspecified"), ("::", "unspecified"), ("240.0.0.1", "reserved"),
        ("100.64.0.1", "not a public address"),
    ])
    def test_non_public_addresses_are_refused(self, text, reason):
        assert toolproxy.refusal(ip(text)) == reason

    @pytest.mark.parametrize("text", [PUBLIC, "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
    def test_public_addresses_pass(self, text):
        assert toolproxy.refusal(ip(text)) is None

    def test_this_machines_own_addresses_are_refused(self):
        local = frozenset({ip(PUBLIC)})
        assert toolproxy.refusal(ip(PUBLIC), local) == "one of this machine's own addresses"
        assert toolproxy.refusal(ip(f"::ffff:{PUBLIC}"), local) == "one of this machine's own addresses"

    def test_interface_addresses_are_read_from_proc(self, tmp_path):
        fib, inet6 = tmp_path / "fib_trie", tmp_path / "if_inet6"
        fib.write_text("Main:\n  +-- 192.0.2.0/24 2 0 2\n     |-- 192.0.2.7\n        /32 host LOCAL\n")
        inet6.write_text("20010db8000000000000000000000001 02 40 00 80 eth0\n")
        found = toolproxy.interface_addresses(fib, inet6)
        assert ip("192.0.2.7") in found and ip("2001:db8::1") in found
        assert toolproxy.interface_addresses(tmp_path / "x", tmp_path / "y") == frozenset()


class TestProxyParsing:
    def test_targets(self):
        assert toolproxy.parse_target("CONNECT", "example.test:443") == ("example.test", 443, None)
        assert toolproxy.parse_target("CONNECT", "[2001:db8::1]:8443") == ("2001:db8::1", 8443, None)
        assert toolproxy.parse_target("GET", "http://example.test/a?b=1") == ("example.test", 80, "/a?b=1")
        for method, target in (("GET", "https://example.test/"), ("GET", "/relative"), ("GET", "ftp://x/"),
                               ("CONNECT", "no-port"), ("CONNECT", "x:0"), ("CONNECT", "x:99999"),
                               ("CONNECT", "x:\u0661")):
            with pytest.raises(toolproxy.ProxyError):
                toolproxy.parse_target(method, target)

    def test_a_forwarded_head_is_origin_form_without_hop_by_hop_headers(self):
        head = toolproxy.forwarded_head("GET", "/p", "HTTP/1.1",
                                        [("Proxy-Authorization", "x"), ("Connection", "X-Drop, close"),
                                         ("X-Drop", "1"), ("Accept", "*/*")], "example.test", 80)
        text = head.decode()
        assert text.startswith("GET /p HTTP/1.1\r\nHost: example.test\r\n")
        assert "Proxy-Authorization" not in text and "X-Drop" not in text and text.endswith("Connection: close\r\n\r\n")

    def test_malformed_heads_are_refused(self):
        for head in (b"GET /", b"GET / FTP/1", b"GET http://x/ HTTP/1.1\r\nbad header", b"GET http://x/ HTTP/1.1\r\n : v"):
            with pytest.raises(toolproxy.ProxyError):
                toolproxy.parse_head(head)


