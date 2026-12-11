"""The scope hook (F45) is one entry of the compiled hooks table beside the guard's (F39), and `install.sh` writes the
same two commands: one command, one matcher, three places that must agree."""

import json
import re
from pathlib import Path

import pytest

from shapa import policy, policycompile, scope

ROOT = Path(__file__).resolve().parents[1]
GUARD = "shapa hook pretool --harness claude"


@pytest.fixture
def tree(wikis, monkeypatch, tmp_path):
    monkeypatch.chdir(wikis.repo)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return wikis


def compile_claude(w, base=None):
    return policycompile.claude(policy.load(w.repo), base)[0]


def commands(settings, event):
    return [(g.get("matcher"), h["command"]) for g in settings.get("hooks", {}).get(event, []) for h in g["hooks"]]


def test_the_compiled_settings_carry_the_guard_first_and_the_scope_hook_after_it(tree):
    s = compile_claude(tree)
    assert commands(s, "PreToolUse") == [("*", GUARD), (scope.HOOK_TOOLS, scope.HOOK_COMMAND)]
    assert commands(s, "UserPromptSubmit") == [("", scope.HOOK_COMMAND)]


def test_a_second_compile_changes_nothing_and_keeps_the_operators_own_hooks(tree):
    own = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "my-linter"}]}],
                     "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "my-prompt-hook"}]}]}}
    once = compile_claude(tree, own)
    twice = compile_claude(tree, json.loads(json.dumps(once)))
    assert once == twice
    assert ("Bash", "my-linter") in commands(once, "PreToolUse") and (None, "my-prompt-hook") in commands(once, "UserPromptSubmit")
    assert [c for _, c in commands(once, "UserPromptSubmit")].count(scope.HOOK_COMMAND) == 1


def test_a_policy_without_hooks_removes_ours_and_only_ours(tree):
    own = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "my-linter"}]}]}}
    settings = compile_claude(tree, own)
    (tree.global_wiki / "shapa.toml").write_text('preset = "off"\n', encoding="utf-8")
    off = compile_claude(tree, settings)
    assert commands(off, "PreToolUse") == [("Bash", "my-linter")] and "UserPromptSubmit" not in off.get("hooks", {})


def test_install_sh_writes_the_same_matcher_and_command():
    text = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert re.search(r'^SCOPE_TOOLS="([^"]*)"', text, re.M).group(1) == scope.HOOK_TOOLS
    assert scope.HOOK_COMMAND == "shapa scope --hook" and 'SCOPE_CMD="$INV scope --hook"' in text


def test_the_service_folder_marker_is_the_policys_file():
    assert scope.SERVICE_FILE == policy.SERVICE_FILE == ".shapa.toml"

