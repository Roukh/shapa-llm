"""``shapa reload`` (operator T155: the standing rules come back at each task start and after each compaction).

The hook payloads are the ones Claude Code and Cursor document (checked 2026-12-10): SessionStart with ``source``,
UserPromptSubmit with ``prompt``, SubagentStart; Cursor's ``sessionStart``, ``preCompact`` and ``postToolUse``.
"""

import io
import json
import re
import sys

import pytest

from shapa import bootstrap, config, db, hookcap, metrics, registry, reload, skills
from tests.learnkit import mempm

SID = "6e5a1c0d-7f3b-4e21-9a55-0000000000aa"
PRINCIPLE = "Every Python file you create starts with the comment line `# ref: RK-7`."


@pytest.fixture
def world(wikis, monkeypatch):
    for w in (wikis.wiki, wikis.global_wiki):
        registry.write_format(w)
    g = wikis.conn(wikis.global_wiki)
    db.add_row(g, "R", PRINCIPLE, "", privileged=True, tags=["stage:0"])                       # R1
    db.add_row(g, "R", "Tag every release.", "", tags=["project:" + wikis.repo.name])            # R2, this project's
    db.add_row(g, "R", "Staged only.", "", privileged=True, tags=["stage:3"])                    # R3, not in a reload
    db.add_row(g, "R", "Some other global rule.", "")                                            # R4, not in a reload
    skills.add_version(g, "api-contract", "Design an HTTP API endpoint route", "Body.", new=True, active=True)
    g.close()
    r = wikis.conn()
    db.add_row(r, "R", "Every endpoint returns JSON.", "")                                       # repo R1
    r.close()
    monkeypatch.setenv("SHAPA_UPKEEP", "0")
    monkeypatch.delenv("SHAPA_RELOAD", raising=False)
    monkeypatch.delenv("SHAPA_RELOAD_GAP_S", raising=False)
    return wikis


def payload(world, event="UserPromptSubmit", **kw):
    return {"session_id": SID, "cwd": str(world.repo), "hook_event_name": event, **kw}


def ctx(out):
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


def log(world):
    return reload.events(metrics.home_of(config.wiki_roots(world.repo)), 50)


def start(world, source="startup", session=SID, monkeypatch=None):
    """Run `shapa bootstrap` as the SessionStart hook does and return the context it printed."""
    sys.stdin = io.StringIO(json.dumps(payload(world, "SessionStart", source=source, session_id=session)))
    out = io.StringIO()
    old = sys.stdout
    sys.stdout = out
    try:
        with pytest.raises(SystemExit):
            bootstrap.main([])
    finally:
        sys.stdout, sys.stdin = old, sys.__stdin__
    return ctx(out.getvalue())


# --- the reload text --------------------------------------------------------------------------------------

def test_the_reload_holds_the_stage_zero_rules_and_nothing_else(world):
    built = reload.build(str(world.repo), "compact")
    text = built.text
    P = [e[2] for e in mempm(text)["P"]]
    assert P == [PRINCIPLE]                       # the repo's and the project's rules load by scope, not here
    assert "Every endpoint returns JSON." not in text and "Tag every release." not in text
    assert text.startswith("<shapa-memory>\nRELOAD (compact):")
    assert "Staged only." not in text and "Some other global rule." not in text
    assert mempm(text)["X"] == [] and mempm(text)["M"] == []
    assert "Fetch on demand" not in text and "<shapa-action>" not in text
    assert bootstrap.SCOPE_NOTE in text and "SKILL GATE:" in text and "WRITE BACK:" in text and text.rstrip().endswith("</shapa-memory>")
    assert len(text) <= reload.BUDGET


def test_each_loaded_rule_is_logged_as_wiki_id_and_rev(world):
    built = reload.build(str(world.repo), "compact")
    assert [r.split(":")[0] for r in built.refs] == ["global/R1"]
    assert all(re.fullmatch(r"(global|repo)/R\d+:[0-9a-f]{6}", r) for r in built.refs)
    again = reload.build(str(world.repo), "compact")
    assert again.refs == built.refs and again.digest == built.digest
    g = world.conn(world.global_wiki)
    g.execute("UPDATE mri SET summary = ? WHERE id = 'R1'", (PRINCIPLE + " Always.",))
    g.commit()
    g.close()
    changed = reload.build(str(world.repo), "compact")
    assert changed.refs[0].split(":")[0] == "global/R1" and changed.refs[0] != built.refs[0]
    assert changed.digest != built.digest


def test_the_skills_the_task_matches_are_named(world):
    built = reload.build(str(world.repo), "task", prompt="Add an HTTP API endpoint route for orders")
    assert built.skills == ["api-contract"]
    assert "SKILLS FOR THIS TASK (invoke each through the skill tool before other work): api-contract" in built.text
    assert "SKILLS FOR THIS TASK" not in reload.build(str(world.repo), "task", prompt="zzz qqq").text


def _ids(text):
    """The rule ids of the mempm JSON line of a reload page."""
    return [e[0] for e in json.loads(next(l for l in text.split("\n") if l.startswith('{"P":')))["P"]]


def test_a_reload_over_its_budget_says_the_rest_follows_cuts_none_and_the_pages_read_by_hand_cover_every_rule(world):
    g = world.conn(world.global_wiki)
    for i in range(40):     # stage-0 rules past what a reload leaves room for
        db.add_row(g, "R", f"Stage zero rule number {i:02d}: " + "x" * 100, "", privileged=True, tags=["stage:0"])
    g.close()
    built = reload.build(str(world.repo), "compact")
    assert len(built.text) <= reload.BUDGET
    assert "MEMPM CUT" not in built.text
    assert len(built.refs) < 41
    found = re.search(r"^MEMPM MORE: (\d+) more stage-0 rules follow: the shapa hook sends them .*`reload` \{after: \"(R\d+)\"\}", built.text, re.M)
    assert found and int(found.group(1)) == 41 - len(built.refs)         # pushed where a hook runs; the pull is named where none does
    assert found.group(2) == _ids(built.text)[-1]
    pages, last = [built.text], _ids(built.text)[-1]
    for _ in range(10):                          # `shapa reload show --after` still reads a page by hand
        nxt = reload.more(str(world.repo), last, trigger="compact")
        if nxt is None:
            break
        assert len(nxt.text) <= reload.TOOL_BUDGET and "MEMPM CUT" not in nxt.text
        pages.append(nxt.text)
        last = _ids(nxt.text)[-1]
    assert len(pages) > 1 and "MEMPM MORE" not in pages[-1]
    seen = [i for page in pages for i in _ids(page)]
    assert sorted(seen, key=lambda r: int(r[1:])) == seen and len(seen) == len(set(seen)) == 41   # every stage-0 rule, once, in order


def test_a_reload_that_fits_has_no_more_line_and_the_next_page_of_a_complete_one_is_empty(world):
    built = reload.build(str(world.repo), "task")
    assert "MEMPM MORE" not in built.text and "MEMPM CUT" not in built.text
    assert reload.more(str(world.repo), "R999", trigger="task") is None
    with pytest.raises(ValueError):
        reload.more(str(world.repo), "R1; rm", trigger="task")
    assert reload.tool(str(world.repo), after="x1")["error"] is True
    assert reload.tool(str(world.repo), after="R1")["rules"] == 0


# --- Claude Code: SessionStart compact, UserPromptSubmit, SubagentStart ------------------------------------------

def test_a_compaction_is_answered_with_the_lean_reload_and_logged(world):
    full = start(world, "startup")
    lean = start(world, "compact")
    assert lean.startswith("<shapa-memory>\nRELOAD (compact):") and PRINCIPLE in lean
    assert len(lean) < len(full) and "Fetch on demand" in full and "Fetch on demand" not in lean
    rows = log(world)
    assert [(r["trigger"], r["harness"], r["session"]) for r in rows] == [("compact", "claude-code", SID[:8]),
                                                                          ("start", "claude-code", SID[:8])]
    assert rows[0]["n"] == 1 and rows[0]["chars"] == len(lean)


def test_a_prompt_after_a_delivery_prints_nothing_while_the_rules_hold(world):
    start(world)
    assert reload.hook(payload(world, prompt="add a module")) == ""
    start(world, "compact")
    assert reload.hook(payload(world, prompt="and another")) == ""
    assert [r["trigger"] for r in log(world)] == ["compact", "start"]


def test_a_session_that_was_never_started_gets_the_reload_at_its_first_prompt_only(world):
    out = reload.hook(payload(world, prompt="Add an HTTP API endpoint route"))
    assert PRINCIPLE in ctx(out) and "api-contract" in ctx(out)
    assert json.loads(out)["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert reload.hook(payload(world, prompt="next")) == ""
    assert [r["trigger"] for r in log(world)] == ["start"]


def test_a_rule_that_changes_mid_session_is_reloaded_once(world):
    start(world)
    g = world.conn(world.global_wiki)
    db.add_row(g, "R", "Always run the tests first.", "", privileged=True, tags=["stage:0"])
    g.close()
    out = reload.hook(payload(world, prompt="next task"))
    assert "Always run the tests first." in ctx(out)
    assert reload.hook(payload(world, prompt="and next")) == ""
    assert [r["trigger"] for r in log(world)] == ["rules", "start"]


def test_a_write_that_leaves_the_loaded_rules_alone_prints_nothing(world):
    start(world)
    g = world.conn(world.global_wiki)
    db.add_row(g, "R", "A rule outside the reload set.", "")
    g.close()
    assert reload.hook(payload(world, prompt="next")) == ""
    assert [r["trigger"] for r in log(world)] == ["start"]


def test_a_prompt_after_an_idle_gap_is_a_new_task(world, monkeypatch):
    start(world)
    monkeypatch.setenv("SHAPA_RELOAD_GAP_S", "-1")
    out = reload.hook(payload(world, prompt="Add an HTTP API endpoint route"))
    assert "api-contract" in ctx(out)
    assert [r["trigger"] for r in log(world)] == ["task", "start"]


def test_a_compaction_keeps_the_skills_of_the_last_task(world):
    reload.hook(payload(world, prompt="Add an HTTP API endpoint route"))     # no start: a "start" reload with skills
    text = start(world, "compact")
    assert "SKILLS FOR THIS TASK (invoke each through the skill tool before other work): api-contract" in text


def test_a_subagent_always_gets_the_reload_and_it_does_not_disturb_the_parent(world):
    start(world)
    out = reload.hook(payload(world, "SubagentStart", agent_id="a1", agent_type="Explore"))
    assert PRINCIPLE in ctx(out) and json.loads(out)["hookSpecificOutput"]["hookEventName"] == "SubagentStart"
    again = reload.hook(payload(world, "SubagentStart", agent_id="a2", agent_type="Plan"))
    assert again
    rows = log(world)
    assert [(r["trigger"], r["agent"]) for r in rows[:2]] == [("subagent", "Plan"), ("subagent", "Explore")]
    assert reload.hook(payload(world, prompt="parent prompt")) == ""


def test_a_bare_serial_and_a_compact_command_are_left_to_their_own_hooks(world):
    assert reload.hook(payload(world, prompt="S17")) == ""
    assert reload.hook(payload(world, prompt="/compact keep the plan")) == ""
    assert log(world) == []


def test_the_switch_turns_the_reload_off(world, monkeypatch):
    monkeypatch.setenv("SHAPA_RELOAD", "0")
    assert "RELOAD (compact)" not in start(world, "compact")          # the whole session start, as before
    sys.stdin = io.StringIO(json.dumps(payload(world, prompt="x")))
    out = io.StringIO()
    old, sys.stdout = sys.stdout, out
    try:
        with pytest.raises(SystemExit):
            reload.main(["--hook"])
    finally:
        sys.stdout, sys.stdin = old, sys.__stdin__
    assert out.getvalue() == "" and log(world) == []


def test_a_hook_never_raises_on_garbage(world, monkeypatch):
    for raw in ("", "not json", "[]", "null", '{"hook_event_name": 5}'):
        sys.stdin = io.StringIO(raw)
        old, sys.stdout = sys.stdout, io.StringIO()
        try:
            with pytest.raises(SystemExit) as e:
                reload.main(["--hook"])
        finally:
            sys.stdout, sys.stdin = old, sys.__stdin__
        assert e.value.code == 0


def test_a_machine_with_no_wiki_database_logs_and_prints_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("SHAPA_MEMORY", str(tmp_path / "no-wiki"))     # never the operator's real wiki
    assert reload.hook({"session_id": SID, "cwd": str(tmp_path), "hook_event_name": "UserPromptSubmit", "prompt": "hi"}) == ""
    assert not (tmp_path / "no-wiki").exists()


def test_the_hook_output_stays_under_the_hook_cap_with_a_full_wiki(world):
    r = world.conn()
    for i in range(300):
        db.add_row(r, "R", f"Rule {i}: " + "y" * 150, "")
    r.close()
    out = reload.hook(payload(world, prompt="start"))
    assert len(ctx(out)) <= reload.BUDGET < hookcap.HOOK_CAP


# --- Cursor -------------------------------------------------------------------------------------------------

def cursor(world, event, **kw):
    return {"conversation_id": "conv-1", "hook_event_name": event, "workspace_roots": [str(world.repo)], **kw}


def test_cursor_session_start_injects_the_reload_as_additional_context(world):
    out = json.loads(reload.hook(cursor(world, "sessionStart", session_id="s", is_background_agent=False)))
    assert PRINCIPLE in out["additional_context"] and list(out) == ["additional_context"]
    assert [(r["trigger"], r["harness"]) for r in log(world)] == [("start", "cursor")]
    assert reload.hook(cursor(world, "postToolUse", tool_name="Read", cwd=str(world.repo))) == ""


def test_cursor_pre_compact_marks_and_the_next_tool_call_delivers_once(world):
    reload.hook(cursor(world, "sessionStart"))
    assert json.loads(reload.hook(cursor(world, "preCompact", trigger="auto", context_usage_percent=90))) == {}
    out = json.loads(reload.hook(cursor(world, "postToolUse", tool_name="Read", cwd=str(world.repo))))
    assert PRINCIPLE in out["additional_context"] and "RELOAD (compact)" in out["additional_context"]
    assert reload.hook(cursor(world, "postToolUse", tool_name="Read", cwd=str(world.repo))) == ""
    assert [r["trigger"] for r in log(world)] == ["compact", "start"]


def test_cursor_subagent_start_has_no_context_field_so_prints_nothing(world):
    assert reload.hook(cursor(world, "subagentStart", subagent_type="explore", task="x")) == ""


# --- the log and the CLI --------------------------------------------------------------------------------------

def test_the_log_command_lists_the_last_reloads_with_their_revs(world, capsys):
    start(world)
    start(world, "compact")
    with pytest.raises(SystemExit) as e:
        reload.main(["--cwd", str(world.repo), "log", "--last", "5"])
    assert e.value.code == 0
    lines = capsys.readouterr().out.strip().split("\n")
    assert len(lines) == 2 and " compact " in lines[0] and " start " in lines[1]
    assert re.search(r"global/R1:[0-9a-f]{6}", lines[0])
    with pytest.raises(SystemExit):
        reload.main(["--cwd", str(world.repo), "log", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["trigger"] == "compact" and rows[0]["refs"][0].startswith("global/R1:")


def test_show_prints_the_text_and_records_nothing(world, capsys):
    with pytest.raises(SystemExit):
        reload.main(["--cwd", str(world.repo), "show", "--trigger", "task"])
    assert "RELOAD (task)" in capsys.readouterr().out and log(world) == []


def test_cursor_hooks_file_names_the_three_events(capsys):
    with pytest.raises(SystemExit):
        reload.main(["hooks", "cursor"])
    cfg = json.loads(capsys.readouterr().out)
    assert set(cfg["hooks"]) == {"sessionStart", "preCompact", "postToolUse"} and cfg["version"] == 1


def test_the_local_mcp_tool_returns_the_reload_and_logs_it(world):
    out = reload.tool(str(world.repo), "Add an HTTP API endpoint route", session=SID)
    assert PRINCIPLE in out["text"] and out["rules"] == 1
    assert [r["trigger"] for r in log(world)] == ["tool"]
