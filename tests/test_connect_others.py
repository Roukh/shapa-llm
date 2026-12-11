"""``shapa connect`` for Codex, OpenCode and Gemini CLI: the guard, the session hooks where their envelope allows, the
response style, the third-party entries that must stay, and the gaps the run says out loud."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from shapa import connect
from tests.connectkit import box, hook_commands  # noqa: F401  (fixture)


def opts(*names, **kw) -> connect.Opts:
    return connect.Opts(harnesses=list(names) or None, prompt_mode="skip", no_host=True, no_mcp=True, no_install=True, **kw)


@pytest.fixture
def on(box):  # noqa: F811
    box.shapa_bin()
    return box


def go(*names, **kw):
    return connect.run(opts(*names, **kw))


def wiki(box, **files):
    w = box.shapa / "memory"
    w.mkdir(parents=True, exist_ok=True)
    (w / "AGENTS.md").write_text("# marker\n")
    for name, text in files.items():
        (w / name).write_text(text)
    return w


def style(box, text="Answer in short plain sentences.\n"):
    wiki(box, **{"response-style.md": text})


def policy(box, text):
    wiki(box, **{"shapa.toml": text})


def read(path):
    return json.loads(path.read_text())


THIRD = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "~/bin/agent-state.sh session"}]}],
                   "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/opt/audit/log-tool.sh"}]}]}}


# --- Codex -----------------------------------------------------------------------------------------------------

def test_codex_gets_the_blocking_guard_the_session_hooks_and_a_trust_reminder(on):
    reports, status = go("codex")
    s = read(on.codex / "hooks.json")
    assert status == 0 and reports[0].action == "wired"
    [guard] = [h for g in s["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert guard["command"] == "shapa hook pretool --harness codex" and guard["onFailure"] == "block"
    assert "bootstrap" in hook_commands(s, "SessionStart")[0] and "remote sync --hook" in hook_commands(s, "SessionStart")[0]
    assert "shapa capture" in hook_commands(s, "Stop")[0]
    assert [g for ev in s["hooks"].values() for g in ev if g.get("matcher") == ""] == []  # no empty matcher key
    assert any("/hooks" in n and "hash" in n for n in reports[0].notes)


def test_codex_keeps_third_party_hooks_and_collapses_doubled_shapa_ones(on):
    seed = json.loads(json.dumps(THIRD))
    seed["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "shapa capture"},
                                        {"type": "command", "command": "shapa maintain --prune"}]}]
    on.codex.mkdir()
    (on.codex / "hooks.json").write_text(json.dumps(seed))
    go("codex")
    go("codex")
    s = read(on.codex / "hooks.json")
    assert "~/bin/agent-state.sh session" in hook_commands(s, "SessionStart")
    assert "/opt/audit/log-tool.sh" in hook_commands(s, "PreToolUse")
    assert sum("capture" in c for c in hook_commands(s, "Stop")) == 1
    assert not [c for ev in s["hooks"] for c in hook_commands(s, ev) if "--prune" in c]


def test_codex_agents_md_carries_the_response_style_as_its_own_block_and_follows_the_note(on):
    style(on)
    on.codex.mkdir()
    (on.codex / "AGENTS.md").write_text("my codex notes\n")
    go("codex")
    text = (on.codex / "AGENTS.md").read_text()
    assert text.startswith("my codex notes\n") and "BEGIN shapa-style" in text and "short plain sentences" in text
    go("codex")
    assert (on.codex / "AGENTS.md").read_text() == text  # idempotent
    (on.shapa / "memory" / "response-style.md").unlink()
    go("codex")
    assert (on.codex / "AGENTS.md").read_text() == "my codex notes\n"  # the note is gone, so is the block


def test_a_wiki_without_a_style_note_adds_no_block_and_creates_no_agents_md(on):
    go("codex")
    assert not (on.codex / "AGENTS.md").exists()


def test_the_response_style_is_read_without_its_frontmatter_and_cut(on):
    style(on, "---\nid: x\n---\nBe brief.\n")
    assert connect.response_style() == "Be brief."
    style(on, "x" * 30_000)
    assert len(connect.response_style()) < 20_100 and connect.response_style().endswith("(cut)")


def test_codex_uninstall_is_byte_for_byte(on):
    style(on)
    on.codex.mkdir()
    (on.codex / "hooks.json").write_bytes(b'{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"shapa capture"}]}]}}')
    (on.codex / "AGENTS.md").write_bytes(b"my notes")
    before = on.snapshot()
    go("codex")
    assert on.snapshot() != before
    assert connect.run(opts("codex", uninstall=True))[1] == 0
    assert on.snapshot() == before


# --- Gemini ----------------------------------------------------------------------------------------------------

def test_gemini_gets_the_guard_with_its_name_and_the_session_hooks_in_milliseconds(on):
    reports, status = go("gemini")
    s = read(on.gemini / "settings.json")
    assert status == 0 and s["hooks"]["BeforeTool"][0]["hooks"][0]["name"] == "shapa-guard"
    assert s["hooksConfig"]["enabled"] is True
    start = s["hooks"]["SessionStart"][0]["hooks"][0]
    assert start["timeout"] == 60_000 and start["name"] == "shapa-session-start" and "bootstrap" in start["command"]
    assert s["hooks"]["SessionEnd"][0]["hooks"][0]["command"] == "shapa commit --hook"
    assert any("fail open" in n or "stop or subagent" in n for n in reports[0].notes)


def test_gemini_keeps_the_operators_keys_and_mcp_servers_and_gets_the_style_block(on):
    style(on)
    on.gemini.mkdir()
    (on.gemini / "settings.json").write_text(json.dumps({"theme": "x", "mcpServers": {"other": {"command": "o"}}, **THIRD}, indent=2))
    (on.gemini / "GEMINI.md").write_text("gemini notes\n")
    go("gemini")
    s = read(on.gemini / "settings.json")
    assert s["theme"] == "x" and s["mcpServers"] == {"other": {"command": "o"}}
    assert "~/bin/agent-state.sh session" in hook_commands(s, "SessionStart")
    assert "BEGIN shapa-style" in (on.gemini / "GEMINI.md").read_text()
    assert connect.run(opts("gemini", check=True))[1] == 0


# --- OpenCode --------------------------------------------------------------------------------------------------

def test_the_opencode_plugin_and_deny_entries_go_after_the_operators_and_nothing_is_replaced(on):
    on.opencode.mkdir(parents=True)
    (on.opencode / "opencode.json").write_text(json.dumps({"theme": "dark", "permission": {"edit": {"*": "ask"}, "bash": {"git *": "allow"}}}))
    reports, status = go("opencode")
    plugin = (on.opencode / "plugin" / "shapa-guard.js").read_text()
    assert status == 0 and "ShapaGuard" in plugin and 'const COMMAND = "shapa";' in plugin
    cfg = read(on.opencode / "opencode.json")
    assert cfg["theme"] == "dark" and list(cfg["permission"]["edit"])[0] == "*" and cfg["permission"]["edit"]["*"] == "ask"
    assert cfg["permission"]["edit"]["**/shapa.toml"] == "deny" and cfg["permission"]["bash"]["git *"] == "allow"
    assert cfg["permission"]["bash"]["shapa policy set*"] == "deny"
    assert any("no memory hooks" in n for n in reports[0].notes)


def test_an_operator_permission_that_is_one_value_is_left_and_said(on):
    on.opencode.mkdir(parents=True)
    (on.opencode / "opencode.json").write_text(json.dumps({"permission": "ask"}))
    reports, _ = go("opencode")
    assert read(on.opencode / "opencode.json") == {"permission": "ask"} and any("single value" in n for n in reports[0].notes)
    (on.opencode / "opencode.json").write_text(json.dumps({"permission": {"edit": "allow"}}))
    reports, _ = go("opencode")
    assert read(on.opencode / "opencode.json")["permission"]["edit"] == "allow" and any("permission.edit" in n for n in reports[0].notes)


def test_the_plugin_runs_the_shapa_the_hooks_use(on):
    go("opencode", shapa="python3 -m shapa")
    path = on.opencode / "plugin" / "shapa-guard.js"
    plugin = path.read_text()
    assert 'const COMMAND = "python3";' in plugin and '"-m", "shapa", "hook", "pretool", "--harness", "opencode"' in plugin
    node = shutil.which("node")
    if node:
        r = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_with_the_guard_off_an_old_plugin_goes_and_no_deny_entries_are_added(on):
    go("opencode")
    assert (on.opencode / "plugin" / "shapa-guard.js").is_file()
    policy(on, 'preset = "off"\n')
    go("opencode")
    assert not (on.opencode / "plugin" / "shapa-guard.js").exists()


def test_a_plugin_the_operator_wrote_under_another_name_is_never_touched(on):
    (on.opencode / "plugin").mkdir(parents=True)
    (on.opencode / "plugin" / "mine.js").write_text("export const Mine = async () => ({})\n")
    go("opencode")
    policy(on, 'preset = "off"\n')
    go("opencode")
    assert (on.opencode / "plugin" / "mine.js").read_text().startswith("export const Mine")


def test_uninstall_is_byte_for_byte_and_after_an_edit_removes_only_shapas_entries(on):
    on.opencode.mkdir(parents=True)
    (on.opencode / "opencode.json").write_bytes(b'{"theme":"dark","permission":{"edit":{"*":"ask"}}}')
    before = on.snapshot()
    go("opencode")
    assert connect.run(opts("opencode", uninstall=True))[1] == 0 and on.snapshot() == before
    go("opencode")
    cfg = read(on.opencode / "opencode.json")
    cfg["theme"] = "light"
    (on.opencode / "opencode.json").write_text(json.dumps(cfg, indent=2))
    assert connect.run(opts("opencode", uninstall=True))[1] == 0
    assert read(on.opencode / "opencode.json") == {"theme": "light", "permission": {"edit": {"*": "ask"}}}
    assert not (on.opencode / "plugin" / "shapa-guard.js").exists()


@pytest.mark.parametrize("name,raw", [("codex", "{nope"), ("gemini", "[]"), ("opencode", "// c\n{}")])
def test_a_malformed_config_is_refused_with_a_way_out_and_left_alone(on, name, raw):
    target = {"codex": on.codex / "hooks.json", "gemini": on.gemini / "settings.json", "opencode": on.opencode / "opencode.json"}[name]
    target.parent.mkdir(parents=True)
    target.write_text(raw)
    reports, status = go(name)
    assert status == 1 and reports[0].action == "refused" and reports[0].hint and target.read_text() == raw


def test_all_three_at_once_each_wired_and_a_second_run_is_clean(on):
    for name in ("codex", "gemini", "opencode"):
        on.stub(name)
    common = {"prompt_mode": "skip", "no_host": True, "no_mcp": True, "no_install": True}
    reports, status = connect.run(connect.Opts(**common))
    assert status == 0 and {r.harness for r in reports} == {"codex", "gemini", "opencode"}
    assert connect.run(connect.Opts(check=True, **common))[1] == 0
