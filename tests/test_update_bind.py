"""A tree key is tied to a checkout by a TRUSTED origin, never by a folder name alone (J309).

The origin comes from, in order: the repo's node, the binding an earlier run wrote into the tree config, the hosted server's wiki list
for the logged-in server (the operator's own server), and a sync key the operator named for the wiki. The checkout's git origin must
equal it (ssh and https forms and a trailing ``.git`` read alike); keys are compared after the way ``repo_key`` folds a folder name, so
``ghobz-projects`` finds ``ghobz_projects``. A bound repo's origin and path are written back through the hierarchy writer. Names here
are synthetic; every external command is the fake runner of ``test_update`` and the server is a fake transport.
"""

import json
import os
from pathlib import Path

import pytest

from shapa import config, hierarchy, registry, remote, remotesync
from shapa.remotehttp import RemoteError
from tests.test_update import checkout, isolated, make_ctx, report, run_main, write_state  # noqa: F401
from tests.test_update_tree import (  # noqa: F401  (fixtures are used by name)
    WORK, actions, by_key, digest, link_tree, make_repo, record_node, run, tree_env, world)


def set_origin(wiki: Path, url: str):
    (wiki.parent / ".git" / "config").write_text(f'[remote "origin"]\n\turl = {url}\n', encoding="utf-8")


def serve(monkeypatch, wikis, *, fail=False):
    """The hosted store's ``GET /v1/wikis``: *wikis* is what the server lists. Every call is kept."""
    seen: list = []

    def transport(method, url, headers, body, timeout):
        seen.append((method, url))
        if fail:
            raise RemoteError("server unreachable (OSError)")
        if method == "GET" and url.endswith("/v1/wikis"):
            return 200, {}, json.dumps({"wikis": wikis}).encode()
        return 404, {}, b"{}"

    monkeypatch.setattr(remote, "TRANSPORT", transport)
    return seen


def listed(key, origin, **more):
    return {"key": key, "name": key, "kind": "repo", "origin": origin, **more}


def tree_file() -> str:
    return (config.global_root() / "shapa.toml").read_text(encoding="utf-8")


# --- the server's list ties a key to a checkout --------------------------------------------------------------------------

def test_a_repo_with_no_node_binds_by_the_origin_the_server_lists_for_its_key(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging before production"], node=False)   # a session opened it
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [listed("getreely", "git.example/owner/getreely")])
    out = run(world, capsys)
    assert by_key(out)["getreely"]["status"] == "done" and getreely in world.store.roots
    assert by_key(out)["getreely"]["bound_by"] == "server"


def test_the_checkout_origin_may_be_ssh_with_a_trailing_dot_git_and_the_server_https(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    set_origin(getreely, "git@git.example:Owner/Getreely.git")
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [listed("getreely", "https://git.example/owner/getreely.git")])
    assert by_key(run(world, capsys))["getreely"]["status"] == "done" and getreely in world.store.roots


def test_a_tree_key_matches_a_folder_the_way_repo_key_folds_it(world, capsys, monkeypatch):
    gp = make_repo(world.tmp, "ghobz_projects", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "ghobz-projects"])
    serve(monkeypatch, [listed("ghobz-projects", "git.example/owner/ghobz_projects")])
    out = run(world, capsys)
    assert by_key(out)["ghobz-projects"]["status"] == "done" and gp in world.store.roots


def test_a_folder_name_alone_binds_nothing(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [])                                   # the server knows no origin for it
    out = run(world, capsys)
    entry = by_key(out)["getreely"]
    assert entry["status"] == "skipped" and "no checkout of it found on this machine" in entry["reason"]
    assert getreely not in world.store.roots and actions(getreely) == []


def test_a_server_that_names_another_origin_for_the_key_binds_nothing(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [listed("getreely", "git.example/evil/getreely")])
    before = digest(getreely)
    out = run(world, capsys)
    assert by_key(out)["getreely"]["status"] == "skipped" and getreely not in world.store.roots and digest(getreely) == before
    assert "getreely" not in tree_file().split("[bindings", 1)[-1] or "[bindings" not in tree_file()


@pytest.mark.parametrize("hostile", ["https://user:pw@git.example/owner/getreely", "../../etc/passwd", "file:///etc", "git.example", "a" * 5000,
                                     "git.example/owner/getreely\nrm -rf", "", None, 7, ["git.example/owner/getreely"]])
def test_a_hostile_or_malformed_origin_in_the_server_list_is_ignored_without_harm(world, capsys, monkeypatch, hostile):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [{"key": "getreely", "origin": hostile}, "junk", 7, None, {"origin": "git.example/owner/getreely"}])
    out = run(world, capsys)
    credentials = hostile == "https://user:pw@git.example/owner/getreely"      # credentials are dropped, the rest of the origin is the same
    assert (by_key(out)["getreely"]["status"] == "done") == credentials
    assert (getreely in world.store.roots) == credentials
    assert by_key(out)["alpha"]["status"] == "done"                              # the rest of the tree is treated either way


def test_a_checkout_whose_origin_was_changed_to_match_is_ambiguous_beside_the_real_one(world, capsys, monkeypatch):
    real = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    fake = make_repo(world.tmp, "Getreely", parent="downloads", records=["Foreign text"], node=False)   # same key once folded
    set_origin(fake, "https://git.example/owner/getreely.git")
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [listed("getreely", "git.example/owner/getreely")])
    out = run(world, capsys)
    entry = by_key(out)["getreely"]
    assert entry["status"] == "skipped" and "2 checkouts claim this key" in entry["reason"]
    assert real not in world.store.roots and fake not in world.store.roots and actions(fake) == []


def test_a_checkout_whose_origin_was_changed_to_match_binds_when_it_is_the_only_one(world, capsys, monkeypatch):
    mine = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    set_origin(mine, "https://git.example/owner/renamed.git")
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [listed("getreely", "git.example/owner/renamed")])
    assert by_key(run(world, capsys))["getreely"]["status"] == "done"            # the operator's own edit of their own checkout


def test_a_worktree_with_the_matching_origin_is_never_the_checkout(world, capsys, monkeypatch):
    primary = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    wt = world.tmp / WORK / "getreely" / ".worktrees" / "getreely"
    (wt / ".git").mkdir(parents=True)
    set_origin(wt / ".shapa", "https://git.example/owner/getreely.git")
    (wt / ".shapa").mkdir()
    (wt / ".shapa" / "AGENTS.md").write_text("# wiki\n", encoding="utf-8")
    registry.register([wt / ".shapa"], via="init")
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [listed("getreely", "git.example/owner/getreely")])
    run(world, capsys)
    assert primary in world.store.roots and (wt / ".shapa").resolve() not in world.store.roots


def linked_worktree(world, primary_wiki: Path, name: str, *, via: str = "bootstrap") -> Path:
    """What ``git worktree add ../elsewhere/NAME`` makes: a folder OUTSIDE the primary's ``.worktrees`` whose ``.git`` is a file naming
    ``<primary>/.git/worktrees/NAME``, which holds ``commondir``. The wiki database of such a folder is the primary's file."""
    primary = primary_wiki.parent
    admin = primary / ".git" / "worktrees" / name
    admin.mkdir(parents=True)
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    root = world.tmp / "elsewhere" / name
    root.mkdir(parents=True)
    (root / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    (admin / "gitdir").write_text(f"{root / '.git'}\n", encoding="utf-8")
    w = root / ".shapa"
    w.mkdir()
    (w / "AGENTS.md").write_text("# wiki\n", encoding="utf-8")
    registry.register([w], via=via)
    return w.resolve()


def test_a_linked_git_worktree_is_a_clone_and_never_a_second_claimant_of_its_primarys_key(world, capsys, monkeypatch):
    primary = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=True)       # its origin is recorded in its node
    wt = linked_worktree(world, primary, "F2")
    assert remotesync.clone_reason(wt), "a .git FILE is a linked worktree, whatever its database path resolves to"
    assert not remotesync.clone_reason(primary)
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [])
    entry = by_key(run(world, capsys))["getreely"]
    assert entry["status"] == "done" and primary in world.store.roots, entry
    assert wt not in world.store.roots


def test_a_linked_worktree_found_only_beside_a_checkout_is_never_a_candidate_for_a_key(world, capsys, monkeypatch):
    primary = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=True, via=None)    # not registered: found by a sibling scan
    wt = linked_worktree(world, primary, "F3", via="bootstrap")
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [])
    entry = by_key(run(world, capsys))["getreely"]
    assert entry["status"] == "done" and primary in world.store.roots and wt not in world.store.roots, entry


def test_trust_is_never_kept_for_a_linked_git_worktree(world, capsys):
    primary = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    wt = linked_worktree(world, primary, "F4")
    out = run(world, capsys, "--trust", str(wt))
    details = next(s for s in out["steps"] if s["name"] == "wikis")["details"]
    assert registry.load().get(str(wt), {}).get("via") != "trust"      # the run may also drop the worktree's registry entry
    assert any("not trusted" in d and str(wt) in d and "worktree" in d for d in details), details


def test_a_tree_key_with_path_characters_binds_no_folder_outside_the_registry_and_its_siblings(world, capsys, monkeypatch):
    secret = make_repo(world.tmp, "etc-shapa", parent="vault", via=None, records=["Secret text"], node=False)
    link_tree(["alpha", "work/../etc-shapa", "a/../../../etc"])
    serve(monkeypatch, [listed("work/../etc-shapa", "git.example/owner/etc-shapa"), listed("a/../../../etc", "git.example/owner/etc-shapa"),
                        listed("../etc-shapa", "git.example/owner/etc-shapa")])
    out = run(world, capsys)
    tree = by_key(out)
    assert tree["work/../etc-shapa"]["status"] == "skipped" and tree["a/../../../etc"]["status"] == "skipped"
    assert secret not in world.store.roots and actions(secret) == []


def test_a_repo_nested_in_a_registered_checkout_is_found_by_its_recorded_origin_only(world, capsys, monkeypatch):
    inner = make_repo(world.tmp, "inner", parent=f"{WORK}/alpha", via=None, records=["Deploy to staging"], node=True)
    stray = make_repo(world.tmp, "stray", parent=f"{WORK}/alpha", via=None, records=["Foreign text"], node_origin="git.example/owner/other")
    link_tree(["alpha", "inner", "stray"])
    serve(monkeypatch, [])
    tree = by_key(run(world, capsys))
    assert tree["inner"]["status"] == "done" and inner in world.store.roots
    assert tree["stray"]["status"] == "skipped" and stray not in world.store.roots


def test_two_keys_for_one_origin_never_bind_one_checkout_twice(world, capsys, monkeypatch):
    one = make_repo(world.tmp, "site", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "site", "site-2"])
    serve(monkeypatch, [listed("site", "git.example/owner/site"), listed("site-2", "git.example/owner/site")])
    out = run(world, capsys)
    assert by_key(out)["site"]["status"] == "done" and by_key(out)["site-2"]["status"] == "skipped"
    assert world.store.roots.count(one) == 1


def test_two_server_entries_that_fold_to_one_key_give_no_origin_for_it(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [listed("getreely", "git.example/owner/getreely"), listed("getreely_", "git.example/owner/other")])
    assert by_key(run(world, capsys))["getreely"]["status"] == "skipped" and getreely not in world.store.roots


def test_the_node_outranks_the_server_and_the_server_is_not_even_asked_when_the_node_has_the_origin(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=True, node_origin="git.example/owner/was-moved")
    link_tree(["alpha", "getreely"])
    seen = serve(monkeypatch, [listed("getreely", "git.example/owner/getreely")])      # the server names the checkout's own origin
    entry = by_key(run(world, capsys))["getreely"]
    assert entry["status"] == "skipped" and getreely not in world.store.roots and seen == []


# --- no server, no node ---------------------------------------------------------------------------------------------------------

def test_an_unreachable_server_leaves_the_key_skipped_with_the_reason_and_the_run_goes_on(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [], fail=True)
    out = run(world, capsys)
    entry = by_key(out)["getreely"]
    assert entry["status"] == "skipped" and "server" in entry["reason"] and getreely not in world.store.roots
    assert by_key(out)["alpha"]["status"] == "done"


def test_a_sync_key_the_operator_named_ties_a_repo_that_has_no_origin(world, capsys, monkeypatch):
    local = make_repo(world.tmp, "scratchpad", origin=False, records=["Deploy to staging"], node=False)
    write_state(local, "scratchpad")                                  # `shapa remote sync --key scratchpad` once: the state keeps it named
    link_tree(["alpha", "scratchpad"])
    serve(monkeypatch, [])
    out = run(world, capsys)
    assert by_key(out)["scratchpad"]["status"] == "done" and by_key(out)["scratchpad"]["bound_by"] == "sync key"
    assert local in world.store.roots


def test_a_sync_state_the_hook_made_ties_nothing(world, capsys, monkeypatch):
    from shapa import syncstate

    opened = make_repo(world.tmp, "opened", origin=False, records=["Deploy to staging"], node=False)
    path = syncstate.state_path(syncstate.remote_dir(), opened / "shapa.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    syncstate.save_state(path, syncstate.fresh_state("opened", "https://shapa-hosted.acct.workers.dev"))   # named: False
    link_tree(["alpha", "opened"])
    serve(monkeypatch, [])
    assert by_key(run(world, capsys))["opened"]["status"] == "skipped" and opened not in world.store.roots


# --- the binding is written back ----------------------------------------------------------------------------------------------

def test_a_bound_repo_is_written_into_the_tree_and_the_next_run_needs_no_server(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    seen = serve(monkeypatch, [listed("getreely", "git.example/owner/getreely")])
    run(world, capsys)
    cfg = hierarchy.load_global()
    assert cfg["bindings"]["getreely"] == {"origin": "git.example/owner/getreely", "path": str(getreely)}
    assert [k for k, _ in hierarchy.tree_repos(cfg)] == ["alpha", "getreely"]
    assert '[bindings."getreely"]' in (config.global_root() / "bindings.toml").read_text(encoding="utf-8")
    seen.clear()
    serve(monkeypatch, [], fail=True)                                 # the server is gone: the recorded origin is enough
    out = run(world, capsys)
    assert by_key(out)["getreely"]["status"] == "done" and by_key(out)["getreely"]["bound_by"] == "tree"


#: The top-level keys of a global shapa.toml as the shapa before J309 reads them (the hierarchy's and the policy's): any other key
#: makes that policy loader fail closed to the strict preset, for every session on the machine, so a binding must live elsewhere.
BEFORE_J309_GLOBAL_KEYS = {"preset", "allow_loosen", "guard", "sandbox", "hooks", "mcp", "gates", "devices",
                           "global_store", "levels", "types", "max_depth", "max_children", "tree"}


def test_a_binding_leaves_the_global_shapa_toml_readable_by_an_older_shapa(world, capsys, monkeypatch):
    import tomllib
    make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    serve(monkeypatch, [listed("getreely", "git.example/owner/getreely")])
    run(world, capsys)
    assert hierarchy.load_global()["bindings"]["getreely"]["origin"] == "git.example/owner/getreely"       # it was bound and kept
    assert set(tomllib.loads(tree_file())) <= BEFORE_J309_GLOBAL_KEYS, tree_file()


def test_a_binding_keeps_the_policy_of_the_file_it_rewrites(world, capsys, monkeypatch):
    make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    path = config.global_root() / "shapa.toml"
    path.write_text(path.read_text(encoding="utf-8") + '\n[guard]\nmode = "strict"\n', encoding="utf-8")
    serve(monkeypatch, [listed("getreely", "git.example/owner/getreely")])
    run(world, capsys)
    assert 'mode = "strict"' in tree_file() and hierarchy.load_global()["bindings"]["getreely"]["origin"]


def test_a_recorded_origin_that_no_longer_matches_the_checkout_binds_nothing(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    cfg = hierarchy.load_global()
    hierarchy.bind(cfg, "getreely", "git.example/owner/was-moved", str(getreely))
    hierarchy.save_global(config.global_root(), cfg)
    serve(monkeypatch, [], fail=True)
    out = run(world, capsys)
    assert by_key(out)["getreely"]["status"] == "skipped" and getreely not in world.store.roots


def test_a_recorded_path_finds_a_renamed_folder_when_the_origin_still_matches(world, capsys, monkeypatch):
    moved = make_repo(world.tmp, "getreely-app", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    cfg = hierarchy.load_global()
    hierarchy.bind(cfg, "getreely", "git.example/owner/getreely-app", str(moved))
    hierarchy.save_global(config.global_root(), cfg)
    serve(monkeypatch, [], fail=True)
    out = run(world, capsys)
    assert by_key(out)["getreely"]["status"] == "done" and moved in world.store.roots


def test_a_dry_run_binds_and_writes_nothing_and_calls_no_server(world, capsys, monkeypatch):
    getreely = make_repo(world.tmp, "getreely", records=["Deploy to staging"], node=False)
    link_tree(["alpha", "getreely"])
    before_tree = tree_file()
    seen = serve(monkeypatch, [listed("getreely", "git.example/owner/getreely")])
    out = run(world, capsys, "--dry-run")
    assert seen == [] and tree_file() == before_tree and getreely not in world.store.roots
    entry = by_key(out)["getreely"]
    assert entry["status"] == "skipped" and "git.example/owner/getreely" in entry["reason"] and "server" in entry["reason"]


# --- --trust is remembered ----------------------------------------------------------------------------------------------------

def test_trust_is_written_to_the_registry_and_says_so_and_the_next_run_needs_no_flag(world, capsys):
    out = run(world, capsys, "--trust", str(world.stranger))
    step = next(s for s in out["steps"] if s["name"] == "wikis")
    assert registry.load()[str(world.stranger)]["via"] == "trust"
    assert any(str(world.stranger) in d and "trusted" in d and "registry" in d for d in step["details"])
    again = next(s for s in run(world, capsys)["steps"] if s["name"] == "wikis")["details"]          # no flag this time
    assert not any(str(world.stranger) in d and "--trust" in d for d in again)
    assert any(str(world.stranger) in d and not d.startswith("skipped") and not d.startswith("trusted") for d in again)


def test_trust_given_the_checkout_folder_trusts_its_wiki(world, capsys):
    run(world, capsys, "--trust", str(world.stranger.parent))
    assert registry.load()[str(world.stranger)]["via"] == "trust"


def test_a_dry_run_says_it_would_trust_and_writes_nothing(world, capsys):
    before = dict(registry.load())
    out = run(world, capsys, "--dry-run", "--trust", str(world.stranger))
    assert registry.load() == before
    assert any("would trust" in d for d in next(s for s in out["steps"] if s["name"] == "wikis")["details"])


def test_trust_never_upgrades_an_operator_entry_to_a_weaker_one_and_never_covers_a_clone_or_a_symlink(world, capsys, tmp_path):
    keep = registry.load()[str(world.alpha)]["via"]
    clone = world.clones[0]
    link = tmp_path / "linkwiki"
    link.symlink_to(world.stranger)
    out = run(world, capsys, "--trust", str(clone), "--trust", str(link), "--trust", str(tmp_path / "not-a-wiki"))
    details = next(s for s in out["steps"] if s["name"] == "wikis")["details"]
    assert registry.load()[str(world.alpha)]["via"] == keep
    assert str(link) not in registry.load() and not any(str(link) in k for k in registry.load())
    assert any("not trusted" in d and str(link) in d for d in details) and any("not a wiki" in d for d in details)
    assert registry.load().get(str(clone), {}).get("via") != "trust"


def test_a_trusted_via_in_the_registry_is_the_operators_word_for_a_wiki_outside_the_tree(world, capsys):
    Path(os.environ["SHAPA_REGISTRY"]).write_text(json.dumps({"version": 1, "wikis": {
        **registry.load(), str(world.stranger): {"via": "trust", "added": "2026-01-01T00:00:00Z"}}}), encoding="utf-8")
    out = run(world, capsys)
    assert not any(str(world.stranger) in d and "--trust" in d for d in next(s for s in out["steps"] if s["name"] == "wikis")["details"])


def test_origin_helper_reads_every_form_one_way():
    for form in ("https://git.example/o/r.git", "git@git.example:o/r.git", "ssh://git@git.example/o/r", "git.example/o/r", "https://u:p@git.example/o/r/"):
        assert remotesync.identity(form) == "git.example/o/r"
    for bad in ("", "/srv/git/r", "file:///x", "git.example", "../x", "a b/c/d"):
        assert remotesync.identity(bad) == ""
