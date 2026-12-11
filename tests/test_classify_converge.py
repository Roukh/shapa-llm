"""``shapa classify`` run again and again must converge: a record the model already judged unclear is not asked again until its
text changes, so every run reads records not yet asked and the loop ends with a stated count of records the model cannot place."""

import json

from shapa import classify, db
from tests.test_classify_model import Fake, repo, tags, vague  # noqa: F401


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
        fake = Fake("{}")
        rep = classify.classify_wiki(repo.wiki, vectors=False, model=fake)
        asked.append(rep.model["asked"])
        left.append(rep.model["remaining"])
    assert asked == [15, 15, 0] and left == [15, 0, 0]                   # each run takes records not yet asked; none is read twice
    fake = Fake("{}")
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=fake)
    assert not fake.prompts and rep.model["calls"] == 0                  # the loop has ended
    assert rep.model["remaining"] == 0 and rep.model["unplaceable"] == 30
    assert any("30 record(s) the model cannot place" in line for line in classify.render(rep))


def test_a_failed_or_garbled_call_judges_nothing_and_is_asked_again(repo):
    fill(repo, 4)
    garbled = Fake("sorry, I cannot help with that")
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=garbled)
    assert rep.model["asked"] == 0 and rep.model["unplaceable"] == 0 and any("no readable answer" in n for n in rep.notes)
    again = Fake("{}")
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=again)
    assert len(again.prompts) == 1 and rep.model["asked"] == 4 and rep.model["unplaceable"] == 4


def test_a_record_the_model_placed_is_not_left_in_the_unplaceable_count(repo):
    a, b = fill(repo, 2)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=Fake(lambda p: json.dumps({a: {"action": "test"}})))
    assert rep.model["assigned"] == 1 and rep.model["unplaceable"] == 1
    c = repo.conn(repo.wiki)
    assert "action:test" in tags(c, a) and not any(t.startswith("action:") for t in tags(c, b))
    c.close()


def test_a_relabelled_record_keeps_its_mark_and_an_edited_one_is_asked_again(repo):
    (rid,) = fill(repo, 1)
    classify.classify_wiki(repo.wiki, vectors=False, model=Fake("{}"))
    c = repo.conn(repo.wiki)
    uid = db.uid_of(c, rid)
    c.close()
    from shapa import metrics   # the mark is keyed by the uid, which a relabel keeps

    m = metrics.open_local(repo.wiki)
    keys = [r[0] for r in m.execute("SELECT id FROM c_model")]
    m.close()
    assert keys == [uid]
    again = Fake("{}")
    classify.classify_wiki(repo.wiki, vectors=False, model=again)
    assert not again.prompts
    c = repo.conn(repo.wiki)
    db.update_row(c, rid, summary="Always weigh number 0 twice before you say a thing is done, then once more", privileged=True)
    c.close()
    edited = Fake("{}")
    classify.classify_wiki(repo.wiki, vectors=False, model=edited)
    assert len(edited.prompts) == 1


def test_a_memory_that_cannot_be_written_is_said_not_swallowed(repo, monkeypatch):
    fill(repo, 2)
    from shapa import metrics

    def broken(*a, **k):
        raise OSError("disk is full")

    monkeypatch.setattr(metrics, "open_local", broken)
    rep = classify.classify_wiki(repo.wiki, vectors=False, model=Fake("{}"))
    assert any("could not read what it asked before" in n for n in rep.notes)
    assert any("could not remember" in n for n in rep.notes)
