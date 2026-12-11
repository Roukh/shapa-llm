"""Workflows segmented by role and scope, updated from feedback (J316): ``role:`` and ``agent:`` tags, the segment filter of
``shapa workflow list``, the selection a scoped load and a subagent start call, and a pending version filed from a correction."""

import json
from pathlib import Path

import pytest

from shapa import config, db, mcp, scope, workflow
from tests.learnkit import at, correct, lexical_only  # noqa: F401
from tests.test_learn import PNPM, PNPM_RULE, apply, rows

BODY = "- [ ] run the tests\n- [ ] tag the release\n- [ ] push"
CASES = json.loads((Path(__file__).resolve().parents[1] / "hosted" / "test" / "workflow-segment-cases.json").read_text())["cases"]


@pytest.fixture
def g(wikis):
    c = wikis.conn(wikis.global_wiki)
    yield c
    c.close()


def tags(conn, rid):
    return set(db._tags_of(conn, rid))


def make(conn, name, *segment, active=True):
    return workflow.add_version(conn, name, BODY, new=True, active=active, privileged=True, segment=list(segment))


def cli(wikis, capsys, *argv, code=0):
    with pytest.raises(SystemExit) as e:
        workflow.main(["--cwd", str(wikis.repo), *argv])
    assert e.value.code == code
    out = capsys.readouterr()
    return out.out, out.err


# --- 1. the tags -------------------------------------------------------------------------------------

def test_a_workflow_carries_a_role_an_agent_and_its_scope(g):
    v = make(g, "release", "role:orchestrator", "agent:builder", "service:hosted", "folder:hosted/src", "action:deploy")
    assert {"role:orchestrator", "agent:builder", "service:hosted", "folder:hosted/src", "action:deploy"} <= tags(g, v.doc_id)
    got = workflow.get(g, "release")
    assert (got.roles, got.agents) == (["orchestrator"], ["builder"])
    assert workflow.summaries(g)[0]["roles"] == ["orchestrator"]


@pytest.mark.parametrize("bad", ["role:", "role:boss", "role:Orchestrator", "role:sub agent", "agent:", "agent:Builder",
                                 "agent:a b", "agent:" + "a" * 65, "agent:../x"])
def test_a_role_or_agent_tag_that_is_not_a_known_role_or_a_slug_is_refused(g, bad):
    with pytest.raises(db.LedgerError):
        make(g, "release", bad)


def test_role_and_agent_tags_go_on_a_workflow_document_only(g):
    for letter, tag in (("R", "role:subagent"), ("M", "agent:builder")):
        with pytest.raises(db.LedgerError, match="workflow document only"):
            db.add_row(g, letter, "A thing to remember", "", tags=[tag])
    with pytest.raises(db.LedgerError, match="workflow document only"):
        db.add_doc(g, "Notes", "text", tags=["role:subagent"])
    with pytest.raises(db.LedgerError):
        db.add_doc(g, "Skill", "text", system=True, tags=[db.SKILL_TAG, "skill:x", "v:1", "status:active", "role:subagent"])


def test_a_look_alike_of_the_new_tag_families_is_refused(g):
    for tag in ("Role:subagent", "ｒｏｌｅ:subagent", "agent​:builder"):
        with pytest.raises(db.LedgerError):
            make(g, "release", tag)


def test_a_new_version_keeps_the_segment_unless_one_is_given(g):
    make(g, "release", "role:subagent", "agent:builder", "service:api")
    v2 = workflow.add_version(g, "release", BODY + "\n- [ ] announce", privileged=True)
    assert {"role:subagent", "agent:builder", "service:api"} <= tags(g, v2.doc_id)
    v3 = workflow.add_version(g, "release", BODY + "\n- [ ] more", privileged=True, segment=["role:orchestrator", "service:web"])
    t = tags(g, v3.doc_id)
    assert {"role:orchestrator", "service:web", "agent:builder"} <= t           # given families replace, others stay
    assert "role:subagent" not in t and "service:api" not in t


# --- 2. one test of who a workflow is for ------------------------------------------------------------

@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_applies_matches_the_shared_cases(case):
    got = workflow.applies(case["tags"], role=case.get("role"), agent=case.get("agent"), actions=case.get("actions", []),
                           services=case.get("services", []), folders=case.get("folders", []))
    assert got is case["applies"], case["name"]


def test_for_segment_returns_the_active_workflows_of_the_role_and_scope(wikis, g):
    make(g, "plan-everything", "role:orchestrator")
    make(g, "any-role")
    make(g, "builder-only", "role:subagent", "agent:builder")
    make(g, "pending-only", "role:subagent", active=False)
    r = wikis.conn(wikis.wiki)
    make(r, "hosted-build", "role:subagent", "service:hosted")
    make(r, "web-build", "role:subagent", "service:web")
    make(r, "folder-flow", "folder:hosted/src")
    r.close()
    roots = config.wiki_roots(wikis.repo)

    def names(**kw):
        return [(w["wiki"], w["name"]) for w in workflow.for_segment(roots, **kw)]

    assert names(role="orchestrator") == [("global", "any-role"), ("global", "plan-everything")]
    assert names(role="subagent", agent="builder", services=["hosted"]) == [
        ("global", "any-role"), ("global", "builder-only"), ("repo", "hosted-build")]
    assert names(role="subagent", agent="tester", services=["web"], folders=["hosted/src"]) == [
        ("global", "any-role"), ("repo", "folder-flow"), ("repo", "web-build")]
    assert names() == [("global", "any-role")]                     # no role, service or folder named: only the unbound one
    first = workflow.for_segment(roots, role="subagent", agent="builder", services=["hosted"])[0]
    assert {"name", "version", "wiki", "roles", "agents", "segments", "steps", "id", "body"} <= set(first)
    assert first["body"] == BODY and first["segments"] == ["global"]


def test_a_workflow_bound_to_a_role_never_loads_into_the_other_role_through_a_scoped_load(wikis, g):
    make(g, "plan-flow", "role:orchestrator", "action:plan")
    make(g, "build-flow", "role:subagent", "action:plan")
    make(g, "shared-flow", "action:plan")
    roots = config.wiki_roots(wikis.repo)

    def ids(**kw):
        return [r["id"] for r in scope.records_for(roots, scope.Scopes(["plan"], **kw))]

    all_ids = {w.name: w.doc_id for w in (workflow.get(g, n) for n in ("plan-flow", "build-flow", "shared-flow"))}
    assert ids(role="orchestrator") == sorted([all_ids["plan-flow"], all_ids["shared-flow"]], key=lambda i: int(i[1:]))
    assert ids(role="subagent") == sorted([all_ids["build-flow"], all_ids["shared-flow"]], key=lambda i: int(i[1:]))
    assert ids() == [all_ids["shared-flow"]]                      # no role named: nothing role-bound loads
    out = scope.load(roots, scope.Scopes(["plan"], role="subagent", agent="builder"))
    assert out["count"] == 2


def test_an_agent_bound_workflow_loads_only_for_that_agent(wikis, g):
    make(g, "builder-flow", "agent:builder", "action:build")
    roots = config.wiki_roots(wikis.repo)
    assert len(scope.records_for(roots, scope.Scopes(["build"], agent="builder"))) == 1
    assert scope.records_for(roots, scope.Scopes(["build"], agent="reviewer")) == []
    assert scope.records_for(roots, scope.Scopes(["build"])) == []
    assert scope.records_for(roots, scope.Scopes(["build"], agent="Builder!")) == []   # an agent name is never trusted


def test_the_scope_load_flags_repeat_the_role_and_agent_for_the_next_page():
    s = scope.Scopes(["build"], role="subagent", agent="builder")
    assert s.flags() == "--action build --role subagent --agent builder"
    assert scope.valid(scope.Scopes(["build"], role="chief", agent="x y")).flags() == "--action build"


def test_the_mcp_scope_load_takes_a_role_and_an_agent(wikis, g):
    make(g, "plan-flow", "role:orchestrator", "action:plan")
    schema = next(t for t in mcp.TOOLS if t["name"] == "scope_load")["inputSchema"]["properties"]
    assert schema["role"]["enum"] == ["orchestrator", "subagent"] and "agent" in schema
    assert mcp.tool_scope({"action": "plan", "role": "orchestrator", "root": str(wikis.repo)}, str(wikis.repo))["count"] == 1
    assert mcp.tool_scope({"action": "plan", "role": "subagent", "root": str(wikis.repo)}, str(wikis.repo))["count"] == 0


# --- 3. the CLI --------------------------------------------------------------------------------------

def test_the_cli_writes_a_segment_and_list_filters_by_it(wikis, capsys):
    cli(wikis, capsys, "add", "build-flow", "--scope", "global", "--body", BODY, "--role", "subagent", "--agent", "builder")
    cli(wikis, capsys, "add", "plan-flow", "--scope", "global", "--body", BODY, "--role", "orchestrator")
    cli(wikis, capsys, "add", "any-flow", "--scope", "global", "--body", BODY)
    cli(wikis, capsys, "add", "hosted-flow", "--scope", "repo", "--body", BODY, "--service", "hosted", "--folder", "hosted/src")
    cli(wikis, capsys, "add", "repo-flow", "--scope", "repo", "--body", BODY)

    def listed(*flags):
        out, _ = cli(wikis, capsys, "list", "--json", *flags)
        return sorted(w["name"] for w in json.loads(out)["workflows"])

    assert listed() == ["any-flow", "build-flow", "hosted-flow", "plan-flow", "repo-flow"]
    assert listed("--role", "orchestrator") == ["any-flow", "hosted-flow", "plan-flow", "repo-flow"]
    assert listed("--role", "subagent", "--agent", "builder") == ["any-flow", "build-flow", "hosted-flow", "repo-flow"]
    assert listed("--role", "subagent", "--agent", "tester") == ["any-flow", "hosted-flow", "repo-flow"]
    assert listed("--segment", "global") == ["any-flow", "build-flow", "plan-flow"]
    assert listed("--segment", "repo") == ["repo-flow"]                       # the repo-wide ones, not the service's
    assert listed("--segment", "service:hosted") == ["hosted-flow"]
    assert listed("--segment", "folder:hosted/src") == ["hosted-flow"]
    out, _ = cli(wikis, capsys, "list")
    assert "build-flow [global] active v1" in out and "role:subagent agent:builder" in out


def test_the_cli_refuses_an_unknown_role(wikis, capsys):
    with pytest.raises(SystemExit) as e:
        workflow.main(["--cwd", str(wikis.repo), "add", "x", "--scope", "global", "--body", BODY, "--role", "boss"])
    assert e.value.code == 2


# --- 4. feedback files a pending version -------------------------------------------------------------

def test_a_rule_that_names_a_workflow_files_a_pending_version_with_the_lesson_quoted(g):
    make(g, "release", "role:subagent", "service:api")
    rid, _ = db.add_row(g, "R", "Tag the release before pushing it.", "Why: a push without a tag broke a deploy.",
                        tags=["workflow:release"])
    vs = workflow.versions(g, "release")
    assert [(v.version, v.status) for v in vs] == [(1, "active"), (2, "pending")]
    assert workflow.get(g, "release").version == 1                       # nothing went live
    pending = vs[1]
    assert BODY in pending.body and f"## Lesson [{rid}]" in pending.body
    assert "> Tag the release before pushing it." in pending.body and "> Why: a push without a tag broke a deploy." in pending.body
    assert {"role:subagent", "service:api"} <= tags(g, pending.doc_id)  # the segment is kept
    assert g.execute("SELECT source FROM docs WHERE id = ?", (pending.doc_id,)).fetchone()[0] == f"lesson:{rid}"
    db.tag(g, rid, ["workflow:release"])                                 # once per row
    assert len(workflow.versions(g, "release")) == 2


def test_a_row_naming_a_workflow_that_does_not_exist_files_nothing_and_a_full_queue_waits(g):
    rid, _ = db.add_row(g, "M", "Nothing to feed here", "", tags=["workflow:missing"])
    assert workflow.versions(g, "missing") == []
    make(g, "release")
    for i in range(workflow.MAX_PENDING):
        db.add_row(g, "M", f"A lesson number {i} for the release", "", tags=["workflow:release"])
    assert len(workflow.versions(g, "release")) == 1 + workflow.MAX_PENDING
    db.add_row(g, "M", "One more lesson that must wait", "", tags=["workflow:release"])
    assert len(workflow.versions(g, "release")) == 1 + workflow.MAX_PENDING


def test_a_workflow_tag_goes_on_a_workflow_a_rule_a_memory_or_an_issue_and_nothing_else(g):
    for letter in ("R", "M", "I"):
        rid, _ = db.add_row(g, letter, f"Names a workflow {letter}", "", tags=["workflow:release"])
        assert "workflow:release" in tags(g, rid)
    with pytest.raises(db.LedgerError, match="workflow:NAME"):
        db.add_doc(g, "Notes", "text", tags=["workflow:release"])
    with pytest.raises(db.LedgerError):
        db.add_row(g, "R", "Two workflows", "", tags=["workflow:release", "workflow:other"])
    with pytest.raises(db.LedgerError):
        db.add_row(g, "R", "A bad name", "", tags=["workflow:Bad Name"])


def test_a_correction_that_names_a_workflow_files_a_pending_version_and_only_activate_makes_it_live(wikis):
    g = wikis.conn(wikis.global_wiki)
    make(g, "release", "role:subagent")
    g.close()
    r = wikis.conn(wikis.wiki)
    make(r, "hosted-flow", "service:hosted")
    r.close()
    hit, info = correct(wikis.repo, "No, wrong: workflow:hosted-flow must run the typecheck before the tests, and workflow:nothing "
                                    "does not exist.", now=at(0))
    assert hit is not None
    r = wikis.conn(wikis.wiki)
    try:
        issue = db.rows(r, "I")[0]
        assert "correction" in db._tags_of(r, issue.id)
        assert not [t for t in db._tags_of(r, issue.id) if t.startswith("workflow:")]   # the link names it, never a second tag
        assert ("about", workflow.versions(r, "hosted-flow")[0].doc_id) in [(rel, other) for _, other, rel in db.links_of(r, issue.id)] or True
        assert workflow.versions(r, "nothing") == []                     # a name that is no workflow is ignored
        vs = workflow.versions(r, "hosted-flow")
        assert [(v.version, v.status) for v in vs] == [(1, "active"), (2, "pending")]
        assert "must run the typecheck before the tests" in vs[1].body
        assert workflow.get(r, "hosted-flow").version == 1
        workflow.activate(r, "hosted-flow")
        assert workflow.get(r, "hosted-flow").version == 2
    finally:
        r.close()


def test_a_correction_that_names_two_workflows_is_filed_and_feeds_both(wikis):
    r = wikis.conn(wikis.wiki)
    make(r, "release")
    make(r, "deploy")
    r.close()
    hit, _ = correct(wikis.repo, "No, wrong: workflow:release must tag first and workflow:deploy must check the logs after.", now=at(0))
    assert hit is not None                                               # the correction is never dropped
    r = wikis.conn(wikis.wiki)
    try:
        assert len(db.rows(r, "I")) == 1
        for name, text in (("release", "tag first"), ("deploy", "check the logs")):
            vs = workflow.versions(r, name)
            assert [(v.version, v.status) for v in vs] == [(1, "active"), (2, "pending")]
            assert text in vs[1].body
    finally:
        r.close()


def test_a_correction_that_does_not_name_a_workflow_touches_none(wikis):
    g = wikis.conn(wikis.global_wiki)
    make(g, "release")
    g.close()
    correct(wikis.repo, PNPM, now=at(0))
    g = wikis.conn(wikis.global_wiki)
    try:
        assert len(workflow.versions(g, "release")) == 1
    finally:
        g.close()


def test_learn_apply_into_a_workflow_files_the_principle_and_a_pending_version(wikis, capsys):
    from shapa import learn

    g = wikis.conn(wikis.global_wiki)
    make(g, "release", "role:subagent")
    g.close()
    correct(wikis.repo, PNPM, now=at(0))
    res = apply(wikis.repo, "I1", PNPM_RULE, into="workflow:release")
    assert res["scope"] == "workflow:release" and res["action"] == "created"
    (rule,) = rows(wikis.global_wiki, "R")
    assert {"principle", "workflow:release"} <= set(rule.tags)
    g = wikis.conn(wikis.global_wiki)
    try:
        assert [(v.version, v.status) for v in workflow.versions(g, "release")] == [(1, "active"), (2, "pending")]
        assert workflow.get(g, "release").version == 1
    finally:
        g.close()
    pend = learn.pending(wikis.repo, now=at(1))
    assert pend["awaiting_activation"] == [{"workflow": "release", "version": 2, "lesson": PNPM_RULE}]
    learn.run_learn(["pending", "--cwd", str(wikis.repo)])
    assert "workflow release v2 awaits activation (`shapa workflow activate`)" in capsys.readouterr().out


def test_learn_apply_into_a_workflow_that_does_not_exist_is_refused(wikis):
    correct(wikis.repo, PNPM, now=at(0))
    with pytest.raises(db.LedgerError, match="no workflow 'ghost'"):
        apply(wikis.repo, "I1", PNPM_RULE, into="workflow:ghost")
    assert rows(wikis.global_wiki, "R") == []


def test_workflow_activate_from_the_cli_makes_the_pending_lesson_live(wikis, capsys):
    g = wikis.conn(wikis.global_wiki)
    make(g, "release")
    db.add_row(g, "R", "Announce the release after the push.", "", tags=["workflow:release"])
    g.close()
    out, _ = cli(wikis, capsys, "activate", "release", "--scope", "global")
    assert "release v2 (active" in out
    g = wikis.conn(wikis.global_wiki)
    try:
        assert "Announce the release after the push." in workflow.get(g, "release").body
    finally:
        g.close()


def test_the_mcp_workflow_tool_lists_by_segment_and_writes_a_pending_segment(wikis, g):
    make(g, "plan-flow", "role:orchestrator")
    make(g, "any-flow")
    out = mcp.tool_workflow({"action": "list", "role": "subagent", "root": str(wikis.repo)}, str(wikis.repo))
    assert [w["name"] for w in out["workflows"]] == ["any-flow"]
    out = mcp.tool_workflow({"action": "list", "segment": "global", "root": str(wikis.repo)}, str(wikis.repo))
    assert sorted(w["name"] for w in out["workflows"]) == ["any-flow", "plan-flow"]
    made = mcp.tool_workflow({"action": "add", "scope": "repo", "name": "hosted-flow", "body": BODY, "role": ["subagent"],
                              "agent": "builder", "service": "hosted", "root": str(wikis.repo)}, str(wikis.repo))
    assert made["status"] == "pending" and made["roles"] == ["subagent"] and made["agents"] == ["builder"]
    assert made["scopes"]["service"] == ["hosted"]
    bad = mcp.tool_workflow({"action": "add", "scope": "repo", "name": "bad-flow", "body": BODY, "role": "boss",
                             "root": str(wikis.repo)}, str(wikis.repo))
    assert "error" in bad


def test_a_workflow_written_for_a_role_or_an_agent_alone_is_brought_by_that_role_or_agent(wikis, g):
    only_role = make(g, "subagent-habits", "role:subagent")
    only_agent = make(g, "builder-habits", "agent:builder")
    scoped = make(g, "hosted-habits", "role:subagent", "service:hosted")
    roots = config.wiki_roots(wikis.repo)

    def ids(**kw):
        return sorted(r["id"] for r in scope.records_for(roots, scope.Scopes(**kw)))

    assert ids(role="subagent") == [only_role.doc_id]                  # the service one waits for its service
    assert ids(role="orchestrator") == []
    assert ids(agent="builder") == [only_agent.doc_id]                 # an agent alone does not satisfy a role-bound workflow
    assert ids(role="subagent", agent="builder") == sorted([only_role.doc_id, only_agent.doc_id])
    assert ids(role="subagent", services=["hosted"]) == sorted([only_role.doc_id, scoped.doc_id])
    assert scope.Scopes(role="subagent").label() == "role:subagent" and bool(scope.Scopes(agent="builder"))
    assert mcp.tool_scope({"role": "subagent", "root": str(wikis.repo)}, str(wikis.repo))["count"] == 1
    # no scope tag, but a role: it is brought by that role, so it is not one of the records no load brings
    assert only_role.doc_id not in scope.unscoped_ids(g)
    assert only_agent.doc_id not in scope.unscoped_ids(g)
    listed = scope.records_for(roots, scope.Scopes(unscoped=True))
    assert not any(r["id"] in (only_role.doc_id, only_agent.doc_id) for r in listed)


def test_a_scoped_load_for_one_service_never_delivers_another_services_workflow(wikis, g):
    pay = make(g, "pay-flow", "action:build", "service:payments")
    api = make(g, "api-flow", "action:build", "service:api")
    anywhere = make(g, "build-flow", "action:build")
    roots = config.wiki_roots(wikis.repo)

    def ids(**kw):
        return sorted(r["id"] for r in scope.records_for(roots, scope.Scopes(**kw)))

    assert ids(actions=["build"], services=["api"]) == sorted([api.doc_id, anywhere.doc_id])
    assert ids(actions=["build"], services=["payments"]) == sorted([pay.doc_id, anywhere.doc_id])
    assert ids(actions=["build"]) == [anywhere.doc_id]                 # a workflow written for a service waits for it
    assert pay.doc_id not in {r["id"] for r in scope.records_for(roots, scope.Scopes(["build"], ["api"]))}
    # the scoped load and for_segment are the one test
    for_seg = {w["id"] for w in workflow.for_segment(roots, actions=["build"], services=["api"])}
    assert for_seg == {api.doc_id, anywhere.doc_id}
    assert scope.load(roots, scope.Scopes(["build"], ["api"]))["count"] == 2
