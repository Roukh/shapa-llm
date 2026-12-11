"""``shapa policy show|check|set``: reading the effective policy, and the one command that changes it, which only the
operator at a terminal may run."""

import json
import os
import sys

import pytest

from shapa import hierarchy, mcp, policy, policycmd, policypacks


@pytest.fixture
def tree(wikis, monkeypatch, tmp_path):
    (wikis.repo / "svc").mkdir()
    monkeypatch.chdir(wikis.repo)
    public = tmp_path / "public-packs"
    public.mkdir()
    for name in ("core", "shell", "protect", "shapa_policy"):
        (public / f"{name}.toml").write_text(f'[pack]\nname = "{name}"\nversion = 1\n', encoding="utf-8")
    monkeypatch.setattr(policypacks, "PUBLIC_DIR", public)
    for name in policycmd.AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    return wikis


@pytest.fixture
def operator(monkeypatch):
    monkeypatch.setattr(policycmd, "terminal", lambda: True)


def run(*argv):
    return policycmd.run(list(argv))


def repo_file(w):
    return w.wiki / "shapa.toml"


def g(w, text):
    (w.global_wiki / "shapa.toml").write_text(text, encoding="utf-8")


# --- show ---------------------------------------------------------------------------------------------

def test_show_prints_every_value_with_its_layer_and_the_layers_read(tree, capsys):
    g(tree, 'preset = "strict"\n')
    repo_file(tree).write_text('[sandbox]\nnetwork = "none"\n', encoding="utf-8")
    assert run("show") == 0
    out = capsys.readouterr().out
    assert "sandbox.network = none  (repo, explicit)" in out
    assert "sandbox.required = true  (global, preset strict)" in out
    assert str(repo_file(tree)) in out and "global" in out.splitlines()[0]


def test_show_as_json_carries_values_origins_problems_and_violations(tree, capsys):
    g(tree, 'preset = "strict"\n')
    repo_file(tree).write_text('[guard]\nmode = "off"\n', encoding="utf-8")
    assert run("show", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["preset"] == "strict" and data["failed_closed"] is False
    assert data["values"]["guard.mode"] == "enforce" and data["values"]["guard.packs"] == ["core", "shell", "shapa_policy"]
    assert data["origins"]["guard.ask"]["layer"] == "global"
    assert [v["key"] for v in data["violations"]] == ["guard.mode"] and data["problems"] == []
    assert [l["name"] for l in data["layers"]] == ["global", "repo"]


# --- check --------------------------------------------------------------------------------------------

def test_check_is_quiet_and_zero_for_a_clean_policy(tree, capsys):
    assert run("check") == 0
    assert capsys.readouterr().out.strip().startswith("ok\n")


def test_check_fails_with_the_problem_for_a_file_it_cannot_trust(tree, capsys):
    repo_file(tree).write_text("[guard\n", encoding="utf-8")
    assert run("check") == 1
    out = capsys.readouterr().out
    assert "not valid TOML" in out and "failed closed" in out


def test_check_reports_a_loosening_and_fails_on_it_only_when_strict(tree, capsys):
    g(tree, 'preset = "strict"\n')
    repo_file(tree).write_text('[sandbox]\nrequired = false\n', encoding="utf-8")
    assert run("check") == 0
    assert "sandbox.required" in capsys.readouterr().out
    assert run("check", "--strict") == 1


def test_check_fails_for_a_named_pack_that_does_not_exist_under_the_strict_preset(tree, capsys):
    g(tree, 'preset = "strict"\n[guard]\npacks = ["core", "ghost"]\n')
    assert run("check") == 1
    assert "ghost" in capsys.readouterr().out


# --- set: who may ---------------------------------------------------------------------------------------

def test_set_needs_a_terminal_and_writes_nothing_without_one(tree, capsys, monkeypatch):
    monkeypatch.setattr(policycmd, "terminal", lambda: False)
    assert run("set", "sandbox.network", "none") == 2
    assert "terminal" in capsys.readouterr().err
    assert not repo_file(tree).exists()


@pytest.mark.parametrize("marker", ["CLAUDECODE", "CODEX_SANDBOX", "GEMINI_CLI", "OPENCODE"])
def test_set_is_refused_inside_an_agent_session_even_at_a_terminal(tree, operator, capsys, monkeypatch, marker):
    monkeypatch.setenv(marker, "1")
    assert run("set", "sandbox.network", "none") == 2
    assert "agent session" in capsys.readouterr().err
    assert not repo_file(tree).exists()


def test_the_mcp_server_has_no_tool_that_edits_the_policy():
    assert not any("policy" in t["name"] for t in mcp.TOOLS)


# --- set: what it writes -----------------------------------------------------------------------------------

def test_set_writes_the_repo_layer_and_keeps_what_the_file_already_held(tree, operator, capsys):
    hierarchy.save_repo(tree.wiki, {"type": "main", "global_access": 2, "read_stage": 0})
    assert run("set", "sandbox.network", "none") == 0
    assert run("set", "mcp.deny_tools", "a_*, b_*") == 0
    assert run("set", "guard.severity.core.example", "deny") == 0
    assert run("set", "devices.claude.max_writes_per_hour", "30") == 0
    p = policy.load(tree.repo)
    assert p.get("sandbox.network") == "none" and p.get("mcp.deny_tools") == ("a_*", "b_*")
    assert p.get("guard.severity.core.example") == "deny" and p.device("claude") == {"max_writes_per_hour": 30}
    assert hierarchy.load_repo(tree.wiki) == {"type": "main", "global_access": 2, "read_stage": 0}
    assert "sandbox.network = none" in capsys.readouterr().out


def test_set_in_the_global_layer_may_loosen_and_may_name_the_layers_that_may_too(tree, operator):
    assert run("set", "preset", "strict", "--layer", "global") == 0
    assert run("set", "sandbox.network", "open", "--layer", "repo") == 2  # not yet allowed
    assert run("set", "allow_loosen", "repo", "--layer", "global") == 0
    assert run("set", "sandbox.network", "open", "--layer", "repo") == 0
    assert run("set", "sandbox.network", "none", "--layer", "global") == 0
    p = policy.load(tree.repo)
    assert p.preset == "strict" and p.allow_loosen == ("repo",) and p.get("sandbox.network") == "open"


def test_set_refuses_a_value_the_layer_would_not_be_allowed_to_loosen(tree, operator, capsys):
    g(tree, 'preset = "strict"\n')
    repo_file(tree).write_text('type = "main"\n', encoding="utf-8")
    before = repo_file(tree).read_bytes()
    assert run("set", "sandbox.required", "false") == 2
    assert "loosen" in capsys.readouterr().err
    assert repo_file(tree).read_bytes() == before


def test_set_refuses_allow_loosen_outside_the_global_file(tree, operator, capsys):
    assert run("set", "allow_loosen", "repo") == 2
    assert "global" in capsys.readouterr().err
    assert not repo_file(tree).exists()


@pytest.mark.parametrize("key,value", [("sandbox.network", "fasle"), ("sandbox.nope", "x"), ("nope.key", "x"),
                                       ("guard.severity.Bad Id", "deny"), ("devices.a b.enabled", "true"),
                                       ("sandbox.required", "yes"), ("devices.claude.max_writes_per_hour", "0"),
                                       ("sandbox.allow_write", "../x"), ("preset", "paranoid")])
def test_set_refuses_a_key_or_value_that_does_not_fit_and_writes_nothing(tree, operator, capsys, key, value):
    assert run("set", key, value) == 2
    assert capsys.readouterr().err
    assert not repo_file(tree).exists()


def test_set_never_writes_over_a_file_it_cannot_read(tree, operator):
    repo_file(tree).write_text("[guard\n", encoding="utf-8")
    assert run("set", "sandbox.network", "none") == 2
    assert repo_file(tree).read_text(encoding="utf-8") == "[guard\n"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_set_never_writes_through_a_symlink(tree, operator, tmp_path):
    target = tmp_path / "elsewhere.toml"
    target.write_text("", encoding="utf-8")
    os.symlink(target, repo_file(tree))
    assert run("set", "sandbox.network", "none") == 2
    assert target.read_text(encoding="utf-8") == ""


def test_set_in_a_service_folder_makes_its_file_and_stays_inside_the_repo(tree, operator, capsys):
    assert run("set", "sandbox.network", "none", "--layer", "service", "--dir", "svc") == 0
    assert (tree.repo / "svc" / ".shapa.toml").read_text(encoding="utf-8").count("none") == 1
    assert policy.load(tree.repo / "svc").get("sandbox.network") == "none"
    assert policy.load(tree.repo).get("sandbox.network") == "filtered"
    capsys.readouterr()
    for where in (".", "..", str(tree.repo), str(tree.tmp), "nope"):
        assert run("set", "sandbox.network", "none", "--layer", "service", "--dir", where) == 2, where
    assert not (tree.repo / ".shapa.toml").exists()


def test_set_unset_removes_the_key_and_the_layer_goes_back_to_what_is_above_it(tree, operator):
    assert run("set", "sandbox.network", "none") == 0
    assert run("set", "sandbox.network", "--unset") == 0
    assert policy.load(tree.repo).get("sandbox.network") == "filtered"
    assert "network" not in repo_file(tree).read_text(encoding="utf-8")
