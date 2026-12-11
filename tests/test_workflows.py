"""Workflows (F45, J278): a checklist stored as versioned documents tagged workflow and workflow:NAME."""

import json

import pytest

from shapa import db, mcp, scope, workflow

BODY = "- [ ] run the tests\n- [ ] tag the release\n- [ ] push"


@pytest.fixture
def g(wikis):
    c = wikis.conn(wikis.global_wiki)
    yield c
    c.close()


def tags(conn, rid):
    return set(db._tags_of(conn, rid))


def cli(wikis, capsys, *argv, code=0):
    with pytest.raises(SystemExit) as e:
        workflow.main(["--cwd", str(wikis.repo), *argv])
    assert e.value.code == code
    out = capsys.readouterr()
    return out.out, out.err


# --- the record -----------------------------------------------------------------------------------

def test_a_new_workflow_is_version_one_and_active(g):
    v = workflow.add_version(g, "release", BODY, new=True, active=True, privileged=True)
    assert (v.name, v.version, v.status) == ("release", 1, "active")
    assert tags(g, v.doc_id) == {"workflow", "workflow:release", "v:1", "status:active"}
    assert workflow.get(g, "release").body == BODY
    assert workflow.summaries(g) == [{"name": "release", "active": 1, "pending": [], "versions": 1, "steps": 3,
                                      "scopes": {"action": [], "service": [], "folder": [], "type": []}, "roles": [], "agents": []}]


@pytest.mark.parametrize("body", ["", "   ", "no checklist here", "- plain bullet\n- another", "[ ] no bullet", "- [] empty box"])
def test_a_body_without_a_checklist_step_is_refused(g, body):
    with pytest.raises(db.LedgerError, match="workflow"):
        workflow.add_version(g, "release", body, new=True, active=True, privileged=True)


def test_a_body_over_the_cap_and_a_bad_name_are_refused(g):
    with pytest.raises(db.LedgerError, match="at most"):
        workflow.add_version(g, "release", "- [ ] x\n" + "y" * workflow.BODY_MAX, new=True, privileged=True)
    for bad in ("Release", "a b", "-x", "", "a" * 65, "a/b"):
        with pytest.raises(db.LedgerError, match="slug"):
            workflow.add_version(g, bad, BODY, new=True, privileged=True)


def test_an_edit_writes_a_new_version_and_keeps_the_old_one(g):
    workflow.add_version(g, "release", BODY, new=True, active=True, privileged=True)
    v2 = workflow.add_version(g, "release", BODY + "\n- [ ] announce", privileged=True)
    assert (v2.version, v2.status) == (2, "pending")
    assert workflow.get(g, "release").version == 1  # the active one is unchanged
    v2 = workflow.activate(g, "release")
    assert v2.version == 2 and workflow.get(g, "release").version == 2
    assert [(v.version, v.status) for v in workflow.versions(g, "release")] == [(1, "previous"), (2, "active")]
    assert workflow.get(g, "release", 1).body == BODY  # the previous version is still readable


def test_a_new_version_keeps_the_scopes_and_the_stage_of_the_one_before(g):
    v1 = workflow.add_version(g, "release", BODY, new=True, active=True, privileged=True)
    scope.add_scope(g, v1.doc_id, "action", "deploy")
    scope.add_scope(g, v1.doc_id, "service", "api")
    db.retag(g, v1.doc_id, add=["stage:3"], privileged=True)
    v2 = workflow.add_version(g, "release", BODY + "\n- [ ] more", privileged=True)
    assert {"action:deploy", "service:api", "stage:3"} <= tags(g, v2.doc_id)
    workflow.activate(g, "release")
    assert workflow.summaries(g)[0]["scopes"] == {"action": ["deploy"], "service": ["api"], "folder": [], "type": []}


def test_an_unprivileged_edit_cannot_carry_stage_zero_and_a_workflow_is_no_project_document(g):
    v1 = workflow.add_version(g, "release", BODY, new=True, active=True, privileged=True)
    db.retag(g, v1.doc_id, add=["stage:0"], privileged=True)
    v2 = workflow.add_version(g, "release", BODY + "\n- [ ] more", privileged=False)
    assert "stage:0" not in tags(g, v2.doc_id) and db.STAGE_PROPOSED in tags(g, v2.doc_id)
    assert db.project_of(tags(g, v2.doc_id)) is None
    db.add_doc(g, "Plain doc", "text")  # the lean gate never meets a workflow


def test_the_pending_queue_is_bounded(g):
    workflow.add_version(g, "release", BODY, new=True, active=True, privileged=True)
    for i in range(workflow.MAX_PENDING):
        workflow.add_version(g, "release", f"{BODY}\n- [ ] v{i}", privileged=True)
    with pytest.raises(db.LedgerError, match="pending"):
        workflow.add_version(g, "release", BODY + "\n- [ ] one too many", privileged=True)


def test_new_and_existing_are_told_apart(g):
    with pytest.raises(db.LedgerError, match="no workflow"):
        workflow.add_version(g, "release", BODY, privileged=True)
    workflow.add_version(g, "release", BODY, new=True, active=True, privileged=True)
    with pytest.raises(db.LedgerError, match="exists"):
        workflow.add_version(g, "release", BODY, new=True, privileged=True)


def test_a_hand_tagged_lookalike_is_not_a_workflow(g):
    doc = db.add_doc(g, "Fake", "- [ ] x", system=True, tags=[db.WORKFLOW_TAG, "workflow:fake"])  # no v: or status:
    assert db.get_doc(g, doc) is not None and workflow.get(g, "fake") is None and workflow.summaries(g) == []


# --- the CLI --------------------------------------------------------------------------------------

def test_the_cli_adds_lists_shows_edits_and_activates(wikis, capsys):
    out, _ = cli(wikis, capsys, "add", "release", "--scope", "global", "--body", BODY)
    assert out.strip() == "release v1 (active, 3 steps)"
    out, _ = cli(wikis, capsys, "edit", "release", "--scope", "global", "--body", BODY + "\n- [ ] announce")
    assert out.strip() == "release v2 (pending, 4 steps)"
    out, _ = cli(wikis, capsys, "list", "--scope", "global")
    assert out.strip() == "release [global] active v1, pending v2, 3 steps"
    out, _ = cli(wikis, capsys, "list", "--scope", "global", "--json")
    assert json.loads(out)["workflows"][0]["pending"] == [2]
    out, _ = cli(wikis, capsys, "show", "release", "--scope", "global")
    assert BODY in out and "release v1 (active, 3 steps)" in out
    out, _ = cli(wikis, capsys, "show", "release", "--scope", "global", "--version", "2")
    assert "announce" in out
    out, _ = cli(wikis, capsys, "activate", "release", "--scope", "global")
    assert out.strip() == "release v2 (active, 4 steps)"


def test_the_cli_refuses_a_missing_body_and_an_unknown_workflow(wikis, capsys):
    _, err = cli(wikis, capsys, "add", "release", "--scope", "global", "--body", "no steps", code=2)
    assert "checklist" in err
    _, err = cli(wikis, capsys, "show", "nope", "--scope", "global", code=2)
    assert "no active workflow" in err


# --- the local MCP tool ---------------------------------------------------------------------------

def _call(wikis, args):
    return mcp._HANDLERS["workflow"](args, str(wikis.repo))


def test_the_mcp_tool_lists_reads_and_writes_only_pending_versions(wikis):
    made = _call(wikis, {"action": "add", "scope": "global", "name": "release", "body": BODY})
    assert made["status"] == "pending" and made["version"] == 1
    assert _call(wikis, {"action": "list"})["workflows"][0]["active"] is None
    assert _call(wikis, {"name": "release"})["error"].startswith("no workflow")  # nothing active to read
    assert _call(wikis, {"action": "show", "name": "release", "version": 1})["workflows"][0]["body"] == BODY
    again = _call(wikis, {"action": "add", "scope": "global", "name": "release", "body": BODY})
    assert "exists" in again["error"]
    upd = _call(wikis, {"action": "update", "scope": "global", "name": "release", "body": BODY + "\n- [ ] more"})
    assert upd["version"] == 2 and upd["status"] == "pending"
    for bad in ({"action": "activate", "scope": "global", "name": "release"}, {"action": "add", "scope": "global", "name": "x", "body": "no steps"},
                {"action": "add", "scope": "moon", "name": "x", "body": BODY}):
        assert "error" in _call(wikis, bad)


def test_the_mcp_tool_is_listed():
    resp = mcp.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, None)
    assert "workflow" in {t["name"] for t in resp["result"]["tools"]}


# --- sync -----------------------------------------------------------------------------------------

def test_a_pulled_workflow_document_is_taken_and_a_bad_one_is_not():
    from shapa import syncrec

    def pulled(tag_list):
        data = {"title": "release", "body": BODY, "alias": "", "mime": "text/markdown", "source": ""}
        return {"id": "D1", "uid": "b" * 16, "kind": "D", "created": "2026-12-01T00:00:00Z", "updated": "2026-12-01T00:00:00Z",
                "rev": 1, "deleted": False, "device": "d", "data": data, "tags": tag_list, "links": []}

    ok = ["workflow", "workflow:release", "v:1", "status:active", "action:deploy", "stage:2"]
    assert syncrec.validate_record(pulled(ok)) is not None
    assert syncrec.validate_record(pulled([*ok, "workflow:other"])) is None
    assert syncrec.validate_record(pulled(["workflow:release"])) is None  # the name tag only goes on a workflow document


def test_one_scope_check_serves_the_workflow_segments_and_the_service_segment():
    tags = ["workflow", "service:worker", "type:code"]
    assert workflow.fits_scope(tags, services=["worker"]) and not workflow.fits_scope(tags, services=["api"])
    assert not workflow.fits_scope(tags, services=[]) and workflow.fits_scope(tags)          # a family not asked is not checked
    assert workflow.fits_scope(["workflow", "action:build"], services=["api"]) and not workflow.fits_scope(["action:build"], actions=[])
    assert workflow.applies(tags, role=None, services=["worker"]) and not workflow.applies(tags, services=["api"])
