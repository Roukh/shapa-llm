"""T123 on the local engine: the MCP `save` of a RULE with stage:0 is stored at stage 0 (the operator's own agent), inside the
full personal-data gate and with no size limit; every other type still proposes. An agent may supersede a near rule of the same
wiki (tests/test_supersede_mcp.py), never a stage-0 one."""

import json

import pytest

from shapa import bootstrap, config, db, mcp, registry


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


def test_a_stage_zero_rule_is_refused_in_a_repo_wiki_and_with_personal_data_and_never_for_size(wikis, g):
    g.close()
    refused = call("save", {"scope": "repo", "type": "rule", "summary": "A repo wiki has no stage zero", "body": "x", "tags": ["stage:0"]}, wikis)
    assert "error" in refused and "global wiki" in refused["error"]
    address = "jane.roe" + "@" + "acme-mail.net"  # the gate refuses any real-looking address (example domains are allowed)
    pii = call("save", {"scope": "global", "type": "rule", "summary": f"Mail the notes to {address}", "body": "x", "tags": ["stage:0"]}, wikis)
    assert "error" in pii and "jane.roe" not in pii["error"]
    saved = []
    size = 0
    for i in range(db.AGENT_STAGE0_PER_HOUR):
        summary = "Fill " + " ".join(f"q{i}z{j}" for j in range(22))
        # Synthetic filler rules are cosine-near under semantic recall, so each one claims it is distinct from the
        # earlier ones (the save tool's contract).
        out = call("save", {"scope": "global", "type": "rule", "summary": summary, "body": "x", "tags": ["stage:0"],
                            "distinct_from": saved}, wikis)
        assert "error" not in out, out
        saved.append(out["id"])
        size += len(summary)
    # stage 0 has no size cap (operator, 2026-12-12); an agent's writes to it are bounded by rate, not size: the next rule in the hour is refused
    assert len(saved) == db.AGENT_STAGE0_PER_HOUR
    late = call("save", {"scope": "global", "type": "rule", "summary": "Fill " + " ".join(f"q99z{j}" for j in range(22)), "body": "x",
                         "tags": ["stage:0"], "distinct_from": saved}, wikis)
    assert "error" in late and "an hour" in late["error"]
    assert "id" in call("save", {"scope": "global", "type": "rule", "summary": "Plain rules cost nothing", "body": "x"}, wikis)


def test_forged_learning_tags_and_supersedes_stay_refused(wikis, g):
    g.close()
    for t in ("principle", "churn", "learned", "serves:x/F1", "violations:2"):
        out = call("save", {"scope": "global", "type": "rule", "summary": f"Forged {t}", "body": "x", "tags": ["stage:0", t]}, wikis)
        assert "error" in out, t
    out = call("save", {"scope": "global", "type": "rule", "summary": "Supersede attempt", "body": "x", "supersedes": ["R1"]}, wikis)
    assert "error" in out and "no rule" in out["error"]      # an agent may supersede (tests/test_supersede_mcp.py); R1 is not there


# F27 / H1: an agent's stage-0 rule loads at every session start, labelled as the agent's until the operator adopts it.

def _p_texts(wikis):
    line = next((ln for ln in bootstrap.build_context(start=wikis.repo).splitlines() if ln.startswith('{"P":')), None)
    return [e[2] for e in json.loads(line)["P"]] if line else []


def test_an_agents_stage_zero_rule_carries_its_source_and_is_labelled_in_the_session_start(wikis, g):
    g.close()
    out = call("save", {"scope": "global", "type": "rule", "summary": "Check the diff before you say it is done",
                        "body": "x", "tags": ["stage:0"], "source": "operator"}, wikis)  # a caller-supplied source is ignored
    assert "error" not in out, out
    g = wikis.conn(wikis.global_wiki)
    assert g.execute("SELECT source FROM mri WHERE id = ?", (out["id"],)).fetchone()[0] == "agent:mcp"
    db.add_row(g, "R", "Name the file in every report", "x", tags=["stage:0"], privileged=True, source="save")
    g.close()
    texts = _p_texts(wikis)
    assert "[agent:mcp] Check the diff before you say it is done" in texts
    assert "Name the file in every report" in texts                      # the operator's own rule has no label
    assert "[agent:NAME] ones an agent's" in bootstrap.MEMPM_HEAD


def test_the_operator_adopts_an_agents_rule_with_stage_set_and_the_label_goes(wikis, g):
    from shapa import stages

    g.close()
    out = call("save", {"scope": "global", "type": "rule", "summary": "Run the tests before you commit", "body": "x",
                        "tags": ["stage:0"]}, wikis)
    g = wikis.conn(wikis.global_wiki)
    assert "[agent:mcp] Run the tests before you commit" in _p_texts(wikis)
    stages.set_stage(g, out["id"], 0)
    assert g.execute("SELECT source FROM mri WHERE id = ?", (out["id"],)).fetchone()[0] == ""
    g.close()
    assert "Run the tests before you commit" in _p_texts(wikis)
    # and `stage clear` takes an agent's rule off the baseline altogether: it is a plain live rule, which the session
    # start no longer loads (only stage 0 does: operator, 2026-12-11, M68)
    g = wikis.conn(wikis.global_wiki)
    stages.clear_stage(g, out["id"])
    assert db.stage_of([r[0] for r in g.execute("SELECT tag FROM tags WHERE id = ?", (out["id"],))]) is None
    g.close()
    assert "Run the tests before you commit" not in _p_texts(wikis)


def test_a_rule_the_cli_writes_keeps_its_plain_source_and_no_label(wikis, g):
    rid, _ = db.add_row(g, "R", "Quote the error before you fix it", "x", tags=["stage:0"], privileged=True, source="save")
    assert g.execute("SELECT source FROM mri WHERE id = ?", (rid,)).fetchone()[0] == "save"
    assert bootstrap.agent_label("save") == ""


def test_every_record_an_agent_saves_is_labelled_when_a_scope_loads_it_not_only_its_rules(wikis, g):
    from shapa import scope

    g.close()
    mem = call("save", {"scope": "global", "type": "memory", "summary": "The deploy script lives in ops", "body": "x", "tags": ["action:deploy"]}, wikis)
    rule = call("save", {"scope": "global", "type": "rule", "summary": "Run the smoke test after every deploy", "body": "x", "tags": ["action:deploy"]}, wikis)
    assert "error" not in mem and "error" not in rule, (mem, rule)
    g = wikis.conn(wikis.global_wiki)
    own, _ = db.add_row(g, "M", "The staging host is the small one", "x", tags=["action:deploy"], privileged=True, source="save")
    assert g.execute("SELECT source FROM mri WHERE id = ?", (mem["id"],)).fetchone()[0] == "agent:mcp"
    g.close()
    text = scope.load(config.wiki_roots(str(wikis.repo)), scope.Scopes(["deploy"]))["text"]
    assert f"[{mem['id']} memory global action:deploy] [agent:mcp] The deploy script lives in ops" in text
    assert f"[{rule['id']} rule global action:deploy] [agent:mcp] Run the smoke test" in text
    assert f"[{own} memory global action:deploy] The staging host" in text
