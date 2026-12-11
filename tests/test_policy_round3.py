"""The last F39 fix round (re-check of the first two): the repo root comes from the registry and never from a nested
marker, `policy set` is also denied by a guard rule (data), Codex, Gemini and OpenCode get what they support natively,
`.git/hooks` and `.git/config` are write-denied, and the doctor re-checks every write allow on each run."""

import json
import sys
from pathlib import Path

import pytest

from shapa import policy, policycmd, policycompile, policydoctor, policypacks, registry
from tests.test_doctor_policy import about, box, compile_into, findings  # noqa: F401  (fixtures and helpers)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="symlinks, modes")

STRICT_REPO = 'preset = "strict"\n[sandbox]\nnetwork = "none"\nrequired = true\n[mcp]\nunlisted = "deny"\n'


@pytest.fixture
def tree(wikis, monkeypatch, tmp_path):
    (wikis.repo / "svc" / "api").mkdir(parents=True)
    monkeypatch.chdir(wikis.repo)
    for name in policycmd.AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("SHAPA_REGISTRY", str(tmp_path / "registry.json"))
    wikis.home = home
    return wikis


@pytest.fixture
def registered(tree):
    """The repo wiki is in the registry, the way `shapa init` leaves it."""
    registry.register([tree.wiki], via="init")
    return tree


def g(w, text):
    (w.global_wiki / "shapa.toml").write_text(text, encoding="utf-8")


def r(w, text):
    (w.wiki / "shapa.toml").write_text(text, encoding="utf-8")


def plant_marker(w, where="svc"):
    d = w.repo / where / ".shapa"
    d.mkdir(parents=True)
    (d / "AGENTS.md").write_text("x\n", encoding="utf-8")


def plant_git(w, where="svc", as_file=False):
    d = w.repo / where
    d.mkdir(parents=True, exist_ok=True)
    if as_file:
        (d / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
    else:
        (d / ".git").mkdir()


def compiled(w, **kw):
    return policycompile.claude(policy.load(w.repo), None, **kw)


# --- 1. the repo root is the registered checkout ------------------------------------------------------------------

@pytest.mark.parametrize("as_file", [False, True])
def test_the_auditors_exact_plant_cannot_take_the_repo_layer(registered, as_file):
    r(registered, STRICT_REPO)
    plant_marker(registered)
    plant_git(registered, as_file=as_file)
    p = policy.load(registered.repo / "svc" / "api")
    assert [l.name for l in p.layers] == ["repo"]
    assert p.get("sandbox.network") == "none" and p.get("sandbox.required") is True and p.get("mcp.unlisted") == "deny"
    assert p.failed_closed and any("nested" in x for x in p.problems)


def test_policy_check_exits_1_and_the_doctor_reports_the_plant(registered, capsys):
    r(registered, STRICT_REPO)
    plant_marker(registered)
    plant_git(registered)
    assert policycmd.run(["check"], cwd=registered.repo / "svc" / "api") == 1
    assert "nested" in capsys.readouterr().out
    assert any("nested" in f for f in policydoctor.report(registered.repo / "svc" / "api")["findings"])


def test_a_nested_git_alone_is_reported_too(registered):
    r(registered, STRICT_REPO)
    plant_git(registered)
    p = policy.load(registered.repo / "svc" / "api")
    assert p.get("sandbox.network") == "none" and any("nested" in x for x in p.problems)


def test_a_planted_wiki_that_got_registered_does_not_win_over_the_outer_root(registered):
    r(registered, STRICT_REPO)
    plant_marker(registered)
    registry.register([registered.repo / "svc" / ".shapa"], via="bootstrap")
    p = policy.load(registered.repo / "svc" / "api")
    assert p.get("sandbox.network") == "none" and [l.name for l in p.layers] == ["repo"]


def test_without_a_registry_entry_the_outermost_marker_is_the_root_never_the_nearest(tree):
    r(tree, STRICT_REPO)
    plant_marker(tree)
    plant_git(tree)
    p = policy.load(tree.repo / "svc" / "api")
    assert p.get("sandbox.network") == "none" and [l.name for l in p.layers] == ["repo"]


def test_a_repo_that_is_not_nested_anywhere_is_quiet(registered):
    r(registered, STRICT_REPO)
    p = policy.load(registered.repo / "svc" / "api")
    assert not p.problems and p.get("sandbox.network") == "none"


# --- 2. policy set is the operator's, outside the agent: a guard rule in the CLI pack format (data) ------------------

def test_a_public_pack_denies_policy_set_and_compile_out_from_an_agent_tool_call_in_any_spelling():
    pack = policypacks.load(["shapa_policy"], strict=True)
    assert [rule.id for rule in pack.rules] == ["shapa_policy.operator-only"]
    rule = pack.rules[0]
    assert rule.decision == "deny" and rule.kinds == ("shell",) and rule.fact == "cli.refused"
    tables = {k: v for k, v in pack.tables.items() if k.startswith("cli_")}
    spellings = set()
    for table in tables.values():
        spellings |= set(table["names"])
    assert {"shapa", "shapa.cli", "shapa.policycmd", "policycmd"} <= spellings
    verbs = [tuple(e["words"]) for t in tables.values() for e in t["deny"]]
    assert ("policy", "set") in verbs and ("policy", "compile") in verbs and ("set",) in verbs


F38_CLI_KEYS = {"names", "names_regex", "resolve", "real_path_contains", "strict", "exact_command", "lock_command",
                "value_options", "bool_values", "env_allow", "deny_args", "deny_options", "path_only_options",
                "operator_verbs", "allow", "unlisted_why", "deny", "forms", "help_flags", "subcommand_re", "only_why",
                "paths", "read_options", "write_options", "read_scope", "nested", "upload_walk", "deny_words", "why"}
F38_DENY_KEYS = {"words", "why", "has_option", "next_in", "next_not_in"}


def test_the_cli_tables_use_only_keys_the_guard_engines_table_reader_accepts():
    pack = policypacks.load(["shapa_policy"], strict=True)
    for name, table in pack.tables.items():
        if name.startswith("cli_"):
            assert set(table) <= F38_CLI_KEYS, name
            assert all(set(e) <= F38_DENY_KEYS for e in table["deny"]), name


def test_the_default_packs_load_it():
    assert "shapa_policy" in policy.PRESETS["standard"]["guard.packs"]
    assert "shapa_policy" in policy.PRESETS["strict"]["guard.packs"]


def test_agents_md_says_the_operator_runs_policy_set_outside_the_agent():
    text = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    assert "run by the operator outside the agent" in text and "second layer" in text


# --- 3. codex, gemini and opencode: what each can do natively, and what remains ----------------------------------------

def test_gemini_excludes_the_policy_commands_natively_and_keeps_the_operators_entries(tree):
    base = {"tools": {"exclude": ["run_shell_command(rm -rf)"]}}
    s, notes = policycompile.gemini(policy.load(tree.repo), base)
    ex = s["tools"]["exclude"]
    assert ex[0] == "run_shell_command(rm -rf)"
    assert {"run_shell_command(shapa policy set)", "run_shell_command(python3 -m shapa policy set)",
            "run_shell_command(python -m shapa policy set)"} <= set(ex)
    assert any("remains" in n and "write_file" in n for n in notes)


def test_gemini_excludes_nothing_when_the_policy_is_off(tree):
    g(tree, 'preset = "off"\n')
    s, _ = policycompile.gemini(policy.load(tree.repo))
    assert "exclude" not in s.get("tools", {})


def test_codex_says_what_it_does_by_itself_and_what_remains(tree):
    _, notes = policycompile.codex(policy.load(tree.repo))
    text = " ".join(notes)
    assert "remains" in text and ".codex" in text and "core.protected-path" in text


def test_opencode_prints_the_permission_entries_it_supports_and_protects_the_plugin_file(tree, capsys):
    fragment, notes = policycompile.opencode_permissions(policy.load(tree.repo))
    perm = json.loads(fragment)["permission"]
    assert perm["edit"]["**/shapa.toml"] == "deny" and perm["edit"]["**/.opencode/plugin/shapa-guard.js"] == "deny"
    assert perm["bash"]["shapa policy set*"] == "deny" and perm["bash"]["python* -m shapa policy set*"] == "deny"
    assert any("remains" in n for n in notes)
    assert policycmd.run(["compile", "opencode", "--permissions"], cwd=tree.repo) == 0
    assert '"permission"' in capsys.readouterr().out
    text, _ = policycompile.opencode(policy.load(tree.repo))
    assert '".opencode/plugin/shapa-guard.js"' in text


def test_the_plugin_files_and_the_registry_are_write_denied_for_a_shell_too(tree):
    deny = compiled(tree)[0]["sandbox"]["filesystem"]["denyWrite"]
    assert "**/.opencode/plugin/shapa-guard.js" in deny and "~/.config/opencode/plugin/shapa-guard.js" in deny
    assert any(d.endswith("wikis.json") for d in deny)


# --- 4. .git/hooks and .git/config, not all of .git -----------------------------------------------------------------

def test_git_hooks_and_config_are_write_denied_but_not_the_rest_of_dot_git(tree):
    s, _ = compiled(tree)
    deny = s["sandbox"]["filesystem"]["denyWrite"]
    assert {"**/.git/hooks", "**/.git/hooks/**", "**/.git/config"} <= set(deny)
    assert "**/.git" not in deny and "**/.git/**" not in deny and "**/.git/index" not in deny
    assert {"Edit(**/.git/hooks/**)", "Edit(**/.git/config)"} <= set(s["permissions"]["deny"])


# --- 5. the doctor re-checks every compiled write allow on each run ---------------------------------------------------

def test_an_allow_that_became_a_link_after_the_compile_is_found_by_the_doctor(box):
    (box.repo / "cache").mkdir()
    (box.wiki / "shapa.toml").write_text('[sandbox]\nallow_write = ["cache"]\n', encoding="utf-8")
    compile_into(box)
    assert findings(box) == []
    (box.repo / "cache").rmdir()
    (box.home / ".shapa").mkdir(exist_ok=True)
    (box.repo / "cache").symlink_to(box.home / ".shapa")
    found = [f for f in findings(box) if "allowWrite" in f]
    assert found and "symbolic link" in found[0] and str(box.repo / "cache") in found[0]


def test_an_allow_that_reaches_a_credential_folder_is_a_finding_whoever_wrote_it(box):
    s = compile_into(box)
    (box.home / ".ssh").mkdir(exist_ok=True)
    s["sandbox"].setdefault("filesystem", {}).setdefault("allowWrite", []).extend([str(box.home / ".ssh"), "~/.shapa"])
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    found = [f for f in findings(box) if "allowWrite" in f]
    assert len(found) == 2 and all("credential" in f or "device token" in f for f in found)


def test_an_ordinary_allow_is_quiet(box):
    s = compile_into(box)
    (box.home / "work").mkdir()
    s["sandbox"].setdefault("filesystem", {}).setdefault("allowWrite", []).extend([str(box.home / "work"), "~/work"])
    box.claude.write_text(json.dumps(s), encoding="utf-8")
    assert not [f for f in findings(box) if "allowWrite" in f]
