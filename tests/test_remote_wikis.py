"""``shapa remote wikis``: list the hosted wikis, and remove a stray one (the owner key and a one-time code, never argv)."""

import json

import pytest

from shapa import remote
from tests.hosted_double import OWNER_KEY, TOTP_CODE
from tests.test_remote import double, logged_in, one_time_code, run  # noqa: F401  (the fixtures are imported)
from tests.test_remote_totp import tty  # noqa: F401


@pytest.fixture(autouse=True)
def owner_key(monkeypatch):
    monkeypatch.setenv("SHAPA_OWNER_KEY", OWNER_KEY)


def wiki(double, key, origin="github.com/Roukh/shapa-llm"):
    double.put_wiki(key, {"name": key, "kind": "repo", "origin": origin})


def test_wikis_lists_every_hosted_wiki_with_its_origin(double, logged_in, capsys):
    wiki(double, "shapa-llm")
    wiki(double, "f42")
    code, out, _ = run(capsys, ["wikis"])
    assert code == 0
    assert "shapa-llm" in out and "f42" in out and "github.com/Roukh/shapa-llm" in out
    assert ("GET", "/v1/wikis") in double.calls
    assert not any(path.startswith("/admin/") for _m, path in double.calls)  # a device token is enough to list


def test_wikis_json_is_a_list_of_the_fields_and_nothing_else(double, logged_in, capsys):
    wiki(double, "f42")
    code, out, _ = run(capsys, ["wikis", "--json"])
    assert code == 0
    rows = json.loads(out)
    assert [r["key"] for r in rows] == ["f42"]
    assert set(rows[0]) <= {"key", "name", "kind", "origin", "created", "counts", "path", "type"}


def test_delete_removes_the_wiki_with_the_owner_key_and_a_code_in_a_header(double, logged_in, capsys):
    wiki(double, "f42")
    code, out, err = run(capsys, ["wikis", "--delete", "f42"])
    assert code == 0, err
    assert "removed f42" in out
    assert "f42" not in double.wikis
    assert ("DELETE", "/admin/wikis/f42") in double.calls
    assert double.codes_seen == [TOTP_CODE]
    assert all(TOTP_CODE not in path and OWNER_KEY not in path for _m, path in double.calls)


def test_there_is_no_way_to_pass_the_code_or_the_key_on_the_command_line(double):
    for flag in ("--totp", "--code", "--owner-key"):
        with pytest.raises(SystemExit):
            remote.run(["wikis", "--delete", "f42", flag, "123456"])


def test_a_missing_or_malformed_code_stops_before_the_server_is_asked(double, logged_in, capsys, monkeypatch):
    wiki(double, "f42")
    monkeypatch.setenv("SHAPA_TOTP_CODE", "12ab56")
    code, _out, err = run(capsys, ["wikis", "--delete", "f42"])
    assert code == 1 and "6 digits" in err
    assert ("DELETE", "/admin/wikis/f42") not in double.calls and "f42" in double.wikis


def test_a_wrong_code_is_refused_and_removes_nothing(double, logged_in, capsys, monkeypatch):
    wiki(double, "f42")
    monkeypatch.setenv("SHAPA_TOTP_CODE", "000000")
    code, _out, err = run(capsys, ["wikis", "--delete", "f42"])
    assert code == 1 and "code" in err
    assert "f42" in double.wikis


def test_the_global_wiki_is_never_removed_and_the_refusal_is_shown(double, logged_in, capsys):
    wiki(double, "global")
    code, _out, err = run(capsys, ["wikis", "--delete", "global", "--force"])
    assert code == 1 and "global" in err
    assert "global" in double.wikis


def test_a_wiki_a_node_names_needs_force_and_the_refusal_says_so(double, logged_in, capsys):
    wiki(double, "f42")
    double.node_keys.add("f42")
    code, _out, err = run(capsys, ["wikis", "--delete", "f42"])
    assert code == 1 and "force" in err and "f42" in double.wikis
    code, out, err = run(capsys, ["wikis", "--delete", "f42", "--force"])
    assert code == 0, err
    assert "removed f42" in out and "node" in out
    assert ("DELETE", "/admin/wikis/f42") in double.calls and double.last_query == {"force": "1"}


@pytest.mark.parametrize("key", ["Bad Key", "../global", "a/b", "", "X" * 80, "UPPER"])
def test_a_key_that_is_no_wiki_key_never_reaches_the_server(double, logged_in, capsys, key):
    code, _out, err = run(capsys, ["wikis", "--delete", key])
    assert code == 1 and "wiki key" in err
    assert not any(m == "DELETE" for m, _p in double.calls)


def test_force_without_delete_is_refused(double, logged_in, capsys):
    code, _out, err = run(capsys, ["wikis", "--force"])
    assert code == 1 and "--delete" in err


# --- several wikis, one owner key and one code (J310) -----------------------------------------------------------------

def test_several_deletes_use_one_request_and_one_code(double, logged_in, capsys):
    for key in ("f38", "f39", "f40"):
        wiki(double, key)
    code, out, err = run(capsys, ["wikis", "--delete", "f38", "--delete", "f39", "--delete", "f40"])
    assert code == 0, err
    for key in ("f38", "f39", "f40"):
        assert f"removed {key}" in out
    assert double.wikis == {}
    assert double.batch_bodies == [{"keys": ["f38", "f39", "f40"], "force": False}]
    assert double.codes_seen == [TOTP_CODE]  # ONE code, ONE request
    assert [c for c in double.calls if c[0] != "GET"] == [("POST", "/admin/wikis/remove")]


def test_a_comma_list_and_repeated_flags_mean_the_same_and_repeats_are_sent_once(double, logged_in, capsys):
    for key in ("f38", "f39", "f40"):
        wiki(double, key)
    code, _out, err = run(capsys, ["wikis", "--delete", "f38,f39", "--delete", "f40", "--delete", "f38"])
    assert code == 0, err
    assert double.batch_bodies == [{"keys": ["f38", "f39", "f40"], "force": False}]


def test_force_goes_with_the_batch(double, logged_in, capsys):
    wiki(double, "f38")
    wiki(double, "f39")
    double.node_keys.add("f39")
    code, out, _err = run(capsys, ["wikis", "--delete", "f38,f39"])
    assert code == 1 and "refused f39" in out and "force" in out and "removed f38" in out
    assert "f39" in double.wikis and "f38" not in double.wikis
    code, out, err = run(capsys, ["wikis", "--delete", "f39,f40", "--force"])
    assert double.batch_bodies[-1] == {"keys": ["f39", "f40"], "force": True}
    assert "removed f39" in out and "node" in out


def test_a_batch_with_global_refuses_it_and_still_removes_the_rest(double, logged_in, capsys):
    wiki(double, "global")
    wiki(double, "f38")
    code, out, _err = run(capsys, ["wikis", "--delete", "f38,global"])
    assert code == 1
    assert "removed f38" in out and "refused global" in out
    assert "global" in double.wikis and "f38" not in double.wikis


def test_an_unknown_key_in_a_batch_is_reported_and_exits_1(double, logged_in, capsys):
    wiki(double, "f38")
    code, out, _err = run(capsys, ["wikis", "--delete", "f38,nope"])
    assert code == 1 and "removed f38" in out and "not found nope" in out


@pytest.mark.parametrize("arg", [",", "f38,,f39", " ", "f38,Bad Key", ",f38"])
def test_an_empty_piece_or_a_bad_key_in_the_list_stops_before_any_request(double, logged_in, capsys, arg):
    wiki(double, "f38")
    code, _out, err = run(capsys, ["wikis", "--delete", arg])
    assert code == 1 and "wiki key" in err
    assert not any(m != "GET" for m, _p in double.calls) and "f38" in double.wikis


def test_more_than_50_keys_is_refused_before_any_request(double, logged_in, capsys):
    keys = ",".join(f"w{i}" for i in range(51))
    code, _out, err = run(capsys, ["wikis", "--delete", keys])
    assert code == 1 and "50" in err
    assert not any(m != "GET" for m, _p in double.calls)
    assert run(capsys, ["wikis", "--delete", ",".join(f"w{i}" for i in range(50))])[0] == 1  # 50 are sent (none exist: exit 1)
    assert len(double.batch_bodies[-1]["keys"]) == 50


def test_a_used_code_is_refused_by_the_batch_and_removes_nothing(double, logged_in, capsys):
    double.single_use_codes = True
    wiki(double, "f38")
    wiki(double, "f39")
    assert run(capsys, ["wikis", "--delete", "f38,nope"])[0] == 1  # the code is spent on this one
    code, _out, err = run(capsys, ["wikis", "--delete", "f39,f40"])
    assert code == 1 and "code" in err
    assert "f39" in double.wikis


def test_a_hostile_answer_is_not_trusted(double, logged_in, capsys):
    wiki(double, "f38")
    wiki(double, "f39")
    double.mutate_response = lambda path, payload: {"results": "x"} if path == "/admin/wikis/remove" else payload
    code, _out, err = run(capsys, ["wikis", "--delete", "f38,f39"])
    assert code == 1 and "unexpected" in err


# --- no terminal: one line, exit 2, no traceback ----------------------------------------------------------------------

def _no_terminal(monkeypatch):
    monkeypatch.setattr(remote, "_can_prompt", lambda: False)
    monkeypatch.setattr(remote.getpass, "getpass", lambda *_a, **_k: pytest.fail("getpass is never reached without a terminal"))


def test_the_real_cli_with_no_terminal_prints_one_line_and_exits_2(tmp_path):
    """The real code path: no controlling terminal, stdin closed, no variable. getpass is not faked."""
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if not k.startswith("SHAPA_")}
    env.update(HOME=str(tmp_path), SHAPA_HOME=str(tmp_path / "home"), SHAPA_REMOTE_DIR=str(tmp_path / "remote"),
               SHAPA_REGISTRY=str(tmp_path / "wikis.json"))
    r = subprocess.run([sys.executable, "-m", "shapa", "remote", "wikis", "--delete", "a,b", "--url", "https://hosted.example"], env=env, cwd=tmp_path,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, start_new_session=True, timeout=60)
    assert r.returncode == 2 and "SHAPA_OWNER_KEY" in r.stderr, r.stderr
    assert "Traceback" not in r.stderr and "GetPassWarning" not in r.stderr and "echoed" not in r.stderr
    assert len(r.stderr.strip().splitlines()) == 1


def test_no_owner_key_and_no_terminal_names_the_variable_and_exits_2(double, logged_in, capsys, monkeypatch):
    monkeypatch.delenv("SHAPA_OWNER_KEY", raising=False)
    _no_terminal(monkeypatch)
    wiki(double, "f38")
    code, out, err = run(capsys, ["wikis", "--delete", "f38"])
    assert code == 2 and out == ""
    assert err.strip().count("\n") == 0 and "SHAPA_OWNER_KEY" in err and "Traceback" not in err
    assert "f38" in double.wikis and not any(m != "GET" for m, _p in double.calls)


def test_no_code_and_no_terminal_names_the_variable_and_exits_2(double, logged_in, capsys, monkeypatch):
    monkeypatch.delenv("SHAPA_TOTP_CODE", raising=False)
    _no_terminal(monkeypatch)
    wiki(double, "f38")
    code, out, err = run(capsys, ["wikis", "--delete", "f38,f39"])
    assert code == 2 and out == ""
    assert err.strip().count("\n") == 0 and "SHAPA_TOTP_CODE" in err
    assert "f38" in double.wikis


@pytest.mark.parametrize("argv", [["login", "https://hosted.example"], ["devices", "--revoke-all"], ["reverify"],
                                  ["devices", "--mint", "bot", "--env-file", "/nonexistent-dir/x.env", "--env-var", "BOT_TOKEN"]])
def test_every_command_that_asks_for_the_owner_key_degrades_the_same_without_a_terminal(double, logged_in, capsys, monkeypatch, argv):
    monkeypatch.delenv("SHAPA_OWNER_KEY", raising=False)
    _no_terminal(monkeypatch)
    code, out, err = run(capsys, argv)
    assert code == 2, err
    assert "SHAPA_OWNER_KEY" in err and "Traceback" not in err and err.strip().count("\n") == 0


def test_the_totp_enrolment_prompts_degrade_the_same_without_a_terminal(double, logged_in, capsys, tty, monkeypatch):
    monkeypatch.delenv("SHAPA_TOTP_CODE", raising=False)
    _no_terminal(monkeypatch)
    code, _out, err = run(capsys, ["totp", "enroll"])
    assert code == 2 and "SHAPA_TOTP_CODE" in err and "Traceback" not in err
