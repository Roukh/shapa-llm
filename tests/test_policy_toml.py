"""The policy in shapa.toml: sections, presets, the three layers (global, repo, service folder), the rule that a
lower layer only tightens, and what happens to a file that cannot be trusted (it fails closed)."""

import os
import sys

import pytest

from shapa import hierarchy, policy

STRICT_KEYS = {
    "guard.mode": "enforce",
    "guard.ask": "deny",
    "sandbox.enabled": True,
    "sandbox.required": True,
    "hooks.pretool": True,
    "hooks.fail": "closed",
    "mcp.unlisted": "deny",
}


@pytest.fixture
def tree(wikis, monkeypatch):
    """The global wiki, a repo wiki, and a service folder ``svc/api`` inside the repo; cwd at the repo root."""
    (wikis.repo / "svc" / "api").mkdir(parents=True)
    monkeypatch.chdir(wikis.repo)
    return wikis


def put(path, text):
    path.write_text(text, encoding="utf-8")


def g(w, text):
    put(w.global_wiki / "shapa.toml", text)


def r(w, text):
    put(w.wiki / "shapa.toml", text)


def s(w, text, folder="svc"):
    put(w.repo / folder / ".shapa.toml", text)


# --- defaults and presets -------------------------------------------------------------------------

def test_no_files_gives_the_standard_preset_and_says_the_values_are_defaults(tree):
    p = policy.load(tree.repo)
    assert p.preset == "standard" and not p.problems and not p.violations
    assert p.get("guard.mode") == "enforce" and p.get("guard.ask") == "ask"
    assert p.get("sandbox.required") is False and p.get("hooks.fail") == "closed"
    assert p.origin("guard.mode").layer == "default"


def test_the_strict_preset_requires_the_sandbox_and_fails_closed(tree):
    g(tree, 'preset = "strict"\n')
    p = policy.load(tree.repo)
    assert p.preset == "strict"
    for key, want in STRICT_KEYS.items():
        assert p.get(key) == want, key
    assert p.origin("sandbox.required").layer == "global"
    assert p.origin("sandbox.required").via == "preset strict"


def test_the_off_preset_switches_enforcement_off_and_nothing_else_is_implied(tree):
    g(tree, 'preset = "off"\n')
    p = policy.load(tree.repo)
    assert p.get("guard.mode") == "off" and p.get("hooks.pretool") is False
    assert p.get("sandbox.enabled") is False and p.get("mcp.unlisted") == "allow"
    assert p.get("guard.packs") == ()


def test_every_preset_is_at_least_as_strict_as_the_one_below_it():
    for key, spec in policy.SPECS.items():
        off, standard, strict = (policy.PRESETS[n][key] for n in ("off", "standard", "strict"))
        assert spec.tighter_or_equal(off, standard), key
        assert spec.tighter_or_equal(standard, strict), key


def test_an_explicit_value_beats_the_preset_of_the_same_file(tree):
    g(tree, 'preset = "strict"\n[sandbox]\nnetwork = "none"\n[mcp]\nunlisted = "ask"\n')
    p = policy.load(tree.repo)
    assert p.get("sandbox.network") == "none" and p.get("mcp.unlisted") == "ask"
    assert p.origin("sandbox.network").via == "explicit"


def test_an_unknown_preset_is_refused(tree):
    g(tree, 'preset = "paranoid"\n')
    p = policy.load(tree.repo)
    assert any("preset" in x for x in p.problems) and p.get("guard.mode") == "enforce"


# --- layers -----------------------------------------------------------------------------------------

def test_a_repo_layer_can_tighten_and_the_origin_names_the_file(tree):
    r(tree, '[sandbox]\nnetwork = "none"\nrequired = true\n[guard]\nask = "deny"\n')
    p = policy.load(tree.repo)
    assert p.get("sandbox.network") == "none" and p.get("sandbox.required") is True
    assert p.origin("sandbox.network").layer == "repo"
    assert p.origin("sandbox.network").path == str(tree.wiki / "shapa.toml")
    assert p.origin("guard.mode").layer == "default"


def test_a_repo_layer_cannot_loosen_a_stricter_global_layer(tree):
    g(tree, 'preset = "strict"\n')
    r(tree, '[guard]\nmode = "off"\n[sandbox]\nrequired = false\nnetwork = "open"\n[hooks]\nfail = "open"\n')
    p = policy.load(tree.repo)
    assert not p.problems
    assert p.get("guard.mode") == "enforce" and p.get("sandbox.required") is True
    assert p.get("sandbox.network") == "filtered" and p.get("hooks.fail") == "closed"
    wanted = {v.key for v in p.violations}
    assert {"guard.mode", "sandbox.required", "sandbox.network", "hooks.fail"} <= wanted
    one = next(v for v in p.violations if v.key == "guard.mode")
    assert (one.layer, one.wanted, one.kept) == ("repo", "off", "enforce")


def test_a_looser_preset_in_a_lower_layer_is_one_violation_and_changes_nothing(tree):
    g(tree, 'preset = "strict"\n')
    r(tree, 'preset = "off"\n')
    p = policy.load(tree.repo)
    assert p.preset == "strict" and p.get("guard.mode") == "enforce"
    assert [v.key for v in p.violations] == ["preset"]


def test_a_lower_layer_may_only_loosen_when_the_global_file_allows_that_layer(tree):
    g(tree, 'preset = "strict"\nallow_loosen = ["repo"]\n')
    r(tree, '[sandbox]\nrequired = false\nenabled = false\n[hooks]\nfail = "open"\n')
    s(tree, '[sandbox]\nrequired = true\nenabled = true\n[guard]\nmode = "off"\n')
    p = policy.load(tree.repo / "svc")
    # the repo loosened (allowed); the service folder is not allowed to, so only its tightening counts
    assert p.get("sandbox.required") is True and p.get("sandbox.enabled") is True
    assert p.get("hooks.fail") == "open" and p.get("guard.mode") == "enforce"
    assert [(v.layer, v.key) for v in p.violations] == [("service", "guard.mode")]
    assert not p.problems


def test_allow_loosen_in_a_repo_or_service_file_is_ignored_and_reported(tree):
    g(tree, 'preset = "strict"\n')
    r(tree, 'allow_loosen = ["repo", "service"]\n[guard]\nmode = "off"\n')
    p = policy.load(tree.repo)
    assert p.get("guard.mode") == "enforce"
    assert any(v.key == "allow_loosen" and v.layer == "repo" for v in p.violations)


def test_allow_loosen_names_only_repo_or_service(tree):
    g(tree, 'allow_loosen = ["everyone"]\n')
    assert any("allow_loosen" in x for x in policy.load(tree.repo).problems)


def test_a_service_folder_narrows_the_repo_policy_and_nested_folders_stack(tree):
    (tree.repo / "svc" / "api" / "deep").mkdir()
    g(tree, 'preset = "standard"\n')
    r(tree,'[sandbox]\ndeny_read = [".env"]\n')
    s(tree, '[sandbox]\ndeny_read = ["secrets/**"]\nnetwork = "none"\n')
    s(tree, '[mcp]\nunlisted = "deny"\n', folder="svc/api")
    p = policy.load(tree.repo / "svc" / "api" / "deep")
    assert p.get("sandbox.network") == "none" and p.get("mcp.unlisted") == "deny"
    assert {".env", "secrets/**"} <= set(p.get("sandbox.deny_read"))
    assert [l.name for l in p.layers] == ["global", "repo", "service", "service"]
    assert p.origin("mcp.unlisted").layer == "service"
    assert p.origin("mcp.unlisted").path == str(tree.repo / "svc" / "api" / ".shapa.toml")


def test_a_service_folder_does_not_apply_outside_it(tree):
    s(tree, '[sandbox]\nnetwork = "none"\n')
    assert policy.load(tree.repo).get("sandbox.network") == "filtered"
    assert policy.load(tree.repo / "svc").get("sandbox.network") == "none"


def test_a_service_folder_cannot_loosen_what_the_repo_set(tree):
    r(tree, '[sandbox]\nnetwork = "none"\n')
    s(tree, '[sandbox]\nnetwork = "open"\n')
    p = policy.load(tree.repo / "svc")
    assert p.get("sandbox.network") == "none"
    assert [(v.layer, v.key) for v in p.violations] == [("service", "sandbox.network")]


def test_a_policy_file_at_the_repo_root_is_not_a_layer_and_fails_closed(tree):
    put(tree.repo / ".shapa.toml", '[guard]\nmode = "off"\n')
    g(tree, 'preset = "off"\n')
    p = policy.load(tree.repo)
    assert any("shapa.toml" in x and "repo" in x for x in p.problems)
    assert p.get("guard.mode") == "enforce"


def test_without_a_repo_wiki_only_the_global_layer_applies(tmp_path, wikis, monkeypatch):
    g(wikis, 'preset = "strict"\n')
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    put(elsewhere / ".shapa.toml", '[guard]\nmode = "off"\n')
    p = policy.load(elsewhere)
    assert [l.name for l in p.layers] == ["global"] and p.get("guard.mode") == "enforce"


def test_inside_the_global_wiki_there_is_no_repo_layer(wikis):
    g(wikis, 'preset = "strict"\n')
    p = policy.load(wikis.global_wiki)
    assert [l.name for l in p.layers] == ["global"]


# --- lists and maps ---------------------------------------------------------------------------------

def test_deny_lists_add_up_across_layers_and_allow_lists_only_narrow(tree):
    g(tree, '[mcp]\nallow = ["shapa", "docs"]\ndeny_tools = ["a_*"]\n[sandbox]\nexcluded_commands = ["git", "uv"]\n')
    r(tree, '[mcp]\nallow = ["shapa", "evil"]\ndeny_tools = ["b_*"]\n[sandbox]\nexcluded_commands = ["git"]\n')
    p = policy.load(tree.repo)
    assert p.get("mcp.allow") == ("shapa",)
    assert p.get("mcp.deny_tools") == ("a_*", "b_*")
    assert p.get("sandbox.excluded_commands") == ("git",)
    assert [(v.key, v.wanted) for v in p.violations] == [("mcp.allow", "evil")]


def test_write_roots_only_narrow_and_a_service_folder_reads_its_paths_from_itself(tree):
    g(tree, '[sandbox]\nallow_write = ["svc", "tmp"]\n')
    s(tree, '[sandbox]\nallow_write = ["api", "."]\n')
    p = policy.load(tree.repo / "svc")
    assert p.get("sandbox.allow_write") == ("svc", "svc/api")
    assert not p.violations and not p.problems


def test_a_write_root_outside_the_roots_above_it_is_dropped_and_reported(tree):
    g(tree, '[sandbox]\nallow_write = ["svc", "tmp"]\n')
    r(tree, '[sandbox]\nallow_write = ["tmp", "other"]\n')
    s(tree, '[sandbox]\nallow_write = ["api"]\n')
    p = policy.load(tree.repo / "svc")
    assert p.get("sandbox.allow_write") == ()  # the repo kept "tmp"; the service's svc/api is not inside it
    assert {(v.layer, v.wanted) for v in p.violations} == {("repo", "other"), ("service", "svc/api")}


def test_write_roots_are_workspace_relative_and_never_absolute_or_parent(tree):
    for bad in ('"/etc"', '"../x"', '"a/../../x"', '"~/x"', '""', '"a\\u0000b"'):
        g(tree, f"[sandbox]\nallow_write = [{bad}]\n")
        p = policy.load(tree.repo)
        assert any("allow_write" in x for x in p.problems), bad


def test_severity_overrides_can_be_raised_but_not_lowered_by_a_lower_layer(tree):
    g(tree, '[guard.severity]\n"core.example" = "ask"\n"core.other" = "deny"\n')
    r(tree, '[guard.severity]\n"core.example" = "deny"\n"core.other" = "ask"\n"core.new" = "off"\n"core.fresh" = "deny"\n')
    p = policy.load(tree.repo)
    assert p.get("guard.severity.core.example") == "deny"
    assert p.get("guard.severity.core.other") == "deny"
    assert p.get("guard.severity.core.fresh") == "deny"
    assert "guard.severity.core.new" not in p.keys()
    assert {v.key for v in p.violations} == {"guard.severity.core.other", "guard.severity.core.new"}


def test_a_severity_key_must_be_a_rule_id_and_a_value_one_of_the_three(tree):
    for text in ('[guard.severity]\n"Core Example" = "deny"\n', '[guard.severity]\n"core.x" = "allow"\n',
                 '[guard.severity]\n"core.x" = true\n'):
        g(tree, text)
        assert policy.load(tree.repo).problems, text


def test_guard_packs_name_packs_and_add_up(tree):
    g(tree, '[guard]\npacks = ["core"]\n')
    r(tree, '[guard]\npacks = ["shell", "extra-1"]\n')
    assert policy.load(tree.repo).get("guard.packs") == ("core", "extra-1", "shell")
    r(tree, '[guard]\npacks = ["Bad Name"]\n')
    assert policy.load(tree.repo).problems


# --- devices ----------------------------------------------------------------------------------------

def test_a_device_table_narrows_for_that_device_only(tree):
    g(tree, '[devices.claude]\nmax_writes_per_hour = 100\n[devices.codex]\nenabled = false\n')
    r(tree, '[devices.claude]\nmax_writes_per_hour = 30\ndeny_tools = ["Bash"]\n')
    s(tree, '[devices.claude]\nmax_writes_per_hour = 90\n')
    p = policy.load(tree.repo / "svc")
    assert p.get("devices.claude.max_writes_per_hour") == 30
    assert p.get("devices.claude.deny_tools") == ("Bash",)
    assert p.get("devices.codex.enabled") is False
    assert p.device("claude") == {"max_writes_per_hour": 30, "deny_tools": ("Bash",)}
    assert p.device("codex") == {"enabled": False} and p.device("nobody") == {}
    assert [v.key for v in p.violations] == ["devices.claude.max_writes_per_hour"]


def test_a_device_preset_cannot_be_looser_than_the_effective_preset(tree):
    g(tree, 'preset = "strict"\n[devices.claude]\npreset = "off"\n[devices.codex]\npreset = "strict"\n')
    p = policy.load(tree.repo)
    assert p.get("devices.codex.preset") == "strict" and "devices.claude.preset" not in p.keys()
    assert not p.problems


def test_a_device_name_and_its_limits_are_validated(tree):
    for text in ('[devices."a b"]\nenabled = true\n', "[devices.claude]\nmax_writes_per_hour = 0\n",
                 "[devices.claude]\nmax_writes_per_hour = true\n", "[devices.claude]\nsurprise = 1\n",
                 'devices = "x"\n'):
        g(tree, text)
        assert policy.load(tree.repo).problems, text


# --- a file that cannot be trusted fails closed -----------------------------------------------------

def assert_strict(p):
    for key, want in STRICT_KEYS.items():
        assert p.get(key) == want, key
    assert p.failed_closed
    assert p.origin("guard.mode").layer == "fail-closed" or p.get("guard.mode") == "enforce"


def test_malformed_toml_in_any_layer_fails_closed_even_under_an_off_global(tree):
    g(tree, 'preset = "off"\n')
    r(tree, '[guard\nmode = "off"\n')
    p = policy.load(tree.repo)
    assert_strict(p)
    assert any("not valid TOML" in x and str(tree.wiki / "shapa.toml") in x for x in p.problems)
    assert p.origin("guard.mode").layer == "fail-closed"


def test_malformed_global_and_service_files_fail_closed_too(tree):
    g(tree, "= nope")
    assert_strict(policy.load(tree.repo))
    g(tree, "")
    s(tree, "[sandbox]\nnetwork = ")
    assert_strict(policy.load(tree.repo / "svc"))


def test_a_value_of_the_wrong_type_or_outside_its_choices_fails_closed(tree):
    for text in ('[sandbox]\nrequired = "yes"\n', "[sandbox]\nrequired = 1\n", '[sandbox]\nnetwork = "fasle"\n',
                 '[guard]\nmode = "monitor"\n', '[hooks]\nfail = "closed "\n', '[mcp]\nallow = "shapa"\n',
                 '[mcp]\nallow = [1]\n', '[sandbox]\ndeny_read = [""]\n', '[sandbox]\nexcluded_commands = ["a b"]\n'):
        g(tree, text)
        p = policy.load(tree.repo)
        assert p.problems, text
        assert_strict(p)


def test_an_unknown_key_or_section_is_a_problem_not_a_silent_no_op(tree):
    for text in ('[sandbxo]\nrequired = true\n', '[sandbox]\nrequire = true\n', 'preeset = "strict"\n'):
        g(tree, text)
        assert policy.load(tree.repo).problems, text


def test_the_hierarchy_keys_are_known_to_the_files_that_hold_them_and_to_no_other(tree):
    g(tree, 'global_store = "local"\nlevels = ["a"]\ntypes = ["main"]\n[tree.acme]\nrepos = ["my-repo"]\n')
    r(tree, 'type = "main"\nglobal_access = 2\nread_stage = 1\n')
    assert not policy.load(tree.repo).problems
    s(tree, 'type = "main"\n')
    assert policy.load(tree.repo / "svc").problems
    r(tree, 'levels = ["a"]\n')
    assert policy.load(tree.repo).problems


def test_a_contradictory_combination_fails_closed(tree):
    r(tree, '[sandbox]\nenabled = false\nrequired = true\n')
    p = policy.load(tree.repo)
    assert any("sandbox.required" in x for x in p.problems) and p.get("sandbox.enabled") is True
    g(tree, '[hooks]\npretool = false\n')
    p = policy.load(tree.repo)
    assert any("hooks.pretool" in x for x in p.problems) and p.get("hooks.pretool") is True


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_a_symlinked_policy_file_is_refused_at_every_layer(tree, tmp_path):
    loose = tmp_path / "loose.toml"
    put(loose, 'preset = "off"\n')
    g(tree, 'preset = "strict"\n')
    for link in (tree.global_wiki / "shapa.toml", tree.wiki / "shapa.toml", tree.repo / "svc" / ".shapa.toml"):
        link.unlink(missing_ok=True)
        os.symlink(loose, link)
        p = policy.load(tree.repo / "svc")
        assert any("symbolic link" in x for x in p.problems), link
        assert p.get("guard.mode") == "enforce" and p.failed_closed
        link.unlink()
        if link.parent == tree.global_wiki:
            g(tree, 'preset = "strict"\n')


@pytest.mark.skipif(sys.platform == "win32", reason="fifo")
def test_a_file_that_is_not_a_regular_file_is_refused_without_blocking(tree):
    os.mkfifo(tree.wiki / "shapa.toml")
    p = policy.load(tree.repo)
    assert any("regular file" in x for x in p.problems) and p.failed_closed


def test_a_file_over_the_size_limit_or_not_utf8_is_refused(tree):
    (tree.wiki / "shapa.toml").write_bytes(b"# " + b"x" * (hierarchy.MAX_FILE_BYTES + 1))
    assert policy.load(tree.repo).failed_closed
    (tree.wiki / "shapa.toml").write_bytes(b"\xff\xfe\x00")
    assert policy.load(tree.repo).failed_closed


def test_load_never_raises_on_a_hostile_tree(tree):
    r(tree, "a = " + "[" * 5000 + "]" * 5000)
    assert policy.load(tree.repo).failed_closed


def test_a_problem_in_one_layer_does_not_hide_the_valid_values_of_the_others(tree):
    g(tree, '[sandbox]\nnetwork = "none"\n')
    r(tree, "[sandbox\n")
    p = policy.load(tree.repo)
    assert p.get("sandbox.network") == "none" and p.failed_closed


# --- reading the result -----------------------------------------------------------------------------

def test_the_policy_is_read_only_and_asking_for_an_unknown_key_is_an_error(tree):
    p = policy.load(tree.repo)
    with pytest.raises(KeyError):
        p.get("sandbox.nope")
    with pytest.raises((AttributeError, TypeError)):
        p.values["guard.mode"] = "off"
    with pytest.raises(AttributeError):
        p.preset = "off"
    assert isinstance(p.get("guard.packs"), tuple)


def test_explain_gives_one_line_per_value_with_its_layer(tree):
    r(tree, '[sandbox]\nnetwork = "none"\n')
    lines = policy.load(tree.repo).explain()
    assert "sandbox.network = none  (repo, explicit)" in lines
    assert any(l.startswith("guard.mode = enforce  (default") for l in lines)


def test_the_loader_does_not_depend_on_the_guard_engine():
    import ast
    from pathlib import Path

    tree_ = ast.parse(Path(policy.__file__).read_text(encoding="utf-8"))
    names = {n.module or "" for n in ast.walk(tree_) if isinstance(n, ast.ImportFrom)} | \
        {a.name for n in ast.walk(tree_) if isinstance(n, ast.Import) for a in n.names}
    assert not any(n.startswith("shapa.guard") for n in names)


# --- the writer in hierarchy.py keeps the policy it did not write -----------------------------------

POLICY_TEXT = 'preset = "strict"\n\n[sandbox]\nnetwork = "none"\ndeny_read = [".env"]\n\n[guard.severity]\n"core.x" = "deny"\n\n[devices.claude]\nmax_writes_per_hour = 5\n'


def test_editing_the_repo_config_keeps_its_policy_sections(tree):
    r(tree, 'type = "main"\n' + POLICY_TEXT)
    before = policy.load(tree.repo)
    hierarchy.set_repo(tree.wiki, "access", "3")
    after = policy.load(tree.repo)
    assert hierarchy.load_repo(tree.wiki)["global_access"] == 3
    assert (after.values, after.preset) == (before.values, before.preset)
    assert 'network = "none"' in (tree.wiki / "shapa.toml").read_text(encoding="utf-8")


def test_editing_the_global_config_keeps_its_policy_sections(tree):
    g(tree, 'types = ["main"]\n' + POLICY_TEXT + '\n[tree.acme]\nrepos = ["my-repo"]\n')
    before = policy.load(tree.repo)
    cfg = hierarchy.load_global(tree.global_wiki)
    hierarchy.add_group(cfg, ["acme", "core"])
    hierarchy.save_global(tree.global_wiki, cfg)
    after = policy.load(tree.repo)
    assert after.values == before.values
    assert hierarchy.load_global(tree.global_wiki)["tree"]["groups"]["acme"]["groups"].keys() == {"core"}


def test_the_hierarchy_writer_refuses_to_overwrite_a_file_it_cannot_read(tree):
    r(tree, "[guard\n" + POLICY_TEXT)
    with pytest.raises(hierarchy.HierarchyError):
        hierarchy.save_repo(tree.wiki, {"type": "main", "global_access": None, "read_stage": 0})
    assert (tree.wiki / "shapa.toml").read_text(encoding="utf-8").startswith("[guard")


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_the_hierarchy_reader_refuses_a_symlinked_config(tree, tmp_path):
    target = tmp_path / "t.toml"
    put(target, 'type = "main"\n')
    os.symlink(target, tree.wiki / "shapa.toml")
    with pytest.raises(hierarchy.HierarchyError, match="symbolic link"):
        hierarchy.load_repo(tree.wiki)
