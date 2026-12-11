"""The session gates (F43) and `shapa connect` (F40) together, with nothing stubbed: a Claude Code settings file that still
holds the earlier runtime's gate scripts is connected by the real command, against the real `shapa hook` subcommands, in a
temp HOME. The legacy gates must give way to the session gates once each, the guard hook must be there, the operator's own
hooks must stay, and `--uninstall` must put the bytes back."""

from __future__ import annotations

import json

import pytest

from shapa import connecthooks
from tests.connectkit import box, hook_commands  # noqa: F401  (fixture)
from tests.test_connect_legacy import KEPT, LEGACY, RT, legacy_commands, settings_with

FLAGS = ("--harness", "claude-code", "--prompt-mode", "skip", "--no-host", "--no-mcp", "--no-install")
GATES = {"SubagentStart": "hook subagent-start --harness claude",
         "SubagentStop": "hook subagent-stop --harness claude",
         "Stop": "hook stop --harness claude"}
GATES_ON = '[gates]\nskills = "on"\nlearn = "on"\nreply = "on"\n'


@pytest.fixture
def old_runtime(box):  # noqa: F811
    """A machine wired by the earlier runtime: its gate scripts at a synthetic path, beside hooks that are not its own."""
    box.shapa_bin()
    box.claude.mkdir()
    path = box.claude / "settings.json"
    path.write_text(json.dumps(settings_with(legacy_commands() + KEPT), indent=2) + "\n", encoding="utf-8")
    return box, path


def every_command(settings: dict) -> list[str]:
    return [c for event in settings["hooks"] for c in hook_commands(settings, event)]


def occurrences(settings: dict, event: str, needle: str) -> int:
    return sum(needle in c for c in hook_commands(settings, event))


def test_connect_replaces_the_legacy_gates_with_the_session_gates_once_and_uninstall_restores_the_bytes(old_runtime):
    box, path = old_runtime  # noqa: F811
    (box.shapa / "memory" / "shapa.toml").write_text(GATES_ON, encoding="utf-8")  # every preset leaves the gates off
    original = path.read_bytes()

    box.connect(*FLAGS, check=True)
    settings = box.settings()
    commands = every_command(settings)

    assert not [c for c in commands if connecthooks.is_legacy_script(c)], commands
    assert not [c for c in commands if any(f"{RT}/{name}" in c for name in LEGACY)], commands
    for event, needle in GATES.items():
        assert occurrences(settings, event, needle) == 1, (event, hook_commands(settings, event))
    assert occurrences(settings, "PreToolUse", "hook pretool --harness claude") == 1, hook_commands(settings, "PreToolUse")
    for event, _matcher, command in KEPT:  # the operator's own hooks, and the rest of the file, stay
        assert command in hook_commands(settings, event), (event, command)
    assert settings["model"] == "operator-model"

    after = path.read_bytes()
    box.connect(*FLAGS, check=True)
    assert path.read_bytes() == after, "a second run changed the file"
    assert box.connect(*FLAGS, "--check").returncode == 0
    settings = box.settings()
    for event, needle in GATES.items():
        assert occurrences(settings, event, needle) == 1, (event, "after a second run")

    box.connect(*FLAGS, "--uninstall", check=True)
    assert path.read_bytes() == original


def test_the_legacy_gates_stay_while_the_session_gates_are_off(old_runtime):
    """The gates are off in every preset: nothing replaces the earlier runtime's scripts, so connect must not take them
    out and leave an agent with no gate at all."""
    box, path = old_runtime  # noqa: F811
    box.connect(*FLAGS, check=True)
    settings = box.settings()
    commands = every_command(settings)
    for name in ("build_rule.py", "audit_queue.py", "learn.py", "learn_apply.py"):
        assert [c for c in commands if f"{RT}/{name}" in c], f"{name} was removed with no session gate to replace it"
    for event, needle in GATES.items():
        assert occurrences(settings, event, needle) == 0, (event, hook_commands(settings, event))
    assert occurrences(settings, "PreToolUse", "hook pretool --harness claude") == 1
