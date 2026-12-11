"""The hook scripts of the earlier, separate runtime (skill gate, audit queue, learn directive, reply check, transcript)
are legacy once shapa does the same itself: ``shapa connect`` replaces them, leaves every other third-party hook alone,
and ``--uninstall`` brings the original bytes back."""

from __future__ import annotations

import json

import pytest

from shapa import connect, connecthooks
from tests.connectkit import box, hook_commands  # noqa: F401  (fixture)

RT = "/opt/old-runtime/scripts/runtime"
LEGACY = ("build_rule.py", "agent_transcript.py", "audit_queue.py", "learn.py", "learn_apply.py")
#: (event, matcher, script): where the earlier runtime wired each of its legacy scripts.
LEGACY_HOOKS = [
    ("SessionStart", "startup|resume|clear|compact", "build_rule.py"),
    ("SessionStart", "startup|resume|clear|compact", "learn.py"),
    ("Stop", "", "learn.py"),
    ("Stop", "", "agent_transcript.py"),
    ("PreToolUse", "Agent|Task", "build_rule.py"),
    ("SubagentStart", "", "build_rule.py"),
    ("SubagentStop", "", "build_rule.py"),
    ("SubagentStop", "", "learn.py"),
    ("SubagentStop", "", "audit_queue.py"),
    ("PostToolUse", "Bash", "build_rule.py"),
    ("PostToolUse", "Skill", "learn.py"),
    ("PostToolUse", "Skill", "learn_apply.py"),
]
#: Third-party hooks that must stay: other scripts of the same runtime, an unrelated learn.py, a plain program, a mixed command.
KEPT = [
    ("SessionStart", "startup", f"python3 {RT}/ignore.py --session-start"),
    ("SessionStart", "startup", f"python3 {RT}/prune.py --session-start"),
    ("Stop", "", f"python3 {RT}/reap.py --stop"),
    ("PreToolUse", "Bash|Read", f"python3 {RT}/guard.py"),
    ("PostToolUse", "mcp__.*", f"python3 {RT}/mcp_redact.py"),
    ("WorktreeCreate", "", f"python3 {RT}/worktree_create.py"),
    ("Stop", "", "python3 /home/someone/notes/learn.py"),
    ("SessionEnd", "", f"in=$(cat); printf '%s' \"$in\" | shapa remote sync --hook; printf '%s' \"$in\" | python3 {RT}/pr_digest.py"),
    ("Stop", "", "my-notifier --done"),
]


def settings_with(hooks):
    table: dict[str, list] = {}
    for event, matcher, command in hooks:
        group = {"hooks": [{"type": "command", "command": command, "timeout": 5}]}
        if matcher:
            group = {"matcher": matcher, **group}
        table.setdefault(event, []).append(group)
    return {"model": "operator-model", "hooks": table}


def legacy_commands():
    return [(e, m, f"python3 {RT}/{s}") for e, m, s in LEGACY_HOOKS]


@pytest.fixture
def on(box):  # noqa: F811
    box.shapa_bin()
    box.claude.mkdir()
    return box


def write(box, data):  # noqa: F811
    path = box.claude / "settings.json"
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path


def test_every_legacy_script_goes_and_each_event_ends_with_one_shapa_entry_per_hook(on):
    write(on, settings_with(legacy_commands() + KEPT))
    reports, status = connect.run(connect.Opts(harnesses=["claude-code"], prompt_mode="skip", no_host=True, no_mcp=True, no_install=True))
    assert status == 0, reports
    settings = on.settings()
    every = [c for ev in settings["hooks"] for c in hook_commands(settings, ev)]
    assert not [c for c in every if connecthooks.is_legacy_script(c)], every
    assert not [c for c in every if any(f"{RT}/{name}" in c for name in LEGACY)], every
    for event in {e for e, _m, _s in LEGACY_HOOKS}:
        shapa = [c for c in hook_commands(settings, event) if connecthooks.is_managed(c)]
        assert len(shapa) == len(set(shapa)), f"{event}: a shapa hook twice: {shapa}"
        assert shapa, f"{event}: no shapa hook"
    assert settings["model"] == "operator-model"
    note = next(n for r in reports for n in r.notes if "legacy hook" in n)
    assert "12" in note


def test_every_other_third_party_hook_is_left_alone(on):
    write(on, settings_with(legacy_commands() + KEPT))
    connect.run(connect.Opts(harnesses=["claude-code"], prompt_mode="skip", no_host=True, no_mcp=True, no_install=True))
    settings = on.settings()
    for event, _matcher, command in KEPT:
        assert command in hook_commands(settings, event), (event, command)


def test_a_second_run_changes_nothing_and_check_is_clean(on):
    write(on, settings_with(legacy_commands() + KEPT))
    opts = dict(harnesses=["claude-code"], prompt_mode="skip", no_host=True, no_mcp=True, no_install=True)
    connect.run(connect.Opts(**opts))
    after = (on.claude / "settings.json").read_bytes()
    connect.run(connect.Opts(**opts))
    assert (on.claude / "settings.json").read_bytes() == after
    assert connect.run(connect.Opts(check=True, **opts))[1] == 0


def test_uninstall_restores_the_original_bytes_and_the_legacy_hooks(on):
    path = write(on, settings_with(legacy_commands() + KEPT))
    original = path.read_bytes()
    opts = dict(harnesses=["claude-code"], prompt_mode="skip", no_host=True, no_mcp=True, no_install=True)
    connect.run(connect.Opts(**opts))
    assert path.read_bytes() != original
    reports, status = connect.run(connect.Opts(uninstall=True, **opts))
    assert status == 0, reports
    assert path.read_bytes() == original


def test_uninstall_of_an_edited_file_removes_shapas_hooks_and_does_not_touch_a_legacy_script_the_operator_put_back(on):
    path = write(on, settings_with(KEPT))
    opts = dict(harnesses=["claude-code"], prompt_mode="skip", no_host=True, no_mcp=True, no_install=True)
    connect.run(connect.Opts(**opts))
    data = json.loads(path.read_text())
    data["hooks"].setdefault("Stop", []).append({"hooks": [{"type": "command", "command": f"python3 {RT}/learn.py"}]})
    path.write_text(json.dumps(data, indent=2) + "\n")  # an edit after connect: the byte restore cannot apply
    connect.run(connect.Opts(uninstall=True, **opts))
    left = json.loads(path.read_text())
    assert f"python3 {RT}/learn.py" in hook_commands(left, "Stop")
    assert not [c for ev in left["hooks"] for c in hook_commands(left, ev) if connecthooks.is_managed(c)]


@pytest.mark.parametrize("command,legacy", [
    (f"python3 {RT}/learn.py 5", True),
    (f"python3 {RT}/learn_apply.py --x", True),
    (f"python3 -u {RT}/audit_queue.py", True),
    (f"in=$(cat); printf '%s' \"$in\" | python3 {RT}/agent_transcript.py", True),
    (f"python3 {RT}/learn_extra.py", False),
    (f"python3 {RT}/ignore.py", False),
    ("python3 /home/someone/learn.py", False),
    ("python3 /opt/scripts/learn.py", False),
    (f"python3 {RT}/learn.py && my-tool", False),
    (f"bash {RT}/learn.py", False),
    ("learn.py", False),
])
def test_the_legacy_test_reads_the_script_by_its_folder_and_name(command, legacy):
    assert connecthooks.is_legacy_script(command) is legacy
