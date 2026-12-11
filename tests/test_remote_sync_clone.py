"""``shapa remote sync`` run inside a full CLONE of a repo (J281).

A builder works in ``<repo>/.worktrees/F42``, a full clone with its own ``.git`` directory, its own ``.shapa`` copy of the wiki and the
same origin as the primary checkout. Its folder name used to become a wiki key, so a sync from there registered a stray hosted wiki
``f42``. A clone's wiki is a copy of the primary's: its sync is refused (saying where to run it), the clone is never registered, and the
primary still syncs under its own key. An origin that is a path on this machine is no ``host/owner/repo``, so it is never sent as one."""

import json

import pytest

from shapa import db, registry, remote, remotesync, syncstate
from tests.test_remote import OWNER_KEY, URL, double, logged_in, one_time_code, run  # noqa: F401  (the fixtures are imported)

GITHUB = "https://github.com/Roukh/shapa-llm.git"


def checkout(folder, origin, *, bare_git=True):
    """A fake checkout: a ``.git`` directory with an origin, and a format-4 wiki with one row."""
    (folder / ".git").mkdir(parents=True)
    (folder / ".git" / "config").write_text(f'[remote "origin"]\n\turl = {origin}\n', encoding="utf-8")
    (folder / ".shapa").mkdir()
    (folder / ".shapa" / "AGENTS.md").write_text("# marker\n", encoding="utf-8")
    c = db.connect(folder / ".shapa", create=True)
    db.add_row(c, "M", f"a memory in {folder.name}")
    c.close()
    return folder


@pytest.fixture
def primary(tmp_path, wikis):
    return checkout(tmp_path / "shapa-llm", GITHUB)


def test_a_sync_run_in_a_nested_clone_registers_no_stray_wiki_and_says_where_to_run_it(logged_in, double, primary, capsys):
    clone = checkout(primary / ".worktrees" / "F42", GITHUB)
    code, out, err = run(capsys, ["sync", "--cwd", str(clone)])
    assert "f42" not in double.wikis and "F42" not in double.wikis
    assert code == 1
    assert "clone" in err and str(primary) in err and "from" in err
    assert not (syncstate.remote_dir() / "sync").exists() or all("f42" not in p.name.lower() for p in (syncstate.remote_dir() / "sync").iterdir())


def test_the_primary_still_syncs_under_its_own_key_and_a_clone_beside_it_changes_nothing(logged_in, double, primary, capsys):
    checkout(primary / ".worktrees" / "F42", GITHUB)
    code, out, err = run(capsys, ["sync", "--cwd", str(primary)])
    assert code == 0, err
    assert "shapa-llm" in double.wikis and "f42" not in double.wikis
    assert double.wikis["shapa-llm"].origin == "github.com/Roukh/shapa-llm"


def test_the_hook_in_a_clone_says_it_skipped_the_clone_and_registers_nothing(logged_in, double, primary, capsys, monkeypatch):
    from tests.test_remote import hook

    clone = checkout(primary / ".worktrees" / "F43", GITHUB)
    code, cap = hook(capsys, monkeypatch, clone)
    assert code == 0
    assert "f43" not in double.wikis
    assert "clone" in cap.out.lower() and str(primary) in cap.out


def test_an_explicit_key_does_not_turn_a_clone_into_a_wiki_either(logged_in, double, primary, capsys):
    clone = checkout(primary / ".worktrees" / "F42", GITHUB)
    code, _out, err = run(capsys, ["sync", "--cwd", str(clone), "--key", "f42"])
    assert code == 1 and "f42" not in double.wikis and "clone" in err


def test_a_clone_made_from_a_local_path_is_a_clone_even_when_it_is_not_nested(logged_in, double, primary, tmp_path, capsys):
    clone = checkout(tmp_path / "elsewhere" / "scratch-copy", str(primary))
    code, _out, err = run(capsys, ["sync", "--cwd", str(clone)])
    assert code == 1 and "scratch-copy" not in double.wikis and "clone" in err and str(primary) in err


def test_a_local_path_origin_is_never_an_origin_to_send(wikis, tmp_path):
    for url in ("/home/user/projects/shapa-llm", "../shapa-llm", "./shapa-llm", "file:///home/user/shapa-llm"):
        (wikis.repo / ".git" / "config").write_text(f'[remote "origin"]\n\turl = {url}\n', encoding="utf-8")
        assert remotesync.git_origin(wikis.wiki) == "", url
    (wikis.repo / ".git" / "config").write_text('[remote "origin"]\n\turl = git@github.com:Roukh/shapa-llm.git\n', encoding="utf-8")
    assert remotesync.git_origin(wikis.wiki) == "github.com/Roukh/shapa-llm"


def test_a_repo_nested_in_another_with_a_different_origin_is_its_own_repo(logged_in, double, primary, capsys):
    vendored = checkout(primary / "vendor" / "other-tool", "https://github.com/Someone/other-tool.git")
    code, _out, err = run(capsys, ["sync", "--cwd", str(vendored)])
    assert code == 0, err
    assert "other-tool" in double.wikis


def test_a_second_machine_clone_with_nothing_around_it_is_the_primary_there(logged_in, double, tmp_path, capsys):
    only = checkout(tmp_path / "laptop" / "shapa-llm", GITHUB)
    code, _out, err = run(capsys, ["sync", "--cwd", str(only)])
    assert code == 0, err
    assert "shapa-llm" in double.wikis


def test_status_names_a_clone_instead_of_giving_it_a_key(logged_in, primary, capsys):
    clone = checkout(primary / ".worktrees" / "F42", GITHUB)
    code, out, _ = run(capsys, ["status", "--cwd", str(clone)])
    line = next(l for l in out.splitlines() if "F42" in l)
    assert "clone of" in line and str(primary) in line and "pending" not in line and "needs --key" not in line
    data = json.loads(run(capsys, ["status", "--cwd", str(clone), "--json"])[1])
    assert any(w.get("clone_of") == str(primary) for w in data["wikis"])


def test_the_all_form_skips_a_registered_clone_and_syncs_the_primary(logged_in, double, primary, capsys):
    clone = checkout(primary / ".worktrees" / "F42", GITHUB)
    registry.register([primary / ".shapa", clone / ".shapa"], via="test")
    code, _out, err = run(capsys, ["sync", "--all", "--cwd", str(primary)])
    assert "shapa-llm" in double.wikis and "f42" not in double.wikis
    assert "clone" in err


# A clone made ANYWHERE from the same origin (a scratch folder, a temp directory) is not nested in the primary and names no local
# path, yet it is still no repo of its own: a registered checkout with the same origin that was registered first is the primary.

def test_a_clone_outside_the_primary_tree_with_the_same_origin_is_refused_not_given_a_folder_key(logged_in, double, primary, tmp_path, capsys):
    clone = checkout(tmp_path / "scratch" / "F42", GITHUB)
    registry.register([primary / ".shapa"], via="test")
    registry.register([clone / ".shapa"], via="test")
    assert remotesync.clone_of(clone / ".shapa") == primary
    code, _out, err = run(capsys, ["sync", "--cwd", str(clone)])
    assert code == 1 and "f42" not in double.wikis and "clone" in err and str(primary) in err
    assert not (syncstate.remote_dir() / "sync").exists() or all("f42" not in p.name.lower() for p in (syncstate.remote_dir() / "sync").iterdir())


def test_the_hook_in_a_clone_outside_the_primary_tree_registers_nothing(logged_in, double, primary, tmp_path, capsys, monkeypatch):
    from tests.test_remote import hook

    clone = checkout(tmp_path / "elsewhere" / "F44", GITHUB)
    registry.register([primary / ".shapa"], via="test")
    registry.register([clone / ".shapa"], via="test")
    code, cap = hook(capsys, monkeypatch, clone)
    assert code == 0
    assert "f44" not in double.wikis and not double.wikis.get("F44")
    assert "clone" in cap.out.lower() and str(primary) in cap.out


def test_the_registered_primary_still_syncs_when_a_clone_is_registered_after_it(logged_in, double, primary, tmp_path, capsys):
    clone = checkout(tmp_path / "scratch" / "F42", GITHUB)
    registry.register([primary / ".shapa"], via="test")
    registry.register([clone / ".shapa"], via="test")
    code, _out, err = run(capsys, ["sync", "--cwd", str(primary)])
    assert code == 0, err
    assert "shapa-llm" in double.wikis and "f42" not in double.wikis


def test_a_registered_checkout_whose_registered_twin_is_gone_is_its_own_primary(logged_in, double, primary, tmp_path, capsys):
    gone = checkout(tmp_path / "old" / "shapa-llm", GITHUB)
    registry.register([gone / ".shapa"], via="test")
    import shutil
    shutil.rmtree(gone)
    registry.register([primary / ".shapa"], via="test")
    code, _out, err = run(capsys, ["sync", "--cwd", str(primary)])
    assert code == 0, err
    assert "shapa-llm" in double.wikis


def test_a_primary_made_from_a_local_copy_syncs_when_it_is_given_a_key(logged_in, double, tmp_path, capsys):
    backup = checkout(tmp_path / "backup" / "proj", GITHUB)
    work = checkout(tmp_path / "work" / "proj", str(backup))
    code, _out, err = run(capsys, ["sync", "--cwd", str(work)])
    assert code == 1 and "clone" in err and "proj" not in double.wikis      # the guess is a clone, and says where to look
    code, _out, err = run(capsys, ["sync", "--cwd", str(work), "--key", "proj-main"])
    assert code == 0, err
    assert "proj-main" in double.wikis
    code, _out, err = run(capsys, ["sync", "--cwd", str(work)])               # the key is kept: no flag needed the next time
    assert code == 0, err
