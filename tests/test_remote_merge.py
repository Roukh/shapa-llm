"""``shapa remote wikis --merge SRC --into DST``: merge a hosted copy into its repo's live wiki (the owner key and ONE one-time code
for every pair, never argv). The Worker's merge is tested in ``hosted/test/wiki-merge.test.ts``; here the CLI against the double."""

import pytest

from shapa import remote
from tests.hosted_double import OWNER_KEY
from tests.test_remote import double, logged_in, one_time_code, run  # noqa: F401  (the fixtures are imported)


@pytest.fixture(autouse=True)
def owner_key(monkeypatch):
    monkeypatch.setenv("SHAPA_OWNER_KEY", OWNER_KEY)


def wiki(double, key, records=()):
    double.put_wiki(key, {"name": key, "kind": "repo", "origin": "github.com/Roukh/shapa-llm"})
    for rid, uid, summary, *updated in records:
        double.wikis[key].records[rid] = {"id": rid, "uid": uid, "kind": rid[0], "deleted": False, "data": {"summary": summary},
                                          "updated": updated[0] if updated else "2026-01-01T00:00:00Z"}


def pair_fixture(double):
    wiki(double, "loop", [("M1", "u-same-0000000001", "same"), ("M2", "u-diff-0000000002", "copy says", "2026-01-02T00:00:00Z"),
                          ("M3", "u-only-0000000003", "only here"), ("M4", "u-live-0000000004", "copy old", "2026-01-01T00:00:00Z")])
    wiki(double, "ghobz_projects", [("M1", "u-same-0000000001", "same"), ("M2", "u-diff-0000000002", "live says"),
                                    ("M4", "u-live-0000000004", "live new", "2026-01-03T00:00:00Z")])


def test_a_dry_run_prints_the_counts_per_kind_and_changes_nothing(double, logged_in, capsys):
    pair_fixture(double)
    code, out, err = run(capsys, ["wikis", "--merge", "loop", "--into", "ghobz_projects", "--dry-run"])
    assert code == 0, err
    assert "would merge loop into ghobz_projects: 1 copied, 1 duplicate, 1 replaced, 1 kept, 0 deleted there" in out
    assert "memory" in out
    assert double.merge_bodies == [{"pairs": [{"src": "loop", "into": "ghobz_projects"}], "dry_run": True, "force": False}]
    assert "loop" in double.wikis and "M3" not in double.wikis["ghobz_projects"].records


def test_a_real_merge_copies_then_says_the_copy_was_removed(double, logged_in, capsys):
    pair_fixture(double)
    code, out, err = run(capsys, ["wikis", "--merge", "loop", "--into", "ghobz_projects"])
    assert code == 0, err
    assert "merged loop into ghobz_projects: 1 copied, 1 duplicate, 1 replaced, 1 kept" in out and "removed loop (4 records)" in out
    assert "loop" not in double.wikis and "M3" in double.wikis["ghobz_projects"].records
    assert double.merge_bodies[-1]["dry_run"] is False


def test_several_pairs_share_one_code_and_one_request(double, logged_in, capsys):
    pair_fixture(double)
    wiki(double, "getmotion", [("R1", "u-rule-0000000001", "a rule")])
    wiki(double, "getreely")
    before = len(double.codes_seen)
    code, out, err = run(capsys, ["wikis", "--merge", "loop", "--into", "ghobz_projects", "--merge", "getmotion", "--into", "getreely"])
    assert code == 0, err
    assert len(double.codes_seen) == before + 1 and len(double.merge_bodies) == 1
    assert [p["src"] for p in double.merge_bodies[0]["pairs"]] == ["loop", "getmotion"]
    assert "merged getmotion into getreely" in out


def test_a_refused_pair_exits_1_and_the_rest_still_runs(double, logged_in, capsys):
    pair_fixture(double)
    code, out, _err = run(capsys, ["wikis", "--merge", "nope", "--into", "ghobz_projects", "--merge", "loop", "--into", "ghobz_projects"])
    assert code == 1 and "not found nope" in out and "merged loop into ghobz_projects" in out


@pytest.mark.parametrize("argv, why", [
    (["--merge", "a"], "--into"),
    (["--merge", "a", "--into", "b", "--into", "c"], "--into"),
    (["--merge", "a", "--into", "a"], "itself"),
    (["--merge", "global", "--into", "b"], "global"),
    (["--merge", "a", "--into", "global"], "global"),
    (["--merge", "Bad Key", "--into", "b"], "wiki key"),
    (["--merge", "a", "--into", "b", "--merge", "a", "--into", "c"], "once"),
    (["--merge", "a", "--into", "b", "--merge", "b", "--into", "c"], "both"),
    (["--merge", "a", "--into", "b", "--delete", "c"], "separate"),
    (["--into", "b"], "--into"),
])
def test_a_malformed_list_stops_before_any_request_and_any_prompt(double, logged_in, capsys, monkeypatch, argv, why):
    monkeypatch.delenv("SHAPA_OWNER_KEY", raising=False)
    code, _out, err = run(capsys, ["wikis", *argv])
    assert code in (1, 2) and why in err and "SHAPA_OWNER_KEY" not in err
    assert not any(m != "GET" for m, _p in double.calls)


def test_more_than_20_pairs_is_refused_before_any_request(double, logged_in, capsys):
    argv = ["wikis"]
    for i in range(21):
        argv += ["--merge", f"s{i}", "--into", f"d{i}"]
    code, _out, err = run(capsys, argv)
    assert code == 1 and "20" in err and not any(m != "GET" for m, _p in double.calls)


def test_dry_run_and_force_go_with_a_command(double, logged_in, capsys):
    assert run(capsys, ["wikis", "--dry-run"])[0] == 1
    assert run(capsys, ["wikis", "--delete", "f38", "--dry-run"])[0] == 1
    assert not any(m != "GET" for m, _p in double.calls)


def test_the_owner_key_is_never_on_the_command_line_and_no_terminal_names_the_variable(double, logged_in, capsys, monkeypatch):
    monkeypatch.delenv("SHAPA_OWNER_KEY", raising=False)
    monkeypatch.setattr(remote, "_can_prompt", lambda: False)
    pair_fixture(double)
    code, out, err = run(capsys, ["wikis", "--merge", "loop", "--into", "ghobz_projects"])
    assert code == 2 and out == "" and "SHAPA_OWNER_KEY" in err and err.strip().count("\n") == 0
    assert "loop" in double.wikis


def test_a_hostile_answer_is_not_trusted(double, logged_in, capsys):
    pair_fixture(double)
    double.mutate_response = lambda path, payload: {"results": "x"} if path == "/admin/wikis/merge" else payload
    code, _out, err = run(capsys, ["wikis", "--merge", "loop", "--into", "ghobz_projects"])
    assert code == 1 and "unexpected" in err


def test_the_legend_says_what_newer_means_that_notes_are_never_replaced_and_counts_edits_after_a_delete(double, logged_in, capsys):
    pair_fixture(double)
    double.edited_after_delete = 2
    code, out, err = run(capsys, ["wikis", "--merge", "loop", "--into", "ghobz_projects"])
    assert code == 0, err
    assert "the last time a record was touched (a retag counts), not the last text edit" in out
    assert "A note is never replaced" in out
    assert "2 record(s) were edited in the copy after the live wiki deleted them" in out
