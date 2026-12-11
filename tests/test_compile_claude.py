"""``shapa policy compile claude``: the effective policy as Claude Code settings (a PreToolUse hook that blocks when
it fails, the sandbox, permission denies), merged into the file it is given and never into the real home folder."""

import json
import os
import sys

import pytest

from shapa import policy, policycmd, policycompile, policypacks

HOOK = "shapa hook pretool --harness claude"


@pytest.fixture
def tree(wikis, monkeypatch, tmp_path):
    monkeypatch.chdir(wikis.repo)
    for name in policycmd.AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return wikis


def g(w, text):
    (w.global_wiki / "shapa.toml").write_text(text, encoding="utf-8")


def compiled(w, base=None, **kw):
    return policycompile.claude(policy.load(w.repo), base, **kw)


def hooks_of(settings, event="PreToolUse"):
    return [h for group in settings.get("hooks", {}).get(event, []) for h in group["hooks"]]


# --- the hook, the sandbox ------------------------------------------------------------------------------

def test_strict_compiles_a_blocking_hook_and_a_required_sandbox(tree):
    g(tree, 'preset = "strict"\n')
    s, notes = compiled(tree)
    [hook] = [h for h in hooks_of(s) if h["command"] == HOOK]
    assert hook["command"] == HOOK and hook["onFailure"] == "block" and hook["type"] == "command"
    assert hook["timeout"] <= 60 and s["hooks"]["PreToolUse"][0]["matcher"] == "*"
    sb = s["sandbox"]
    assert sb["enabled"] is True and sb["failIfUnavailable"] is True and sb["allowUnsandboxedCommands"] is False


def test_standard_hook_still_blocks_on_failure_but_the_sandbox_is_not_required(tree):
    s, _ = compiled(tree)
    assert hooks_of(s)[0]["onFailure"] == "block"
    assert s["sandbox"]["enabled"] is True and "failIfUnavailable" not in s["sandbox"]
    assert "allowUnsandboxedCommands" not in s["sandbox"]


def test_a_policy_that_lets_the_hook_fail_open_leaves_out_on_failure(tree):
    g(tree, '[hooks]\nfail = "open"\n')
    s, _ = compiled(tree)
    assert "onFailure" not in hooks_of(s)[0]


def test_off_compiles_nothing(tree):
    g(tree, 'preset = "off"\n')
    s, _ = compiled(tree)
    assert s == {}


def test_a_warning_only_guard_cannot_be_compiled_yet(tree):
    g(tree, '[guard]\nmode = "warn"\n')
    with pytest.raises(policycompile.CompileError, match="warn"):
        compiled(tree)


def test_network_none_denies_every_domain_and_filtered_leaves_the_operators_domains(tree):
    g(tree, '[sandbox]\nnetwork = "none"\n')
    s, _ = compiled(tree)
    assert s["sandbox"]["network"] == {"allowedDomains": [], "strictAllowlist": True}
    g(tree, "")
    base = {"sandbox": {"network": {"allowedDomains": ["api.example.com"]}}}
    s, _ = compiled(tree, base)
    assert s["sandbox"]["network"] == {"allowedDomains": ["api.example.com"]}


def test_network_open_cannot_be_expressed_and_says_so(tree):
    g(tree, 'preset = "off"\n[sandbox]\nenabled = true\nnetwork = "open"\n[hooks]\npretool = false\n')
    s, notes = compiled(tree)
    assert "network" not in s.get("sandbox", {}) and any("network" in n for n in notes)


def test_excluded_commands_and_write_roots_follow_the_policy(tree):
    g(tree, '[sandbox]\nexcluded_commands = ["git"]\nallow_write = [".", "tmp"]\n')
    s, notes = compiled(tree)
    assert s["sandbox"]["excludedCommands"][:2] == ["git", "git *"]
    # the last entry is the credential folder whose own CLI runs in the sandbox (protect.toml sandbox_open)
    assert s["sandbox"]["filesystem"]["allowWrite"] == [str((tree.repo / "tmp").resolve()), "~/.config/gh"]
    g(tree, '[sandbox]\nallow_write = ["svc"]\n')
    s, notes = compiled(tree)
    assert s["sandbox"]["filesystem"]["allowWrite"] == [str((tree.repo / "svc").resolve()), "~/.config/gh"] and any("narrower" in n for n in notes)


# --- secrets, credentials, the device token ----------------------------------------------------------------

def test_secret_files_credential_folders_and_the_device_token_are_denied_for_reading(tree):
    s, _ = compiled(tree)
    deny = s["permissions"]["deny"]
    for rule in ("Read(./.env)", "Read(**/.env)", "Read(**/*.pem)", "Read(~/.ssh)", "Read(~/.ssh/**)",
                 "Read(~/.aws/**)", "Read(~/.shapa/remote.token*)"):
        assert rule in deny, rule
    read = s["sandbox"]["filesystem"]["denyRead"]
    assert ".env" in read and "~/.ssh" in read and "~/.shapa/remote.token*" in read


def test_the_policy_and_the_harness_settings_cannot_be_edited_by_the_agent(tree):
    deny = compiled(tree)[0]["permissions"]["deny"]
    for rule in ("Edit(**/shapa.toml)", "Edit(**/.shapa.toml)", "Edit(**/.claude/settings.json)",
                 "Edit(~/.claude/settings.json)"):
        assert rule in deny, rule


def test_a_write_allow_that_would_reach_the_device_token_or_a_credential_folder_is_dropped(tree):
    base = {"sandbox": {"filesystem": {"allowWrite": ["~/.shapa", "~/.shapa/remote.token", "~/.ssh/keys", "~/work",
                                                      "/tmp/build"]}}}
    s, notes = compiled(tree, base)
    assert s["sandbox"]["filesystem"]["allowWrite"] == ["~/work", "/tmp/build", "~/.config/gh"]
    assert sum("write allow" in n for n in notes) == 3


def test_the_mcp_policy_becomes_permissions(tree):
    g(tree, '[mcp]\nallow = ["shapa", "docs"]\ndeny_tools = ["mcp__shapa__delete", "WebFetch"]\n')
    s, _ = compiled(tree)
    assert {"mcp__shapa", "mcp__docs"} <= set(s["permissions"]["allow"])
    assert {"mcp__shapa__delete", "WebFetch"} <= set(s["permissions"]["deny"])


def test_unlisted_mcp_servers_that_the_settings_cannot_express_are_said_so(tree):
    g(tree, 'preset = "strict"\n')
    assert any("mcp.unlisted" in n for n in compiled(tree)[1])


# --- the device ---------------------------------------------------------------------------------------------

def test_a_device_table_for_claude_adds_its_denies(tree):
    g(tree, '[devices.claude]\ndeny_tools = ["Bash(rm *)"]\n[devices.codex]\ndeny_tools = ["Edit"]\n')
    deny = compiled(tree)[0]["permissions"]["deny"]
    assert "Bash(rm *)" in deny and "Edit" not in deny


def test_a_device_the_policy_disables_gets_no_settings(tree):
    g(tree, "[devices.claude]\nenabled = false\n")
    with pytest.raises(policycompile.CompileError, match="disabled"):
        compiled(tree)


# --- keeping what the operator owns -------------------------------------------------------------------------

OPERATOR = {
    "model": "sonnet", "env": {"A": "1"}, "enabledPlugins": {"x@y": True},
    "permissions": {"allow": ["Bash(git *)"], "deny": ["Bash(curl *)"], "defaultMode": "plan"},
    "hooks": {"PostToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "fmt"}]}],
              "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine --check"}]}]},
    "sandbox": {"autoAllowBashIfSandboxed": True, "filesystem": {"denyRead": ["~/private"]}},
}


def test_the_operators_own_keys_and_entries_are_kept_and_ours_are_added(tree):
    s, _ = compiled(tree, json.loads(json.dumps(OPERATOR)))
    assert (s["model"], s["env"], s["enabledPlugins"]) == ("sonnet", {"A": "1"}, {"x@y": True})
    assert s["permissions"]["defaultMode"] == "plan" and "Bash(git *)" in s["permissions"]["allow"]
    assert s["permissions"]["deny"][0] == "Bash(curl *)" and "Read(./.env)" in s["permissions"]["deny"]
    assert s["hooks"]["PostToolUse"] == OPERATOR["hooks"]["PostToolUse"]
    commands = [h["command"] for h in hooks_of(s)]
    assert commands[0] == "mine --check" and commands.count(HOOK) == 1
    assert s["sandbox"]["autoAllowBashIfSandboxed"] is True
    assert s["sandbox"]["filesystem"]["denyRead"][0] == "~/private" and ".env" in s["sandbox"]["filesystem"]["denyRead"]


def test_compiling_again_changes_nothing_and_a_stale_or_duplicate_hook_of_ours_is_replaced(tree):
    first, _ = compiled(tree, json.loads(json.dumps(OPERATOR)))
    again, _ = compiled(tree, json.loads(json.dumps(first)))
    assert again == first
    stale = json.loads(json.dumps(first))
    stale["hooks"]["PreToolUse"].append({"matcher": "*", "hooks": [{"type": "command", "command": "shapa hook pretool"}]})
    stale["hooks"]["PreToolUse"].append({"hooks": [{"type": "command", "command": HOOK + " --old"}]})
    fixed, _ = compiled(tree, stale)
    assert [h["command"] for h in hooks_of(fixed)].count(HOOK) == 1
    assert not [h for h in hooks_of(fixed) if h["command"].startswith("shapa hook") and h["command"] != HOOK]
    assert "mine --check" in [h["command"] for h in hooks_of(fixed)]


def test_the_policy_off_removes_our_hook_and_nothing_else(tree):
    first, _ = compiled(tree, json.loads(json.dumps(OPERATOR)))
    g(tree, 'preset = "off"\n')
    s, _ = compiled(tree, first)
    assert [h["command"] for h in hooks_of(s)] == ["mine --check"]
    assert s["permissions"]["deny"] == first["permissions"]["deny"]  # restrictions already compiled stay until the operator edits them


def test_a_base_that_is_not_a_settings_object_is_refused(tree):
    for bad in ([], "x", {"hooks": []}, {"hooks": {"PreToolUse": {}}}, {"permissions": {"deny": "x"}}, {"sandbox": []}):
        with pytest.raises(policycompile.CompileError):
            compiled(tree, bad)


# --- the command ----------------------------------------------------------------------------------------------

def cli(*argv):
    return policycmd.run(["compile", "claude", *argv])


def test_the_command_prints_json_without_writing_anything(tree, capsys, tmp_path):
    assert cli() == 0
    out = capsys.readouterr().out
    assert json.loads(out)["sandbox"]["enabled"] is True
    assert not (tmp_path / "home").exists()


def test_the_command_writes_the_given_file_merges_into_it_and_backs_it_up_once(tree, tmp_path, monkeypatch):
    monkeypatch.setattr(policycmd, "terminal", lambda: True)
    out = tmp_path / "settings.json"
    out.write_text(json.dumps(OPERATOR), encoding="utf-8")
    assert cli("--out", str(out)) == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["model"] == "sonnet" and HOOK in [h["command"] for h in hooks_of(written)]
    backup = tmp_path / "settings.json.shapa-bak"
    assert json.loads(backup.read_text(encoding="utf-8")) == OPERATOR
    assert cli("--out", str(out)) == 0
    assert json.loads(backup.read_text(encoding="utf-8")) == OPERATOR and json.loads(out.read_text(encoding="utf-8")) == written


def test_the_command_never_overwrites_a_settings_file_it_cannot_read(tree, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(policycmd, "terminal", lambda: True)
    out = tmp_path / "settings.json"
    out.write_text('{"model": ', encoding="utf-8")
    assert cli("--out", str(out)) == 2
    assert out.read_text(encoding="utf-8") == '{"model": ' and not (tmp_path / "settings.json.shapa-bak").exists()
    assert "settings.json" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_the_command_never_writes_through_a_symlink(tree, tmp_path, monkeypatch):
    monkeypatch.setattr(policycmd, "terminal", lambda: True)
    real = tmp_path / "real.json"
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "settings.json"
    os.symlink(real, link)
    assert cli("--out", str(link)) == 2
    assert real.read_text(encoding="utf-8") == "{}"


def test_writing_a_settings_file_is_the_operators_like_set(tree, tmp_path, monkeypatch, capsys):
    out = tmp_path / "settings.json"
    assert cli("--out", str(out)) == 2 and "terminal" in capsys.readouterr().err
    monkeypatch.setattr(policycmd, "terminal", lambda: True)
    monkeypatch.setenv("CLAUDECODE", "1")
    assert cli("--out", str(out)) == 2 and "agent session" in capsys.readouterr().err
    assert not out.exists()


def test_a_policy_that_failed_closed_still_compiles_strictly_and_says_why(tree, capsys):
    g(tree, 'preset = "off"\n')
    (tree.wiki / "shapa.toml").write_text("[guard\n", encoding="utf-8")
    assert cli() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["sandbox"]["failIfUnavailable"] is True
    assert "failed closed" in captured.err


def test_the_protect_pack_is_where_the_lists_come_from(tree, monkeypatch, tmp_path):
    public = tmp_path / "other"
    public.mkdir()
    (public / "protect.toml").write_text(
        '[pack]\nname = "protect"\nversion = 1\n[tables.secret_files]\nglobs = ["only.secret"]\n'
        '[tables.credential_dirs]\nhome = ["~/.cred"]\n[tables.device_token]\nhome = ["~/.tok*"]\n'
        '[tables.harness_settings]\nfiles = ["pol.toml"]\n', encoding="utf-8")
    monkeypatch.setattr(policypacks, "PUBLIC_DIR", public)
    deny = compiled(tree)[0]["permissions"]["deny"]
    assert "Read(./only.secret)" in deny and "Read(~/.cred/**)" in deny and "Read(~/.tok*)" in deny
    assert "Edit(**/pol.toml)" in deny and "Read(./.env)" not in deny
