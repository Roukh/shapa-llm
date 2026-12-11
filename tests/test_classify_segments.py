"""Classify attributes every record to a level and a type (F46, J311): the global wiki, the repo (its main set) or one service,
with its record types; it reports what stays unattributed, what names a service the repo does not have, and near-duplicates."""

import json

import pytest

from shapa import classify, db, hierarchy, scope
from tests.test_services import repo3  # noqa: F401  (the fixture: a repo with three service folders)


def tags(conn, rid):
    return set(db._tags_of(conn, rid))


@pytest.fixture
def repo(repo3):  # noqa: F811
    c = repo3.conn(repo3.wiki)
    yield repo3, c
    c.close()


# --- the type ------------------------------------------------------------------------------------------------------

def test_a_record_gets_every_type_it_is_about_and_an_unfitting_one_is_reported_untyped(wikis):
    c = wikis.conn(wikis.global_wiki)
    wording, _ = db.add_row(c, "R", "Use plain short words in every message; no filler and no flattery in the reply", "")
    commit, _ = db.add_row(c, "R", "Squash each branch into one commit before the merge and push with a clear message", "")
    both, _ = db.add_row(c, "R", "Write each commit message and the merge note in plain short words", "")
    vague, _ = db.add_row(c, "R", "Be good", "")
    rep = classify.classify_conn(c, "global", None, vectors=False)
    assert "type:language" in tags(c, wording) and not {"type:git"} & tags(c, wording)
    assert "type:git" in tags(c, commit)
    assert {"type:git", "type:language"} <= tags(c, both)                        # one record may carry several
    assert not any(t.startswith("type:") for t in tags(c, vague))
    assert [u.id for u in rep.untyped] == [vague] and rep.untyped[0].reason
    c.close()


def test_the_operators_own_type_is_a_valid_name_and_an_unknown_one_is_refused(wikis):
    cfg = hierarchy.load_global(wikis.global_wiki)
    hierarchy.add_record_type(cfg, "payments")
    hierarchy.save_global(wikis.global_wiki, cfg)
    assert "payments" in hierarchy.record_types(wikis.global_wiki) and "language" in hierarchy.record_types(wikis.global_wiki)
    c = wikis.conn(wikis.global_wiki)
    rid, _ = db.add_row(c, "R", "Round every amount half to even", "")
    assert scope.add_scope(c, rid, "type", "language") == rid and "type:language" in tags(c, rid)
    with pytest.raises(db.LedgerError, match="not one of the record types"):
        scope.add_scope(c, rid, "type", "invented")
    with pytest.raises(db.LedgerError):
        db.retag(c, rid, add=["type:Bad Name"], privileged=True)
    c.close()


def test_the_model_pass_is_asked_for_types_and_only_known_ones_are_taken(wikis):
    c = wikis.conn(wikis.global_wiki)
    rid, _ = db.add_row(c, "R", "Be good", "")
    asked = []

    def fake(prompt, timeout):
        asked.append(prompt)
        return json.dumps({rid: {"action": None, "types": ["language", "nonsense"]}})

    classify.classify_conn(c, "global", None, vectors=False, model=fake, index_home=wikis.global_wiki)
    assert tags(c, rid) == {"type:language"} and '"ask": ["action", "type"]' in asked[0] and "language" in asked[0]
    c.close()


# --- attribution ---------------------------------------------------------------------------------------------------

def test_a_record_that_names_a_service_folder_is_attributed_to_the_service_and_its_folder(repo):
    r, c = repo
    by_path, _ = db.add_row(c, "R", "Retry the call in api/server.ts with a backoff", "")
    by_service, _ = db.add_row(c, "R", "Keep the jobs idempotent", "", tags=["service:worker"])
    by_folder, _ = db.add_row(c, "R", "Keep the page light", "", tags=["folder:apps/web/static"])
    main, _ = db.add_row(c, "R", "Name every branch after its job", "")
    rep = classify.classify_wiki(r.wiki, vectors=False)
    c2 = r.conn(r.wiki)
    assert {"service:api", "folder:api"} <= tags(c2, by_path)
    assert {"service:worker", "folder:worker"} <= tags(c2, by_service)           # the service's folder from the map
    assert {"service:web", "folder:apps/web/static"} <= tags(c2, by_folder)      # the folder's service from the map
    assert not any(t.startswith("service:") for t in tags(c2, main))
    assert rep.levels["service"] == {"api": 1, "worker": 1, "web": 1} and rep.levels["repo"] == 1 and rep.levels["global"] == 0
    c2.close()


def test_the_global_wiki_is_the_global_level_and_the_report_counts_both(repo):
    r, c = repo
    g = r.conn(r.global_wiki)
    db.add_row(g, "R", "Never commit secrets, tokens or private keys anywhere", "")
    rep_g = classify.classify_conn(g, "global", None, vectors=False)
    assert rep_g.levels == {"global": 1, "repo": 0, "service": {}}
    g.close()


def test_what_no_scope_reaches_stays_unattributed_and_a_stale_service_is_named(repo):
    r, c = repo
    vague, _ = db.add_row(c, "R", "Be good", "")
    stale, _ = db.add_row(c, "R", "Ship the billing page", "", tags=["service:billing", "action:deploy"])
    rep = classify.classify_wiki(r.wiki, vectors=False)
    assert vague in [u.id for u in rep.unattributed] and stale not in [u.id for u in rep.unattributed]
    assert [u.id for u in rep.stale] == [stale] and "billing" in rep.stale[0].reason
    c2 = r.conn(r.wiki)
    assert tags(c2, stale) >= {"service:billing", "action:deploy"}              # reported, never changed or dropped
    c2.close()


def test_duplicates_are_reported_within_a_wiki_and_across_the_global_wiki_and_nothing_is_deleted(repo):
    r, c = repo
    a, _ = db.add_row(c, "R", "Stage files by name and never add everything with a dot before committing", "")
    b, _ = db.add_row(c, "R", "Stage files by name, never add everything with a dot, before committing", "")
    pos, _ = db.add_row(c, "R", "Always squash every branch into one commit before the merge happens", "")
    neg, _ = db.add_row(c, "R", "Never squash every branch into one commit before the merge happens", "")
    g = r.conn(r.global_wiki)
    ga, _ = db.add_row(g, "R", "Stage files by name and never add everything with a dot before committing", "")
    g.close()
    before = {x.id for x in db.rows(c)}
    reports = [classify.classify_wiki(r.global_wiki, label="global", vectors=False), classify.classify_wiki(r.wiki, label="repo", vectors=False)]
    classify.cross_duplicates(reports, [(r.global_wiki, "global"), (r.wiki, "repo")])
    pairs = {(d["a"], d["b"]) for d in reports[1].duplicates}
    assert (a, b) in pairs and (pos, neg) not in pairs                              # the opposite is no duplicate
    assert (f"global/{ga}", a) in pairs and (f"global/{ga}", b) in pairs           # across the wikis
    assert {x.id for x in db.rows(r.conn(r.wiki))} >= before                       # reported, never deleted


def test_a_second_run_changes_nothing_and_a_dry_run_writes_nothing(repo):
    r, c = repo
    db.add_row(c, "R", "Retry the call in api/server.ts with a backoff and verify the test suite", "")
    snapshot = sorted((x.id, tuple(sorted(x.tags))) for x in db.rows(c))
    rep = classify.classify_wiki(r.wiki, dry_run=True, vectors=False)
    assert rep.changes and sorted((x.id, tuple(sorted(x.tags))) for x in db.rows(r.conn(r.wiki))) == snapshot
    classify.classify_wiki(r.wiki, vectors=False)
    assert classify.classify_wiki(r.wiki, vectors=False).changes == []


def test_the_cli_prints_the_levels_and_json_carries_every_list(repo, capsys):
    r, c = repo
    db.add_row(c, "R", "Retry the call in api/server.ts with a backoff", "")
    with pytest.raises(SystemExit):
        classify.main(["--cwd", str(r.repo), "--scope", "repo", "--json", "--no-model"])
    w = json.loads(capsys.readouterr().out)["wikis"][0]
    assert set(w) >= {"levels", "unattributed", "stale", "duplicates", "untyped"} and w["levels"]["service"] == {"api": 1}
    with pytest.raises(SystemExit):
        classify.main(["--cwd", str(r.repo), "--scope", "repo", "--dry-run", "--no-model"])
    assert "levels: global 0, repo (main set) 0, services: api 1" in capsys.readouterr().out
