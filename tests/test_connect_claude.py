"""``shapa connect`` for Claude Code: what the compiled policy and the session hooks write into the user-level
settings, what is removed (legacy, doubled and prune hooks), what must survive, and the order of the sync hook."""

from __future__ import annotations

import json
import subprocess

import pytest

from shapa import connect, connecthooks
from tests.connectkit import box, hook_commands  # noqa: F401  (fixture)


def opts(**kw) -> connect.Opts:
    kw.setdefault("harnesses", ["claude-code"])
    return connect.Opts(prompt_mode="skip", no_host=True, no_mcp=True, no_install=True, **kw)


@pytest.fixture
def on(box):  # noqa: F811
    box.shapa_bin()
    return box


def go(**kw):
    return connect.run(opts(**kw))


def seed(box, data=None, raw=None):
    box.claude.mkdir(exist_ok=True)
    (box.claude / "settings.json").write_text(raw if raw is not None else json.dumps(data, indent=2) + "\n")


def all_commands(settings):
    return [c for ev in settings.get("hooks", {}) for c in hook_commands(settings, ev)]


# --- a fresh install --------------------------------------------------------------------------------------------

def test_a_fresh_install_wires_the_guard_the_sandbox_the_denies_and_the_memory_hooks(on):
    reports, status = go()
    s = on.settings()
    assert status == 0 and reports[0].action == "wired"
    [guard] = [h for g in s["hooks"]["PreToolUse"] for h in g["hooks"] if "hook pretool" in h["command"]]
    assert guard["command"] == "shapa hook pretool --harness claude" and guard["onFailure"] == "block"
    assert s["sandbox"]["enabled"] is True
    deny = s["permissions"]["deny"]
    for home in ("~/.ssh", "~/.aws", "~/.kube", "~/.netrc", "~/.npmrc"):  # the credential folders, from the pack
        assert f"Read({home})" in deny
    assert any(".env" in d for d in deny) and any("settings.json" in d for d in deny)
    wanted = {"SessionStart": ["bootstrap", "ledger hook-start", "commit --hook"], "UserPromptSubmit": ["fetch", "correction", "serial --hook", "reload --hook", "scope --hook"],
              "Stop": ["capture"], "SubagentStop": ["capture"], "SubagentStart": ["reload --hook"], "PostToolUse": ["ledger hook-posttool", "hook posttool"],
              "SessionEnd": ["commit --hook"]}
    for event, parts in wanted.items():
        text = "\n".join(hook_commands(s, event))
        for part in parts:
            assert part in text, (event, part)


def test_no_hook_ever_runs_prune(on):
    go()
    assert not [c for c in all_commands(on.settings()) if "--prune" in c or " maintain" in c]


def test_the_sync_hook_is_wired_and_runs_before_the_session_start_it_reports(on, tmp_path):
    go()
    start = hook_commands(on.settings(), "SessionStart")[0]
    log = tmp_path / "order.log"
    stub = on.bin / "shapa"
    stub.write_text(f"#!/bin/sh\necho \"$* <<$(cat)>>\" >> {log}\n")
    subprocess.run(["sh", "-c", start], input='{"source":"compact"}', text=True, env=on.env(), check=True, timeout=20)
    lines = log.read_text().splitlines()
    assert lines[0].startswith("remote sync --hook") and lines[1].startswith("bootstrap")
    assert all('<<{"source":"compact"}>>' in line for line in lines)  # both read the hook payload
    assert "SHAPA_SERVE_AUTOSTART=1" in start


def test_only_the_syncs_own_output_is_discarded(on):
    """The sync's line would come ahead of the session start's JSON (its `SYNC:` line reaches the session through bootstrap,
    from last-hook.json); every other hook says what it did where the harness reads it."""
    go()
    for command in all_commands(on.settings()):
        for call in command.split(";"):
            quiet = ">/dev/null" in call.replace(" ", "") or "2>&1" in call
            assert quiet == ("shapa remote sync --hook" in call), call


def test_no_auto_commit_leaves_out_both_commit_hooks(on):
    go(no_auto_commit=True)
    assert not [c for c in all_commands(on.settings()) if "commit --hook" in c]
    assert any("remote sync --hook" in c for c in hook_commands(on.settings(), "SessionEnd"))


# --- the policy decides the guard -------------------------------------------------------------------------------

def policy(box, text):
    wiki = box.shapa / "memory"
    wiki.mkdir(parents=True, exist_ok=True)
    (wiki / "AGENTS.md").write_text("# marker\n")
    (wiki / "shapa.toml").write_text(text)


def test_a_policy_that_lets_the_guard_fail_open_drops_the_block_switch(on):
    policy(on, '[hooks]\nfail = "open"\n')
    go()
    [guard] = [h for g in on.settings()["hooks"]["PreToolUse"] for h in g["hooks"] if "hook pretool" in h["command"]]
    assert "onFailure" not in guard


def test_a_policy_with_the_guard_off_wires_no_guard_and_no_posttool_but_still_the_memory_hooks(on):
    policy(on, 'preset = "off"\n')
    go()
    cmds = all_commands(on.settings())
    assert not [c for c in cmds if "hook pretool" in c or "hook posttool" in c]
    assert any("bootstrap" in c for c in cmds)


def test_a_policy_that_cannot_be_compiled_refuses_and_writes_nothing(on):
    policy(on, '[guard]\nmode = "warn"\n')
    seed(on, {"model": "x"})
    before = on.snapshot()
    reports, status = go()
    assert status == 1 and reports[0].action == "refused" and "warn" in reports[0].reason
    assert on.snapshot() == before


# --- what must survive ------------------------------------------------------------------------------------------

OPERATOR = {
    "model": "opus", "theme": "dark", "env": {"CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"},
    "enabledPlugins": {"x@y": True}, "deniedMcpServers": [{"serverName": "claude.ai Gmail"}],
    "permissions": {"deny": ["Bash(cat ~/.aws/*)"], "allow": ["Bash(git status)"]},
    "sandbox": {"network": {"allowedDomains": ["github.com"]}, "filesystem": {"allowWrite": ["~/.cache/uv"]}},
    "hooks": {"SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "~/bin/agent-state.sh session"}]}],
              "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/opt/audit/log-tool.sh"}]}]},
}


def test_operator_owned_keys_and_third_party_hooks_survive(on):
    seed(on, OPERATOR)
    go()
    s = on.settings()
    for key in ("model", "theme", "env", "enabledPlugins", "deniedMcpServers"):
        assert s[key] == OPERATOR[key]
    assert s["permissions"]["deny"][0] == "Bash(cat ~/.aws/*)" and s["permissions"]["allow"][0] == "Bash(git status)"  # theirs first
    assert s["sandbox"]["network"] == {"allowedDomains": ["github.com"]} and "~/.cache/uv" in s["sandbox"]["filesystem"]["allowWrite"]
    assert "~/bin/agent-state.sh session" in hook_commands(s, "SessionStart")
    assert "/opt/audit/log-tool.sh" in hook_commands(s, "PreToolUse")


def test_the_formatting_of_the_operators_file_is_kept(on):
    seed(on, raw='{\n\t"model": "x"\n}\n')
    go()
    text = (on.claude / "settings.json").read_text()
    assert text.startswith('{\n\t"model": "x",') and text.endswith("}\n")


# --- legacy, doubled and prune hooks ----------------------------------------------------------------------------

DOUBLED = {"hooks": {
    "SessionStart": [
        {"matcher": "", "hooks": [{"type": "command", "command": "command -v shapa >/dev/null && shapa remote sync --hook; shapa bootstrap || true"}]},
        {"matcher": "", "hooks": [{"type": "command", "command": "SHAPA_SERVE_AUTOSTART=1 /home/u/.local/bin/shapa bootstrap"}]},
        {"matcher": "", "hooks": [{"type": "command", "command": "shapa ledger hook-start"}, {"type": "command", "command": "shapa ledger hook-start || true"}]},
        {"matcher": "", "hooks": [{"type": "command", "command": "python3 scripts/runtime/guard_legacy.py --session-start"}]},
    ],
    "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "shapa capture"}, {"type": "command", "command": "shapa maintain --prune"},
                                         {"type": "command", "command": "shapa capture ; shapa maintain --prune"}]},
             {"matcher": "", "hooks": [{"type": "command", "command": "python3 -m shapa capture"}]}],
    "UserPromptSubmit": [{"matcher": "", "hooks": [{"type": "command", "command": "shapa fetch"}, {"type": "command", "command": "shapa fetch"}]}],
    "PostToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "shapa ledger hook-posttool"}, {"type": "http", "url": "https://example.com/h"}]}],
}}


def count(settings, needle):
    return len([c for c in all_commands(settings) if needle in c])


def test_doubled_wrapped_and_retargeted_shapa_hooks_collapse_to_one_each(on):
    seed(on, DOUBLED)
    reports, _ = go()
    s = on.settings()
    assert count(s, "bootstrap") == 1 and count(s, "ledger hook-start") == 1 and count(s, "fetch") == 1
    assert hook_commands(s, "Stop").count("shapa capture") == 0 and count(s, "capture") == 2  # Stop (chained with the sync) and SubagentStop
    assert count(s, "ledger hook-posttool") == 1
    assert {"type": "http", "url": "https://example.com/h"} in [h for g in s["hooks"]["PostToolUse"] for h in g["hooks"]]  # another kind of hook stays


def test_prune_hooks_are_removed_whatever_their_spelling_and_the_operator_is_told(on):
    seed(on, DOUBLED)
    reports, _ = go()
    assert not [c for c in all_commands(on.settings()) if "--prune" in c]
    assert any("prune hook" in n for n in reports[0].notes)


def test_a_legacy_hook_goes_only_when_the_operator_named_it(on):
    seed(on, DOUBLED)
    go()
    assert count(on.settings(), "guard_legacy.py") == 1  # unmanaged: kept
    go(legacy=["guard_legacy.py"])
    assert count(on.settings(), "guard_legacy.py") == 0
    on.shapa.mkdir(exist_ok=True)
    seed(on, {"hooks": {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "python3 /srv/old/reap_old.py --stop"}]}]}})
    (on.shapa / "connect.toml").write_text('legacy_hooks = ["reap_old.py"]\n')
    reports, _ = go()
    assert count(on.settings(), "reap_old.py") == 0 and any("legacy" in n for n in reports[0].notes)


def test_a_command_that_mixes_shapa_with_another_program_is_kept_and_said(on):
    mixed = "shapa remote sync --hook && /opt/x/prune_scratch.sh --session-end"
    seed(on, {"hooks": {"SessionEnd": [{"matcher": "", "hooks": [{"type": "command", "command": mixed}]}]}})
    reports, _ = go()
    assert mixed in hook_commands(on.settings(), "SessionEnd") and any("mixes shapa" in n for n in reports[0].notes)


def test_shapa_commands_that_are_not_hooks_are_not_ours(on):
    other = "shapa serial set T5"
    seed(on, {"hooks": {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": other}]}]}})
    go()
    assert other in hook_commands(on.settings(), "Stop")


def test_a_second_run_writes_nothing_and_check_is_clean(on):
    seed(on, DOUBLED | {"model": "x"})
    go()
    first = on.snapshot()
    reports, status = go()
    assert status == 0 and reports[0].action == "unchanged" and on.snapshot() == first
    assert go(check=True)[1] == 0


def test_check_finds_a_hook_that_no_longer_resolves(on):
    go()
    (on.bin / "shapa").unlink()
    _, status = connect.run(opts(check=True, shapa="shapa"))
    assert status == 1


# --- the shapa invocation ---------------------------------------------------------------------------------------

def test_an_absolute_shapa_with_a_space_in_its_path_is_used_everywhere_and_replaced_later(on):
    exe = on.root / "my tools" / "shapa"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    quoted = f"'{exe}'"
    go(shapa=quoted)
    cmds = all_commands(on.settings())
    assert cmds and all(c.startswith(("in=$(cat)", quoted, "SHAPA_SERVE_AUTOSTART=1")) or f"| {quoted}" in c for c in cmds)
    assert not [c for c in cmds if connecthooks.parse(c).owned and "shapa " in c.replace(quoted, "") and quoted not in c]
    assert connecthooks.is_managed(cmds[0])
    go()  # back to the one on PATH: every command is rewritten, none doubled
    s = on.settings()
    assert count(s, "bootstrap") == 1 and not [c for c in all_commands(s) if "my tools" in c]


# --- refusals ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["{ not json", "[1, 2]", '{"hooks": []}', '{"hooks": {"Stop": {}}}', '{"hooks": {"Stop": [3]}}',
                                 "// c\n{}", '{"permissions": []}'])
def test_a_malformed_settings_file_is_refused_untouched(on, raw):
    seed(on, raw=raw)
    reports, status = go()
    assert status == 1 and reports[0].action == "refused" and reports[0].hint
    assert (on.claude / "settings.json").read_text() == raw and not list(on.claude.glob("*.shapa-bak"))


def test_a_settings_file_over_a_megabyte_is_refused(on):
    seed(on, raw='{"x": "' + "a" * (1024 * 1024 + 10) + '"}')
    reports, status = go()
    assert status == 1 and "1 MB" in reports[0].reason


# --- uninstall --------------------------------------------------------------------------------------------------

def test_uninstall_restores_the_operators_file_byte_for_byte_including_its_old_hooks(on):
    seed(on, raw=json.dumps(DOUBLED | {"model": "x"}, separators=(",", ":")))
    before = on.snapshot()
    go()
    assert on.snapshot() != before
    reports, status = connect.run(opts(uninstall=True))
    assert status == 0 and on.snapshot() == before


def test_uninstall_of_a_fresh_install_leaves_no_file_and_no_folder_connect_made(on):
    before = on.snapshot()
    go()
    connect.run(opts(uninstall=True))
    assert on.snapshot() == before and not on.claude.exists()


def test_uninstall_after_an_edit_takes_out_only_shapas_hooks(on):
    seed(on, OPERATOR)
    go()
    s = on.settings()
    s["model"] = "haiku"
    (on.claude / "settings.json").write_text(json.dumps(s, indent=2) + "\n")
    reports, status = connect.run(opts(uninstall=True))
    after = on.settings()
    assert status == 0 and after["model"] == "haiku"
    assert not [c for c in all_commands(after) if connecthooks.parse(c).owned]
    assert "/opt/audit/log-tool.sh" in hook_commands(after, "PreToolUse")
    assert any("permission rules" in n for r in reports for n in r.notes)


# --- with the system prompt, the usual way --------------------------------------------------------------------

def test_connect_with_the_prompt_is_one_install_and_uninstalls_byte_for_byte(on):
    seed(on, raw='{"model":   "x"}')
    (on.claude / "CLAUDE.md").write_bytes(b"# my notes\nbe kind\n")
    before = on.snapshot()
    reports, status = connect.run(connect.Opts(harnesses=["claude"], no_host=True, no_install=True))
    assert status == 0 and reports[0].action == "wired"
    assert "shapa-harness" in (on.claude / "CLAUDE.md").read_text() and (on.shapa / "prompts" / "claude-code.md").is_file()
    assert any(c.startswith("prompt:") for c in reports[0].changes)
    assert connect.run(connect.Opts(harnesses=["claude"], no_host=True, no_install=True, check=True))[1] == 0
    first = on.snapshot()
    assert connect.run(connect.Opts(harnesses=["claude"], no_host=True, no_install=True))[1] == 0
    assert on.snapshot() == first  # a second run: no diff at all
    reports, status = connect.run(connect.Opts(harnesses=["claude"], no_host=True, no_install=True, uninstall=True))
    assert status == 0 and on.snapshot() == before


def test_the_scope_hook_is_the_one_the_scope_module_names_once_for_the_tools_and_once_for_the_prompt(on):
    from shapa import scope

    go()
    s = on.settings()
    pre = [(g["matcher"], h["command"]) for g in s["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert (scope.HOOK_TOOLS, scope.HOOK_COMMAND) in pre and pre.count((scope.HOOK_TOOLS, scope.HOOK_COMMAND)) == 1
    assert hook_commands(s, "UserPromptSubmit").count(scope.HOOK_COMMAND) == 1


def test_the_prune_pattern_connect_removes_is_the_one_doctor_flags(on):
    from shapa import status

    forms = ["shapa maintain --prune", "/home/u/.local/bin/shapa maintain --prune", "python3 -m shapa maintain --prune",
             "SHAPA_MEMORY=/x/wiki shapa maintain --prune", "shapa maintain --verbose --prune", "shapa capture ; shapa maintain --prune"]
    lookalikes = ["shapa maintain --dry-run", "shapa maintain --prune --dry-run", "shapa maintain --pruned", "echo shapa maintain",
                  "/opt/other/tool maintain --prune"]
    for form in forms:
        assert status.is_prune_command(form) and connecthooks.is_prune(form), form
    for other in lookalikes:
        assert not status.is_prune_command(other) and not connecthooks.is_prune(other), other


def test_connect_wires_each_stop_hook_to_the_event_it_answers_and_none_of_them_to_the_other(on):
    """J315: with the gates on, `hook stop` is on Stop only, the subagent gates on SubagentStart/SubagentStop and the
    parent's notice on the Agent tool's PostToolUse; capture (a no-op for a subagent's payload) is on both stops, and a
    second run changes nothing."""
    policy(on, '[gates]\nskills = "on"\nlearn = "on"\nreply = "on"\n')
    go()
    s = on.settings()

    def at(event):
        return [(g.get("matcher", ""), h["command"]) for g in s["hooks"].get(event, []) for h in g["hooks"]]

    assert ("", "shapa hook stop --harness claude") in at("Stop")
    assert ("", "shapa hook subagent-stop --harness claude") in at("SubagentStop")
    assert ("", "shapa hook subagent-start --harness claude") in at("SubagentStart")
    assert ("Agent|Task", "shapa hook subagent-notice --harness claude") in at("PostToolUse")
    for event, commands in s["hooks"].items():
        for group in commands:
            for h in group["hooks"]:
                c = h["command"]
                assert ("hook stop" in c) <= (event == "Stop"), (event, c)
                assert ("hook subagent-stop" in c) <= (event == "SubagentStop"), (event, c)
                assert ("hook subagent-notice" in c) <= (event == "PostToolUse"), (event, c)
    first = on.snapshot()
    go()
    assert on.snapshot() == first


# --- gh runs outside the sandbox, behind the guard (J307) ----------------------------------------------------------

GH = "~/.config/gh"


def test_no_sandboxed_command_and_no_tool_reads_or_writes_the_gh_config_folder(on):
    """The folder holds the token file. gh is not a sandbox exception of the compile's own making: the sandbox hides the
    folder like every other credential folder, so a sandboxed process can neither read nor rewrite it."""
    go()
    s = on.settings()
    fs = s["sandbox"]["filesystem"]
    assert GH in fs["denyRead"] and f"Read({GH})" in s["permissions"]["deny"] and f"Read({GH}/**)" in s["permissions"]["deny"]
    for key in ("allowRead", "allowWrite"):
        assert not [e for e in fs.get(key, []) if "config/gh" in e], key
    first = on.snapshot()
    go()
    assert on.snapshot() == first


def test_the_compile_never_excludes_gh_on_its_own(on):
    go()
    assert not [e for e in on.settings()["sandbox"].get("excludedCommands", []) if e.split(" ")[0] == "gh"]


def test_an_allow_that_opens_the_gh_folder_is_dropped_whoever_wrote_it_and_the_rest_stays(on):
    """An allowWrite or allowRead naming the folder (the operator's, or one an earlier compile wrote) would let a sandboxed
    command at the token file: both go, with a note, and an unrelated allow stays."""
    seed(on, {"sandbox": {"filesystem": {"allowWrite": [GH, "~/work"], "allowRead": [GH, "~/books"], "denyRead": ["~/mine"]}}})
    reports, _ = go()
    fs = on.settings()["sandbox"]["filesystem"]
    assert fs["allowWrite"] == ["~/work"] and fs["allowRead"] == ["~/books"]
    assert GH in fs["denyRead"] and "~/mine" in fs["denyRead"]
    assert any("config/gh" in n and "read allow" in n for n in reports[0].notes)
    assert any("config/gh" in n and "write allow" in n for n in reports[0].notes)
    first = on.snapshot()
    go()
    assert on.snapshot() == first


def test_gh_is_excluded_from_the_sandbox_only_when_the_operators_policy_lists_it_and_the_guard_stays_in_front(on):
    policy(on, '[sandbox]\nexcluded_commands = ["gh"]\n')
    go()
    s = on.settings()
    assert [e for e in s["sandbox"]["excludedCommands"] if e in ("gh", "gh *")] == ["gh", "gh *"]
    [guard] = [h for g in s["hooks"]["PreToolUse"] for h in g["hooks"] if "hook pretool" in h["command"]]
    assert guard["command"] == "shapa hook pretool --harness claude"
    assert GH in s["sandbox"]["filesystem"]["denyRead"]  # excluded commands run outside the sandbox; the folder stays hidden inside it
    first = on.snapshot()
    go()
    assert on.snapshot() == first


def test_the_operators_one_line_policy_set_is_what_makes_connect_exclude_gh(on, monkeypatch):
    """`shapa policy set sandbox.excluded_commands gh --layer global`, then `shapa connect --harness claude-code`."""
    from shapa import policycmd

    monkeypatch.setattr(policycmd, "refuse_unless_operator", lambda: None)  # the terminal check is the operator's own line
    policy(on, 'preset = "standard"\n')
    policycmd.set_value("sandbox.excluded_commands", "gh", layer="global", cwd=on.shapa)
    go()
    assert [e for e in on.settings()["sandbox"]["excludedCommands"] if e in ("gh", "gh *")] == ["gh", "gh *"]
