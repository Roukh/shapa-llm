"""``shapa remote events``: the security events and, apart from them, the per-call log (``--calls``)."""

import json

import pytest

from tests.hosted_double import OWNER_KEY
from tests.test_remote import double, logged_in, one_time_code, run  # noqa: F401  (the fixtures are imported)

CALLS = [
    {"id": 3, "ts": "2026-12-11T10:02:00Z", "device": "d2", "tool": "save", "wiki": "global", "outcome": "quota",
     "code": "rate_limited", "detail": "this device's profile \"builder\" allows 2 writes an hour", "ip": "203.0.113.9",
     "country": "DE", "session": "", "token": "shp_leak"},
    {"id": 2, "ts": "2026-12-11T10:01:00Z", "device": "d2", "tool": "search", "wiki": "", "outcome": "ok", "code": "", "detail": "",
     "ip": "203.0.113.9", "country": "DE", "session": ""},
    {"id": 1, "ts": "2026-12-11T10:00:00Z", "device": "d3", "tool": "delete", "wiki": "shapa-llm", "outcome": "denied",
     "code": "forbidden", "detail": "x\nforged line", "ip": "203.0.113.7", "country": "", "session": ""},
]


@pytest.fixture(autouse=True)
def owner(monkeypatch):
    monkeypatch.setenv("SHAPA_OWNER_KEY", OWNER_KEY)


def test_calls_are_listed_from_their_own_route_and_the_security_events_are_left_alone(double, logged_in, capsys):
    double.call_log = CALLS
    double.events = [{"id": 1, "ts": "2026-12-11T09:00:00Z", "device": "", "event": "verify_failed", "ip": "", "country": "", "asn": "", "ua": "", "detail": "wrong code"}]
    code, out, _ = run(capsys, ["events", "--calls"])
    assert code == 0 and ("GET", "/admin/calls") in double.calls and ("GET", "/admin/events") not in double.calls
    lines = out.strip().splitlines()
    assert len(lines) == 3
    assert "save" in lines[0] and "quota rate_limited" in lines[0] and "allows 2 writes an hour" in lines[0]
    assert "search" in lines[1] and lines[1].rstrip().endswith("ok")
    assert "forged line" in lines[2] and "x forged line" in lines[2]  # a newline in a field is one line, never two
    code, out, _ = run(capsys, ["events"])
    assert "verify_failed" in out and "save" not in out


def test_calls_filter_by_device_and_outcome_and_limit_on_the_server(double, logged_in, capsys):
    double.call_log = CALLS
    code, out, _ = run(capsys, ["events", "--calls", "--device", "d2", "--outcome", "quota", "--limit", "7"])
    assert code == 0
    assert double.call_queries[-1] == {"limit": "7", "device": "d2", "outcome": "quota"}
    assert len(out.strip().splitlines()) == 1


def test_calls_json_keeps_only_the_known_fields(double, logged_in, capsys):
    double.call_log = CALLS
    code, out, err = run(capsys, ["events", "--calls", "--json"])
    rows = json.loads(out)
    assert code == 0 and [r["tool"] for r in rows] == ["save", "search", "delete"]
    assert all(set(r) == {"id", "ts", "device", "tool", "wiki", "outcome", "code", "detail", "ip", "country", "session"} for r in rows)
    assert "shp_leak" not in out + err and OWNER_KEY not in out + err


@pytest.mark.parametrize("argv, message", [
    (["events", "--outcome", "ok"], "--outcome goes with --calls"),
    (["events", "--calls", "--device", "not an id"], "not a device id"),
])
def test_a_wrong_calls_request_is_refused_before_the_server_is_asked(double, logged_in, capsys, argv, message):
    code, _out, err = run(capsys, argv)
    assert code != 0 and message in err
    assert ("GET", "/admin/calls") not in double.calls
