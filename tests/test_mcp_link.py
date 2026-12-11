"""The local MCP `link` tool: the code path of `shapa row link`, kept inside one wiki, never dangling (T120 f)."""

import json

import pytest

from shapa import db, mcp, registry


@pytest.fixture
def two(wikis):
    for w in (wikis.wiki, wikis.global_wiki):
        registry.write_format(w)
    g, r = wikis.conn(wikis.global_wiki), wikis.conn()
    ids = {
        "rule": db.add_row(g, "R", "Read the research before pricing", "", tags=[])[0],
        "base": db.add_row(g, "R", "Baseline rule", "", tags=["stage:0"], privileged=True)[0],
        "mem": db.add_row(g, "M", "A global memory", "")[0],
        "job": db.add_item(r, "J", "A repo job"),
        "rrule": db.add_row(r, "R", "A repo rule", "")[0],
    }
    g.close()
    r.close()
    (wikis.wiki / "research").mkdir()
    (wikis.wiki / "research" / "pricing-study.md").write_text(
        "---\nid: pricing-study\ntype: research\ncreated: \"2026-12-01T00:00:00Z\"\nsummary: \"Pricing study\"\n"
        "scope: repo\nstatus: active\n---\nFindings.\n", encoding="utf-8")
    return wikis, ids


def call(tool, args, cwd):
    r = mcp.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": tool, "arguments": args}}, cwd)
    return json.loads(r["result"]["content"][0]["text"])


def test_a_link_is_stored_through_db_link_and_get_returns_it(two):
    wikis, ids = two
    cwd = str(wikis.repo)
    assert call("get", {"id": ids["mem"]}, cwd)["links"] == []
    out = call("link", {"src": ids["mem"], "rel": "about", "dst": ids["rule"], "wiki": "global"}, cwd)
    assert out == {"src": ids["mem"], "rel": "about", "dst": ids["rule"], "wiki": "global"}
    assert [ids["mem"], ids["rule"], "about"] in call("get", {"id": ids["mem"]}, cwd)["links"]
    g = wikis.conn(wikis.global_wiki)
    assert db.links_of(g, ids["rule"]) == [(ids["mem"], ids["rule"], "about")]   # and reads from the other end
    g.close()
    assert call("link", {"src": ids["mem"], "rel": "about", "dst": ids["rule"], "wiki": "global"}, cwd)["rel"] == "about"
    g = wikis.conn(wikis.global_wiki)
    assert len(db.links_of(g, ids["mem"])) == 1                  # the same link twice is stored once
    g.close()


def test_a_job_links_to_a_research_note_file_of_its_own_wiki(two):
    wikis, ids = two
    cwd = str(wikis.repo)
    out = call("link", {"src": ids["job"], "rel": "related", "dst": "pricing-study"}, cwd)
    assert out["dst"] == "pricing-study" and out["wiki"] != "global"
    assert [ids["job"], "pricing-study", "related"] in call("get", {"id": ids["job"]}, cwd)["links"]


def test_a_link_never_dangles_or_crosses_wikis(two):
    wikis, ids = two
    cwd = str(wikis.repo)
    assert "no record or note" in call("link", {"src": ids["job"], "rel": "about", "dst": "J9999"}, cwd)["error"]
    # the global rule is not in the repo wiki: a link stays inside one wiki
    assert "one wiki" in call("link", {"src": ids["job"], "rel": "about", "dst": ids["mem"]}, cwd)["error"]
    assert "no record" in call("link", {"src": "R999", "rel": "about", "dst": ids["rule"]}, cwd)["error"]
    g, r = wikis.conn(wikis.global_wiki), wikis.conn()
    assert db.links_of(g, ids["mem"]) == [] and db.links_of(r, ids["job"]) == []
    g.close()
    r.close()


def test_an_id_in_two_wikis_needs_the_wiki_named(two):
    wikis, ids = two
    cwd = str(wikis.repo)
    assert ids["rule"] == ids["rrule"] == "R1"
    assert "pass `wiki`" in call("link", {"src": "R1", "rel": "related", "dst": "R1"}, cwd)["error"]


def test_supersedes_a_bad_rel_a_baseline_source_and_oversized_input_are_refused(two):
    wikis, ids = two
    cwd = str(wikis.repo)
    refused = call("link", {"src": ids["rule"], "rel": "supersedes", "dst": ids["base"], "wiki": "global"}, cwd)
    assert "operator's CLI" in refused["error"]
    assert "rel must be" in call("link", {"src": ids["rule"], "rel": "x; DROP TABLE links", "dst": ids["mem"]}, cwd)["error"]
    assert "baseline" in call("link", {"src": ids["base"], "rel": "related", "dst": ids["mem"], "wiki": "global"}, cwd)["error"]
    assert "at most" in call("link", {"src": "R" * 500, "rel": "about", "dst": ids["mem"]}, cwd)["error"]
    assert "required" in call("link", {"rel": "about"}, cwd)["error"]
    g = wikis.conn(wikis.global_wiki)
    assert db.links_of(g, ids["rule"]) == [] and db.links_of(g, ids["base"]) == []
    g.close()


def test_no_self_link_no_conflict_with_a_baseline_record_and_the_cap_counts_both_ends(two, monkeypatch):
    wikis, ids = two
    cwd = str(wikis.repo)
    assert "itself" in call("link", {"src": ids["mem"], "rel": "conflicts", "dst": ids["mem"], "wiki": "global"}, cwd)["error"]
    refused = call("link", {"src": ids["mem"], "rel": "conflicts", "dst": ids["base"], "wiki": "global"}, cwd)
    assert "baseline" in refused["error"]
    monkeypatch.setattr(mcp, "MAX_LINKS_PER_RECORD", 3)
    g = wikis.conn(wikis.global_wiki)
    others = [db.add_row(g, "M", f"Inbound {i}", "")[0] for i in range(5)]
    g.close()
    got = [call("link", {"src": o, "rel": "related", "dst": ids["base"], "wiki": "global"}, cwd) for o in others]
    assert [("error" in r) for r in got] == [False, False, False, True, True]   # inbound links to a stage-0 record are capped too
    g = wikis.conn(wikis.global_wiki)
    assert len(db.links_of(g, ids["base"])) == 3 and db.links_of(g, ids["mem"]) == []
    g.close()


def test_a_record_holds_a_bounded_number_of_links(two, monkeypatch):
    wikis, ids = two
    monkeypatch.setattr(mcp, "MAX_LINKS_PER_RECORD", 3)
    g = wikis.conn(wikis.global_wiki)
    others = [db.add_row(g, "M", f"Memory {i}", "")[0] for i in range(5)]
    g.close()
    out = [call("link", {"src": ids["mem"], "rel": "related", "dst": o, "wiki": "global"}, str(wikis.repo)) for o in others]
    assert [("error" in o) for o in out] == [False, False, False, True, True]
