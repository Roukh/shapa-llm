"""scope_load takes a `type` (F46, J311): the records of a record type load by name, in the CLI, the local MCP tool and
(tests/test_parity.py, hosted/test/scope.test.ts) the Worker's."""

import json

import pytest

from shapa import config, db, mcp, scope


@pytest.fixture
def typed(wikis):
    g = wikis.conn(wikis.global_wiki)
    r = wikis.conn(wikis.wiki)
    ids = {
        "lang": db.add_row(g, "R", "Use plain short words in every message", "", tags=["type:language"], privileged=True)[0],
        "code": db.add_row(g, "R", "Name helpers by what they do", "", tags=["type:code"], privileged=True)[0],
        "both": db.add_row(r, "M", "Short names in prose and in code", "", tags=["type:language", "type:code"], privileged=True)[0],
        "none": db.add_row(g, "R", "Be good", "", privileged=True)[0],
        "act": db.add_row(g, "R", "Run the suite first", "", tags=["action:test"], privileged=True)[0],
    }
    g.close()
    r.close()
    return wikis, ids


def test_a_type_loads_only_its_records_from_both_wikis(typed):
    wikis, ids = typed
    roots = config.wiki_roots(str(wikis.repo))
    got = scope.load(roots, scope.Scopes(types=["language"]))
    assert got["count"] == 2 and got["scopes"] == ["type:language"]
    assert "Use plain short words" in got["text"] and "Short names in prose" in got["text"] and "Name helpers" not in got["text"]
    assert "type:language" in got["text"] and "--type language" in scope.Scopes(types=["language"]).flags()
    both = scope.load(roots, scope.Scopes(types=["language", "code"]))
    assert both["count"] == 3 and both["scopes"] == ["type:language", "type:code"]


def test_a_value_no_tag_can_carry_is_dropped_and_a_type_alone_is_a_scope(typed):
    wikis, _ = typed
    s = scope.valid(scope.Scopes(types=["language", "Bad Name", "code", "language"]))
    assert s.types == ["language", "code"] and bool(s) and not bool(scope.valid(scope.Scopes(types=["Bad"])))


def test_the_records_a_type_brings_are_not_counted_unscoped(typed):
    wikis, ids = typed
    g = wikis.conn(wikis.global_wiki)
    assert scope.unscoped_ids(g) == [ids["none"]]            # the typed ones and the action one are brought by a scope
    g.close()


def test_the_mcp_tool_and_the_cli_take_a_type(typed, capsys):
    wikis, ids = typed
    out = mcp.tool_scope({"type": ["code"]}, str(wikis.repo))
    assert out["count"] == 2 and "Name helpers" in out["text"]
    assert "type" in json.dumps([t for t in mcp.TOOLS if t["name"] == "scope_load"][0]["inputSchema"]["properties"])
    with pytest.raises(SystemExit) as e:
        scope.main(["--cwd", str(wikis.repo), "load", "--type", "language", "--json"])
    assert e.value.code == 0 and json.loads(capsys.readouterr().out)["count"] == 2
