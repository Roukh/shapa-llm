"""A note's ``stage:0`` is the hosted store's access marker (a baseline device reads only the notes that carry it),
not the baseline: a pulled note keeps it, a local edit pushes it back, and it never counts as a stage-0 record.
A note under ``research/`` never carries it (operator, 2026-12-10): nothing local accepts, keeps or pushes it there."""

import pytest

from shapa import db, stages, syncrec, syncstate
from tests.test_sync import KEY, Device, HostedDouble, note_rec, row_rec  # noqa: F401  (the fixtures are imported)
from tests.test_sync import a, b, double  # noqa: F401


def test_a_note_takes_only_the_access_marker_as_a_stage_tag():
    db.check_stage_tags(["stage:0"], "N")
    db.check_stage_tags(["project:p", "stage:0"], "N")
    db.check_stage_tags(["stage:0"], "N", "arch/open.md")
    db.check_stage_tags(["stage:0"], "N", "open.md")
    for bad in (["stage:1"], ["stage-proposed:0"], ["stage:0", "stage:3"], ["stage:0", "stage-proposed:0"], ["stage:x"]):
        with pytest.raises(db.LedgerError):
            db.check_stage_tags(bad, "N")
    # unchanged for everything else: a document and a task still take no stage
    for letter in ("D", "T", "F", "J"):
        with pytest.raises(db.LedgerError):
            db.check_stage_tags(["stage:0"], letter)


def test_a_note_under_research_takes_no_access_marker():
    db.check_stage_tags([], "N", "research/open.md")
    db.check_stage_tags(["project:p"], "N", "research/open.md")
    with pytest.raises(db.LedgerError, match="research/"):
        db.check_stage_tags(["stage:0"], "N", "research/open.md")
    with pytest.raises(db.LedgerError):
        db.check_stage_tags(["project:p", "stage:0"], "N", "research/open.md")
    # what is no research note path is no research note: none of these is a note id, and none gets the folder's rule
    for look_alike in ("Research/open.md", "./research/open.md", "research/../open.md", "research%2Fopen.md",
                       "rеsearch/open.md", "research∕open.md", " research/open.md"):
        assert not db.is_research_note(look_alike) or look_alike == "research/../open.md"
        assert not syncrec.is_note_id(look_alike), look_alike
    # a path that starts with the folder is research, whatever follows (the id check is syncrec.is_note_id's)
    assert db.is_research_note("research/../open.md") and not syncrec.is_note_id("research/../open.md")
    assert not db.is_research_note(None) and not db.is_research_note("research.md")


def test_a_pulled_note_with_the_marker_is_accepted_and_one_with_another_stage_is_not():
    ok = syncrec.validate_record(note_rec("arch/open.md", "hello\n", tags=["project:p", "stage:0"]))
    assert ok is not None and ok["tags"] == ["project:p", "stage:0"]
    root = syncrec.validate_record(note_rec("open.md", "hello\n", tags=["stage:0"]))
    assert root is not None and root["tags"] == ["stage:0"]
    for tags in (["stage:1"], ["stage-proposed:0"], ["stage:0", "stage:2"]):
        assert syncrec.validate_record(note_rec("research/bad.md", "x\n", tags=tags)) is None
        assert syncrec.validate_record(note_rec("arch/bad.md", "x\n", tags=tags)) is None


def test_a_pulled_research_note_is_taken_in_without_the_marker():
    rec = syncrec.validate_record(note_rec("research/open.md", "hello\n", tags=["project:p", "stage:0"]))
    assert rec is not None and rec["tags"] == ["project:p"]
    rec = syncrec.validate_record(note_rec("research/open.md", "hello\n", tags=["stage:0"]))
    assert rec is not None and rec["tags"] == []
    # a deleted one carries nothing either way
    gone = syncrec.validate_record(note_rec("research/open.md", "", deleted=True, tags=["stage:0"]))
    assert gone is not None and gone["tags"] == []


def test_the_marker_survives_a_local_edit_and_both_directions_of_sync(a, b, double):
    a.sync()  # registers the wiki on the double
    double.remote_put(KEY, note_rec("arch/open.md", "from the agent\n", tags=["project:p", "stage:0"], updated="2026-01-01T00:00:00Z"))
    res = a.sync()
    assert res.status == "ok"
    assert (a.wiki / "arch" / "open.md").read_text() == "from the agent\n"
    # the note is a file: nothing about it lands in the database, so the baseline budget never sees it
    c = a.conn()
    try:
        assert stages.baseline_size(c) == 0
        assert c.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    finally:
        c.close()
    # the operator edits the file; the push carries the tags it was pulled with
    (a.wiki / "arch" / "open.md").write_text("edited by the operator\n", encoding="utf-8")
    res = a.sync()
    assert res.status == "ok" and res.sent_put == 1
    live = double.live(KEY)["arch/open.md"]
    assert live["data"]["body"] == "edited by the operator\n"
    assert live["tags"] == ["project:p", "stage:0"]
    # a second device pulls it with the marker, edits it and pushes it back the same
    b.sync()
    (b.wiki / "arch" / "open.md").write_text("edited on b\n", encoding="utf-8")
    b.sync()
    assert double.live(KEY)["arch/open.md"]["tags"] == ["project:p", "stage:0"]
    # a marker taken off on the server is taken off here too, and a later edit does not bring it back
    double.remote_put(KEY, note_rec("arch/open.md", "edited on b\n", tags=["project:p"], updated="2026-06-01T00:00:00Z"))
    a.sync()
    (a.wiki / "arch" / "open.md").write_text("after removal\n", encoding="utf-8")
    a.sync()
    assert double.live(KEY)["arch/open.md"]["tags"] == ["project:p"]


def _sent_tags(double, since, note_id):
    """The tags of every put of *note_id* the client sent in the requests after the first *since*."""
    return [o["record"]["tags"] for _, req in double.sync_requests[since:] for o in req["ops"]
            if o["op"] == "put" and o["record"]["id"] == note_id]


def test_a_research_note_never_pushes_the_marker_back(a, b, double):
    a.sync()
    # an older server still marks the note: it is pulled, kept without the marker, and no edit pushes the marker
    double.remote_put(KEY, note_rec("research/open.md", "from the agent\n", tags=["project:p", "stage:0"], updated="2026-01-01T00:00:00Z"))
    assert a.sync().status == "ok"
    assert (a.wiki / "research" / "open.md").read_text() == "from the agent\n"
    state = syncstate.load_state(syncstate.state_path(a.rdir, db.db_path(a.wiki)), KEY, "https://hosted.example")
    assert state["note_tags"].get("research/open.md") == ["project:p"]
    (a.wiki / "research" / "open.md").write_text("edited by the operator\n", encoding="utf-8")
    before = len(double.sync_requests)
    res = a.sync()
    assert res.status == "ok" and res.sent_put == 1
    assert _sent_tags(double, before, "research/open.md") == [["project:p"]]
    b.sync()
    (b.wiki / "research" / "open.md").write_text("edited on b\n", encoding="utf-8")
    before = len(double.sync_requests)
    b.sync()
    assert _sent_tags(double, before, "research/open.md") == [["project:p"]]


def test_a_sync_state_written_before_the_rule_is_cleaned_on_load_and_never_pushed(a, double):
    a.sync()
    double.remote_put(KEY, note_rec("research/open.md", "from the agent\n", tags=["project:p"], updated="2026-01-01T00:00:00Z"))
    double.remote_put(KEY, note_rec("arch/keep.md", "kept\n", tags=["stage:0"], updated="2026-01-01T00:00:00Z"))
    assert a.sync().status == "ok"
    path = syncstate.state_path(a.rdir, db.db_path(a.wiki))
    state = syncstate.load_state(path, KEY, "https://hosted.example")
    state["note_tags"]["research/open.md"] = ["project:p", "stage:0"]  # as an older client stored it
    syncstate.save_state(path, state)
    cleaned = syncstate.load_state(path, KEY, "https://hosted.example")
    assert cleaned["note_tags"]["research/open.md"] == ["project:p"]
    assert cleaned["note_tags"]["arch/keep.md"] == ["stage:0"]
    # a state that held nothing but the marker holds no entry
    state["note_tags"]["research/open.md"] = ["stage:0"]
    syncstate.save_state(path, state)
    assert "research/open.md" not in syncstate.load_state(path, KEY, "https://hosted.example")["note_tags"]
    # the push overlay drops it too, even for a state object that was not loaded through load_state
    from shapa import sync as sync_mod
    local = {"research/open.md": note_rec("research/open.md"), "arch/keep.md": note_rec("arch/keep.md")}
    sync_mod._overlay_note_tags(local, {"note_tags": {"research/open.md": ["project:p", "stage:0"], "arch/keep.md": ["stage:0"]}})
    assert local["research/open.md"]["tags"] == ["project:p"]
    assert local["arch/keep.md"]["tags"] == ["stage:0"]


def test_a_note_moved_between_research_and_arch_keeps_only_what_its_new_path_allows(a, double):
    a.sync()
    double.remote_put(KEY, note_rec("arch/open.md", "text\n", tags=["stage:0"], updated="2026-01-01T00:00:00Z"))
    assert a.sync().status == "ok"
    # a copy of the file lands in research/: a new note id, which has no marker to push
    (a.wiki / "research").mkdir(exist_ok=True)
    (a.wiki / "research" / "open.md").write_text("text\n", encoding="utf-8")
    assert a.sync().status == "ok"
    assert double.live(KEY)["research/open.md"]["tags"] == []
    assert double.live(KEY)["arch/open.md"]["tags"] == ["stage:0"]
    state = syncstate.load_state(syncstate.state_path(a.rdir, db.db_path(a.wiki)), KEY, "https://hosted.example")
    assert "research/open.md" not in state["note_tags"] and state["note_tags"]["arch/open.md"] == ["stage:0"]
    # and a copy out of research/ to the root: the new note starts with none as well, never the marker of the old path
    (a.wiki / "open.md").write_text("text\n", encoding="utf-8")
    assert a.sync().status == "ok"
    assert double.live(KEY)["open.md"]["tags"] == []


def test_a_note_with_no_tags_on_the_server_pushes_none(a, double):
    (a.wiki / "plain.md").write_text("plain\n", encoding="utf-8")
    a.sync()
    assert double.live(KEY)["plain.md"]["tags"] == []
    (a.wiki / "plain.md").write_text("plain v2\n", encoding="utf-8")
    a.sync()
    assert double.live(KEY)["plain.md"]["tags"] == []
