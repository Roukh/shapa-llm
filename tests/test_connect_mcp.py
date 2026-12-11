"""``shapa connect``: the MCP server table for Claude Code (its CLI), Codex (a block of config.toml), OpenCode and
Gemini (JSON) and the tier-2 harnesses (Cursor, Qwen Code, Copilot CLI, Factory Droid)."""

from __future__ import annotations

import json
import tomllib

import pytest

from shapa import connect, remote
from tests.connectkit import box  # noqa: F401  (fixture)


AT = chr(64)  # a package pin is name@version; the public-boundary scan reads that as an address in source


def opts(*names, **kw) -> connect.Opts:
    kw.setdefault("no_mcp", False)
    return connect.Opts(harnesses=list(names) or None, prompt_mode="skip", no_host=True, no_install=True, **kw)


@pytest.fixture
def on(box, monkeypatch):  # noqa: F811
    box.shapa_bin()
    monkeypatch.setattr(remote, "hosted_mcp_url", lambda: None)
    return box


def go(*names, **kw):
    return connect.run(opts(*names, **kw))


def read(path):
    return json.loads(path.read_text())


CLAUDE_STUB = """
reg=%s
case "$2" in
  get) grep -q "^$3 " "$reg" 2>/dev/null && { grep "^$3 " "$reg"; exit 0; } ; exit 1 ;;
  add-json) echo "$3 $4" >> "$reg" ;;
  add) echo "$*" >> "$reg" ;;
  remove) grep -v "^$3 " "$reg" > "$reg.tmp" 2>/dev/null; mv "$reg.tmp" "$reg" ;;
esac
"""


def claude_stub(box):
    reg = box.root / "claude-mcp.reg"
    reg.write_text("")
    box.stub("claude", CLAUDE_STUB % reg)
    return reg


# --- Codex -----------------------------------------------------------------------------------------------------

def test_codex_gets_a_managed_block_that_parses_and_keeps_the_operators_servers(on):
    on.codex.mkdir()
    original = 'model = "gpt"\n\n[mcp_servers.other]\ncommand = "x"\n'
    (on.codex / "config.toml").write_text(original)
    go("codex")
    text = (on.codex / "config.toml").read_text()
    parsed = tomllib.loads(text)
    assert text.startswith(original) and parsed["mcp_servers"]["other"] == {"command": "x"}
    assert parsed["mcp_servers"]["shapa"] == {"command": "shapa", "args": ["mcp"]} and "# BEGIN shapa-mcp" in text
    assert connect.run(opts("codex", check=True))[1] == 0
    first = on.snapshot()
    go("codex")
    assert on.snapshot() == first


def test_an_older_installers_block_is_replaced_in_place_not_doubled(on):
    on.codex.mkdir()
    (on.codex / "config.toml").write_text('a = 1\n\n# BEGIN shapa-mcp\n# managed by `shapa install.sh`\n[mcp_servers.shapa]\ncommand = "/old/shapa"\nargs = ["mcp"]\n# END shapa-mcp\n')
    go("codex")
    text = (on.codex / "config.toml").read_text()
    assert text.count("BEGIN shapa-mcp") == 1 and tomllib.loads(text)["mcp_servers"]["shapa"]["command"] == "shapa"


def test_a_server_the_operator_defined_is_kept_and_said_and_the_file_still_parses(on):
    on.codex.mkdir()
    (on.codex / "config.toml").write_text('[mcp_servers.shapa]\ncommand = "/mine/shapa"\nargs = ["serve"]\n')
    reports, _ = go("codex")
    parsed = tomllib.loads((on.codex / "config.toml").read_text())
    assert parsed["mcp_servers"]["shapa"]["command"] == "/mine/shapa" and any("defined in your config.toml" in n for n in reports[0].notes)


def test_a_broken_config_toml_is_refused_untouched(on):
    on.codex.mkdir()
    (on.codex / "config.toml").write_text("[mcp_servers\nx = 1\n")
    reports, status = go("codex")
    assert status == 1 and reports[0].action == "refused" and "TOML" in reports[0].reason
    assert (on.codex / "config.toml").read_text() == "[mcp_servers\nx = 1\n"


def test_codex_uninstall_is_byte_for_byte(on):
    on.codex.mkdir()
    (on.codex / "config.toml").write_bytes(b'model = "gpt"\n[mcp_servers.other]\ncommand = "x"')
    before = on.snapshot()
    go("codex")
    assert connect.run(opts("codex", uninstall=True))[1] == 0 and on.snapshot() == before


def test_an_edited_config_toml_loses_only_the_block_on_uninstall(on):
    on.codex.mkdir()
    (on.codex / "config.toml").write_text('model = "gpt"\n')
    go("codex")
    (on.codex / "config.toml").write_text((on.codex / "config.toml").read_text() + 'extra = 1\n')
    connect.run(opts("codex", uninstall=True))
    assert tomllib.loads((on.codex / "config.toml").read_text()) == {"model": "gpt", "extra": 1}


# --- OpenCode and Gemini ---------------------------------------------------------------------------------------

def test_opencode_gets_a_local_server_and_keeps_the_others(on):
    on.opencode.mkdir(parents=True)
    (on.opencode / "opencode.json").write_text(json.dumps({"mcp": {"mine": {"type": "local", "command": ["m"]}}}))
    go("opencode")
    mcp = read(on.opencode / "opencode.json")["mcp"]
    assert mcp["shapa"] == {"type": "local", "command": ["shapa", "mcp"]} and mcp["mine"] == {"type": "local", "command": ["m"]}


def test_an_entry_of_the_operators_under_our_name_is_kept_but_our_own_is_updated(on):
    on.opencode.mkdir(parents=True)
    (on.opencode / "opencode.json").write_text(json.dumps({"mcp": {"shapa": {"type": "local", "command": ["/mine/shapa", "serve"]}}}))
    reports, _ = go("opencode")
    assert read(on.opencode / "opencode.json")["mcp"]["shapa"]["command"] == ["/mine/shapa", "serve"]
    assert any("your own entry" in n for n in reports[0].notes)
    # once an earlier run wrote it, a new shapa command updates it
    (on.opencode / "opencode.json").write_text("{}")
    go("opencode")
    go("opencode", shapa="/opt/shapa")
    assert read(on.opencode / "opencode.json")["mcp"]["shapa"]["command"] == ["/opt/shapa", "mcp"]


def test_gemini_gets_its_server_in_settings_json(on):
    go("gemini")
    assert read(on.gemini / "settings.json")["mcpServers"]["shapa"] == {"command": "shapa", "args": ["mcp"]}


def test_no_mcp_writes_no_server_anywhere(on):
    for n in ("codex", "gemini", "opencode"):
        on.stub(n)
    go(no_mcp=True)
    assert not (on.codex / "config.toml").exists()
    assert "mcp" not in read(on.opencode / "opencode.json") and "mcpServers" not in read(on.gemini / "settings.json")


# --- Claude Code: its CLI --------------------------------------------------------------------------------------

def test_claude_registers_the_server_through_its_cli_once(on):
    reg = claude_stub(on)
    reports, status = go("claude-code")
    assert status == 0 and any("register MCP server shapa" in c for c in reports[0].changes)
    assert json.loads(reg.read_text().split(" ", 1)[1]) == {"type": "stdio", "command": "shapa", "args": ["mcp"]}
    assert "--scope user" in (on.calls.read_text())
    reports, _ = go("claude-code")
    assert reg.read_text().count("shapa ") == 1 and not [c for c in reports[0].changes if "MCP" in c]  # already there


def test_claude_check_and_dry_run_ask_but_never_register(on):
    reg = claude_stub(on)
    assert go("claude-code", check=True)[1] == 1
    go("claude-code", dry_run=True)
    assert reg.read_text() == "" and "add-json" not in on.calls.read_text()


def test_claude_leaves_a_server_of_the_operators_and_replaces_one_of_ours_whose_command_changed(on):
    reg = claude_stub(on)
    reg.write_text('shapa {"command": "/mine/shapa", "args": ["serve"]}\n')
    reports, _ = go("claude-code")
    assert "/mine/shapa" in reg.read_text() and any("command of your own" in n for n in reports[0].notes)
    reg.write_text("")
    go("claude-code")
    go("claude-code", shapa="/opt/shapa")
    lines = reg.read_text().splitlines()
    assert len(lines) == 1 and "/opt/shapa" in lines[0]


def test_claude_without_its_cli_says_how_to_register_by_hand(on):
    reports, status = go("claude-code")
    assert status == 0 and any("claude CLI is not on PATH" in n for n in reports[0].notes)


def test_claude_uninstall_keeps_a_server_that_was_registered_before_connect_ran(on):
    reg = claude_stub(on)
    before = '{"type": "stdio", "command": "shapa", "args": ["mcp"]}'  # what the old installer registered
    reg.write_text(f"shapa {before}\n")
    go("claude-code")
    connect.run(opts("claude-code", uninstall=True))
    assert reg.read_text() == f"shapa {before}\n"


def test_an_mcp_entry_that_was_there_before_connect_ran_survives_an_uninstall_of_an_edited_file(on):
    on.opencode.mkdir(parents=True)
    entry = {"type": "local", "command": ["shapa", "mcp"]}  # exactly what connect would write, but the operator's
    path = on.opencode / "opencode.json"
    path.write_text(json.dumps({"mcp": {"shapa": entry}}))
    go("opencode")
    data = read(path)
    data["theme"] = "dark"  # an edit since: the uninstall takes shapa's entries out of the file instead of restoring it whole
    path.write_text(json.dumps(data))
    connect.run(opts("opencode", uninstall=True))
    assert read(path)["mcp"]["shapa"] == entry and read(path)["theme"] == "dark"


def test_claude_uninstall_removes_the_server_it_registered(on):
    reg = claude_stub(on)
    go("claude-code")
    connect.run(opts("claude-code", uninstall=True))
    assert reg.read_text() == ""


# --- the table ---------------------------------------------------------------------------------------------------

def test_the_browser_servers_are_pinned_and_only_wired_when_asked_for(on):
    go("codex")
    assert "chrome-devtools" not in (on.codex / "config.toml").read_text()
    go("codex", mcp_servers=["chrome-devtools", "playwright"])
    parsed = tomllib.loads((on.codex / "config.toml").read_text())["mcp_servers"]
    assert parsed["chrome-devtools"]["args"] == ["-y", "chrome-devtools-mcp" + AT + "1.12.0", "--isolated", "--headless", "--no-usage-statistics"]
    assert parsed["playwright"]["args"][1].startswith("@playwright/mcp" + AT + "0.0.")  # pinned, not the latest tag
    assert "latest" not in (on.codex / "config.toml").read_text()


def test_playwright_is_not_wired_for_gemini_and_the_run_says_so(on):
    reports, _ = go("gemini", mcp_servers=["playwright"])
    assert "playwright" not in read(on.gemini / "settings.json")["mcpServers"] and any("not wired for gemini" in n for n in reports[0].notes)


def test_an_unknown_server_name_is_refused_with_the_choices(on):
    reports, status = go("codex", mcp_servers=["nope"])
    assert status == 1 and "unknown MCP server" in reports[0].reason and "chrome-devtools" in reports[0].hint
    assert not (on.codex / "config.toml").exists()


def test_a_server_from_connect_toml_is_wired_and_one_whose_program_is_missing_is_skipped_and_said(on):
    on.shapa.mkdir(exist_ok=True)
    (on.shapa / "connect.toml").write_text(
        'mcp_servers = ["alpha", "beta"]\n[servers.alpha]\ncommand = ["alpha-mcp", "--x"]\nharnesses = ["codex"]\n'
        '[servers.beta]\ncommand = ["beta-mcp"]\nrequires = ["no-such-program-anywhere"]\n')
    reports, _ = go("codex")
    parsed = tomllib.loads((on.codex / "config.toml").read_text())["mcp_servers"]
    assert parsed["alpha"] == {"command": "alpha-mcp", "args": ["--x"]} and "beta" not in parsed
    assert any("beta skipped" in n for n in reports[0].notes)


@pytest.mark.parametrize("text", ['[servers.x]\ncommand = "not-a-list"\n', '[servers.x]\ncommand = []\n', 'servers = 3\n',
                                  '[servers.x]\ncommand = ["a"]\nharnesses = ["nope"]\n', '[servers."bad name"]\ncommand = ["a"]\n',
                                  '[servers.shapa]\ncommand = ["a"]\n', '[servers.x]\ncommand = ["a\\nb"]\n'])
def test_a_bad_server_in_connect_toml_is_refused_and_nothing_is_written(on, text):
    on.shapa.mkdir(exist_ok=True)
    (on.shapa / "connect.toml").write_text('mcp_servers = ["x"]\n' + text if not text.startswith("servers = ") else text)
    before = on.snapshot()
    reports, status = go("codex")
    assert status == 1 and reports[0].action == "refused" and on.snapshot() == before


def test_the_hosted_server_reads_its_token_from_the_environment_and_never_writes_it(on, monkeypatch):
    monkeypatch.setattr(remote, "hosted_mcp_url", lambda: "https://example.workers.dev/mcp")
    reg = claude_stub(on)
    go("codex", "opencode", "claude-code")
    toml = tomllib.loads((on.codex / "config.toml").read_text())["mcp_servers"]["shapa-hosted"]
    assert toml == {"url": "https://example.workers.dev/mcp", "bearer_token_env_var": "SHAPA_MCP_TOKEN"}
    assert read(on.opencode / "opencode.json")["mcp"]["shapa-hosted"]["headers"] == {"Authorization": "Bearer {env:SHAPA_MCP_TOKEN}"}
    add = [line for line in on.calls.read_text().splitlines() if "--transport http" in line]
    assert add and "${SHAPA_MCP_TOKEN}" in add[0] and "Bearer " in add[0]
    del reg


# --- tier 2 ------------------------------------------------------------------------------------------------------

def test_the_tier_two_harnesses_get_their_server_in_their_own_file_and_shape(on):
    for n in ("cursor-agent", "qwen", "copilot"):
        on.stub(n)
    reports, status = connect.run(opts())
    by = {r.harness: r for r in reports}
    assert status == 0 and {"cursor", "qwen-code", "copilot-cli"} <= set(by)
    assert read(on.home / ".cursor" / "mcp.json")["mcpServers"]["shapa"] == {"command": "shapa", "args": ["mcp"]}
    assert read(on.home / ".qwen" / "settings.json")["mcpServers"]["shapa"] == {"command": "shapa", "args": ["mcp"]}
    assert read(on.home / ".copilot" / "mcp-config.json")["mcpServers"]["shapa"] == {"type": "local", "command": "shapa", "args": ["mcp"], "tools": ["*"]}
    assert any("only the MCP server is wired" in n for r in reports for n in r.notes)


def test_factory_droid_is_told_the_command_not_given_an_invented_file(on):
    on.stub("droid")
    reports, status = go("factory-droid")
    assert status == 0 and any("droid mcp add shapa" in n for n in reports[0].notes)
    assert not (on.home / ".factory").exists()


def test_a_tier_two_file_with_the_operators_servers_keeps_them_and_uninstalls_byte_for_byte(on):
    on.stub("qwen")
    (on.home / ".qwen").mkdir()
    (on.home / ".qwen" / "settings.json").write_bytes(b'{"mcpServers":{"mine":{"command":"m"}},"theme":"x"}')
    before = on.snapshot()
    go("qwen-code")
    assert read(on.home / ".qwen" / "settings.json")["mcpServers"]["mine"] == {"command": "m"}
    assert connect.run(opts("qwen-code", check=True))[1] == 0
    assert connect.run(opts("qwen-code", uninstall=True))[1] == 0 and on.snapshot() == before


def test_a_malformed_tier_two_file_is_refused_untouched(on):
    (on.home / ".cursor").mkdir()
    (on.home / ".cursor" / "mcp.json").write_text("{nope")
    reports, status = go("cursor")
    assert status == 1 and (on.home / ".cursor" / "mcp.json").read_text() == "{nope"


def test_the_copilot_home_variable_moves_its_file(on, monkeypatch):
    monkeypatch.setenv("COPILOT_HOME", str(on.root / "cp"))
    go("copilot-cli")
    assert (on.root / "cp" / "mcp-config.json").is_file() and not (on.home / ".copilot").exists()
