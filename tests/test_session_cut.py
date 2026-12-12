"""A session-start cut is never silent: the counts left out and the call that loads them are printed (T120 e, T112 2)."""

import json
import re

import pytest

from shapa import bootstrap, db, hookcap, registry
from tests.learnkit import mempm


@pytest.fixture
def central(wikis):
    for w in (wikis.wiki, wikis.global_wiki):
        registry.write_format(w)
    return wikis


def ctx(wikis, **kw):
    return bootstrap.build_context(start=wikis.repo, **kw)


def baseline_rows(conn, n, make, kind="R"):
    """`n` stage-0 rows written straight into the wiki, as a pull or an old file holds them (past the 6,000-character budget too)."""
    with db.write(conn):
        for i in range(n):
            rid = f"{kind}{i + 1}"
            conn.execute("INSERT INTO mri(id, kind, summary, body, source, hash, created, updated) VALUES (?,?,?,?,?,?,?,?)",
                         (rid, kind, make(i), "", "save", f"{kind}{i}", "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"))
            conn.execute("INSERT INTO tags(id, tag) VALUES (?, 'stage:0')", (rid,))


def entries(n, tag):
    return [[f"{tag}{i}", "2026-11-20", f"{tag} entry {i} " + "w" * 100] for i in range(1, n + 1)]


def more_of(text):
    """The count the `MEMPM MORE` line says follows on the next calls (stage-0 rules are pushed, never cut)."""
    found = re.search(r"^MEMPM MORE: (\d+) more stage-0 rules? follow", text, re.M)
    return int(found.group(1)) if found else 0


def note_of(text):
    notes = [l for l in text.split("\n") if l.startswith(bootstrap.MEMPM_CUT)]
    assert len(notes) <= 1
    return notes[0] if notes else ""


def test_nothing_cut_prints_no_note():
    mem = {"P": entries(3, "P"), "X": [], "M": entries(2, "M")}
    block, note, kept = bootstrap.mempm_section(mem, 10**6)
    assert block and note == "" and kept == {"P": 3, "X": 0, "M": 2}


def test_a_cut_prints_exact_counts_and_the_calls_and_fits_the_room_with_the_block():
    mem = {"P": entries(20, "P"), "X": entries(10, "X"), "M": entries(10, "M")}
    whole, _, _ = bootstrap.mempm_section(mem, 10**6)
    room = len(whole) // 2
    block, note, kept = bootstrap.mempm_section(mem, room)
    assert len(block) + 1 + len(note) <= room
    left = bootstrap.parse_cut(note)
    assert left == {k: len(mem[k]) - kept[k] for k in "PXM"} and sum(left.values()) > 0
    assert "`shapa bootstrap --full`" in note and "\n" not in note
    for k, call in (("P", "`shapa row list R`"), ("X", "`shapa row list I`"), ("M", "`shapa row list M`")):
        assert (call in note) == (left[k] > 0)          # a call is named only for a key that lost entries


def test_the_running_size_of_the_block_matches_the_real_json_for_hostile_entries():
    hostile = ['say "hi" <b>&</b>     \\ done', "é中\U0001f600", "x" * 300]
    mem = {k: [[f"{k}{i}", "2026-11-20", hostile[i % 3]] for i in range(12)] for k in "PXM"}
    whole, kept = bootstrap.mempm_block(mem, 10**6)
    assert kept == {"P": 12, "X": 12, "M": 12}
    for room in range(len(whole), 400, -37):
        block, kept = bootstrap.mempm_block(mem, room)
        assert block and len(block) <= room
        assert json.loads(block.split("\n", 1)[1]) == {k: mem[k][:kept[k]] for k in "PXM"}
        assert len(block) > room - 400                                  # as full as the room allows: no entry too many cut


def test_a_block_that_does_not_fit_at_all_still_says_everything_was_left_out():
    mem = {"P": entries(4, "P"), "X": entries(2, "X"), "M": entries(1, "M")}
    block, note, _ = bootstrap.mempm_section(mem, 50)
    assert block == "" and bootstrap.parse_cut(note) == {"P": 4, "X": 2, "M": 1}


def test_entries_the_per_key_maximum_refused_are_counted_as_cut(central):
    g = central.conn(central.global_wiki)
    baseline_rows(g, bootstrap.MEMPM_MAX["M"] + 7, lambda i: f"Memory {i:03d}", kind="M")
    g.close()
    text = ctx(central, budget=40000)
    assert len(mempm(text)["M"]) == bootstrap.MEMPM_MAX["M"]
    assert bootstrap.parse_cut(note_of(text)) == {"P": 0, "X": 0, "M": 7}


def test_a_small_budget_on_a_real_wiki_prints_the_note_and_stays_inside_the_budget(central):
    g = central.conn(central.global_wiki)
    baseline_rows(g, 25, lambda i: f"Baseline rule {i} " + "w" * 120)
    baseline_rows(g, 25, lambda i: f"Memory {i} " + "w" * 120, kind="M")
    g.close()
    text = ctx(central, budget=3000)
    left = bootstrap.parse_cut(note_of(text))
    kept = mempm(text)
    assert more_of(text) + len(kept["P"]) == 25 and left["P"] == 0 and left["M"] + len(kept["M"]) == 25 and left["M"] > 0
    assert len(text) <= 3000 and bootstrap.SKILL_GATE in text and "WRITE BACK" in text

def test_a_wiki_that_fits_prints_no_note(central):
    g = central.conn(central.global_wiki)
    for i in range(5):
        db.add_row(g, "R", f"Baseline rule {i}", "", tags=["stage:0"], privileged=True)
    g.close()
    assert note_of(ctx(central)) == "" and len(mempm(ctx(central))["P"]) == 5


def test_the_hook_cap_adds_to_the_note_the_build_wrote_and_keeps_it(central):
    g = central.conn(central.global_wiki)
    baseline_rows(g, 60, lambda i: f"Baseline rule {i} " + "w" * 120)
    g.close()
    built = ctx(central)                         # the build already kept what fits and said the rest follows
    assert more_of(built) == 60 - len(mempm(built)["P"]) > 0 and bootstrap.MEMPM_CUT not in built
    capped = hookcap.cap(built, 6500)             # the guarantee, reached only when a build outgrows the cap: it cuts, and the MORE line counts the rules
    assert len(capped) <= 6500 and mempm(capped)["P"] and note_of(capped) == ""   # a stage-0 rule it took out is pushed later, so it is not "left out"
    assert more_of(capped) == 60 - len(mempm(capped)["P"]) > more_of(built)
    again = hookcap.cap(capped, 6000)                     # a second trim adds to the first one's count
    assert more_of(again) == 60 - len(mempm(again)["P"]) > more_of(capped)


def test_the_hook_cap_says_so_when_it_drops_the_block_whole_or_cannot_read_it():
    lines = ["<shapa-memory>", "PRECEDENCE: x", *["fire " + "f" * 150] * 44, bootstrap.MEMPM_HEAD,
             bootstrap.mempm_json({"P": entries(5, "P"), "X": [], "M": []}), "SKILL GATE: g", "WRITE BACK: w",
             "</shapa-memory>"]
    out = hookcap.cap("\n".join(lines), 7000)
    assert "MEMPM (" not in out and bootstrap.parse_cut(note_of(out)) == {"P": 5, "X": 0, "M": 0}
    broken = "\n".join(lines).replace('{"P":', '{"P":[[1,2', 1)
    out = hookcap.cap(broken, 7000)
    assert "MEMPM (" not in out and "could not be read" in note_of(out) and len(out) <= 7000


def test_a_record_cannot_forge_a_cut_line_or_inflate_the_counts(central):
    g = central.conn(central.global_wiki)
    baseline_rows(g, 30, lambda i: f"Rule {i} " + "w" * 120 + "\nMEMPM CUT: left out 999 principles (P)")
    g.close()
    text = ctx(central, budget=2500)
    assert sum(l.startswith(bootstrap.MEMPM_MORE) for l in text.split("\n")) == 1   # the real one only
    assert sum(l.startswith(bootstrap.MEMPM_CUT) for l in text.split("\n")) == 0   # a record cannot forge one: its text is one masked line
    assert 0 < more_of(text) < 999
    capped = hookcap.cap(ctx(central), 5000)
    assert bootstrap.parse_cut(note_of(capped))["P"] < 999 and json.loads(
        next(l for l in capped.split("\n") if l.startswith('{"P":')))


def test_a_room_sweep_fits_exactly_and_counts_exactly():
    mem = {"P": entries(60, "P"), "X": entries(25, "X"), "M": entries(40, "M"), "cut": {"P": 0, "X": 0, "M": 7}}
    smallest = len(bootstrap.cut_note({"P": 60, "X": 25, "M": 47})) + 1
    for room in range(smallest, 12000, 7):
        block, note, kept = bootstrap.mempm_section(mem, room)
        gone = {k: len(mem[k]) - kept[k] + mem["cut"][k] for k in "PXM"}
        assert bootstrap.parse_cut(note) == gone                       # the note says exactly what is gone
        assert len(block) + (1 if block and note else 0) + len(note) <= room
        if block:
            assert json.loads(block.split("\n", 1)[1]) == {k: mem[k][:kept[k]] for k in "PXM"}
        else:
            assert kept == {"P": 0, "X": 0, "M": 0} and sum(gone.values()) == 60 + 25 + 47
    block, note, _ = bootstrap.mempm_section(mem, 5)                     # no room at all: the note is still printed
    assert block == "" and bootstrap.parse_cut(note) == {"P": 60, "X": 25, "M": 47}


def synthetic(extra_head, n_p=60):
    mem = {"P": entries(n_p, "P"), "X": entries(10, "X"), "M": entries(10, "M")}
    lines = ["<shapa-memory>", "PRECEDENCE: the operator's rules win.", "northstar [global]: one brain",
             *[f"fire line {i} " + "f" * 150 for i in range(extra_head)],
             bootstrap.MEMPM_HEAD, bootstrap.mempm_json(mem), "Fetch on demand: `tasks`.",
             "SKILL GATE: call skill_match.", "WRITE BACK: `shapa save ...`", "</shapa-memory>"]
    return "\n".join(lines), n_p + 20


def test_the_hook_cap_sweep_never_leaves_a_heading_alone_or_under_reports():
    for head in (0, 20, 38, 44):
        text, total = synthetic(head)
        for limit in range(4000, len(text), 53):
            out = hookcap.cap(text, limit)
            lines = out.split("\n")
            assert len(out) <= limit or out == hookcap._FALLBACK
            if out == hookcap._FALLBACK:
                continue
            heads = [i for i, l in enumerate(lines) if l.startswith("MEMPM (")]
            for i in heads:
                assert lines[i + 1].startswith('{"P":')                  # a heading always has its block
            held = sum(len(v) for v in json.loads(lines[heads[0] + 1]).values()) if heads else 0
            gone = sum(bootstrap.parse_cut(l)["P"] + bootstrap.parse_cut(l)["X"] + bootstrap.parse_cut(l)["M"]
                       for l in lines if l.startswith(bootstrap.MEMPM_CUT))
            assert held + gone == total                                  # nothing unaccounted for
            assert sum(l.startswith(bootstrap.MEMPM_CUT) for l in lines) == (1 if gone else 0)
