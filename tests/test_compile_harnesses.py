"""``shapa policy compile codex|gemini|opencode``: the effective policy as each harness can express it, and, for
each, what it cannot (said in the notes, never silently dropped). Claude Code is tests/test_compile_claude.py."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from shapa import policy, policycmd, policycompile

HERE = Path(__file__).resolve().parent


@pytest.fixture
def tree(wikis, monkeypatch, tmp_path):
    monkeypatch.chdir(wikis.repo)
    for name in policycmd.AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return wikis


def g(w, text):
    (w.global_wiki / "shapa.toml").write_text(text, encoding="utf-8")


def compile_(w, harness, base=None, **kw):
    return policycompile.COMPILERS[harness](policy.load(w.repo), base, **kw)


def hooks_of(settings, event):
    return [h for group in settings.get("hooks", {}).get(event, []) for h in group["hooks"]]


# --- Codex ----------------------------------------------------------------------------------------------------

def test_codex_gets_a_pretool_hook_that_blocks_on_failure_and_a_trust_reminder(tree):
    s, notes = compile_(tree, "codex")
    [hook] = hooks_of(s, "PreToolUse")
    assert hook["command"] == "shapa hook pretool --harness codex" and hook["onFailure"] == "block"
    assert "matcher" not in s["hooks"]["PreToolUse"][0]
    assert any("/hooks" in n and "trust" in n for n in notes)


def test_codex_keeps_the_operators_hooks_and_replaces_its_own(tree):
    base = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "mine"},
                                                 {"type": "command", "command": "shapa hook pretool --harness codex --old"}]}],
                      "Stop": [{"hooks": [{"type": "command", "command": "bye"}]}]}}
    s, _ = compile_(tree, "codex", base)
    assert [h["command"] for h in hooks_of(s, "PreToolUse")] == ["mine", "shapa hook pretool --harness codex"]
    assert hooks_of(s, "Stop")[0]["command"] == "bye"
    again, _ = compile_(tree, "codex", s)
    assert again == s


def test_codex_off_removes_only_its_hook(tree):
    first, _ = compile_(tree, "codex", {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "mine"}]}]}})
    g(tree, 'preset = "off"\n')
    s, _ = compile_(tree, "codex", first)
    assert [h["command"] for h in hooks_of(s, "PreToolUse")] == ["mine"]


def test_the_codex_config_fragment_sets_the_sandbox_and_says_what_it_cannot(tree):
    g(tree, 'preset = "strict"\n[sandbox]\nnetwork = "none"\nallow_write = [".", "tmp"]\n')
    text, notes = policycompile.codex_toml(policy.load(tree.repo))
    assert 'sandbox_mode = "workspace-write"' in text and "[sandbox_workspace_write]" in text
    assert f'writable_roots = ["{(tree.repo / "tmp").resolve()}"]' in text and "network_access = false" in text
    import tomllib
    assert tomllib.loads(text)["sandbox_workspace_write"]["network_access"] is False
    assert any("fail" in n for n in notes) and any("deny_read" in n or "read" in n for n in notes)


def test_the_codex_config_fragment_is_empty_when_the_sandbox_is_not_asked_for(tree):
    g(tree, 'preset = "off"\n')
    text, _ = policycompile.codex_toml(policy.load(tree.repo))
    assert "sandbox_mode" not in text


# --- Gemini ---------------------------------------------------------------------------------------------------

def test_gemini_gets_a_before_tool_hook_and_says_it_cannot_fail_closed(tree):
    s, notes = compile_(tree, "gemini")
    [hook] = hooks_of(s, "BeforeTool")
    assert hook["command"] == "shapa hook pretool --harness gemini" and hook["type"] == "command"
    assert hook["timeout"] == 30000 and s["hooksConfig"] == {"enabled": True}
    assert any("fail open" in n for n in notes)
    assert "sandbox" not in s["tools"]  # a Gemini sandbox cannot be best effort: not asked for unless required


def test_gemini_requires_its_sandbox_when_the_policy_does(tree):
    g(tree, 'preset = "strict"\n[sandbox]\nnetwork = "none"\nallow_write = ["svc"]\n')
    s, _ = compile_(tree, "gemini", {"tools": {"other": 1}})
    assert {k: v for k, v in s["tools"].items() if k != "exclude"} == {"other": 1, "sandbox": True, "sandboxNetworkAccess": False, "sandboxAllowedPaths": [str((tree.repo / "svc").resolve())]}


def test_gemini_keeps_the_operators_keys_and_hooks(tree):
    base = {"theme": "x", "hooks": {"BeforeTool": [{"hooks": [{"type": "command", "command": "mine"}]}],
                                    "AfterTool": [{"hooks": [{"type": "command", "command": "after"}]}]}}
    s, _ = compile_(tree, "gemini", base)
    assert s["theme"] == "x" and [h["command"] for h in hooks_of(s, "BeforeTool")][0] == "mine"
    assert hooks_of(s, "AfterTool")[0]["command"] == "after"
    assert compile_(tree, "gemini", s)[0] == s


def test_a_malformed_gemini_or_codex_base_is_refused(tree):
    for harness in ("codex", "gemini"):
        for bad in ([], {"hooks": []}, {"hooks": {"BeforeTool": {}, "PreToolUse": {}}}):
            with pytest.raises(policycompile.CompileError):
                compile_(tree, harness, bad)


def test_both_follow_the_device_switch(tree):
    g(tree, "[devices.codex]\nenabled = false\n[devices.gemini]\nenabled = false\n[devices.opencode]\nenabled = false\n")
    for harness in ("codex", "gemini", "opencode"):
        with pytest.raises(policycompile.CompileError, match="disabled"):
            compile_(tree, harness)


# --- OpenCode --------------------------------------------------------------------------------------------------

def test_opencode_compiles_to_a_plugin_that_exports_exactly_one_plugin(tree):
    text, notes = compile_(tree, "opencode")
    assert "shapa" in text and '"tool.execute.before"' in text and "spawnSync" in text
    assert text.count("export ") == 1 and "export const ShapaGuard" in text
    assert any(".opencode/plugin" in n for n in notes)


def test_opencode_has_nothing_to_write_when_the_guard_is_off(tree):
    g(tree, 'preset = "off"\n')
    with pytest.raises(policycompile.CompileError, match="guard"):
        compile_(tree, "opencode")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_opencode_plugin_blocks_what_the_guard_blocks_and_what_it_cannot_judge(tree, tmp_path):
    plugin = tmp_path / "shapa-guard.mjs"
    plugin.write_text(compile_(tree, "opencode")[0], encoding="utf-8")
    result = subprocess.run(["node", "--test", str(HERE / "opencode_bridge" / "shim.test.mjs")], capture_output=True, text=True,
                            env={"PATH": os.environ["PATH"], "SHAPA_TEST_PLUGIN": str(plugin), "HOME": str(tmp_path), "TMPDIR": str(tmp_path)},
                            timeout=120)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]


# --- the command -----------------------------------------------------------------------------------------------

def test_the_command_prints_each_harness_and_the_codex_fragment(tree, capsys):
    for harness in ("codex", "gemini"):
        assert policycmd.run(["compile", harness]) == 0
        assert "shapa hook pretool" in json.loads(capsys.readouterr().out)["hooks"][
            {"codex": "PreToolUse", "gemini": "BeforeTool"}[harness]][0]["hooks"][0]["command"]
    assert policycmd.run(["compile", "opencode"]) == 0
    assert "ShapaGuard" in capsys.readouterr().out
    g(tree, 'preset = "strict"\n')
    assert policycmd.run(["compile", "codex", "--toml"]) == 0
    assert 'sandbox_mode = "workspace-write"' in capsys.readouterr().out
    assert policycmd.run(["compile", "gemini", "--toml"]) == 2


def test_writing_the_opencode_plugin_is_the_operators_and_never_through_a_symlink(tree, tmp_path, monkeypatch, capsys):
    out = tmp_path / "shapa-guard.js"
    assert policycmd.run(["compile", "opencode", "--out", str(out)]) == 2 and not out.exists()
    monkeypatch.setattr(policycmd, "terminal", lambda: True)
    assert policycmd.run(["compile", "opencode", "--out", str(out)]) == 0
    assert "ShapaGuard" in out.read_text(encoding="utf-8")
    out.unlink()
    real = tmp_path / "real.js"
    real.write_text("x", encoding="utf-8")
    if sys.platform != "win32":
        os.symlink(real, out)
        assert policycmd.run(["compile", "opencode", "--out", str(out)]) == 2
        assert real.read_text(encoding="utf-8") == "x"


def test_the_opencode_plugin_carries_the_protected_paths_from_the_pack_and_the_global_wiki(tree):
    text, notes = compile_(tree, "opencode")
    assert '".shapa/shapa.toml"' in text and '".shapa/AGENTS.md"' in text
    assert json.dumps(str(tree.global_wiki / "shapa.toml")) in text
    assert any("shell" in n and "not seen" in n for n in notes)
