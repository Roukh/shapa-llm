"""T123 on the local engine: the MCP `save` of a RULE with stage:0 is stored at stage 0 (the operator's own agent), inside the
baseline budget and the full personal-data gate; every other type still proposes, `supersedes` stays CLI-only."""

import json

import pytest

from shapa import bootstrap, db, mcp, registry


@pytest.fixture
def g(wikis):
    for w in (wikis.wiki, wikis.global_wiki):
        registry.write_format(w)
    c = wikis.conn(wikis.global_wiki)
    yield c
    c.close()


def call(tool, args, wikis):
    r = mcp.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": tool, "arguments": args}}, str(wikis.repo))
    return json.loads(r["result"]["content"][0]["text"])


def tags(conn, rid):
    return set(db._tags_of(conn, rid))


def test_a_rule_saved_over_mcp_with_stage_zero_is_stored_at_stage_zero_and_served(wikis, g):
    g.close()
    out = call("save", {"scope": "global", "type": "rule", "summary": "Do the lowest-hanging fruit first",
                        "body": "Operating.", "tags": ["stage:0"]}, wikis)
    assert "error" not in out, out
    g = wikis.conn(wikis.global_wiki)
    assert tags(g, out["id"]) == {"stage:0"}
    g.close()
    assert "lowest-hanging fruit" in bootstrap.build_context(start=wikis.repo)


def test_every_other_type_and_a_plain_rule_keep_their_old_behaviour(wikis, g):
    g.close()
    mem = call("save", {"scope": "global", "type": "memory", "summary": "A staged memory", "body": "x", "tags": ["stage:0"]}, wikis)
    idea = call("save", {"scope": "global", "type": "idea", "summary": "A staged idea", "body": "x", "tags": ["stage:0"]}, wikis)
    plain = call("save", {"scope": "global", "type": "rule", "summary": "Say it in few words", "body": "x"}, wikis)
    g = wikis.conn(wikis.global_wiki)
    assert tags(g, mem["id"]) == {"stage-proposed:0"}
    assert tags(g, idea["id"]) == {"stage-proposed:0", "idea"}
    assert tags(g, plain["id"]) == set()
    g.close()


def test_a_stage_zero_rule_is_refused_past_the_budget_in_a_repo_wiki_and_with_personal_data(wikis, g):
    g.close()
    refused = call("save", {"scope": "repo", "type": "rule", "summary": "A repo wiki has no stage zero", "body": "x", "tags": ["stage:0"]}, wikis)
    assert "error" in refused and "global wiki" in refused["error"]
    address = "jane.roe" + "@" + "acme-mail.net"  # the gate refuses any real-looking address (example domains are allowed)
    pii = call("save", {"scope": "global", "type": "rule", "summary": f"Mail the notes to {address}", "body": "x", "tags": ["stage:0"]}, wikis)
    assert "error" in pii and "jane.roe" not in pii["error"]
    for i in range(60):
        words = " ".join(f"q{i}z{j}" for j in range(22))  # every rule its own words: no near-duplicate refusal
        out = call("save", {"scope": "global", "type": "rule", "summary": f"Fill {words}", "body": "x", "tags": ["stage:0"]}, wikis)
        if "error" in out:
            assert "the baseline holds" in out["error"]
            break
    else:
        pytest.fail("the budget never refused")
    # what was refused stored nothing, and a plain rule is no cost to the baseline
    assert "id" in call("save", {"scope": "global", "type": "rule", "summary": "Plain rules cost nothing", "body": "x"}, wikis)


def test_forged_learning_tags_and_supersedes_stay_refused(wikis, g):
    g.close()
    for t in ("principle", "churn", "learned", "serves:x/F1", "violations:2"):
        out = call("save", {"scope": "global", "type": "rule", "summary": f"Forged {t}", "body": "x", "tags": ["stage:0", t]}, wikis)
        assert "error" in out, t
    out = call("save", {"scope": "global", "type": "rule", "summary": "Supersede attempt", "body": "x", "supersedes": ["R1"]}, wikis)
    assert "error" in out and "CLI" in out["error"]
