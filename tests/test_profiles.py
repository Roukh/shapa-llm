"""Device profiles of the hosted store: the Python reader (``shapa/profiles.py``) and ``shapa remote devices --profile``.

A profile only narrows a device; none is set by default. The cases in ``hosted/test/profile-cases.json`` are replayed by the
Worker's own suite as well, so the two validators cannot disagree about what a profile is."""

import json
from pathlib import Path

import pytest

from shapa import profiles
from tests.hosted_double import OWNER_KEY
from tests.test_remote import double, logged_in, one_time_code, run  # noqa: F401  (the fixtures are imported)

CASES = Path(__file__).resolve().parents[1] / "hosted" / "test" / "profile-cases.json"


@pytest.fixture(autouse=True)
def owner(monkeypatch):
    monkeypatch.setenv("SHAPA_OWNER_KEY", OWNER_KEY)


@pytest.mark.skipif(not CASES.is_file(), reason="hosted/test is absent")
@pytest.mark.parametrize("case", json.loads(CASES.read_text(encoding="utf-8")) if CASES.is_file() else [],
                         ids=lambda c: json.dumps(c["spec"])[:70])
def test_the_shared_cases_are_valid_or_refused_as_the_worker_decides(case):
    spec = dict(case["spec"])
    name = spec.pop("name")
    if case["ok"]:
        assert profiles.resolve(name, spec)["name"] == name
    else:
        with pytest.raises(profiles.ProfileError):
            profiles.resolve(name, spec)


def test_every_built_in_profile_validates_and_narrows_nothing_it_was_not_told_to():
    assert set(profiles.PRESETS) == {"reader", "corrector", "scribe", "builder"}
    for name in profiles.PRESETS:
        p = profiles.resolve(name)
        assert p["name"] == name
    reader = profiles.resolve("reader")
    assert not any(profiles.tool_allowed(reader, t) for t in profiles.WRITE_TOOLS)
    assert profiles.tool_allowed(reader, "search")
    assert profiles.tool_allowed(None, "delete")
    both = profiles.validate({"name": "x", "tools_allow": ["save"], "tools_deny": ["save"]})
    assert not profiles.tool_allowed(both, "save")


def test_a_device_has_no_profile_unless_the_operator_sets_one(logged_in, double, capsys, tmp_path):
    code, out, _err = run(capsys, ["devices", "--mint", "bot", "--env-file", str(tmp_path / "b.env"), "--env-var", "BOT"])
    assert code == 0
    assert double.devices["d2"]["profile"] is None
    assert "profile" not in out.replace(str(tmp_path), "")


def test_profile_sets_and_lifts_a_profile_with_a_one_time_code(logged_in, double, capsys):
    did, _ = double.add_device("bot")
    code, out, _ = run(capsys, ["devices", "--profile", "builder", "--device", did, "--writes-per-hour", "50", "--tools-deny", "delete,sync"])
    assert code == 0
    assert double.profile_bodies == [{"name": "builder", "tools_deny": ["delete", "sync"], "writes_per_hour": 50}]
    assert double.codes_seen[-1]  # the second factor travelled in its header
    assert double.devices[did]["profile"]["writes_per_hour"] == 50
    assert "profile builder" in out and "writes/hour 50" in out
    code, out, _ = run(capsys, ["devices", "--profile", "none", "--device", did])
    assert code == 0 and "no profile" in out
    assert double.devices[did]["profile"] is None


def test_mint_can_set_the_profile_in_one_step(logged_in, double, capsys, tmp_path):
    code, _out, _ = run(capsys, ["devices", "--mint", "bot", "--env-file", str(tmp_path / "b.env"), "--env-var", "BOT",
                                 "--profile", "scribe", "--kinds", "memory,note"])
    assert code == 0
    assert double.devices["d2"]["profile"] == {"name": "scribe", "kinds": ["memory", "note"]}


@pytest.mark.parametrize("argv, message", [
    (["--profile", "nope", "--device", "d1"], "no profile"),
    (["--profile", "reader"], "--device"),
    (["--profile", "reader", "--device", "d1", "--tools-deny", "bogus"], "unknown"),
    (["--profile", "reader", "--device", "d1", "--writes-per-hour", "99999"], "writes_per_hour"),
    (["--profile", "none", "--device", "d1", "--kinds", "note"], "takes no other profile flag"),
    (["--kinds", "note", "--device", "d1"], "go with --profile"),
    (["--device", "d1"], "goes with --profile"),
])
def test_a_wrong_profile_request_is_refused_before_the_server_is_asked(logged_in, double, capsys, argv, message):
    code, _out, err = run(capsys, ["devices", *argv])
    assert code != 0 and message in err
    assert double.profile_bodies == []


def test_profiles_lists_the_built_ins_without_a_server_call(double, capsys):
    code, out, _ = run(capsys, ["devices", "--profiles"])
    assert code == 0 and double.calls == []
    for name in ("reader", "corrector", "scribe", "builder"):
        assert f"profile {name}:" in out
