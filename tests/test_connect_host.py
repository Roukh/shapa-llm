"""``shapa connect``: the host extras (output style, the upgrade skill, the global git ignore, the gitconfig move, the
shared skills link, the git hooks of the repository connect runs in)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from shapa import connect, remote, upgrade
from tests.connectkit import box  # noqa: F401  (fixture)


def opts(*names, **kw) -> connect.Opts:
    return connect.Opts(harnesses=list(names) or ["claude-code"], prompt_mode="skip", no_mcp=True, no_install=True, **kw)


@pytest.fixture
def on(box, monkeypatch):  # noqa: F811
    box.shapa_bin()
    monkeypatch.setattr(remote, "hosted_mcp_url", lambda: None)
    return box


def go(*names, **kw):
    return connect.run(opts(*names, **kw))


def wiki(box, **files):
    w = box.shapa / "memory"
    w.mkdir(parents=True, exist_ok=True)
    (w / "AGENTS.md").write_text("# marker\n")
    for name, text in files.items():
        (w / name).write_text(text)
    return w


def read(path):
    return json.loads(path.read_text())


# --- output style -----------------------------------------------------------------------------------------------

def test_the_response_style_becomes_a_claude_output_style_and_is_selected(on):
    wiki(on, **{"response-style.md": "Answer in short plain sentences.\n"})
    go()
    style = (on.claude / "output-styles" / "shapa.md").read_text()
    assert style.startswith("---\nname: shapa\n") and "keep-coding-instructions: true" in style and "short plain sentences" in style
    assert on.settings()["outputStyle"] == "shapa"
    first = on.snapshot()
    go()
    assert on.snapshot() == first and go(check=True)[1] == 0


def test_an_output_style_the_operator_chose_is_kept_and_so_is_a_file_that_is_not_ours(on):
    wiki(on, **{"response-style.md": "Be brief.\n"})
    on.claude.mkdir()
    (on.claude / "settings.json").write_text(json.dumps({"outputStyle": "Explanatory"}))
    reports, _ = go()
    assert on.settings()["outputStyle"] == "Explanatory" and any("Explanatory" in n for n in reports[0].notes + [n for r in reports for n in r.notes])
    (on.claude / "output-styles").mkdir(exist_ok=True)
    (on.claude / "output-styles" / "shapa.md").write_text("mine\n")
    go()
    assert (on.claude / "output-styles" / "shapa.md").read_text() == "mine\n"


def test_without_a_style_note_no_style_file_and_no_setting_are_written(on):
    go()
    assert not (on.claude / "output-styles").exists() and "outputStyle" not in on.settings()


def test_deleting_the_style_note_takes_the_style_file_and_the_setting_out_again(on):
    w = wiki(on, **{"response-style.md": "Be brief.\n"})
    go()
    (w / "response-style.md").unlink()
    go()
    assert not (on.claude / "output-styles" / "shapa.md").exists() and "outputStyle" not in on.settings()


# --- the upgrade skill ------------------------------------------------------------------------------------------

def test_the_upgrade_skill_is_written_for_claude_and_opencode_and_into_a_shared_folder_the_operator_owns(on):
    on.stub("opencode")
    (on.home / ".agents" / "skills").mkdir(parents=True)
    go("claude-code", "opencode")
    text = upgrade.SKILL_ASSET.read_text()
    assert (on.claude / "skills" / "shapa-upgrade" / "SKILL.md").read_text() == text
    assert (on.xdg / "opencode" / "skills" / "shapa-upgrade" / "SKILL.md").read_text() == text
    assert (on.home / ".agents" / "skills" / "shapa-upgrade" / "SKILL.md").read_text() == text
    assert connect.run(opts("claude-code", "opencode", check=True))[1] == 0


# --- the global git ignore --------------------------------------------------------------------------------------

def test_dot_claude_is_added_to_the_default_global_ignore_as_a_block_and_removed_on_uninstall(on):
    go()
    ignore = on.xdg / "git" / "ignore"
    assert ".claude/" in ignore.read_text() and "BEGIN shapa-connect" in ignore.read_text()
    assert connect.run(opts(uninstall=True))[1] == 0 and not ignore.exists()


def test_a_configured_excludes_file_is_used_and_an_existing_ignore_line_is_enough(on):
    (on.home / ".gitconfig").write_text("[core]\n\texcludesfile = ~/my-ignore\n")
    (on.home / "my-ignore").write_text("*.swp\n.claude/\n")
    before = (on.home / "my-ignore").read_text()
    go()
    assert (on.home / "my-ignore").read_text() == before and not (on.xdg / "git" / "ignore").exists()
    (on.home / "my-ignore").write_text("*.swp\n")
    go()
    assert (on.home / "my-ignore").read_text().startswith("*.swp\n") and "BEGIN shapa-connect" in (on.home / "my-ignore").read_text()


# --- the gitconfig move -----------------------------------------------------------------------------------------

def test_the_gitconfig_is_moved_only_when_asked_and_comes_back_byte_for_byte(on, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    (on.home / ".gitconfig").write_bytes(b"[user]\n\tname = A   B\n")
    before = on.snapshot()
    go()
    assert (on.home / ".gitconfig").exists()  # not by default
    go(relocate_gitconfig=True)
    assert not (on.home / ".gitconfig").exists() and (on.xdg / "git" / "config").read_bytes() == b"[user]\n\tname = A   B\n"
    connect.run(opts(uninstall=True))
    assert on.snapshot() == before


def test_the_gitconfig_stays_when_git_config_global_is_set_or_both_files_exist(on):
    (on.home / ".gitconfig").write_text("[user]\n\tname = a\n")
    reports, _ = go(relocate_gitconfig=True)  # the box sets GIT_CONFIG_GLOBAL
    assert (on.home / ".gitconfig").exists() and any("GIT_CONFIG_GLOBAL" in n for r in reports for n in r.notes)


# --- the shared skills link -------------------------------------------------------------------------------------

def library(box):
    for cat, name in (("dev", "alpha"), ("ops", "beta")):
        d = box.shapa / "skills" / cat / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: does {name}\n---\nbody\n")


def test_the_shared_skills_folder_becomes_a_link_to_a_farm_of_links_and_goes_on_uninstall(on):
    library(on)
    before = on.snapshot()
    go()
    shared = on.home / ".agents" / "skills"
    assert shared.is_symlink() and os.readlink(shared) == str(on.shapa / "skills-link")
    assert sorted(p.name for p in shared.iterdir()) == ["alpha", "beta"]
    assert (shared / "alpha" / "SKILL.md").read_text().startswith("---\nname: alpha")
    assert go(check=True)[1] == 0
    connect.run(opts(uninstall=True))
    assert not shared.exists() and not (on.home / ".agents").exists() and not (on.shapa / "skills-link").exists()
    assert on.snapshot() == before


def test_a_new_skill_is_linked_on_the_next_run_and_a_removed_one_is_unlinked(on):
    library(on)
    go()
    d = on.shapa / "skills" / "dev" / "gamma"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: gamma\ndescription: g\n---\nx\n")
    assert go(check=True)[1] == 1
    go()
    assert (on.home / ".agents" / "skills" / "gamma").is_symlink()
    (d / "SKILL.md").unlink()
    d.rmdir()
    go()
    assert not (on.home / ".agents" / "skills" / "gamma").exists()


def test_a_shared_folder_of_the_operators_and_a_foreign_link_are_never_replaced(on):
    library(on)
    (on.home / ".agents" / "skills").mkdir(parents=True)
    reports, _ = go()
    assert not (on.home / ".agents" / "skills").is_symlink() and any("is yours" in n for r in reports for n in r.notes)
    other = on.root / "elsewhere"
    other.mkdir()
    shutil.rmtree(on.home / ".agents" / "skills")
    (on.home / ".agents" / "skills").symlink_to(other)
    reports, _ = go()
    assert os.readlink(on.home / ".agents" / "skills") == str(other) and any("links elsewhere" in n for r in reports for n in r.notes)


def test_a_dry_run_and_check_make_no_link(on):
    library(on)
    go(dry_run=True)
    go(check=True)
    assert not (on.home / ".agents").exists() and not (on.shapa / "skills-link").exists()


# --- git hooks --------------------------------------------------------------------------------------------------

def repo(box, wiki_dir=".shapa"):
    r = box.root / "proj"
    subprocess.run(["git", "init", "-q", str(r)], check=True, env=box.env())
    if wiki_dir:
        (r / wiki_dir).mkdir()
        (r / wiki_dir / "AGENTS.md").write_text("# marker\n")
    return r


def test_the_git_hooks_are_written_in_the_repo_connect_runs_in_and_removed_on_uninstall(on):
    r = repo(on)
    go(repo=r)
    for name in ("pre-commit", "post-commit"):
        hook = r / ".git" / "hooks" / name
        assert hook.is_file() and "shapa ledger hook" in hook.read_text() and os.access(hook, os.X_OK)
    assert go(repo=r, check=True)[1] == 0
    connect.run(opts(uninstall=True, repo=r))
    assert not (r / ".git" / "hooks" / "pre-commit").exists()


def test_a_repo_without_a_wiki_and_a_hook_of_someone_elses_are_left_alone(on):
    r = repo(on, wiki_dir=None)
    go(repo=r)
    assert not (r / ".git" / "hooks" / "pre-commit").exists()
    r2 = on.root / "proj2"
    subprocess.run(["git", "init", "-q", str(r2)], check=True, env=on.env())
    (r2 / ".shapa").mkdir()
    (r2 / ".shapa" / "AGENTS.md").write_text("# marker\n")
    (r2 / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\necho mine\n")
    go(repo=r2)
    assert (r2 / ".git" / "hooks" / "pre-commit").read_text() == "#!/bin/sh\necho mine\n"


def test_a_check_and_a_dry_run_write_no_hook(on):
    r = repo(on)
    go(repo=r, check=True)
    go(repo=r, dry_run=True)
    assert not (r / ".git" / "hooks" / "pre-commit").exists()


def test_no_host_skips_every_extra(on):
    wiki(on, **{"response-style.md": "Be brief.\n"})
    library(on)
    r = repo(on)
    go(repo=r, no_host=True)
    assert not (on.claude / "output-styles").exists() and not (on.home / ".agents").exists() and not (r / ".git" / "hooks" / "pre-commit").exists()
    assert not (on.xdg / "git").exists()
