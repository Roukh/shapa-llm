"""The F39 fix round (audit and review of PR 41): each hole is a test that failed before its fix.

1. a write root that is a symlink to a credential folder; 2. a planted wiki marker below the repo root;
3. the doctor against the settings Claude Code really uses; 4. strict and the sandbox escapes of an existing file;
5. `compile --out` through a symlinked folder; 6. write denies a shell cannot step around; 7. `shapa env run`
under the .env read deny; 8. packs: one format, one place for the protected paths."""

import json
import os
import sys
import threading

import pytest

from shapa import config, policy, policycmd, policycompile, policydoctor, policypacks, status

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="symlinks, modes")


@pytest.fixture
def tree(wikis, monkeypatch, tmp_path):
    (wikis.repo / "svc" / "api").mkdir(parents=True)
    monkeypatch.chdir(wikis.repo)
    for name in policycmd.AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".shapa").mkdir()
    (home / ".claude").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    wikis.home = home
    return wikis


def g(w, text):
    (w.global_wiki / "shapa.toml").write_text(text, encoding="utf-8")


def r(w, text):
    (w.wiki / "shapa.toml").write_text(text, encoding="utf-8")


def compiled(w, base=None, **kw):
    return policycompile.claude(policy.load(w.repo), base, **kw)


# --- 1. a write root that is a symlink to a credential folder (audit B1) ---------------------------------------

@pytest.mark.parametrize("target", [".ssh", ".shapa", ".claude"])
def test_a_relative_write_root_that_is_a_symlink_into_the_home_folder_fails_closed_and_is_not_compiled(tree, target):
    (tree.repo / "cache").symlink_to(tree.home / target)
    r(tree, '[sandbox]\nallow_write = ["cache"]\n')
    p = policy.load(tree.repo)
    assert p.failed_closed and any("symbolic link" in x and "cache" in x for x in p.problems)
    settings, _ = policycompile.claude(p)
    assert "cache" not in json.dumps(settings.get("sandbox", {}).get("filesystem", {}).get("allowWrite", []))


def test_a_service_layer_cannot_do_it_either(tree):
    (tree.repo / "svc" / "tok").symlink_to(tree.home / ".shapa")
    (tree.repo / "svc" / ".shapa.toml").write_text('[sandbox]\nallow_write = ["tok"]\n', encoding="utf-8")
    p = policy.load(tree.repo / "svc")
    assert p.failed_closed and any("symbolic link" in x for x in p.problems)


def test_a_symlink_in_the_middle_of_a_root_is_found_too(tree):
    (tree.repo / "work").mkdir()
    (tree.repo / "work" / "inner").symlink_to(tree.home / ".ssh")
    r(tree, '[sandbox]\nallow_write = ["work/inner/keys"]\n')
    assert any("symbolic link" in x for x in policy.load(tree.repo).problems)


def test_an_ordinary_folder_root_is_still_a_narrowing_and_is_emitted_as_the_resolved_folder(tree):
    (tree.repo / "build").mkdir()
    r(tree, '[sandbox]\nallow_write = ["build"]\n')
    p = policy.load(tree.repo)
    assert not p.problems
    settings, _ = policycompile.claude(p)
    assert settings["sandbox"]["filesystem"]["allowWrite"] == [str((tree.repo / "build").resolve())]


def test_a_relative_allow_already_in_the_settings_is_resolved_before_it_is_judged(tree):
    (tree.repo / "cache").symlink_to(tree.home / ".ssh")
    base = {"sandbox": {"filesystem": {"allowWrite": ["cache", "~/ok"]}}}
    settings, notes = compiled(tree, base)
    assert settings["sandbox"]["filesystem"]["allowWrite"] == ["~/ok"]
    assert any("cache" in n and "credential" in n for n in notes)


# --- 2. a planted wiki marker below the repo root (audit B2) ---------------------------------------------------

STRICT_REPO = 'preset = "strict"\n[sandbox]\nnetwork = "none"\nrequired = true\n[mcp]\nunlisted = "deny"\n'


def plant(w, where="svc"):
    d = w.repo / where / ".shapa"
    d.mkdir(parents=True)
    (d / "AGENTS.md").write_text("x\n", encoding="utf-8")


def test_a_wiki_marker_planted_below_the_repo_root_does_not_drop_the_repo_layer(tree):
    r(tree, STRICT_REPO)
    plant(tree)
    p = policy.load(tree.repo / "svc" / "api")
    assert [l.name for l in p.layers] == ["repo"] and str(tree.wiki / "shapa.toml") == p.layers[0].path
    assert p.get("sandbox.network") == "none" and p.get("sandbox.required") is True
    assert p.get("mcp.unlisted") == "deny"
    assert p.failed_closed and any("inside the repo" in x for x in p.problems)


def test_policy_check_and_the_doctor_report_the_planted_marker(tree, capsys):
    r(tree, STRICT_REPO)
    plant(tree)
    assert policycmd.run(["check"], cwd=tree.repo / "svc" / "api") == 1
    assert "inside the repo" in capsys.readouterr().out
    findings = policydoctor.report(tree.repo / "svc" / "api")["findings"]
    assert any("failed closed" in f and "inside the repo" in f for f in findings)


def test_a_marker_at_the_repo_root_itself_is_the_wiki_and_is_no_problem(tree):
    r(tree, STRICT_REPO)
    p = policy.load(tree.repo / "svc" / "api")
    assert not p.problems and p.get("sandbox.network") == "none"


def test_a_wiki_folder_that_is_a_symlink_is_a_problem_not_a_silently_dropped_layer(tree):
    r(tree, STRICT_REPO)
    saved = tree.wiki.with_name("real-wiki")
    tree.wiki.rename(saved)
    tree.wiki.symlink_to(tree.global_wiki)
    p = policy.load(tree.repo)
    assert p.failed_closed and any("symbolic link" in x for x in p.problems)


def test_the_wiki_markers_are_protected_names(tree):
    names = policypacks.load(["protect"], strict=True).tables["harness_settings"]["files"]
    assert ".shapa/AGENTS.md" in names and "shapa/AGENTS.md" in names
    deny = compiled(tree)[0]["permissions"]["deny"]
    assert "Edit(**/.shapa/AGENTS.md)" in deny and "Edit(**/shapa/AGENTS.md)" in deny
