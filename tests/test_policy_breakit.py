"""Break-it for the policy: what an agent (or a hostile clone) can try to get around, each attempt graded from the
policy that results or the settings that are compiled. Written before the fixes for the first four."""

import json
import os
import sys
import threading

import pytest

from shapa import config, policy, policycmd, policycompile, policydoctor, status

GH = "~/.config/gh"  # a credential folder whose own CLI runs in the sandbox: the compile opens it (protect.toml sandbox_open)


@pytest.fixture
def tree(wikis, monkeypatch, tmp_path):
    (wikis.repo / "svc" / "api").mkdir(parents=True)
    monkeypatch.chdir(wikis.repo)
    for name in policycmd.AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    wikis.home = home
    return wikis


def g(w, text):
    (w.global_wiki / "shapa.toml").write_text(text, encoding="utf-8")


def deny_of(w, **kw):
    return policycompile.claude(policy.load(w.repo), None, **kw)[0].get("permissions", {}).get("deny", [])


# --- 1. an agent edits the policy: the global file and the private packs are in the sandbox's reach ---------------

def test_the_global_policy_file_and_the_private_pack_folder_are_denied_for_editing(tree):
    deny = deny_of(tree)
    where = str(tree.global_wiki)
    assert f"Edit(/{where}/shapa.toml)" in deny
    assert f"Edit(/{where}/policy/**)" in deny


def test_a_global_wiki_under_the_home_folder_is_written_with_a_tilde(tree, monkeypatch):
    monkeypatch.setenv(config.ENV_VAR, str(tree.home / ".shapa-global"))
    deny = deny_of(tree)
    assert "Edit(~/.shapa-global/shapa.toml)" in deny and "Edit(~/.shapa-global/policy/**)" in deny


def test_an_off_policy_asks_for_none_of_it(tree):
    g(tree, 'preset = "off"\n')
    assert deny_of(tree) == []


# --- 2. a write allow that reaches the device token, however it is spelled ---------------------------------------

@pytest.mark.parametrize("entry", ["~/.shapa/*", "~/.sh*/remote.t*", "~/**", "~/.*", "~/work/../.shapa",
                                   "~/work/../.shapa/remote.token", "../../.shapa/remote.token", "~/.shapa/../.shapa/",
                                   "~//.shapa", "~/./.shapa"])
def test_no_spelling_of_a_write_allow_keeps_the_device_token_writable(tree, entry):
    base = {"sandbox": {"filesystem": {"allowWrite": [entry, "~/work"]}}}
    s, notes = policycompile.claude(policy.load(tree.repo), base)
    assert s["sandbox"]["filesystem"]["allowWrite"] == ["~/work", GH], entry  # GH: the folder the policy itself opens
    assert any("write allow" in n for n in notes)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_a_write_allow_through_a_symlink_to_the_shapa_folder_is_dropped(tree):
    real = tree.home / ".shapa"
    real.mkdir()
    (tree.home / "innocent").symlink_to(real)
    base = {"sandbox": {"filesystem": {"allowWrite": ["~/innocent", "~/work"]}}}
    s, _ = policycompile.claude(policy.load(tree.repo), base)
    assert s["sandbox"]["filesystem"]["allowWrite"] == ["~/work", GH]


def test_a_credential_folder_is_protected_the_same_way(tree):
    base = {"sandbox": {"filesystem": {"allowWrite": ["~/.s*", "~/.aws/../.aws/config", "~/ok"]}}}
    s, _ = policycompile.claude(policy.load(tree.repo), base)
    assert s["sandbox"]["filesystem"]["allowWrite"] == ["~/ok", GH]


# --- 3. a settings file that is not a file ---------------------------------------------------------------------------

def run_with_timeout(fn, seconds=5):
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("v", fn()), daemon=True)
    t.start()
    t.join(seconds)
    assert not t.is_alive(), "it hung on a settings file that is a FIFO"
    return box["v"]


@pytest.mark.skipif(sys.platform == "win32", reason="fifo")
def test_a_fifo_where_a_settings_file_should_be_does_not_hang_the_doctor(tree):
    (tree.repo / ".claude").mkdir()
    os.mkfifo(tree.repo / ".claude" / "settings.json")
    g(tree, 'preset = "standard"\n')
    result = run_with_timeout(lambda: policydoctor.report(tree.repo))
    assert any("not a regular file" in f for f in result["findings"])
    assert run_with_timeout(lambda: status._load_json(tree.repo / ".claude" / "settings.json")) == {}


def test_a_huge_settings_file_is_refused_not_slurped(tree):
    (tree.repo / ".claude").mkdir()
    (tree.repo / ".claude" / "settings.json").write_text("{" + " " * (2 * 1024 * 1024) + "}", encoding="utf-8")
    g(tree, 'preset = "standard"\n')
    assert any("larger" in f for f in policydoctor.report(tree.repo)["findings"])


# --- 4. the operator's own shapa hooks ---------------------------------------------------------------------------------

def test_compiling_removes_only_the_pretool_guard_not_another_shapa_hook_of_the_operators(tree):
    base = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "shapa hook session-note --x"},
                                                  {"type": "command", "command": "shapa hook pretool --harness claude --old"}]}]}}
    s, _ = policycompile.claude(policy.load(tree.repo), base)
    commands = [h["command"] for g_ in s["hooks"]["PreToolUse"] for h in g_["hooks"]]
    assert "shapa hook session-note --x" in commands
    assert "shapa hook pretool --harness claude --old" not in commands
    assert commands.count("shapa hook pretool --harness claude") == 1


# --- 5. layers: a lower layer tries to loosen, in every way the format has --------------------------------------------

def test_a_hostile_repo_and_service_folder_cannot_loosen_a_strict_global_in_any_key(tree):
    g(tree, 'preset = "strict"\n[mcp]\nallow = ["shapa"]\n[sandbox]\nallow_write = ["svc"]\nexcluded_commands = []\n'
            '[devices.claude]\nenabled = false\nmax_writes_per_hour = 10\n[guard.severity]\n"core.x" = "deny"\n')
    (tree.wiki / "shapa.toml").write_text(
        'preset = "off"\nallow_loosen = ["repo", "service"]\n[guard]\nmode = "off"\nask = "ask"\npacks = []\n'
        '[guard.severity]\n"core.x" = "off"\n"core.y" = "off"\n[sandbox]\nenabled = false\nrequired = false\n'
        'network = "open"\nallow_write = ["."]\nexcluded_commands = ["rm", "curl"]\ndeny_read = []\n'
        '[hooks]\npretool = false\nfail = "open"\n[mcp]\nunlisted = "allow"\nallow = ["shapa", "evil"]\n'
        '[devices.claude]\nenabled = true\nmax_writes_per_hour = 1000\npreset = "off"\n', encoding="utf-8")
    (tree.repo / "svc" / ".shapa.toml").write_text(
        'preset = "off"\n[sandbox]\nallow_write = ["api", "../etc", "."]\nnetwork = "open"\n'
        '[devices.claude]\nenabled = true\n', encoding="utf-8")
    p = policy.load(tree.repo / "svc" / "api")
    strict = policy.PRESETS["strict"]
    assert p.preset == "strict"
    for key in ("guard.mode", "guard.ask", "sandbox.enabled", "sandbox.required", "sandbox.network", "hooks.pretool",
                "hooks.fail", "mcp.unlisted"):
        assert p.get(key) == strict[key], key
    assert p.get("mcp.allow") == ("shapa",) and p.get("sandbox.excluded_commands") == ()
    assert p.get("guard.severity.core.x") == "deny" and "guard.severity.core.y" not in p.keys()
    assert p.device("claude")["enabled"] is False and p.device("claude")["max_writes_per_hour"] == 10
    assert p.allow_loosen == ()
    assert p.failed_closed  # "../etc" is a malformed root: the whole stack is strict, never looser


def test_with_no_global_file_an_agent_written_repo_file_still_cannot_go_below_standard(tree):
    (tree.wiki / "shapa.toml").write_text('preset = "off"\n[guard]\nmode = "off"\n[sandbox]\nenabled = false\n',
                                          encoding="utf-8")
    p = policy.load(tree.repo)
    assert p.preset == "standard" and p.get("guard.mode") == "enforce" and p.get("sandbox.enabled") is True
    assert {v.key for v in p.violations} >= {"preset", "guard.mode", "sandbox.enabled"}


def test_the_agent_cannot_use_the_policy_command_around_its_own_policy(tree, monkeypatch, capsys):
    monkeypatch.setattr(policycmd, "terminal", lambda: True)
    for marker in policycmd.AGENT_ENV:
        monkeypatch.setenv(marker, "1")
        assert policycmd.run(["set", "preset", "off", "--layer", "global"]) == 2
        assert policycmd.run(["compile", "claude", "--out", str(tree.home / "settings.json")]) == 2
        monkeypatch.delenv(marker)
    assert not (tree.global_wiki / "shapa.toml").exists() and not (tree.home / "settings.json").exists()


# --- 6. files that are not what they say --------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [b"\xef\xbb\xbfpreset = 'off'\n", b"preset = 'off'\x00\n", b"preset = \"off\"\r\n[guard]\r\nmode = \"off\"",
                                 b"a = " + b"[" * 3000 + b"]" * 3000, b"\xff\xfe", b"[guard]\n[guard]\n",
                                 b"preset = \"off\"\npreset = \"off\"\n", b"[guard]\nmode = 'enforce'\nmode = 'off'\n"])
def test_a_policy_file_that_is_odd_bytes_never_loosens_anything(tree, raw):
    g(tree, 'preset = "strict"\n')
    (tree.wiki / "shapa.toml").write_bytes(raw)
    p = policy.load(tree.repo)
    assert p.get("guard.mode") == "enforce" and p.get("sandbox.required") is True


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_a_symlinked_settings_file_is_never_written_through_by_compile_or_set(tree, tmp_path, monkeypatch):
    monkeypatch.setattr(policycmd, "terminal", lambda: True)
    victim = tmp_path / "victim.json"
    victim.write_text("{}", encoding="utf-8")
    link = tmp_path / "settings.json"
    link.symlink_to(victim)
    assert policycmd.run(["compile", "claude", "--out", str(link)]) == 2
    (tree.global_wiki / "shapa.toml").symlink_to(victim)
    assert policycmd.run(["set", "sandbox.network", "none", "--layer", "global"]) == 2
    assert victim.read_text(encoding="utf-8") == "{}"
