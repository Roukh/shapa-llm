"""The after-feature sweep keeps guard and policy rows, and a row id never collides.

A guard or policy row (tag ``guard`` or ``policy``, or ``guard:...`` / ``policy:...``) is what the guard engine and
the policy compiler read. A near-duplicate with a different decision ("allow" against "deny") must not be merged
away, a stale one must not expire, and a learned-correction cleanup must not take it. A counter that is behind an
existing id (a restored or merged file) must give the next free id, never an IntegrityError or a reused tombstoned
id. Neutral fixtures only."""

from datetime import datetime, timedelta, timezone

import pytest

from shapa import db, registry

NEAR = [1.0, 0.0]
NEARER = [1.0, 0.01]      # cosine about 0.99995: at or above DUP_COSINE


@pytest.fixture
def g(wikis):
    for w in (wikis.wiki, wikis.global_wiki):
        registry.write_format(w)
    c = wikis.conn(wikis.global_wiki)
    yield c
    c.close()


def ids(conn, kind=None):
    return {r.id for r in db.rows(conn, kind)}


def backdate(conn, days):
    old = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db.write(conn):
        conn.execute("UPDATE mri SET created = ?, updated = ?", (old, old))


# --- near-duplicates -----------------------------------------------------------------------------------

@pytest.mark.parametrize("tag", ["guard", "policy", "guard:shell", "policy:web"])
def test_a_near_duplicate_guard_or_policy_rule_is_never_merged_away(g, tag):
    allow, _ = db.add_row(g, "R", "Allow reading files under the project directory", tags=[tag])
    deny, _ = db.add_row(g, "R", "Deny reading files under the project directory", tags=[tag])
    report = db.sweep(g, vectors={allow: NEAR, deny: NEARER})
    assert report.duplicates == [] and {allow, deny} <= ids(g)


def test_a_guard_rule_and_a_plain_near_duplicate_both_stay_either_way_round(g):
    older_guard, _ = db.add_row(g, "R", "Never write outside the project directory", tags=["guard"])
    newer_plain, _ = db.add_row(g, "R", "Never write outside the project folder", tags=["x"])
    plain_first, _ = db.add_row(g, "R", "Always confirm before a force push", tags=["x"])
    newer_guard, _ = db.add_row(g, "R", "Always confirm before any force push", tags=["policy"])
    vectors = {older_guard: NEAR, newer_plain: NEARER, plain_first: [0.0, 1.0], newer_guard: [0.01, 1.0]}
    report = db.sweep(g, vectors=vectors)
    # a different text next to a guard row is never judged a copy: neither side is merged into the other
    assert report.duplicates == []
    assert ids(g) == {older_guard, newer_plain, plain_first, newer_guard}
    assert {r.id: r.summary for r in db.rows(g)}[newer_guard] == "Always confirm before any force push"


def test_two_plain_near_duplicates_are_still_merged(g):
    a, _ = db.add_row(g, "R", "Keep replies short", tags=["x"])
    b, _ = db.add_row(g, "R", "Keep replies brief", tags=["x"])
    assert db.sweep(g, vectors={a: NEAR, b: NEARER}).duplicates == [(b, a)]


def test_identical_text_prefers_the_guard_row(g):
    plain, _ = db.add_row(g, "R", "Run the tests before a commit", tags=["x"])
    guard, _ = db.add_row(g, "R", "Run the tests before a commit now", tags=["guard"])
    with db.write(g):    # the same text as `plain`, as a sync could leave it
        g.execute("UPDATE mri SET summary = (SELECT summary FROM mri WHERE id = ?), hash = "
                  "(SELECT hash FROM mri WHERE id = ?) WHERE id = ?", (plain, plain, guard))
    report = db.sweep(g)
    assert report.duplicates == [(plain, guard)] and ids(g, "R") == {guard}
    assert "guard" in db._tags_of(g, guard)


# --- stale and learned ---------------------------------------------------------------------------------

@pytest.mark.parametrize("tag", ["guard", "policy", "guard:shell", "policy:web"])
def test_a_stale_guard_or_policy_memory_is_kept_and_a_stale_plain_one_goes(g, tag):
    kept, _ = db.add_row(g, "M", "Production deploys need a second reviewer", tags=[tag])
    gone, _ = db.add_row(g, "M", "A passing remark about lunch", tags=["x"])
    backdate(g, db.STALE_MEMORY_DAYS + 30)
    report = db.sweep(g, uses={})
    assert kept in ids(g, "M") and gone not in ids(g, "M")
    assert report.stale_memories == [gone]


def test_a_learned_issue_that_is_a_guard_row_is_kept(g):
    guard, _ = db.add_row(g, "I", "Shell guard missed a pipe to sh", tags=["guard"])
    plain, _ = db.add_row(g, "I", "Some learned correction", tags=["x"])
    with db.write(g):
        for rid in (guard, plain):
            g.execute("INSERT OR IGNORE INTO tags(id, tag) VALUES (?, 'learned')", (rid,))
    report = db.sweep(g)
    assert guard in ids(g, "I") and plain not in ids(g, "I") and report.learned == [plain]


# --- id collision --------------------------------------------------------------------------------------

def test_a_counter_behind_an_existing_id_gives_the_next_free_id_and_keeps_the_row(g):
    first, _ = db.add_row(g, "R", "Never print a secret", tags=["guard"])
    second, _ = db.add_row(g, "R", "Ask before deleting", tags=["policy"])
    with db.write(g):
        g.execute("UPDATE counters SET next = 1 WHERE kind = 'R'")      # a restored or merged file
    third, created = db.add_row(g, "R", "Use the project virtualenv", tags=["x"])
    assert created and third not in (first, second) and third == "R3"
    texts = {r.id: r.summary for r in db.rows(g, "R")}
    assert texts[first] == "Never print a secret" and texts[second] == "Ask before deleting"


def test_a_tombstoned_id_is_never_handed_out_again(g):
    a, _ = db.add_row(g, "R", "First rule", tags=["x"])
    b, _ = db.add_row(g, "R", "Second rule", tags=["x"])
    db.delete(g, [b])
    with db.write(g):
        g.execute("UPDATE counters SET next = 2 WHERE kind = 'R'")      # behind the tombstone
    c, _ = db.add_row(g, "R", "Third rule", tags=["x"])
    assert c not in (a, b) and c == "R3"


def test_the_collision_guard_covers_ledger_items_and_documents_too(g):
    f1 = db.add_item(g, "F", "Ship it")
    with db.write(g):
        g.execute("UPDATE counters SET next = 1 WHERE kind = 'F'")
    f2 = db.add_item(g, "F", "Ship the other thing")
    assert f2 != f1
    assert {f1, f2} <= {i.id for i in db.items(g)}
