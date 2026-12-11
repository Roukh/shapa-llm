"""Scope tags (F45, J277): ``action:NAME`` (a fixed list), ``service:NAME`` and ``folder:PATH`` on rules, memories, skill
versions and workflow documents, beside the stage tag. (The file keeps the name the job's verify command gives it.)"""

import json

import pytest

from shapa import db, scope, syncrec


@pytest.fixture
def g(wikis):
    c = wikis.conn(wikis.global_wiki)
    yield c
    c.close()


def tags(conn, rid):
    return set(db._tags_of(conn, rid))


def workflow_doc(conn, tag_list=()):
    return db.add_doc(conn, "Release", "- [ ] tag\n- [ ] push", system=True,
                      tags=[db.WORKFLOW_TAG, "workflow:release", *tag_list])


def skill_doc(conn, tag_list=()):
    return db.add_doc(conn, "demo v1", "---\nname: demo\ndescription: d\n---\nbody", system=True,
                      tags=[db.SKILL_TAG, "skill:demo", "v:1", "status:active", *tag_list])


# --- the vocabulary -------------------------------------------------------------------------------

def test_the_action_list_is_fixed_and_the_old_segments_are_gone():
    assert db.ACTIONS == ("build", "review", "test", "deploy", "commit", "research", "write", "plan")
    assert not hasattr(db, "SEGMENTS")


@pytest.mark.parametrize("name", db.ACTIONS)
def test_every_action_is_taken_by_a_rule_and_a_memory(g, name):
    r, _ = db.add_row(g, "R", f"Use plain words {name}", "", tags=[f"action:{name}"])
    m, _ = db.add_row(g, "M", f"Prefers it {name}", "", tags=[f"action:{name}"])
    assert tags(g, r) == {f"action:{name}"} == tags(g, m)


def test_a_skill_version_and_a_workflow_document_take_scopes(g):
    assert "action:deploy" in tags(g, skill_doc(g, ["action:deploy"]))
    assert {"action:build", "service:hosted"} <= tags(g, workflow_doc(g, ["action:build", "service:hosted"]))


@pytest.mark.parametrize("bad", ["action:", "action:cooking", "action:Build", "action:build/x", "action:٣", "action:build;x",
                                 "action:writing"])
def test_an_action_outside_the_list_is_refused(g, bad):
    with pytest.raises(db.LedgerError):
        db.add_row(g, "R", "Rule for " + str(ord(bad[-1])), "", tags=[bad])


def test_segment_is_no_longer_engine_vocabulary(g):
    r, _ = db.add_row(g, "R", "A topic tag", "", tags=["segment:writing"])
    assert tags(g, r) == {"segment:writing"}


def test_a_record_may_carry_several_scopes_of_each_kind_up_to_a_bound(g):
    r, _ = db.add_row(g, "R", "Wide rule", "", tags=["action:build", "action:test", "service:api", "service:web",
                                                    "folder:hosted/src", "folder:tests", "project:shapa", "stage:3"])
    assert len(tags(g, r)) == 8
    with pytest.raises(db.LedgerError, match="at most 8"):
        db.add_row(g, "R", "Too wide", "", tags=[f"folder:d{i}" for i in range(9)])
    db.tag(g, r, ["action:deploy"], privileged=True)  # adding one more is fine
    assert "action:deploy" in tags(g, r)


def test_kinds_that_are_not_content_take_no_scope(g):
    i, _ = db.add_row(g, "I", "A mistake", "")
    t = db.add_item(g, "T", "A task")
    d = db.add_doc(g, "Notes", "text")
    for target in (i, t, d):
        for tag in ("action:build", "service:api", "folder:src"):
            if target == t and tag == "action:build":
                continue  # a job or task names the action it is (below)
            with pytest.raises(db.LedgerError, match="applies to"):
                db.tag(g, target, [tag], privileged=True)
    db.tag(g, t, ["action:build"], privileged=True)
    assert "action:build" in tags(g, t)
    with pytest.raises(db.LedgerError, match="action:"):
        db.tag(g, t, ["action:cooking"], privileged=True)
    with pytest.raises(db.LedgerError, match="applies to"):
        db.add_doc(g, "Notes two", "text", project="other", tags=["action:build"])


@pytest.mark.parametrize("bad", ["Action:build", "ACTION:build", "action​:build", "ａction:build", "Service:api", "service​:api",
                                 "Folder:src", "folder​:src", "Workflow", "workflow​:release", "Workflow:release"])
def test_lookalikes_of_the_new_tags_are_refused_not_stored(g, bad):
    with pytest.raises(db.LedgerError, match="imitates"):
        db.add_row(g, "R", f"lookalike {ord(bad[0])}{len(bad)}", "", tags=[bad])


def test_the_new_tags_are_system_tags_never_topics():
    assert db.WORKFLOW_TAG in db.SYSTEM_TAGS
    assert {"action:", "service:", "folder:", "workflow:"} <= set(db.SYSTEM_TAG_PREFIXES)
    assert db.WORKFLOW_TAG in db.RESERVED_DOC_TAGS


# --- service and folder -----------------------------------------------------------------------------

@pytest.mark.parametrize("ok", ["api", "web-app", "a.b_c", "x1"])
def test_a_service_slug_is_taken(g, ok):
    r, _ = db.add_row(g, "R", f"Service {ok}", "", tags=[f"service:{ok}"])
    assert tags(g, r) == {f"service:{ok}"}


@pytest.mark.parametrize("bad", ["service:", "service:API", "service:-x", "service:a b", "service:a/b", "service:é", "service:" + "a" * 70])
def test_a_malformed_service_is_refused(g, bad):
    with pytest.raises(db.LedgerError, match="service"):
        db.add_row(g, "R", "Bad service", "", tags=[bad])


@pytest.mark.parametrize("ok", ["src", "src/app", "hosted/src", "Docs/API-v2", "a.b/c_d", "tests/fixtures/x.y"])
def test_a_repo_relative_folder_is_taken(g, ok):
    r, _ = db.add_row(g, "R", f"Scoped {ok}", "", tags=[f"folder:{ok}"])
    assert tags(g, r) == {f"folder:{ok}"}


@pytest.mark.parametrize("bad", ["folder:", "folder:/etc", "folder:../x", "folder:a/../b", "folder:./a", "folder:a//b",
                                 "folder:a/", "folder:a\\b", "folder:a b", "folder:C:/x", "folder:~/x", "folder:a/./b",
                                 "folder:..", "folder:.", "folder:é", "folder:" + "a" * 80, "folder:a\x00b", "folder:a%2e%2e/b"])
def test_an_absolute_traversing_or_malformed_folder_is_refused(g, bad):
    with pytest.raises(db.LedgerError, match="folder"):
        db.add_row(g, "R", "Bad folder", "", tags=[bad])


# --- stage tags on workflow documents -------------------------------------------------------------

def test_a_workflow_document_takes_a_stage(g):
    w = workflow_doc(g, ["stage:3"])
    assert "stage:3" in tags(g, w)
    with pytest.raises(db.LedgerError, match="stage"):
        db.add_doc(g, "Plain", "text", tags=["stage:3"])


# --- the guards stay where they were -------------------------------------------------------------

def test_an_unprivileged_writer_still_cannot_make_baseline_by_a_workflow_stage(g):
    w = workflow_doc(g, ["stage:0"])
    assert "stage:0" not in tags(g, w) and db.STAGE_PROPOSED in tags(g, w)


def test_an_agent_writer_may_scope_a_rule_but_not_write_a_workflow(g):
    # the local MCP save is unprivileged: a scope is classification, not authority
    r, _ = db.add_row(g, "R", "Agent rule", "", tags=["action:review", "folder:src"], privileged=False)
    assert {"action:review", "folder:src"} <= tags(g, r)
    with pytest.raises(db.LedgerError, match="reserved"):
        db.add_doc(g, "Mine", "- [ ] x", tags=["workflow", "workflow:mine"])
    with pytest.raises(db.LedgerError, match="engine"):
        db.tag(g, workflow_doc(g), ["workflow:other"])
    with pytest.raises(db.LedgerError, match="workflow document"):
        db.add_row(g, "R", "Impersonator", "", tags=["role:subagent"])
    with pytest.raises(db.LedgerError, match="workflow:NAME"):
        db.add_doc(g, "Notes", "text", tags=["workflow:release"])


def test_a_second_workflow_name_or_a_bad_name_is_refused(g):
    with pytest.raises(db.LedgerError, match="workflow"):
        db.add_doc(g, "Two", "x", system=True, tags=["workflow", "workflow:a", "workflow:b"])
    with pytest.raises(db.LedgerError, match="workflow"):
        db.add_doc(g, "Bad", "x", system=True, tags=["workflow", "workflow:Bad Name"])


# --- add and drop (the CLI's helper) ----------------------------------------------------------------

def test_add_and_drop_keep_the_other_scopes_and_the_stage(g):
    r, _ = db.add_row(g, "R", "Move me", "", tags=["action:build", "stage:2"])
    assert scope.add_scope(g, r, "folder", "hosted/src") == r
    assert scope.add_scope(g, r, "action", "test") == r
    assert tags(g, r) == {"action:build", "action:test", "folder:hosted/src", "stage:2"}
    scope.drop_scope(g, r, "action", "build")
    assert tags(g, r) == {"action:test", "folder:hosted/src", "stage:2"}
    with pytest.raises(db.LedgerError, match="action"):
        scope.add_scope(g, r, "action", "cooking")
    with pytest.raises(db.LedgerError, match="scope is one of"):
        scope.add_scope(g, r, "segment", "writing")
    t = db.add_item(g, "T", "A task")
    with pytest.raises(db.LedgerError):
        scope.add_scope(g, t, "action", "build")


def test_add_works_on_a_skill_version_and_a_workflow(g):
    s, w = skill_doc(g), workflow_doc(g)
    scope.add_scope(g, s, "action", "deploy")
    scope.add_scope(g, w, "service", "api")
    assert "action:deploy" in tags(g, s) and "service:api" in tags(g, w)


def test_the_cli_adds_drops_and_lists(wikis, capsys):
    c = wikis.conn(wikis.global_wiki)
    r, _ = db.add_row(c, "R", "A rule", "")
    c.close()

    def cli(*argv):
        with pytest.raises(SystemExit) as e:
            scope.main(["--cwd", str(wikis.repo), *argv])
        assert e.value.code == 0
        return capsys.readouterr().out

    assert cli("add", r, "action", "plan").strip() == f"{r} action:plan"
    cli("add", r, "folder", "tests")
    listed = json.loads(cli("list", "--json"))
    assert listed["records"] == [{"id": r, "scopes": ["action:plan", "folder:tests"], "summary": "A rule"}]
    assert listed["actions"] == list(db.ACTIONS)
    assert cli("drop", r, "folder", "tests").strip() == f"{r} dropped folder:tests"


def test_a_new_skill_version_keeps_the_scopes_of_the_one_before(g):
    from shapa import skills

    skills.add_version(g, "demo", "does a thing", "body", new=True, active=True)
    v1 = skills.get(g, "demo")
    scope.add_scope(g, v1.doc_id, "action", "deploy")
    scope.add_scope(g, v1.doc_id, "service", "api")
    db.retag(g, v1.doc_id, add=["folder:hosted/src"], privileged=True)
    v2 = skills.add_version(g, "demo", "", "more body")
    assert {"action:deploy", "service:api", "folder:hosted/src"} <= tags(g, v2.doc_id)


# --- sync: a pulled record is held to the same shape ---------------------------------------------------

def _pulled(tag_list, kind="R"):
    data = {"summary": "Use plain words", "body": ""}
    return {"id": f"{kind}1", "uid": "a" * 16, "kind": kind, "created": "2026-12-01T00:00:00Z", "updated": "2026-12-01T00:00:00Z",
            "rev": 1, "deleted": False, "device": "d", "data": data, "tags": tag_list, "links": []}


def test_a_pulled_record_with_a_bad_scope_is_refused():
    assert syncrec.validate_record(_pulled(["action:build", "service:api", "folder:src"])) is not None
    assert syncrec.validate_record(_pulled(["action:cooking"])) is None
    assert syncrec.validate_record(_pulled(["service:A B"])) is None
    assert syncrec.validate_record(_pulled(["folder:../x"])) is None
    assert syncrec.validate_record(_pulled(["Action:build"])) is None
    assert syncrec.validate_record(_pulled(["action:build"], kind="I")) is None
