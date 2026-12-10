"""A correction is an issue row (operator, 2026-12-10): the tag ``correction`` is the learning loop's own,
``learn pending`` and every count of corrections read issue rows only, and ``shapa learn convert`` moves the
memory and rule rows that already carry the tag into issue rows, once."""

import json
import sqlite3

import pytest

from shapa import db, dbsync, learn, ledger, mcp, metrics, node, registry, save, syncrec
from tests.learnkit import at, lexical_only, make_repo  # noqa: F401

SAID = "Always file a layout direction as a rule in the same turn, and name its id in the reply."
CROSS = "See rule R82 for the same direction about file layout."


@pytest.fixture
def g(wikis):
    for w in (wikis.wiki, wikis.global_wiki):
        registry.write_format(w)
    c = wikis.conn(wikis.global_wiki)
    yield c
    c.close()


def tags(conn, rid):
    return set(db._tags_of(conn, rid))


def stray(conn, kind, summary, extra=(), **kw):
    """A memory or rule row carrying the tag, as an agent's `save --tags correction` made it before the tag
    was reserved (the engine's own `add_row` does not check the reserved list)."""
    return db.add_row(conn, kind, summary, "", tags=["correction", *extra], source="save", **kw)[0]


# --- the tag is reserved ---------------------------------------------------------------------------

def test_correction_is_a_learning_tag_on_both_lists():
    assert "correction" in db.LEARNING_TAGS and "correction" in db.SYSTEM_TAGS


@pytest.mark.parametrize("tag", ["correction", "Correction", "correction ", " correction", "corre​ction",
                                 "ｃorrection", "CORRECTION"])
def test_every_agent_entry_point_refuses_the_correction_tag_and_its_lookalikes(wikis, g, tag):
    with pytest.raises((ledger.CommandError, db.LedgerError)):
        ledger.row_main(["add", "M", "A memory worth keeping, stated plainly.", "--scope", "repo", "--tag", tag,
                         "--cwd", str(wikis.repo)])
    rid, _ = db.add_row(g, "M", "An ordinary memory about something else.", "", source="agent")
    with pytest.raises((ledger.CommandError, db.LedgerError)):
        ledger.row_main(["tag", rid, tag, "--scope", "global", "--cwd", str(wikis.repo)])
    assert "error" in mcp.tool_save({"scope": "repo", "type": "memory", "summary": "A memory.", "body": "Because.",
                                     "tags": [tag]}, str(wikis.repo))
    assert "error" in save.save_row(wikis.wiki, "repo", "rule", "Another rule.", "Because.", [tag])
    assert "correction" not in tags(g, rid)
    assert not any(t.lower().startswith("corr") for r in db.rows(g, "M") for t in r.tags)


@pytest.mark.parametrize("tag", ["Correction", "corre​ction", "ｃorrection"])
def test_a_lookalike_cannot_be_stored_by_the_engine_either(g, tag):
    rid, _ = db.add_row(g, "M", "A memory.", "")
    with pytest.raises(db.LedgerError):
        db.tag(g, rid, [tag])


def test_the_engines_own_correction_still_carries_the_tag(wikis):
    from tests.learnkit import correct

    correct(wikis.repo, "No, you used pnpm to install packages in the worktree, use npm install there instead.")
    c = wikis.conn()
    try:
        assert "correction" in tags(c, "I1")
    finally:
        c.close()


# --- pending and the counts read issue rows only ---------------------------------------------------

def test_a_memory_or_rule_row_with_the_tag_is_no_pending_correction(wikis, g):
    stray(g, "M", SAID)
    stray(g, "R", "An ordinary rule filed with the tag by hand.")
    res = learn.pending(wikis.repo)
    assert res["count"] == 0 and res["pending"] == []
    assert learn.awaiting_count(g) == 0
    assert node.build(g, "k")["mistakes"] == 0


def test_an_issue_row_is_still_pending_beside_the_stray_rows(wikis, g):
    stray(g, "M", SAID)
    i, _ = db.add_row(g, "I", "No, put the heading above the fold on mobile.", "Operator said so.",
                      tags=["correction"], source="correction:manual", now=at(0))
    res = learn.pending(wikis.repo)
    assert res["count"] == 1 and [x["id"] for x in res["pending"]] == [i]
    assert learn.awaiting_count(g) == 1 and node.build(g, "k")["mistakes"] == 1


def test_the_metrics_read_counts_issue_rows_only(g):
    stray(g, "M", SAID)
    db.add_row(g, "I", "No, put the heading above the fold on mobile.", "", tags=["correction"], source="correction")
    assert len(metrics._corrections_in(g, {}, "0000", "9999")) == 1


def test_a_pulled_memory_carrying_the_tag_is_data_and_never_pending(wikis, g):
    wire = {"id": "M50", "uid": "u" * 16, "kind": "M", "created": "2026-01-01T00:00:00Z",
            "updated": "2026-01-01T00:00:00Z", "rev": 1, "deleted": False, "device": "other",
            "data": {"summary": "A pulled memory.", "body": "", "alias": None, "source": "", "session": ""},
            "tags": ["correction"], "links": []}
    rec = syncrec.validate_record(json.loads(json.dumps(wire)))
    assert rec is not None and "correction" in rec["tags"]
    with db.write(g):
        dbsync.upsert(g, rec)
    assert learn.awaiting_count(g) == 0 and learn.pending(wikis.repo)["count"] == 0


# --- the conversion --------------------------------------------------------------------------------

def test_convert_moves_stray_rows_into_issue_rows_and_keeps_what_they_were(wikis, g):
    m = stray(g, "M", SAID, ["decision", "project:p1"], now=at(1))
    r = stray(g, "R", "Keep the heading above the fold on mobile screens.", now=at(2))
    other, _ = db.add_row(g, "M", "An unrelated memory.", "")
    db.link(g, m, other, "related")
    db.link(g, other, r, "related")
    uid_before = db.uid_of(g, m)
    res = learn.convert(wikis.repo)
    new = res["wiki"]["global"]["converted"]
    assert set(new) == {m, r}
    c = wikis.conn(wikis.global_wiki)
    try:
        i_m, i_r = new[m], new[r]
        assert i_m[0] == "I" and i_r[0] == "I"
        row = db.get_row(c, i_m)
        assert row.summary == SAID and row.kind == "I" and row.created == "2026-10-02T09:00:00Z"
        assert {"correction", "decision", "project:p1"} <= tags(c, i_m)
        assert row.source == "correction:converted"
        assert db.get_row(c, m) is None and db.get_row(c, r) is None
        assert (i_m, other, "related") in db.links_of(c, i_m) and (other, i_r, "related") in db.links_of(c, other)
        assert c.execute("SELECT count(*) FROM tombstones WHERE id IN (?, ?)", (m, r)).fetchone()[0] == 2
        assert db.uid_of(c, i_m) != uid_before
        assert [x["id"] for x in learn.pending(wikis.repo)["pending"]] == [i_m, i_r]
    finally:
        c.close()


def test_convert_twice_changes_nothing(wikis, g):
    stray(g, "M", SAID)
    first = learn.convert(wikis.repo)
    snap = sorted(tuple(x) for x in g.execute("SELECT id, kind, summary FROM mri"))
    again = learn.convert(wikis.repo)
    assert again["wiki"]["global"]["converted"] == {} and first["wiki"]["global"]["converted"]
    assert snap == sorted(tuple(x) for x in g.execute("SELECT id, kind, summary FROM mri"))
    assert g.execute("SELECT count(*) FROM tombstones").fetchone()[0] == 1


def test_a_converted_row_is_learned_and_dismissed_like_any_correction(wikis, g):
    a = stray(g, "M", SAID, now=at(0))
    b = stray(g, "M", CROSS, now=at(1))
    new = learn.convert(wikis.repo)["wiki"]["global"]["converted"]
    out = learn.apply(wikis.repo, new[a], "File each layout direction as a rule in the same turn.", new=True,
                      wiki="global", serves="northstar", now=at(2))
    assert out["learned"] and out["action"]
    assert learn.dismiss(wikis.repo, new[b], "global")["status"] in ("dismissed", "removed")
    assert learn.pending(wikis.repo)["count"] == 0 and learn.awaiting_count(g) == 0


def test_a_principle_that_carries_the_tag_loses_the_tag_and_stays_a_rule(wikis, g):
    p = stray(g, "R", "Without an exact task from its source, stop and ask.", ["principle", "serves:northstar"])
    res = learn.convert(wikis.repo)["wiki"]["global"]
    assert res["converted"] == {} and res["untagged"] == [p]
    row = db.get_row(g, p)
    assert row.kind == "R" and tags(g, p) == {"principle", "serves:northstar"}


def test_a_baseline_row_is_never_converted(wikis, g):
    b, _ = db.add_row(g, "M", "A baseline memory.", "", tags=["stage:0"], privileged=True)
    g.execute("INSERT INTO tags(id, tag) VALUES (?, 'correction')", (b,))
    g.commit()
    res = learn.convert(wikis.repo)["wiki"]["global"]
    assert res["converted"] == {} and res["skipped"] == [b]
    assert db.get_row(g, b).kind == "M" and "stage:0" in tags(g, b)


def test_dry_run_writes_nothing(wikis, g):
    m = stray(g, "M", SAID)
    res = learn.convert(wikis.repo, dry_run=True)["wiki"]["global"]
    assert res["converted"] == {m: None}
    assert db.get_row(g, m).kind == "M"


def test_the_command_prints_one_line_per_wiki_and_exits_clean(wikis, g, capsys):
    stray(g, "M", SAID)
    assert learn.run_learn(["--cwd", str(wikis.repo), "convert"]) == 0
    out = capsys.readouterr().out
    assert "global" in out and "1" in out
    assert learn.run_learn(["--cwd", str(wikis.repo), "convert", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["wiki"]["global"]["converted"] == {}
