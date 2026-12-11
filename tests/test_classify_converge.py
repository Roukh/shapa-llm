"""``shapa classify`` run again and again must converge: a record the model already judged unclear is not asked again until its
text changes, so every run reads records not yet asked and the loop ends with a stated count of records the model cannot place."""

import json

import pytest

from shapa import classify, db
from tests.test_classify_model import Fake, nulls, repo, tags, vague  # noqa: F401


def fill(wikis, n, word="thing"):
    c = wikis.conn(wikis.wiki)
    ids = [vague(c, f"Always check number {i} twice before you say a {word} is done, and then once more") for i in range(n)]
    c.close()
    return ids


def test_three_runs_over_unplaceable_records_make_progress_and_then_stop(repo, monkeypatch):
    fill(repo, 30)
    monkeypatch.setattr(classify, "MODEL_BATCH", 5)
    monkeypatch.setattr(classify, "MODEL_MAX_CALLS", 3)                 # 15 records a run
    asked, left = [], []
    for _ in range(3):
        fake = Fake(nulls)
        rep = classify.classify_wiki(repo.wiki, vectors=False, model=fake)
        asked.append(rep.model["asked"])
        left.append(rep.model["remaining"])
    assert asked == [15, 15, 0] and left == [15, 0, 0]                   # each run takes records not yet asked; none is read twice
    fake = Fake(nulls)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=fake)
    assert not fake.prompts and rep.model["calls"] == 0                  # the loop has ended
    assert rep.model["remaining"] == 0 and rep.model["unplaceable"] == 30
    assert any("30 record(s) the model cannot place" in line for line in classify.render(rep))


def test_a_failed_or_garbled_call_judges_nothing_and_is_asked_again(repo):
    fill(repo, 4)
    garbled = Fake("sorry, I cannot help with that")
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=garbled)
    assert rep.model["asked"] == 0 and rep.model["unplaceable"] == 0 and any("no readable answer" in n for n in rep.notes)
    again = Fake(nulls)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=again)
    assert len(again.prompts) == 1 and rep.model["asked"] == 4 and rep.model["unplaceable"] == 4


def test_a_record_the_model_placed_is_not_left_in_the_unplaceable_count(repo):
    a, b = fill(repo, 2)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=Fake(lambda p: json.dumps({a: {"action": "test"}, b: {"action": None}})))
    assert rep.model["assigned"] == 1 and rep.model["unplaceable"] == 1
    c = repo.conn(repo.wiki)
    assert "action:test" in tags(c, a) and not any(t.startswith("action:") for t in tags(c, b))
    c.close()


def test_a_relabelled_record_keeps_its_mark_and_an_edited_one_is_asked_again(repo):
    (rid,) = fill(repo, 1)
    classify.classify_wiki(repo.wiki, vectors=False, model=Fake(nulls))
    c = repo.conn(repo.wiki)
    uid = db.uid_of(c, rid)
    c.close()
    from shapa import metrics   # the mark is keyed by the uid, which a relabel keeps

    m = metrics.open_local(repo.wiki)
    keys = [r[0] for r in m.execute("SELECT id FROM c_model")]
    m.close()
    assert keys == [uid]
    again = Fake(nulls)
    classify.classify_wiki(repo.wiki, vectors=False, model=again)
    assert not again.prompts
    c = repo.conn(repo.wiki)
    db.update_row(c, rid, summary="Always weigh number 0 twice before you say a thing is done, then once more", privileged=True)
    c.close()
    edited = Fake(nulls)
    classify.classify_wiki(repo.wiki, vectors=False, model=edited)
    assert len(edited.prompts) == 1


def test_a_memory_that_cannot_be_written_is_said_not_swallowed(repo, monkeypatch):
    fill(repo, 2)
    from shapa import metrics

    def broken(*a, **k):
        raise OSError("disk is full")

    monkeypatch.setattr(metrics, "open_local", broken)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=Fake(nulls))
    assert any("could not read what it asked before" in n for n in rep.notes)
    assert any("could not remember" in n for n in rep.notes)


# --- what counts as "the model judged it" (J309) ------------------------------------------------------------------------------------

def asked_ids(prompt):
    return [r["id"] for r in json.loads(prompt.split("RECORDS:", 1)[1].strip())]


def memo_rows(repo):
    from shapa import metrics

    m = metrics.open_local(repo.wiki)
    try:
        has = m.execute("SELECT 1 FROM sqlite_master WHERE name='c_model'").fetchone()
        return [r[0] for r in m.execute("SELECT id FROM c_model")] if has else []
    finally:
        m.close()


@pytest.mark.parametrize("raw", ["{}", '{"error": "overloaded"}', '{"R1": "test"}', '{"R1": null}', '{"R1": {"service": "api"}}'])
def test_an_answer_that_holds_no_judgment_of_any_asked_record_remembers_nothing_and_is_asked_again(repo, raw):
    fill(repo, 3)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=Fake(raw))
    assert rep.model["asked"] == 0 and rep.model["unplaceable"] == 0 and rep.model["unjudged"] == 3
    assert any("no judgment" in n for n in rep.notes) and memo_rows(repo) == []
    again = Fake(nulls)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=again)
    assert len(again.prompts) == 1 and rep.model["asked"] == 3 and len(memo_rows(repo)) == 3


def test_a_record_the_answer_leaves_out_is_not_remembered_as_unclear(repo):
    ids = fill(repo, 4)
    half = Fake(lambda p: json.dumps({i: {"action": None, "service": None, "folder": None} for i in ids[:2]}))
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=half)
    assert rep.model["asked"] == 2 and rep.model["unplaceable"] == 2 and rep.model["unjudged"] == 2
    assert len(memo_rows(repo)) == 2
    again = Fake(nulls)
    classify.classify_wiki(repo.wiki, vectors=False, model=again)
    assert sorted(asked_ids(again.prompts[0])) == sorted(ids[2:])


def test_a_failed_or_timed_out_call_remembers_nothing_and_is_counted_with_its_exit_code(repo):
    import subprocess

    fill(repo, 3)

    def failing(failure):
        def boom(prompt, timeout=None):
            raise failure
        return boom

    for failure, code in ((classify.CallFailed(137), "exit 137"), (subprocess.TimeoutExpired("claude", 120), "timeout"),
                          (OSError("gone"), "OSError")):
        rep = classify.classify_wiki(repo.wiki, vectors=False, model=failing(failure))
        assert rep.model["calls"] == 1 and rep.model["failed"] == 1 and rep.model["asked"] == 0 and rep.model["unplaceable"] == 0
        assert rep.model["codes"] == [code] and memo_rows(repo) == []


def test_a_memory_written_before_judgments_were_explicit_is_not_trusted(repo):
    """The earlier pass remembered every record of an answer it could not read as 'unclear': a fresh call placed 12 of 12 such records."""
    from shapa import metrics

    ids = fill(repo, 3)
    c = repo.conn(repo.wiki)
    items = {it.id: it for it in classify._items(c)[0]}
    uids = {i: db.uid_of(c, i) for i in ids}
    c.close()
    m = metrics.open_local(repo.wiki)
    m.execute(classify._MEMO_SQL)
    m.executemany("INSERT INTO c_model(id, rev, ts) VALUES (?,?,0)",
                  [(uids[i], classify._rev(items[i]).split(":")[-1]) for i in ids])      # the bare hash an old run wrote: no version in it
    m.commit()
    m.close()
    fake = Fake(nulls)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=fake)
    assert len(fake.prompts) == 1 and rep.model["asked"] == 3 and rep.model["calls"] == 1


def test_the_report_says_when_no_call_was_made_because_every_record_was_remembered(repo):
    fill(repo, 4)
    classify.classify_wiki(repo.wiki, vectors=False, model=Fake(nulls))
    fake = Fake(nulls)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=fake)
    assert not fake.prompts and rep.model["calls"] == 0 and rep.model["remembered"] == 4
    assert any("no model call was made" in ln and "4 record(s) were judged unclear by an earlier call" in ln for ln in classify.render(rep))


def test_the_report_counts_the_calls_that_were_made_answered_and_failed(repo):
    fill(repo, 3)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=Fake(nulls))
    assert rep.model["calls"] == 1 and rep.model["failed"] == 0 and rep.model["codes"] == ["ok"]
    assert any("1 call(s), 1 answered, 0 failed" in ln for ln in classify.render(rep))
