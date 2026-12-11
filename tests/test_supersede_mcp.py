"""Authenticated agents supersede rules through the local MCP `save` (operator, 2026-12-11): the rules of the SAME wiki only,
only a rule the new one shares words or a vector with, at most 5, never a stage-0 rule (the operator's CLI alone supersedes
that), and the old rule is tombstoned with its text kept in the new rule's evidence."""

import json

import pytest

from shapa import db, mcp, registry
from tests.learnkit import lexical_only  # noqa: F401

OLD = "Use pnpm to install packages inside a worktree."
NEW = "Always install packages with pnpm inside a worktree."
INVERTED = "Install packages with npm inside a worktree, never with pnpm."


@pytest.fixture
def two(wikis):
    for w in (wikis.wiki, wikis.global_wiki):
        registry.write_format(w)
    return wikis


def call(tool, args, wikis):
    r = mcp.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": tool, "arguments": args}}, str(wikis.repo))
    return json.loads(r["result"]["content"][0]["text"])


def save_rule(wikis, summary, scope="global", **extra):
    return call("save", {"scope": scope, "type": "rule", "summary": summary, "body": "x", **extra}, wikis)


def live(wikis, wiki):
    c = db.connect(wiki)
    try:
        return {r.id: r for r in db.rows(c, "R")}
    finally:
        c.close()


def tombstoned(wiki):
    c = db.connect(wiki)
    try:
        return {t["id"] for t in db.tombstones(c)}
    finally:
        c.close()


def test_an_agent_supersedes_a_near_rule_of_the_same_wiki_and_the_old_text_is_kept(two):
    old = save_rule(two, OLD)["id"]
    out = save_rule(two, NEW, supersedes=[old])
    assert "error" not in out, out
    assert out["superseded"] == [old]
    rules = live(two, two.global_wiki)
    assert old not in rules and old in tombstoned(two.global_wiki)               # deleted, with a tombstone a store learns from
    assert rules[out["id"]].summary == NEW
    assert f"- supersedes {old} " in rules[out["id"]].body and OLD in rules[out["id"]].body   # restorable from the evidence


@pytest.mark.parametrize("old, new", [
    (OLD, INVERTED),                                                              # quoting the rule and negating it
    ("Always commit the lockfile with the change.", "Never commit the lockfile with the change."),
    ("Always commit the lockfile with the change.", "Don't commit the lockfile with the change."),
    ("Always commit the lockfile with the change.", "Don’t commit the lockfile with the change."),
    ("Enable the cache for the test suite.", "Disable the cache for the test suite."),
])
def test_an_agent_never_supersedes_a_rule_it_says_the_opposite_of(two, old, new):
    rid = save_rule(two, old)["id"]
    out = save_rule(two, new, supersedes=[rid])
    assert "same subject" in out["error"], out
    assert rid in live(two, two.global_wiki) and rid not in tombstoned(two.global_wiki)


def test_the_operator_cli_still_supersedes_an_inverted_rule(two):
    from shapa import save

    rid = save_rule(two, OLD)["id"]
    out = save.save_row(two.global_wiki, "global", "rule", INVERTED, "", [], supersedes=[rid], privileged=True)
    assert "error" not in out and rid not in live(two, two.global_wiki) and rid in tombstoned(two.global_wiki)


def test_a_rule_of_another_wiki_is_never_superseded(two):
    repo_rule = save_rule(two, OLD, scope="repo")["id"]
    out = save_rule(two, NEW, supersedes=[f"repo/{repo_rule}"])                   # the new rule goes to the global wiki
    assert "own wiki" in out["error"]
    assert repo_rule in live(two, two.wiki)
    # a bare id names the wiki the write goes to: global has no such rule, the repo's stays
    out = save_rule(two, NEW, supersedes=[repo_rule])
    assert "error" in out and repo_rule in live(two, two.wiki)
    assert live(two, two.global_wiki) == {}


def test_a_bare_id_means_the_wiki_the_rule_is_written_to(two):
    in_global = save_rule(two, OLD)["id"]
    in_repo = save_rule(two, OLD, scope="repo")["id"]
    assert in_global == in_repo == "R1"
    out = save_rule(two, NEW, scope="repo", supersedes=["R1"])
    assert out["superseded"] == ["R1"] and "R1" in live(two, two.global_wiki)    # the global R1 is untouched


def test_an_unrelated_rule_is_not_superseded(two):
    old = save_rule(two, "Name database tables in the singular form.")["id"]
    out = save_rule(two, NEW, supersedes=[old])
    assert "same subject" in out["error"]
    assert old in live(two, two.global_wiki) and old not in tombstoned(two.global_wiki)


def test_a_stage_zero_rule_is_never_superseded_by_an_agent(two):
    c = db.connect(two.global_wiki)
    base, _ = db.add_row(c, "R", OLD, "", tags=["stage:0"], privileged=True)
    c.close()
    out = save_rule(two, NEW, supersedes=[base])
    assert "baseline" in out["error"] and "CLI" in out["error"]
    assert base in live(two, two.global_wiki)
    # an agent's own stage-0 rule is the operator's baseline until adopted: the same refusal
    mine = save_rule(two, "Check the diff before you say it is done.", tags=["stage:0"])["id"]
    out = save_rule(two, "Check the whole diff before you call the work done.", supersedes=[mine])
    assert "baseline" in out["error"]


def test_six_supersedes_in_one_write_are_refused_and_five_are_allowed(two):
    c = db.connect(two.global_wiki)
    olds = [db.add_row(c, "R", f"Use pnpm to install packages inside worktree number {i}.", "")[0] for i in range(6)]
    c.close()
    out = save_rule(two, NEW, supersedes=olds)
    assert "at most 5" in out["error"] and set(olds) <= set(live(two, two.global_wiki))
    out = save_rule(two, NEW, supersedes=olds[:5])
    assert "error" not in out, out
    assert sorted(out["superseded"]) == sorted(olds[:5]) and olds[5] in live(two, two.global_wiki)


def test_a_churned_rule_is_not_superseded_to_shed_the_mark(two):
    old = save_rule(two, OLD)["id"]
    c = db.connect(two.global_wiki)
    db.retag(c, old, add=["churn"])
    c.close()
    assert "enforcement" in save_rule(two, NEW, supersedes=[old])["error"]
    assert old in live(two, two.global_wiki)


def test_supersedes_of_something_that_is_not_a_rule_id_or_not_a_list_is_refused(two):
    assert "error" in save_rule(two, NEW, supersedes=["M1"])
    assert "error" in save_rule(two, NEW, supersedes=["R99"])
    assert "error" in call("save", {"scope": "global", "type": "rule", "summary": NEW, "body": "x", "supersedes": "R1"}, two)
    assert "error" in call("save", {"scope": "global", "type": "memory", "summary": NEW, "body": "x", "supersedes": ["R1"]}, two)
    assert live(two, two.global_wiki) == {}


def test_a_near_rule_still_needs_the_agent_to_name_it(two):
    save_rule(two, OLD)
    out = save_rule(two, NEW)                                  # near, and neither superseded nor claimed distinct
    assert "error" in out and out.get("candidates")


def test_the_operators_cli_still_supersedes_a_stage_zero_rule(two):
    from shapa import save

    c = db.connect(two.global_wiki)
    base, _ = db.add_row(c, "R", OLD, "", tags=["stage:0"], privileged=True)
    c.close()
    out = save.save_row(two.global_wiki, "global", "rule", NEW, "", [], supersedes=[base], privileged=True)
    assert out.get("superseded") == [base] and base not in live(two, two.global_wiki)


def test_restating_a_rule_replaces_it_once_and_repeated_names_count_once(two):
    old = save_rule(two, OLD)["id"]
    out = save_rule(two, OLD, supersedes=[old, old, f"global/{old}"])        # the same text again, naming it three ways
    assert out["superseded"] == [old] and out["id"] != old
    assert [r.summary for r in live(two, two.global_wiki).values()] == [OLD]   # one rule with that text, never two
    assert "error" in save_rule(two, NEW, supersedes=["r1"])                  # ids are exactly R<n>
