"""The F39 fix round (audit and review of PR 41): each hole is a test that failed before its fix.

1. a write root that is a symlink to a credential folder; 2. a planted wiki marker below the repo root;
3. the doctor against the settings Claude Code really uses; 4. strict and the sandbox escapes of an existing file;
5. `compile --out` through a symlinked folder; 6. write denies a shell cannot step around; 7. `shapa env run`
under the .env read deny; 8. packs: one format, one place for the protected paths."""

import json
import os
import sys
import threading

import pytest

from shapa import config, policy, policycmd, policycompile, policydoctor, policypacks, status

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="symlinks, modes")


@pytest.fixture
def tree(wikis, monkeypatch, tmp_path):
    (wikis.repo / "svc" / "api").mkdir(parents=True)
    monkeypatch.chdir(wikis.repo)
    for name in policycmd.AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".shapa").mkdir()
    (home / ".claude").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    wikis.home = home
    return wikis


def g(w, text):
    (w.global_wiki / "shapa.toml").write_text(text, encoding="utf-8")


def r(w, text):
    (w.wiki / "shapa.toml").write_text(text, encoding="utf-8")


def compiled(w, base=None, **kw):
    return policycompile.claude(policy.load(w.repo), base, **kw)


# --- 1. a write root that is a symlink to a credential folder (audit B1) ---------------------------------------

@pytest.mark.parametrize("target", [".ssh", ".shapa", ".claude"])
def test_a_relative_write_root_that_is_a_symlink_into_the_home_folder_fails_closed_and_is_not_compiled(tree, target):
    (tree.repo / "cache").symlink_to(tree.home / target)
    r(tree, '[sandbox]\nallow_write = ["cache"]\n')
    p = policy.load(tree.repo)
    assert p.failed_closed and any("symbolic link" in x and "cache" in x for x in p.problems)
    settings, _ = policycompile.claude(p)
    assert "cache" not in json.dumps(settings.get("sandbox", {}).get("filesystem", {}).get("allowWrite", []))


def test_a_service_layer_cannot_do_it_either(tree):
    (tree.repo / "svc" / "tok").symlink_to(tree.home / ".shapa")
    (tree.repo / "svc" / ".shapa.toml").write_text('[sandbox]\nallow_write = ["tok"]\n', encoding="utf-8")
    p = policy.load(tree.repo / "svc")
    assert p.failed_closed and any("symbolic link" in x for x in p.problems)


def test_a_symlink_in_the_middle_of_a_root_is_found_too(tree):
    (tree.repo / "work").mkdir()
    (tree.repo / "work" / "inner").symlink_to(tree.home / ".ssh")
    r(tree, '[sandbox]\nallow_write = ["work/inner/keys"]\n')
    assert any("symbolic link" in x for x in policy.load(tree.repo).problems)


def test_an_ordinary_folder_root_is_still_a_narrowing_and_is_emitted_as_the_resolved_folder(tree):
    (tree.repo / "build").mkdir()
    r(tree, '[sandbox]\nallow_write = ["build"]\n')
    p = policy.load(tree.repo)
    assert not p.problems
    settings, _ = policycompile.claude(p)
    assert settings["sandbox"]["filesystem"]["allowWrite"] == [str((tree.repo / "build").resolve()), "~/.config/gh"]


def test_a_relative_allow_already_in_the_settings_is_resolved_before_it_is_judged(tree):
    (tree.repo / "cache").symlink_to(tree.home / ".ssh")
    base = {"sandbox": {"filesystem": {"allowWrite": ["cache", "~/ok"]}}}
    settings, notes = compiled(tree, base)
    assert settings["sandbox"]["filesystem"]["allowWrite"] == ["~/ok", "~/.config/gh"]
    assert any("cache" in n and "credential" in n for n in notes)


# --- 2. a planted wiki marker below the repo root (audit B2) ---------------------------------------------------

STRICT_REPO = 'preset = "strict"\n[sandbox]\nnetwork = "none"\nrequired = true\n[mcp]\nunlisted = "deny"\n'


def plant(w, where="svc"):
    d = w.repo / where / ".shapa"
    d.mkdir(parents=True)
    (d / "AGENTS.md").write_text("x\n", encoding="utf-8")


def test_a_wiki_marker_planted_below_the_repo_root_does_not_drop_the_repo_layer(tree):
    r(tree, STRICT_REPO)
    plant(tree)
    p = policy.load(tree.repo / "svc" / "api")
    assert [l.name for l in p.layers] == ["repo"] and str(tree.wiki / "shapa.toml") == p.layers[0].path
    assert p.get("sandbox.network") == "none" and p.get("sandbox.required") is True
    assert p.get("mcp.unlisted") == "deny"
    assert p.failed_closed and any("inside the repo" in x for x in p.problems)


def test_policy_check_and_the_doctor_report_the_planted_marker(tree, capsys):
    r(tree, STRICT_REPO)
    plant(tree)
    assert policycmd.run(["check"], cwd=tree.repo / "svc" / "api") == 1
    assert "inside the repo" in capsys.readouterr().out
    findings = policydoctor.report(tree.repo / "svc" / "api")["findings"]
    assert any("failed closed" in f and "inside the repo" in f for f in findings)


def test_a_marker_at_the_repo_root_itself_is_the_wiki_and_is_no_problem(tree):
    r(tree, STRICT_REPO)
    p = policy.load(tree.repo / "svc" / "api")
    assert not p.problems and p.get("sandbox.network") == "none"


def test_a_wiki_folder_that_is_a_symlink_is_a_problem_not_a_silently_dropped_layer(tree):
    r(tree, STRICT_REPO)
    saved = tree.wiki.with_name("real-wiki")
    tree.wiki.rename(saved)
    tree.wiki.symlink_to(tree.global_wiki)
    p = policy.load(tree.repo)
    assert p.failed_closed and any("symbolic link" in x for x in p.problems)


def test_the_wiki_markers_are_protected_names(tree):
    names = policypacks.load(["protect"], strict=True).tables["harness_settings"]["files"]
    assert ".shapa/AGENTS.md" in names and "shapa/AGENTS.md" in names
    deny = compiled(tree)[0]["permissions"]["deny"]
    assert "Edit(**/.shapa/AGENTS.md)" in deny and "Edit(**/shapa/AGENTS.md)" in deny


# --- 3. the doctor reads the settings the way Claude Code layers them (audit S2) -------------------------------------

from tests.test_doctor_policy import about, box, compile_into, findings  # noqa: E402,F401  (fixtures and helpers)


def local_file(box):
    return box.repo / ".claude" / "settings.local.json"


def put_local(box, data):
    local_file(box).parent.mkdir(exist_ok=True)
    local_file(box).write_text(json.dumps(data), encoding="utf-8")


def test_a_local_settings_file_that_turns_the_sandbox_and_every_hook_off_is_reported(box):
    compile_into(box)
    put_local(box, {"sandbox": {"enabled": False, "failIfUnavailable": False, "allowUnsandboxedCommands": True,
                                "excludedCommands": ["*"]}, "disableAllHooks": True})
    found = findings(box)
    assert any("sandbox is off" in f for f in found)
    assert any("disableAllHooks" in f for f in found)
    assert any("excludedCommands" in f for f in found)


def test_a_missing_pretool_hook_is_reported_even_when_every_deny_rule_is_there(box):
    s = compile_into(box)
    s.pop("hooks")
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "no shapa pre-tool hook")


def test_a_pretool_hook_that_fails_open_is_reported_when_the_policy_says_closed(box):
    s = compile_into(box)
    for group in s["hooks"]["PreToolUse"]:
        for hook in group["hooks"]:
            hook.pop("onFailure", None)
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "onFailure")


def test_unsandboxed_commands_under_a_required_sandbox_are_reported(box):
    (box.global_wiki / "shapa.toml").write_text('preset = "strict"\n', encoding="utf-8")
    s = compile_into(box)
    put_local(box, {"sandbox": {"allowUnsandboxedCommands": True}})
    assert about(box, "allowUnsandboxedCommands")
    assert s["sandbox"]["allowUnsandboxedCommands"] is False


def test_bypass_permissions_mode_is_reported(box):
    compile_into(box, permissions={"defaultMode": "bypassPermissions", "deny": []})
    assert about(box, "bypassPermissions")


def test_an_excluded_command_the_policy_does_not_list_is_reported(box):
    s = compile_into(box)
    s.setdefault("sandbox", {})["excludedCommands"] = ["bash *"]
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "excludedCommands")


def test_a_machine_compiled_from_the_policy_is_still_quiet(box):
    compile_into(box)
    assert findings(box) == []


# --- 4. strict and the escapes an existing settings file carries (audit S3) -----------------------------------------

ESCAPES = {"sandbox": {"excludedCommands": ["bash *", "python3 *"],
                       "network": {"allowUnixSockets": ["/run/docker.sock"], "allowAllUnixSockets": True}}}


def test_under_a_required_sandbox_the_excluded_commands_are_the_policys_list_and_the_rest_is_said(tree):
    g(tree, 'preset = "strict"\n[sandbox]\nnetwork = "none"\n')
    s, notes = compiled(tree, ESCAPES)
    assert "bash *" not in s["sandbox"]["excludedCommands"] and "python3 *" not in s["sandbox"]["excludedCommands"]
    assert any("bash *" in n and "excludedCommands" in n for n in notes)
    net = s["sandbox"]["network"]
    assert "allowAllUnixSockets" not in net and "allowUnixSockets" not in net
    assert any("unix socket" in n.lower() for n in notes)


def test_without_a_required_sandbox_the_operators_entries_stay(tree):
    g(tree, 'preset = "standard"\n')
    s, _ = compiled(tree, ESCAPES)
    assert "bash *" in s["sandbox"]["excludedCommands"]


def test_a_network_none_policy_says_that_project_settings_ignore_strict_allowlist(tree):
    g(tree, 'preset = "strict"\n[sandbox]\nnetwork = "none"\n')
    _, notes = compiled(tree)
    assert any("strictAllowlist" in n and "project" in n for n in notes)


# --- 5. compile --out through a symlinked folder, and a FIFO (audit S4) --------------------------------------------

@pytest.fixture
def operator(monkeypatch):
    monkeypatch.setattr(policycmd, "terminal", lambda: True)


def test_compile_out_refuses_a_path_that_goes_through_a_symlinked_folder(tree, operator, tmp_path, capsys):
    real = tmp_path / "home" / ".claude"
    (tree.repo / ".claude").symlink_to(real)
    code = policycmd.run(["compile", "claude", "--out", str(tree.repo / ".claude" / "settings.json")], cwd=tree.repo)
    assert code == 2 and "symbolic link" in capsys.readouterr().err
    assert not (real / "settings.json").exists() and not (real / "settings.json.shapa-bak").exists()


def test_compile_out_refuses_a_fifo_without_hanging(tree, operator, tmp_path):
    fifo = tmp_path / "settings.json"
    os.mkfifo(fifo)
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("v", policycmd.run(["compile", "claude", "--out", str(fifo)],
                                                                         cwd=tree.repo)), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "compile --out hung on a FIFO"
    assert box["v"] == 2


def test_a_backup_is_never_written_through_a_link_made_in_between(tree, operator, tmp_path):
    out = tmp_path / "settings.json"
    out.write_text("{}", encoding="utf-8")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    (tmp_path / "settings.json.shapa-bak").symlink_to(victim)
    assert policycmd.run(["compile", "claude", "--out", str(out)], cwd=tree.repo) == 0
    assert victim.read_text(encoding="utf-8") == "keep"


# --- 6. the policy files are write-denied in the sandbox, not only for the edit tool (review B2) --------------------

def test_claude_gets_sandbox_write_denies_for_the_policy_the_packs_the_wiki_marker_and_the_harness_settings(tree):
    s, _ = compiled(tree)
    deny = s["sandbox"]["filesystem"]["denyWrite"]
    for want in ("**/shapa.toml", "**/.shapa.toml", "**/.shapa/shapa.toml", "**/.shapa/AGENTS.md",
                 "**/.claude/settings.json", "**/.claude/settings.local.json", "**/.codex/config.toml",
                 "**/opencode.json", str(tree.global_wiki / "shapa.toml"), str(tree.global_wiki / "policy"),
                 "~/.claude/settings.json"):
        assert want in deny, want


def test_the_pointer_to_the_global_wiki_is_protected_too(tree):
    s, _ = compiled(tree)
    pointer = str(config.CONFIG_FILE)
    assert pointer in s["sandbox"]["filesystem"]["denyWrite"] and f"Edit(/{pointer})" in s["permissions"]["deny"]


def test_an_off_policy_asks_for_no_write_deny(tree):
    g(tree, 'preset = "off"\n')
    s, _ = compiled(tree)
    assert "denyWrite" not in s.get("sandbox", {}).get("filesystem", {})


def test_the_doctor_wants_the_write_denies_the_policy_compiles(box):
    s = compile_into(box)
    s["sandbox"]["filesystem"].pop("denyWrite")
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "denyWrite")


def test_codex_and_gemini_say_plainly_that_they_have_no_write_deny(tree):
    _, codex = policycompile.codex(policy.load(tree.repo))
    _, gemini = policycompile.gemini(policy.load(tree.repo))
    _, toml_notes = policycompile.codex_toml(policy.load(tree.repo))
    for notes in (codex, gemini):
        assert any("not write-protected" in n and "shapa.toml" in n for n in notes)
    assert any("not write-protected" in n for n in toml_notes)


def test_policy_check_lists_which_harnesses_leave_the_policy_files_writable(tree, capsys):
    assert policycmd.run(["check"], cwd=tree.repo) == 0
    out = capsys.readouterr().out
    assert "write protection" in out and "claude" in out and "codex" in out and "gemini" in out


# --- 7. `shapa env run` still works under the .env read deny -----------------------------------------------------

def test_the_env_run_command_is_the_one_excluded_command_the_secret_read_deny_needs(tree):
    s, notes = compiled(tree)
    assert "**/.env" in s["sandbox"]["filesystem"]["denyRead"]
    assert {"shapa env run", "shapa env run *"} <= set(s["sandbox"]["excludedCommands"])
    assert any("env run" in n and "outside the sandbox" in n for n in notes)


def test_env_run_stays_excluded_under_a_required_sandbox_and_nothing_else_does(tree):
    g(tree, 'preset = "strict"\n')
    s, _ = compiled(tree, ESCAPES)
    assert s["sandbox"]["excludedCommands"] == ["shapa env run", "shapa env run *"]


def test_a_policy_with_no_sandbox_adds_no_exclusion(tree):
    g(tree, 'preset = "off"\n')
    s, _ = compiled(tree)
    assert "excludedCommands" not in s.get("sandbox", {})


# --- 8. one pack loader: private packs are the operator's alone, where F38 looks -----------------------------------

def test_a_private_pack_that_others_can_write_is_refused(tree):
    d = tree.global_wiki / "policy"
    d.mkdir()
    pack = d / "mine.toml"
    pack.write_text('[pack]\nname = "mine"\nversion = 1\n', encoding="utf-8")
    pack.chmod(0o666)
    with pytest.raises(policypacks.PackError, match="writable by others"):
        policypacks.load(["mine"], strict=True)
    pack.chmod(0o600)
    assert policypacks.load(["mine"], strict=True)


def test_the_private_pack_folder_follows_the_guard_engines_environment_variable(tree, monkeypatch, tmp_path):
    other = tmp_path / "packs"
    other.mkdir()
    (other / "mine.toml").write_text('[pack]\nname = "mine"\nversion = 1\n', encoding="utf-8")
    (other / "mine.toml").chmod(0o600)
    monkeypatch.setenv("SHAPA_GUARD_PACKS", str(other))
    assert policypacks.private_dir() == other
    assert policypacks.load(["mine"], strict=True)
    s, _ = compiled(tree)
    assert str(other) in s["sandbox"]["filesystem"]["denyWrite"]
