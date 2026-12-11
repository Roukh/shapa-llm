"""``shapa remote wikis``: list the hosted wikis, and remove a stray one (the owner key and a one-time code, never argv)."""

import json

import pytest

from shapa import remote
from tests.hosted_double import OWNER_KEY, TOTP_CODE
from tests.test_remote import double, logged_in, one_time_code, run  # noqa: F401  (the fixtures are imported)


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
