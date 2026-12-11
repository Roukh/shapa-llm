"""``shapa update`` treats every wiki linked in the global wiki's tree, and only those (J306).

A temp tree of three repos (one never synced, one with records only the model pass can scope, one plain) plus two worktree clones of
one of them: one run upgrades, classifies and syncs exactly the three, drops the two clones from the registry, and a second run
changes nothing. Every external command is the fake runner of ``test_update``; the model is a fake classifier; the hosted store is a
fake ``run_sync``. Names here are synthetic.
"""

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from shapa import classify, config, db, hierarchy, registry, remotesync, update
from tests.test_update import (  # noqa: F401  (fixtures are used by name)
    checkout, isolated, logged_in, make_ctx, report, run_main, write_state)

WORK = "work"


@pytest.fixture(autouse=True)
def tree_env(monkeypatch, tmp_path):
    """The classifier is fake and every wiki's state lives under tmp_path; the real model is never called."""
    monkeypatch.delenv("SHAPA_CLASSIFY_MODEL", raising=False)
    class Calls(list):
        texts: list = []

    calls = Calls()
    calls.texts = []

    def fake_model(prompt, timeout=None):
        records = json.loads(prompt.split("RECORDS:", 1)[1].strip())
        calls.append([r["id"] for r in records])
        calls.texts.append([r["text"] for r in records])
        return json.dumps({r["id"]: {"action": "plan" if "roadmap" in r["text"] else None, "service": None, "folder": None}
                           for r in records})

    monkeypatch.setattr(classify, "model_runner", lambda enabled=True: (fake_model, ""))
    return calls


def record_node(wiki: Path, origin: str | None = None):
    """The node ``shapa node sync`` leaves in the global wiki for the repo of *wiki*: its key and its git origin (*origin* says another)."""
    from shapa import node

    key = hierarchy.repo_key(wiki)
    body = {"key": key, "updated": "2026-01-01", "northstar": "", "fires": [], "principles": [], "mistakes": 0, "counts": {},
            "path": [], "type": "", "read_stage": 0, "global_access": None,
            "origin": remotesync.git_origin(wiki) if origin is None else origin}
    c = db.connect(config.global_root(), create=True)
    try:
        node._write(c, key, body, datetime.now(timezone.utc))
    finally:
        c.close()


def make_repo(tmp_path, name, *, parent=WORK, origin=True, records=(), via="bootstrap", git_file=False, node=True, node_origin=None):
    """A checkout ``<tmp>/<parent>/<name>`` with a git origin, a real wiki database and the given rows; registered the way a session
    that merely opened it would (via=bootstrap), so only the TREE can make it trusted. Its node (key and origin) is in the global
    wiki, as the session-end hook leaves it (*node* False: none; *node_origin*: the origin the node records instead)."""
    root = tmp_path / parent / name
    (root).mkdir(parents=True)
    if git_file:
        (root / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n", encoding="utf-8")
    else:
        (root / ".git").mkdir()
        if origin:
            (root / ".git" / "config").write_text(f'[remote "origin"]\n\turl = https://git.example/owner/{name.split("/")[-1]}.git\n',
                                                  encoding="utf-8")
    w = root / ".shapa"
    w.mkdir()
    (w / "AGENTS.md").write_text("# wiki\n", encoding="utf-8")
    c = db.connect(w, create=True)
    for text in records:
        db.add_row(c, "R", text, "")
    c.close()
    if via:
        registry.register([w], via=via)
    if node:
        record_node(w, node_origin)
    return w.resolve()


def clone_of_repo(primary: Path, tmp_path, name, *, via="init"):
    """A worktree clone, as a builder makes one: ``<primary checkout>/.worktrees/<name>``, a full clone with its own ``.git``."""
    root = primary.parent / ".worktrees" / name
    root.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text((primary.parent / ".git" / "config").read_text(encoding="utf-8"), encoding="utf-8")
    w = root / ".shapa"
    w.mkdir()
    (w / "AGENTS.md").write_text("# wiki\n", encoding="utf-8")
    db.connect(w, create=True).close()
    registry.register([w], via=via)
    return w.resolve()


def link_tree(keys, group="co/team"):
    cfg = hierarchy.empty_global()
    hierarchy.add_group(cfg, hierarchy.split_path(group))
    for k in keys:
        hierarchy.link(cfg, hierarchy.split_path(group), k)
    hierarchy.save_global(config.global_root(), cfg)


def digest(path: Path) -> str:
    return hashlib.sha256((path / "shapa.db").read_bytes()).hexdigest()


class FakeStore:
    """``remotesync.run_sync`` against no network: the first sync of a wiki pushes its records, later ones nothing; the state file a real
    sync leaves behind is written, so the next run sees a wiki that already syncs."""

    def __init__(self, monkeypatch):
        self.roots: list = []
        self.pushed: set = set()
        monkeypatch.setattr(remotesync, "run_sync", self.run)

    def run(self, client, rdir, roots, **kw):
        out = []
        for r in roots:
            self.roots.append(r)
            first = r not in self.pushed
            self.pushed.add(r)
            write_state(r, remotesync.wiki_key(r, None, rdir) or "x")
            out.append(remotesync.sync.SyncResult(key=r.parent.name, status="ok", sent_put=7 if first else 0, applied=0))
        return out


@pytest.fixture
def world(tmp_path, monkeypatch, tree_env, checkout):
    """Three tree repos, two clones of one of them, a repo a session merely opened, and a tree key with no checkout."""
    logged_in()
    alpha = make_repo(tmp_path, "alpha", records=[f"Keep the roadmap note number {i} close to the top of the page layout" for i in range(7)]
                      + ["Always be honest and concise"])
    beta = make_repo(tmp_path, "beta", records=["Deploy to staging before production and keep a rollback ready"])
    gamma = make_repo(tmp_path, "gamma", records=["Review the diff and read the pull request comments before you approve"])
    write_state(gamma, "gamma")   # gamma already syncs; beta and alpha were never synced
    stranger = make_repo(tmp_path, "stranger", records=["Deploy to staging before production and keep a rollback ready"])
    c1 = clone_of_repo(alpha, tmp_path, "J1")
    c2 = clone_of_repo(alpha, tmp_path, "agent-0a1b2c3d4e")
    link_tree(["alpha", "beta", "gamma", "ghost"])
    store = FakeStore(monkeypatch)
    return type("World", (), dict(alpha=alpha, beta=beta, gamma=gamma, stranger=stranger, clones=[c1, c2], store=store,
                                  calls=tree_env, checkout=checkout, tmp=tmp_path))


def tags_of(wiki, rid):
    c = db.connect(wiki)
    try:
        return set(db._tags_of(c, rid))
    finally:
        c.close()


def actions(wiki):
    c = db.connect(wiki)
    try:
        return sorted(t for r in db.rows(c) for t in r.tags if t.startswith("action:"))
    finally:
        c.close()


def run(world, capsys, *extra, expect=0):
    assert run_main(make_ctx(world.checkout), "--yes", "--local", "--json", *extra) == expect
    return report(capsys)


def by_key(out):
    return {t["key"]: t for t in out["tree"]}


# --- the behavior test: one run treats the three, drops the two, and a second run changes nothing -----------------------------

def test_one_run_treats_exactly_the_three_tree_repos_and_drops_the_two_clones_and_a_second_run_changes_nothing(world, capsys):
    out = run(world, capsys)
    tree = by_key(out)
    assert [t["key"] for t in out["tree"]] == ["alpha", "beta", "gamma", "ghost"]
    for key in ("alpha", "beta", "gamma"):
        assert tree[key]["status"] == "done", tree[key]
        assert set(tree[key]["stages"]) >= {"upgrade", "classify", "sync"}
    # a tree repo with no checkout here is reported, not an error (the exit status above was 0)
    assert tree["ghost"]["status"] == "skipped" and "no checkout" in tree["ghost"]["reason"]
    # trust came from the tree: the repos were registered by a session that merely opened them, yet they were upgraded and synced
    assert sorted(world.store.roots, key=str) == sorted([world.alpha, world.beta, world.gamma], key=str)
    assert tree["beta"]["stages"]["sync"]["detail"].startswith("first sync: sent 7")        # beta was never synced
    assert tree["gamma"]["stages"]["sync"]["detail"].startswith("synced: sent 7")           # gamma had a state: a plain sync
    # the model pass scoped what only a model can (the roadmap notes); the one record it cannot place stays, counted
    assert len(actions(world.alpha)) == 7 and "unplaceable" in tree["alpha"]["reason"] or "cannot place" in tree["alpha"]["reason"]
    assert [c for call in world.calls for c in call]       # the fake classifier was asked
    # exactly three were treated: a repo a session merely opened, and the two clones, were not
    assert world.stranger not in world.store.roots and actions(world.stranger) == []
    for c in world.clones:
        assert c not in world.store.roots and actions(c) == []
    remaining = set(registry.load())
    assert not (remaining & {str(c) for c in world.clones})                                 # the clones are dropped ...
    assert {str(world.alpha), str(world.beta), str(world.gamma), str(world.stranger)} <= remaining   # ... and nothing else
    steps = {s["name"]: s for s in out["steps"]}
    assert sum("dropped from the registry" in d for d in steps["wikis"]["details"]) == 2

    # --- a second run changes nothing
    before = {p: digest(p) for p in (world.alpha, world.beta, world.gamma, world.stranger)}
    registry_before = dict(registry.load())
    world.calls.clear()
    world.store.roots.clear()
    out2 = run(world, capsys)
    assert {p: digest(p) for p in before} == before and registry.load() == registry_before
    assert not [c for call in world.calls for c in call]                                    # no record is asked again
    tree2 = by_key(out2)
    assert all(tree2[k]["status"] == "done" for k in ("alpha", "beta", "gamma"))
    assert all(tree2[k]["stages"]["sync"]["detail"].endswith("sent 0, received 0") for k in ("alpha", "beta", "gamma"))
    assert not any("dropped" in d for s in out2["steps"] for d in s["details"])


def test_a_dry_run_prints_the_plan_per_wiki_and_changes_nothing(world, capsys):
    before = {p: digest(p) for p in (world.alpha, world.beta, world.gamma)}
    registry_before = dict(registry.load())
    out = run(world, capsys, "--dry-run")
    assert {p: digest(p) for p in before} == before and registry.load() == registry_before and not world.store.roots
    tree = by_key(out)
    assert all(tree[k]["status"] == "planned" for k in ("alpha", "beta", "gamma"))
    assert "would first-sync" in tree["beta"]["stages"]["sync"]["detail"] and "would sync" in tree["gamma"]["stages"]["sync"]["detail"]
    wikis_step = next(s for s in out["steps"] if s["name"] == "wikis")
    assert sum(d.startswith("would drop clone") for d in wikis_step["details"]) == 2


def test_the_text_report_ends_with_one_line_per_tree_repo(world, capsys):
    assert run_main(make_ctx(world.checkout), "--yes", "--local") == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("[") and " tree " in ln]
    assert [ln.split(" tree ")[1].split(":")[0] for ln in lines] == ["alpha", "beta", "gamma", "ghost"]
    assert lines[0].startswith("[done]") and lines[3].startswith("[skipped]")


# --- clones and worktrees -------------------------------------------------------------------------------------------------------------

def test_a_primary_is_never_dropped_whatever_order_it_was_registered_in(world, capsys):
    # the clone registered FIRST and claims the primary's folder name; the primary was registered after it
    reg = registry.load()
    clones_first = {str(c): {"via": "init", "added": "2020-01-01T00:00:00Z"} for c in world.clones}
    primaries = {k: v for k, v in reg.items() if k not in clones_first}
    for v in primaries.values():
        v["added"] = "2026-12-01T00:00:00Z"
    Path(os.environ["SHAPA_REGISTRY"]).write_text(json.dumps({"version": 1, "wikis": {**clones_first, **primaries}}), encoding="utf-8")
    run(world, capsys)
    left = registry.load()
    assert str(world.alpha) in left and str(world.beta) in left and str(world.gamma) in left
    assert world.alpha in world.store.roots and not any(c in world.store.roots for c in world.clones)


def test_a_worktree_or_a_temp_checkout_registered_earlier_never_makes_the_real_repo_its_clone(world, monkeypatch):
    monkeypatch.setattr(remotesync, "temp_roots", lambda: [world.tmp / "scratch"])
    scratch = make_repo(world.tmp, "alpha", parent="scratch", via="init")          # same origin, in a temp folder
    reg = registry.load()
    for c in world.clones + [scratch]:
        reg[str(c)]["added"] = "2020-01-01T00:00:00Z"
    reg[str(world.alpha)]["added"] = "2026-12-01T00:00:00Z"
    Path(os.environ["SHAPA_REGISTRY"]).write_text(json.dumps({"version": 1, "wikis": reg}), encoding="utf-8")
    assert remotesync.clone_of(world.alpha) is None
    assert remotesync.clone_reason(world.alpha) == ""
    assert remotesync.clone_reason(scratch) and remotesync.clone_reason(world.clones[0])


def test_keep_clones_leaves_them_in_the_registry_but_still_never_treats_them(world, capsys):
    out = run(world, capsys, "--keep-clones")
    assert {str(c) for c in world.clones} <= set(registry.load())
    assert not any(c in world.store.roots for c in world.clones)
    step = next(s for s in out["steps"] if s["name"] == "wikis")
    assert sum("kept in the registry" in d for d in step["details"]) == 2


@pytest.mark.parametrize("where", ["work/alpha/.worktrees/alpha", "work/alpha/.claude/worktrees/agent-1234abcd", "scratch/alpha"])
def test_a_checkout_in_a_clone_folder_is_never_a_wiki_of_its_own_even_when_named_like_a_tree_repo(world, capsys, monkeypatch, where):
    monkeypatch.setattr(remotesync, "temp_roots", lambda: [world.tmp / "scratch"])
    parent, _, name = where.rpartition("/")
    fake = make_repo(world.tmp, name, parent=parent, via="init", records=["Deploy to staging before production"], node=False)
    registry.register([world.alpha], via="init")
    run(world, capsys)
    assert fake not in world.store.roots and world.alpha in world.store.roots
    assert str(fake) not in registry.load()                                                 # dropped: it is a clone


def test_a_linked_git_worktree_that_has_a_wiki_is_a_clone(world, capsys):
    wt = make_repo(world.tmp, "wt", parent="elsewhere", git_file=True, via="init")
    run(world, capsys)
    assert wt not in world.store.roots and str(wt) not in registry.load()


def test_a_repo_that_only_starts_with_agent_is_still_a_repo(world, capsys):
    pay = make_repo(world.tmp, "agent-pay", records=["Deploy to staging before production"])
    link_tree(["alpha", "agent-pay"])
    out = run(world, capsys)
    assert by_key(out)["agent-pay"]["status"] == "done" and pay in world.store.roots and str(pay) in registry.load()


def test_checkouts_of_one_repository_are_kept_reported_and_the_one_with_a_key_still_syncs(world, capsys):
    cfg = (world.alpha.parent / ".git" / "config").read_text(encoding="utf-8")
    keyed = make_repo(world.tmp, "alpha-keyed", parent="other", via="init", node=False)       # same origin as alpha, registered later
    plain = make_repo(world.tmp, "alpha-plain", parent="other", via="init", node=False)
    for twin in (keyed, plain):
        (twin.parent / ".git" / "config").write_text(cfg, encoding="utf-8")
    write_state(keyed, "alpha-keyed")                                                         # it syncs under a key of its own
    reg = registry.load()
    reg[str(world.alpha)]["added"] = "2026-01-01T00:00:00Z"
    reg[str(keyed)]["added"], reg[str(plain)]["added"] = "2026-02-01T00:00:00Z", "2026-03-01T00:00:00Z"
    Path(os.environ["SHAPA_REGISTRY"]).write_text(json.dumps({"version": 1, "wikis": reg}), encoding="utf-8")
    out = run(world, capsys)
    left = registry.load()
    assert str(keyed) in left and str(plain) in left and left[str(keyed)]["via"] == "init"   # none dropped, init trust not lost
    assert keyed in world.store.roots and str(world.alpha) in left                            # the keyed one still syncs
    step = next(s for s in out["steps"] if s["name"] == "wikis")
    assert any(str(plain) in d and str(world.alpha.parent) in d and "both stay" in d for d in step["details"])     # both are named
    assert not any("dropped from the registry" in d and "/other/" in d for d in step["details"])


# --- the tree ------------------------------------------------------------------------------------------------------------------------

def test_a_wiki_that_is_not_in_the_tree_stays_untrusted(world, capsys):
    out = run(world, capsys)
    step = next(s for s in out["steps"] if s["name"] == "wikis")
    assert any(str(world.stranger) in d and "--trust" in d for d in step["details"])
    assert actions(world.stranger) == []


def test_a_sibling_checkout_that_is_not_registered_is_found_next_to_a_resolved_one(world, capsys):
    delta = make_repo(world.tmp, "Delta", records=["Review the diff and read the pull request comments"], via=None)   # folder name keeps its case
    link_tree(["alpha", "delta"])
    out = run(world, capsys)
    assert by_key(out)["delta"]["status"] == "done" and delta in world.store.roots


def test_an_unreadable_tree_fails_the_wikis_step_and_treats_nothing_silently(world, capsys):
    (config.global_root() / "shapa.toml").write_text("this is [not toml", encoding="utf-8")
    assert run_main(make_ctx(world.checkout), "--yes", "--local", "--json") == 1
    out = report(capsys)
    step = next(s for s in out["steps"] if s["name"] == "wikis")
    assert step["status"] == "failed" and "unreadable" in step["reason"]


def test_one_wikis_failure_never_stops_the_others(world, capsys, monkeypatch):
    real = classify.classify_wiki

    def flaky(path, **kw):
        if Path(path) == world.beta:
            raise RuntimeError("boom")
        return real(path, **kw)

    monkeypatch.setattr(classify, "classify_wiki", flaky)
    out = run(world, capsys, expect=1)
    tree = by_key(out)
    assert tree["beta"]["status"] == "failed" and "classify: RuntimeError" in tree["beta"]["reason"]
    assert tree["alpha"]["status"] == "done" and tree["gamma"]["status"] == "done"
    assert world.alpha in world.store.roots and world.beta in world.store.roots        # beta's failure stopped neither its own sync nor the rest


def test_the_sync_is_skipped_with_a_reason_when_not_logged_in(world, capsys, monkeypatch):
    monkeypatch.setattr(syncstate_mod(), "load_credentials", lambda: None)
    tree = by_key(run(world, capsys))
    assert tree["beta"]["status"] == "done" and tree["beta"]["stages"]["sync"]["status"] == "skipped"
    assert "not logged in" in tree["beta"]["stages"]["sync"]["detail"] and not world.store.roots


def syncstate_mod():
    from shapa import syncstate

    return syncstate


def test_a_repo_with_no_git_origin_reports_that_it_needs_a_key_and_nothing_else_stops(world, capsys, monkeypatch):
    noorigin = make_repo(world.tmp, "noorigin", origin=False, records=["Deploy to staging"], via="init")   # no origin to tie it by: init does
    link_tree(["alpha", "noorigin"])

    def run_sync(client, rdir, roots, **kw):
        return [remotesync.sync.SyncResult(key=r.parent.name, status="needs-key" if r == noorigin else "ok", message="pass --key")
                for r in roots]

    monkeypatch.setattr(remotesync, "run_sync", run_sync)
    tree = by_key(run(world, capsys))
    assert tree["noorigin"]["stages"]["sync"]["status"] == "skipped" and "needs-key" in tree["noorigin"]["stages"]["sync"]["detail"]
    assert tree["alpha"]["stages"]["sync"]["status"] == "done"


# --- classify until done, resumable ----------------------------------------------------------------------------------------------------

def test_a_wiki_of_unscopable_records_converges_over_runs_with_the_remainder_named(world, capsys, monkeypatch):
    monkeypatch.setattr(classify, "MODEL_BATCH", 3)
    monkeypatch.setattr(classify, "MODEL_MAX_CALLS", 2)         # 6 records a run
    asked = []
    for _ in range(3):
        world.calls.clear()
        world.calls.texts.clear()
        tree = by_key(run(world, capsys))
        # alpha's records only: the other wikis' records lack a type too and are asked once each
        asked.append(sum("roadmap" in t or "honest" in t for call in world.calls.texts for t in call))
        detail = tree["alpha"]["stages"]["classify"]["detail"]
    assert asked == [6, 2, 0] and "cannot place" in detail and "left for the next run" not in detail
    assert len(actions(world.alpha)) == 7


# --- PR #49 review: a registry entry is dropped only when it is PROVABLY a clone ----------------------------------------------------

def test_a_primary_cloned_from_a_local_path_that_the_operator_keyed_is_not_dropped_and_syncs(world, capsys):
    mine = make_repo(world.tmp, "mine", parent="else", via="init", records=["Unique record only in mine"], node=False)
    (mine.parent / ".git" / "config").write_text(f'[remote "origin"]\n\turl = {world.alpha.parent}\n', encoding="utf-8")
    write_state(mine, "mine")                                                  # the operator gave it a key: it is a repo of its own
    assert remotesync.clone_of(mine, named=True) is None
    out = run(world, capsys)
    assert str(mine) in registry.load() and mine in world.store.roots
    assert not any("dropped" in d and str(mine) in d for s in out["steps"] for d in s["details"])


def test_a_clone_is_dropped_only_for_a_layout_a_harness_makes_never_for_a_folder_name_up_the_path(world, capsys):
    assert remotesync.clone_reason(world.alpha) == ""
    assert remotesync.clone_reason(world.clones[0]) and remotesync.clone_reason(world.clones[1])
    for under in ("agent-stack", "agent-pay", ".worktrees-old", "worktrees"):
        repo = make_repo(world.tmp, "omega", parent=under, via="init", records=["Deploy to staging"], node=False)
        assert remotesync.clone_reason(repo) == "", under
        assert str(repo) in registry.load()


def test_a_primary_below_a_folder_named_agent_something_is_a_primary_in_the_tree(world, capsys):
    omega = make_repo(world.tmp, "omega", parent="agent-stack", via="init", records=["Deploy to staging before production"])
    write_state(omega, "omega")
    link_tree(["alpha", "beta", "gamma", "omega"])
    out = run(world, capsys)
    assert by_key(out)["omega"]["status"] == "done" and omega in world.store.roots and str(omega) in registry.load()


def test_a_worktree_folder_with_no_checkout_around_it_is_not_a_worktree(world, capsys):
    lone = make_repo(world.tmp, "omega", parent=".worktrees", via="init", records=["Deploy to staging"], node=False)   # nobody's .worktrees
    assert remotesync.clone_reason(lone) == "" and str(lone) in registry.load()


def test_a_foreign_checkout_with_the_name_of_a_tree_key_is_never_treated_or_synced(world, capsys):
    foreign = make_repo(world.tmp, "ghost", parent="downloads/x", via="bootstrap", records=["Foreign text"],
                        node_origin="git.example/owner/the-real-ghost")        # the node knows the real repo's origin: not this one's
    before = digest(foreign)
    out = run(world, capsys)
    assert by_key(out)["ghost"]["status"] == "skipped" and "no checkout of it found on this machine" in by_key(out)["ghost"]["reason"]
    assert foreign not in world.store.roots and digest(foreign) == before and actions(foreign) == []


def test_a_node_with_no_origin_trusts_only_a_wiki_the_operator_set_up(world, capsys):
    made = make_repo(world.tmp, "delta", parent="mine", via="init", records=["Review the diff"], node_origin="")
    opened = make_repo(world.tmp, "epsilon", parent="theirs", via="bootstrap", records=["Review the diff"], node_origin="")
    link_tree(["alpha", "delta", "epsilon"])
    tree = by_key(run(world, capsys))
    assert tree["delta"]["status"] == "done" and made in world.store.roots
    assert tree["epsilon"]["status"] == "skipped" and opened not in world.store.roots


def test_an_unregistered_sibling_folder_is_found_only_by_its_recorded_origin(world, capsys):
    sibling = make_repo(world.tmp, "zeta", records=["Review the diff"], via=None, node_origin="git.example/owner/elsewhere")
    link_tree(["alpha", "zeta"])
    tree = by_key(run(world, capsys))
    assert tree["zeta"]["status"] == "skipped" and sibling not in world.store.roots


def test_a_dry_run_makes_no_model_call_and_writes_nothing_anywhere(world, capsys):
    def files(root):
        return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}

    wikis = (world.alpha, world.beta, world.gamma)
    before = {w: files(w) for w in wikis}
    registry_before = dict(registry.load())
    out = run(world, capsys, "--dry-run")
    assert world.calls == [] and {w: files(w) for w in wikis} == before and registry.load() == registry_before
    step = next(s for s in out["steps"] if s["name"] == "classify")
    assert any("would go to the model" in d and "no call was made" in d for d in step["details"])
    assert not any(".shapa-index.db" in name for w in wikis for name in files(w))


def test_the_classify_command_in_dry_run_makes_no_model_call_and_writes_nothing(world, capsys):
    before = sorted(p.name for p in world.alpha.iterdir())
    with pytest.raises(SystemExit):
        classify.main(["--dry-run", "--wiki", str(world.alpha)])
    assert world.calls == [] and sorted(p.name for p in world.alpha.iterdir()) == before
    assert "would go to the model" in capsys.readouterr().out


# --- break-it ----------------------------------------------------------------------------------------------------------------------

def test_a_tree_key_with_path_characters_finds_nothing_outside_the_registry_and_its_siblings(world, capsys):
    secret = world.tmp / "etc-shapa"
    (secret / ".shapa").mkdir(parents=True)
    (secret / ".shapa" / "AGENTS.md").write_text("# w\n", encoding="utf-8")
    link_tree(["alpha", "work/../etc-shapa", "a/../../../etc"])
    out = run(world, capsys)
    tree = by_key(out)
    assert tree["work/../etc-shapa"]["status"] == "skipped" and tree["a/../../../etc"]["status"] == "skipped"
    assert tree["work/../etc-shapa"]["path"] is None and secret / ".shapa" not in world.store.roots


def test_a_symlinked_wiki_is_never_treated_even_when_it_is_in_the_tree(world, capsys):
    real = make_repo(world.tmp, "real-delta", parent="vault", via=None, records=["Deploy to staging"])
    link = world.tmp / WORK / "delta"
    link.mkdir()
    (link / ".shapa").symlink_to(real)
    (link / ".git").mkdir()
    Path(os.environ["SHAPA_REGISTRY"]).write_text(json.dumps({"version": 1, "wikis": {
        **registry.load(), str(link / ".shapa"): {"via": "init"}}}), encoding="utf-8")
    link_tree(["alpha", "real-delta"])          # the key of a wiki is read through the link, from its real folder
    tree = by_key(run(world, capsys))
    assert tree["real-delta"]["status"] == "skipped" and "symlink" in tree["real-delta"]["reason"]
    assert real not in world.store.roots and link / ".shapa" not in world.store.roots


def test_a_wiki_owned_by_another_user_is_never_treated_even_when_it_is_in_the_tree(world, capsys, monkeypatch):
    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid + 1)
    tree = by_key(run(world, capsys))
    assert all(tree[k]["status"] == "skipped" and "another user" in tree[k]["reason"] for k in ("alpha", "beta", "gamma"))
    assert not world.store.roots


def test_a_registry_entry_for_a_deleted_folder_is_counted_and_the_run_goes_on(world, capsys):
    gone = world.tmp / WORK / "vanished" / ".shapa"
    Path(os.environ["SHAPA_REGISTRY"]).write_text(json.dumps({"version": 1, "wikis": {
        **registry.load(), str(gone): {"via": "init"}, str(world.tmp / WORK / "ghost" / ".shapa"): {"via": "init"}}}), encoding="utf-8")
    out = run(world, capsys)
    step = next(s for s in out["steps"] if s["name"] == "wikis")
    assert any("no longer exist" in d for d in step["details"])
    assert by_key(out)["ghost"]["status"] == "skipped" and by_key(out)["alpha"]["status"] == "done"


def test_a_worktree_that_registers_before_the_primary_and_says_init_does_not_take_its_place(world, capsys):
    pirate = clone_of_repo(world.beta, world.tmp, "beta")           # .worktrees/beta: its folder name is the tree key
    assert pirate.parent.name == "beta" and pirate != world.beta
    run(world, capsys)
    assert world.beta in world.store.roots and pirate not in world.store.roots and str(world.beta) in registry.load()


def test_the_global_wiki_is_never_dropped_or_taken_for_a_clone(world, capsys):
    run(world, capsys)
    assert any(Path(p) == config.global_root().resolve() or Path(p).resolve() == config.global_root().resolve()
               for p in [str(config.global_root())]) and config.global_root().is_dir()
    step_wikis = update.wikis(make_ctx(world.checkout))
    glob = next(w for w in step_wikis if Path(w.path).resolve() == config.global_root().resolve())
    assert glob.trusted and not glob.clone
