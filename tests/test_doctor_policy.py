"""``shapa doctor`` and the policy: what is wrong with the harness settings on this machine compared with the policy, and
what is wrong with a shapa hook in them. Every finding makes the doctor exit 1."""

import json
import os

import pytest

from shapa import policy, policycompile, policydoctor, status

HOOK = "shapa hook pretool --harness claude"


@pytest.fixture
def box(wikis, monkeypatch, tmp_path):
    """A repo with a global policy that opts in, and an empty home for every harness."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.chdir(wikis.repo)
    (wikis.global_wiki / "shapa.toml").write_text('preset = "standard"\n', encoding="utf-8")
    wikis.claude = home / ".claude" / "settings.json"
    wikis.home = home
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "shapa"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return wikis


def compile_into(box, **edit):
    settings, _ = policycompile.claude(policy.load(box.repo))
    settings.update(edit)
    box.claude.write_text(json.dumps(settings), encoding="utf-8")
    return settings


def findings(box):
    return policydoctor.report(box.repo)["findings"]


def about(box, word):
    return [f for f in findings(box) if word in f]


# --- a machine that matches its policy is quiet ------------------------------------------------------------

def test_settings_compiled_from_the_policy_leave_nothing_to_say(box):
    compile_into(box)
    assert findings(box) == []


def test_without_a_policy_and_without_a_shapa_hook_the_doctor_has_no_opinion(wikis, monkeypatch, tmp_path):
    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text('{"model": "sonnet"}', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.chdir(wikis.repo)
    assert policydoctor.report(wikis.repo)["findings"] == []


# --- the sandbox ------------------------------------------------------------------------------------------------

def test_a_sandbox_the_policy_asks_for_but_the_settings_do_not_enable_is_a_finding(box):
    s = compile_into(box)
    s["sandbox"]["enabled"] = False
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "sandbox is off")
    del s["sandbox"]
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "sandbox is off")


def test_a_required_sandbox_without_fail_if_unavailable_could_be_off_without_a_word(box):
    (box.global_wiki / "shapa.toml").write_text('preset = "strict"\n', encoding="utf-8")
    s = compile_into(box)
    assert findings(box) == []
    del s["sandbox"]["failIfUnavailable"]
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "failIfUnavailable")


# --- the shapa hooks ----------------------------------------------------------------------------------------------

def test_a_hook_that_does_not_resolve_is_a_finding(box):
    s = compile_into(box)
    s["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = "/nonexistent/bin/shapa hook pretool --harness claude"
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "does not resolve")


def test_a_hook_that_points_into_a_worktree_is_a_finding(box, tmp_path):
    fake = tmp_path / "repo" / ".worktrees" / "F9" / ".venv" / "bin"
    fake.mkdir(parents=True)
    exe = fake / "shapa"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    s = compile_into(box)
    s["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = f"{exe} hook pretool --harness claude"
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "worktree") and not about(box, "does not resolve")


def test_a_shapa_hook_wired_twice_is_a_finding_in_one_file_or_across_files(box):
    s = compile_into(box)
    s["hooks"]["PreToolUse"].append({"hooks": [{"type": "command", "command": HOOK}]})
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "more than once")
    s["hooks"]["PreToolUse"].pop()
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert findings(box) == []
    project = box.repo / ".claude"
    project.mkdir()
    (project / "settings.json").write_text(json.dumps({"hooks": s["hooks"]}), encoding="utf-8")
    assert about(box, "more than once")


def test_two_different_shapa_pretool_commands_are_a_finding(box):
    s = compile_into(box)
    s["hooks"]["PreToolUse"].append({"hooks": [{"type": "command", "command": "shapa hook pretool --harness claude --old"}]})
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "two shapa pretool")


def test_a_claude_hook_that_prunes_is_reported_once_by_the_one_detector(box):
    s = compile_into(box)
    s["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "shapa maintain --prune"}]}]
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert about(box, "prune") == []  # status.is_prune_command reports Claude's, as a harness problem
    report = status.gather(box.repo, load_model=False)
    assert len([p for p in status.problems(report) if "prune hook" in p or "maintain --prune" in p]) == 1


def test_a_dry_run_in_a_hook_is_not_a_prune(box):
    s = compile_into(box)
    s["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "shapa maintain --prune --dry-run"}]}]
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    report = status.gather(box.repo, load_model=False)
    assert not [p for p in status.problems(report) if "prune hook" in p]
    assert about(box, "prune") == []


def test_codex_and_gemini_hook_files_get_the_same_checks(box):
    codex = box.home / ".codex"
    codex.mkdir()
    (codex / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "shapa maintain --prune"}]}]}}), encoding="utf-8")
    gemini = box.home / ".gemini"
    gemini.mkdir()
    (gemini / "settings.json").write_text(json.dumps({"hooks": {"BeforeTool": [{"hooks": [
        {"type": "command", "command": "/nonexistent/shapa hook pretool --harness gemini"}]}]}}), encoding="utf-8")
    compile_into(box)
    assert about(box, "hooks.json") and about(box, "prune")
    assert any("gemini" in f and "does not resolve" in f for f in findings(box))


# --- deny rules, settings that cannot be read, the policy itself -------------------------------------------------

def test_deny_rules_the_policy_asks_for_and_the_settings_lack_are_listed(box):
    s = compile_into(box)
    s["permissions"]["deny"] = [r for r in s["permissions"]["deny"] if not r.startswith("Read(~/.ssh")]
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    [f] = about(box, "deny")
    assert "Read(~/.ssh)" in f and "shapa policy compile claude" in f


def test_a_settings_file_that_is_not_json_is_a_finding_because_the_harness_ignores_all_of_it(box):
    box.claude.write_text('{"hooks": ', encoding="utf-8")
    assert about(box, "not valid JSON")


def test_a_policy_that_failed_closed_is_a_finding(box):
    compile_into(box)
    (box.wiki / "shapa.toml").write_text("[guard\n", encoding="utf-8")
    assert about(box, "failed closed")


def test_a_policy_that_cannot_be_compiled_is_a_finding(box):
    compile_into(box)
    (box.global_wiki / "shapa.toml").write_text('[guard]\nmode = "warn"\n', encoding="utf-8")
    assert about(box, "cannot be compiled")


# --- the doctor ------------------------------------------------------------------------------------------------

def test_every_finding_is_a_doctor_problem_and_the_report_carries_them(box):
    s = compile_into(box)
    s["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "shapa maintain --prune"}]}]
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    report = status.gather(box.repo, load_model=False)
    assert any("prune hook" in p for p in status.problems(report))


def test_a_quiet_machine_adds_no_problem(box):
    compile_into(box)
    report = status.gather(box.repo, load_model=False)
    assert report["policy"]["findings"] == []
    assert not [p for p in status.problems(report) if "settings" in p or "policy" in p]


def test_a_repo_config_with_only_a_type_is_no_opt_in(box):
    (box.global_wiki / "shapa.toml").unlink()
    (box.wiki / "shapa.toml").write_text('type = "main"\n', encoding="utf-8")
    box.claude.write_text(json.dumps({"model": "sonnet"}), encoding="utf-8")
    assert policy.load(box.repo).configured is False
    assert findings(box) == []


# --- gh and the sandbox (J307) ----------------------------------------------------------------------------------

def exclude_gh(box):
    (box.global_wiki / "shapa.toml").write_text('preset = "standard"\n[sandbox]\nexcluded_commands = ["gh"]\n', encoding="utf-8")


def gh_line(box):
    lines = [l for l in status.render(status.gather(box.repo, load_model=False), doctor=True).splitlines() if l.startswith("gh:")]
    assert len(lines) == 1, lines
    return lines[0]


def test_the_doctor_says_gh_is_excluded_from_the_sandbox_and_the_guard_hook_is_wired(box):
    exclude_gh(box)
    compile_into(box)
    assert policydoctor.report(box.repo)["gh"] == {"excluded": True, "sandbox": True, "guard_hook": True}
    assert gh_line(box) == "gh: runs outside the sandbox (excluded); the guard hook is wired"
    assert not [p for p in status.problems(status.gather(box.repo, load_model=False)) if "gh runs outside" in p]


def test_the_doctor_says_gh_runs_inside_the_sandbox_when_nobody_excluded_it(box):
    compile_into(box)
    assert policydoctor.report(box.repo)["gh"] == {"excluded": False, "sandbox": True, "guard_hook": True}
    assert gh_line(box) == "gh: runs inside the sandbox, which hides its login folder; the guard hook is wired"
    assert findings(box) == []  # not excluding gh is the default, never a fault


def test_an_excluded_gh_with_no_guard_hook_wired_is_a_problem(box):
    exclude_gh(box)
    s = compile_into(box)
    del s["hooks"]["PreToolUse"]
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert policydoctor.report(box.repo)["gh"]["guard_hook"] is False
    assert gh_line(box) == "gh: runs outside the sandbox (excluded); the guard hook is NOT wired"
    assert [p for p in status.problems(status.gather(box.repo, load_model=False)) if "gh runs outside the sandbox" in p and "no guard" in p]


def test_a_gh_exclusion_the_operator_wrote_in_the_settings_by_hand_is_seen_too(box):
    s = compile_into(box)
    s["sandbox"]["excludedCommands"] = ["/usr/bin/gh *"]
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert policydoctor.report(box.repo)["gh"]["excluded"] is True


def test_with_no_claude_settings_the_doctor_has_nothing_to_say_about_gh(wikis, monkeypatch, tmp_path):
    home = tmp_path / "h"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.chdir(wikis.repo)
    assert policydoctor.report(wikis.repo).get("gh") is None
