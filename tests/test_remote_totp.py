"""``shapa remote totp|reverify|events`` and the one-time code every access-granting admin call carries."""

import json

import pytest

from shapa import remote
from tests.hosted_double import OWNER_KEY, TOTP_CODE, TOTP_SEED
from tests.test_remote import double, logged_in, one_time_code, run  # noqa: F401  (the fixtures are imported)


@pytest.fixture(autouse=True)
def owner(monkeypatch):
    monkeypatch.setenv("SHAPA_OWNER_KEY", OWNER_KEY)


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(remote, "_is_tty", lambda: True)


def test_enroll_prints_the_uri_once_on_a_terminal_and_confirms_the_first_code(double, logged_in, capsys, tty):
    code, out, err = run(capsys, ["totp", "enroll"])
    assert code == 0, err
    assert "otpauth://totp/shapa" in out and "digits=6" in out and "period=30" in out and "SHA-1" in out
    assert "enrolled" in out.splitlines()[-1]
    assert OWNER_KEY not in out + err
    assert double.totp == {"enrolled": True, "pending": False}
    assert ("POST", "/admin/totp/confirm") in double.calls


def test_enroll_refuses_a_pipe_or_a_file_so_the_seed_is_never_logged(double, logged_in, capsys):
    code, out, err = run(capsys, ["totp", "enroll"])
    assert code == 1
    assert TOTP_SEED not in out + err
    assert "terminal" in err
    assert ("POST", "/admin/totp/enroll") not in double.calls  # nothing was started


def test_a_second_enrolment_sends_the_current_code(double, logged_in, capsys, tty):
    double.totp = {"enrolled": True, "pending": False}
    code, out, err = run(capsys, ["totp", "enroll"])
    assert code == 0, err
    assert TOTP_CODE in double.codes_seen


def test_a_wrong_first_code_leaves_the_enrolment_pending_and_says_how_to_retry(double, logged_in, capsys, tty, monkeypatch):
    monkeypatch.setenv("SHAPA_TOTP_CODE", "000000")

    def no_prompt(*_a, **_k):
        raise EOFError

    monkeypatch.setattr(remote.getpass, "getpass", no_prompt)  # the wrong code from the environment is not asked for again
    code, out, err = run(capsys, ["totp", "enroll"])
    assert code == 2 and "SHAPA_TOTP_CODE" in err  # no terminal to ask the next code on: the variable to set is named
    assert double.totp == {"enrolled": False, "pending": True}
    assert TOTP_SEED not in err


def test_status_names_no_seed(double, logged_in, capsys):
    code, out, err = run(capsys, ["totp", "status"])
    assert code == 0
    assert "enrolled: False" in out and "server key set: True" in out
    assert TOTP_SEED not in out + err


def test_every_access_granting_call_carries_a_code_in_a_header_never_in_the_url_or_body(double, logged_in, capsys, tmp_path):
    env = tmp_path / "agent.env"
    assert run(capsys, ["devices", "--mint", "agent", "--env-file", str(env), "--env-var", "T"])[0] == 0
    assert run(capsys, ["devices", "--reverify", "d1"])[0] == 0
    assert run(capsys, ["reverify"])[0] == 0
    assert run(capsys, ["devices", "--revoke-all"])[0] == 0
    assert double.codes_seen == [TOTP_CODE] * 4
    assert all(TOTP_CODE not in path for _m, path in double.calls)


def test_a_missing_or_malformed_code_stops_before_the_server_is_asked(double, logged_in, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SHAPA_TOTP_CODE", "12ab56")
    code, out, err = run(capsys, ["devices", "--revoke-all"])
    assert code == 1 and "6 digits" in err
    assert ("POST", "/admin/revoke-all") not in double.calls
    assert not any(d["revoked"] for d in double.devices.values())


def test_there_is_no_way_to_pass_the_code_on_the_command_line(double):
    with pytest.raises(SystemExit):
        remote.run(["devices", "--revoke-all", "--totp", "123456"])
    with pytest.raises(SystemExit):
        remote.run(["totp", "enroll", "123456"])


def test_a_code_with_a_space_or_dash_is_cleaned(double, logged_in, capsys, monkeypatch):
    monkeypatch.setenv("SHAPA_TOTP_CODE", "123 456")
    assert run(capsys, ["devices", "--revoke-all"])[0] == 0


def test_revoke_all_says_how_many_and_stops_every_token(double, logged_in, capsys):
    code, out, _ = run(capsys, ["devices", "--revoke-all"])
    assert code == 0 and "revoked 1 device" in out
    assert all(d["revoked"] for d in double.devices.values())


def test_delete_client_revokes_its_grants(double, logged_in, capsys):
    double.devices["d1"]["client_id"] = "client-1"
    code, out, _ = run(capsys, ["devices", "--delete-client", "client-1"])
    assert code == 0 and "1 grant(s) revoked" in out
    assert ("DELETE", "/admin/clients/client-1") in double.calls
    assert run(capsys, ["devices", "--delete-client", "bad id with spaces"])[0] == 1


def test_the_device_list_shows_when_a_check_runs_out_or_that_it_never_ran(double, logged_in, capsys):
    double.devices["d1"]["verify_expires"] = "2099-01-15T00:00:00Z"
    double.devices["d2"] = {"id": "d2", "name": "grant", "scopes": ["read"], "revoked": False, "token": "x", "reach": "full"}
    code, out, _ = run(capsys, ["devices"])
    assert "verified until 2099-01-15T00:00:00Z" in out
    assert "NOT VERIFIED" in out.splitlines()[1]


def test_events_lists_the_audit_log_as_text_and_as_json_without_inventing_fields(double, logged_in, capsys):
    double.events = [
        {"id": 2, "ts": "2026-12-10T10:00:00Z", "device": "d1", "event": "verify", "ip": "203.0.113.5", "country": "DE", "asn": "64500", "ua": "x", "detail": "laptop", "token": "shp_leak"},
        {"id": 1, "ts": "2026-12-10T09:00:00Z", "device": "", "event": "verify_failed", "ip": "203.0.113.6", "country": "", "asn": "", "ua": "", "detail": "wrong or used one-time code"},
    ]
    code, out, _ = run(capsys, ["events", "--limit", "5"])
    assert code == 0
    assert "verify" in out and "203.0.113.5 DE AS64500" in out and "laptop" in out
    code, out, _ = run(capsys, ["events", "--json"])
    rows = json.loads(out)
    assert [r["event"] for r in rows] == ["verify", "verify_failed"]
    assert all(set(r) == {"id", "ts", "device", "event", "ip", "country", "asn", "ua", "detail"} for r in rows)
    assert "shp_leak" not in out
    assert ("GET", "/admin/events") in double.calls


def test_events_json_and_status_json_never_carry_the_seed_or_the_owner_key(double, logged_in, capsys, tty):
    run(capsys, ["totp", "enroll"])
    code, out, err = run(capsys, ["events", "--json"])
    assert TOTP_SEED not in out + err and OWNER_KEY not in out + err


def test_the_401_hint_names_the_reverify_command():
    from shapa.remotehttp import Client

    client = Client("https://hosted.example", "tok-0123456789", transport=lambda *a: (401, {}, b'{"error":{"code":"unauthorized","message":"verification lapsed"}}'))
    with pytest.raises(remote.RemoteError) as e:
        client.request("GET", "/v1/whoami")
    assert "shapa remote reverify" in str(e.value) and "verification lapsed" in str(e.value)


# --- a device refused from a new place: the owner sees the place and confirms it before a code is sent --------------------

def _waiting(double, place="BR|64500"):
    double.devices["d1"]["pending_place"] = place


def test_reverify_shows_the_waiting_place_and_sends_exactly_that_one(double, logged_in, capsys, monkeypatch):
    _waiting(double)
    monkeypatch.setattr(remote, "_confirm", lambda prompt: True)
    code, out, err = run(capsys, ["reverify"])
    assert code == 0, err
    assert "country BR" in out and "network AS64500" in out
    assert double.reverify_bodies == ["BR|64500"]
    assert double.codes_seen == [TOTP_CODE]
    assert double.devices["d1"]["pending_place"] == ""


def test_declining_the_place_sends_neither_the_code_nor_a_request(double, logged_in, capsys, monkeypatch):
    _waiting(double)
    monkeypatch.setattr(remote, "_confirm", lambda prompt: False)
    code, out, _ = run(capsys, ["devices", "--reverify", "d1"])
    assert code == 1 and "not verified" in out
    assert double.codes_seen == []
    assert not any(path.endswith("/reverify") for _m, path in double.calls)


def test_no_terminal_means_no_confirmation_and_nothing_is_sent(double, logged_in, capsys, monkeypatch):
    _waiting(double)

    def eof(_prompt=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    code, _out, err = run(capsys, ["reverify"])
    assert code == 1 and "terminal" in err
    assert double.codes_seen == [] and double.reverify_bodies == []


def test_a_place_that_changed_after_it_was_shown_is_refused_by_the_server(double, logged_in, capsys, monkeypatch):
    _waiting(double)

    def confirm_then_it_changes(_prompt):
        double.devices["d1"]["pending_place"] = "CN|1234"  # another place turns up while the owner reads the prompt
        return True

    monkeypatch.setattr(remote, "_confirm", confirm_then_it_changes)
    code, _out, err = run(capsys, ["reverify"])
    assert code == 1 and "not the one you confirmed" in err
    assert double.reverify_bodies == ["BR|64500"]
    assert double.devices["d1"]["pending_place"] == "CN|1234" and not double.devices["d1"].get("verified")


def test_a_device_with_no_waiting_place_asks_nothing(double, logged_in, capsys, monkeypatch):
    monkeypatch.setattr(remote, "_confirm", lambda prompt: pytest.fail("no place waits: nothing to confirm"))
    code, out, err = run(capsys, ["reverify"])
    assert code == 0, err
    assert double.reverify_bodies == [""]


def test_a_malformed_place_from_the_server_is_refused_before_any_prompt(double, logged_in, capsys, monkeypatch):
    _waiting(double, "BR 64500\x1b[31m")
    monkeypatch.setattr(remote, "_confirm", lambda prompt: pytest.fail("never shown"))
    code, out, err = run(capsys, ["reverify"])
    assert code == 1 and "\x1b" not in out + err
    assert double.reverify_bodies == []


def test_a_first_enrolment_needs_the_owner_key_alone_and_asks_for_no_code(double, logged_in, capsys, tty, monkeypatch):
    monkeypatch.delenv("SHAPA_TOTP_CODE", raising=False)
    monkeypatch.setattr(remote.getpass, "getpass", lambda *_a, **_k: pytest.fail("a first enrolment asks no code"))
    monkeypatch.setattr(remote, "_totp_code", lambda prompt="": TOTP_CODE if "First" in prompt else pytest.fail(prompt))
    code, out, err = run(capsys, ["totp", "enroll"])
    assert code == 0, err
    assert double.codes_seen == [] and double.totp == {"enrolled": True, "pending": False}
