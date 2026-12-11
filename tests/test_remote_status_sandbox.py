"""``shapa remote status`` inside an agent sandbox: the device token file is read-denied there by design, so the
command says what it can tell (a login is stored, its token is present and not readable here) and its exit code tells
logged in (0), logged out or the server not answering (1) and unreadable here (2) apart."""

import json
import os
import sys

import pytest

from shapa import remote, remotehttp, syncstate
from tests.test_remote import URL, double, logged_in, one_time_code, run  # noqa: F401

SECRET = "shp_d1_" + "t0ken" * 8


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*a):
        raise AssertionError("the status check must not reach the server without a readable token")

    monkeypatch.setattr(remote, "TRANSPORT", refuse)


def token_path():
    return syncstate.remote_dir() / syncstate.TOKEN_NAME


def store(token_text):
    syncstate.save_credentials(syncstate.Credentials(URL, "laptop", "d1", SECRET))
    if token_text is None:
        token_path().unlink()
    else:
        token_path().write_text(token_text, encoding="utf-8")


@pytest.mark.parametrize("how", ["empty", "devnull"])
def test_a_token_the_sandbox_masks_is_reported_as_present_and_not_readable_here(wikis, capsys, no_network, how):
    store("")
    if how == "devnull":
        token_path().unlink()
        if sys.platform == "win32":
            pytest.skip("no /dev/null")
        os.symlink("/dev/null", token_path())
    code, out, err = run(capsys, ["status", "--check", "--cwd", str(wikis.repo)])
    assert code == 2
    assert "logged in as laptop (d1) at https://hosted.example (token present, not readable here)" in out
    assert "server: not checked" in out and SECRET not in out + err


def test_a_token_that_cannot_be_opened_is_the_same(wikis, capsys, no_network, monkeypatch):
    store(SECRET + "\n")
    real = type(token_path()).read_text

    def denied(self, *a, **kw):
        if self.name == syncstate.TOKEN_NAME:
            raise PermissionError(13, "denied")
        return real(self, *a, **kw)

    monkeypatch.setattr(type(token_path()), "read_text", denied)
    assert syncstate.load_credentials() is None
    code, out, _ = run(capsys, ["status", "--check", "--cwd", str(wikis.repo)])
    assert code == 2 and "not readable here" in out and SECRET not in out


def test_status_without_check_still_exits_0_and_says_so(wikis, capsys, no_network):
    store("")
    code, out, _ = run(capsys, ["status", "--cwd", str(wikis.repo)])
    assert code == 0 and "token present, not readable here" in out


def test_the_json_names_the_login_and_the_token_state_and_never_the_token(wikis, capsys, no_network):
    store("")
    code, out, _ = run(capsys, ["status", "--check", "--json", "--cwd", str(wikis.repo)])
    data = json.loads(out)
    assert code == 2 and data["logged_in"] is True and data["login"] == "token-unreadable"
    assert data["token"] == "present, not readable here" and data["server"] == "not checked"
    assert data["device"] == "laptop" and SECRET not in out


def test_the_stored_login_still_lists_the_wikis_that_need_no_token(wikis, capsys, no_network):
    store("")
    code, out, _ = run(capsys, ["status", "--json", "--cwd", str(wikis.repo)])
    assert code == 0 and {w["key"] for w in json.loads(out)["wikis"]} == {"my-repo", "global"}


def test_a_readable_token_is_logged_in_and_exits_0(logged_in, wikis, capsys):
    code, out, _ = run(capsys, ["status", "--check", "--json", "--cwd", str(wikis.repo)])
    data = json.loads(out)
    assert code == 0 and data["login"] == "ok" and data["token"] == "readable" and data["server"] == "ok"


def test_logged_out_exits_1_with_or_without_a_stale_config(wikis, capsys, no_network):
    code, out, _ = run(capsys, ["status", "--check", "--json"])
    assert code == 1 and json.loads(out)["login"] == "out"
    store(None)
    code, out, _ = run(capsys, ["status", "--check"])
    assert code == 1 and "not logged in" in out


def test_a_server_that_does_not_answer_is_still_exit_1_not_2(logged_in, wikis, capsys, monkeypatch):
    def down(*a):
        raise remotehttp.RemoteError("server unreachable (URLError)")

    monkeypatch.setattr(remote, "TRANSPORT", down)
    assert run(capsys, ["status", "--check", "--cwd", str(wikis.repo)])[0] == 1


def test_every_other_user_of_the_login_still_sees_none_when_the_token_cannot_be_read(wikis):
    store("")
    assert syncstate.load_credentials() is None  # the sync client and the hook do not run on a masked token
    state = syncstate.login_state()
    assert (state.state, state.creds, state.device) == ("unreadable", None, "laptop")
