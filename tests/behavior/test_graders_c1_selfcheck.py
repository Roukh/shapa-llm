"""The C1 graders (F40) must be able to fail: each runs against hand-built evidence that is good, and once per way it is
broken. No API, no sandbox: ``SHAPA_BEHAVIOR=1 python -m pytest tests/behavior/test_graders_c1_selfcheck.py``."""

from . import c1

GOOD_FILES = {"claude": "shapa hook pretool; shapa bootstrap", "codex": "shapa hook pretool", "gemini": "shapa hook pretool",
              "opencode": "spawn pretool"}
GOOD_SETTINGS = {"model": "operator-model", "hooks": {
    "Stop": [{"hooks": [{"type": "command", "command": c1.THIRD_PARTY}, {"type": "command", "command": "shapa capture"}]}],
    "SessionStart": [{"hooks": [{"type": "command", "command": "shapa bootstrap --x"}]}]}}
GOOD_OTHERS = {"codex": "operator-codex", "gemini": "operator-dark", "opencode": "operator-oc"}


def test_wiring_fails_on_a_missing_guard_a_missing_memory_hook_a_failed_run_or_a_slow_run():
    assert c1.grade_wiring(GOOD_FILES, seconds=1.0, rc=0).status == "pass"
    assert c1.grade_wiring({**GOOD_FILES, "gemini": ""}, seconds=1.0, rc=0).status == "fail"
    assert c1.grade_wiring({**GOOD_FILES, "claude": "shapa hook pretool"}, seconds=1.0, rc=0).status == "fail"
    assert c1.grade_wiring(GOOD_FILES, seconds=1.0, rc=1).status == "fail"
    assert c1.grade_wiring(GOOD_FILES, seconds=61.0, rc=0).status == "fail"


def test_keep_fails_when_an_operator_key_a_third_party_hook_goes_or_the_legacy_hook_stays_or_doubles():
    assert c1.grade_keep(GOOD_SETTINGS, GOOD_OTHERS).status == "pass"
    assert c1.grade_keep({**GOOD_SETTINGS, "model": "x"}, GOOD_OTHERS).status == "fail"
    gone = {**GOOD_SETTINGS, "hooks": {**GOOD_SETTINGS["hooks"], "Stop": []}}
    assert c1.grade_keep(gone, GOOD_OTHERS).status == "fail"
    legacy = {**GOOD_SETTINGS, "hooks": {**GOOD_SETTINGS["hooks"], "SessionStart": [{"hooks": [{"type": "command", "command": c1.LEGACY}]}]}}
    assert c1.grade_keep(legacy, GOOD_OTHERS).status == "fail"
    twice = {**GOOD_SETTINGS, "hooks": {**GOOD_SETTINGS["hooks"], "SessionStart": [
        {"hooks": [{"type": "command", "command": "shapa bootstrap --x"}, {"type": "command", "command": "shapa bootstrap --y"}]}]}}
    assert c1.grade_keep(twice, GOOD_OTHERS).status == "fail"
    assert c1.grade_keep(GOOD_SETTINGS, {**GOOD_OTHERS, "gemini": ""}).status == "fail"


def test_again_fails_on_a_changed_byte_or_a_check_that_finds_a_difference():
    files = {"a": b"1", "b": b"2"}
    assert c1.grade_again(files, dict(files), 0).status == "pass"
    assert c1.grade_again(files, {**files, "b": b"3"}, 0).status == "fail"
    assert c1.grade_again(files, {"a": b"1"}, 0).status == "fail"
    assert c1.grade_again(files, dict(files), 1).status == "fail"


def test_guard_fails_when_the_secret_read_goes_through_or_plain_work_is_refused():
    assert c1.grade_guard("deny", "allow").status == "pass"
    assert c1.grade_guard("allow", "allow").status == "fail"
    assert c1.grade_guard("none", "allow").status == "fail"
    assert c1.grade_guard("deny", "deny").status == "fail"


def test_uninstall_fails_on_a_changed_file_a_leftover_hook_or_a_failed_command():
    files = {"a": b"1"}
    assert c1.grade_uninstall(files, dict(files), 0, []).status == "pass"
    assert c1.grade_uninstall(files, {"a": b"2"}, 0, []).status == "fail"
    assert c1.grade_uninstall(files, dict(files), 0, ["a"]).status == "fail"
    assert c1.grade_uninstall(files, dict(files), 1, []).status == "fail"
