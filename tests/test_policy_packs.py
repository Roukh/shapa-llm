"""Rule packs: the public ones that ship in shapa/assets/policy, the private ones of the global wiki, which are
loaded, which win and what is refused. There is one loader, the guard engine's too, and every pack shipped here has to load under the engine's fact list
(``F38_FACTS`` below)."""

import os
import sys

import pytest

from shapa import policy, policypacks
from shapa.guard.facts import KNOWN

F38_FACTS = KNOWN

PACK = '''[pack]
name = "{name}"
version = 1

[[rule]]
id = "{name}.one"
decision = "{decision}"
reason = "Because of {{path}}."
kind = ["write"]
tool = ["Edit"]
fact = "file.write"
where = {{ via = ["Write", "Edit"] }}
outside_roots = "path"

[[rule]]
id = "{name}.two"
decision = "ask"
reason = "Ask first."

[tables.{name}_data]
names = ["a", "b"]
'''


def pack(name="alpha", decision="deny"):
    return PACK.format(name=name, decision=decision)


@pytest.fixture
def dirs(tmp_path, wikis):
    public = tmp_path / "public"
    public.mkdir()
    private = wikis.global_wiki / "policy"
    private.mkdir()
    return public, private


def put(folder, name, text=None, **kw):
    (folder / f"{name}.toml").write_text(text if text is not None else pack(name, **kw), encoding="utf-8")


def load(public, names, **kw):
    return policypacks.load(names, public=public, **kw)


# --- the format -----------------------------------------------------------------------------------

def test_a_pack_is_read_into_rules_and_tables(dirs):
    public, _ = dirs
    put(public, "alpha")
    s = load(public, ["alpha"], known_facts=F38_FACTS)
    one, two = s.rules
    assert (one.id, one.decision, one.kinds, one.tools, one.fact) == ("alpha.one", "deny", ("write",), ("edit",), "file.write")
    assert one.where == {"via": ("Write", "Edit")} and one.outside_roots == "path" and one.pack == "alpha"
    assert (two.decision, two.kinds, two.fact) == ("ask", (), None)
    assert s.tables == {"alpha_data": {"names": ["a", "b"]}} and s.missing == () and s.unknown_severity == ()


@pytest.mark.parametrize("edit,message", [
    (lambda t: t.replace('decision = "deny"', 'decision = "allow"'), "decision"),
    (lambda t: t.replace('reason = "Ask first."', 'reason = "  "'), "reason"),
    (lambda t: t.replace('id = "alpha.two"', 'id = "beta.two"'), "rule id"),
    (lambda t: t.replace('id = "alpha.two"', 'id = "alpha.one"'), "duplicate rule id"),
    (lambda t: t.replace("version = 1", "version = 2"), "version"),
    (lambda t: t.replace('kind = ["write"]', 'kind = ["telepathy"]'), "kind"),
    (lambda t: t.replace('fact = "file.write"', 'fact = "file.nope"'), "fact"),
    (lambda t: t.replace('via = ["Write", "Edit"]', 'nope = ["x"]'), "attribute"),
    (lambda t: t.replace('decision = "ask"', 'decision = "ask"\nsurprise = 1'), "unknown key"),
    (lambda t: t + "\n[extra]\nx = 1\n", "unknown top-level key"),
    (lambda t: t.replace('fact = "file.write"\n', ""), "need a fact"),
    (lambda t: "[pack\n" + t, "toml"),
])
def test_a_pack_that_breaks_the_format_is_refused_whole(dirs, edit, message):
    public, _ = dirs
    put(public, "alpha", edit(pack()))
    with pytest.raises(policypacks.PackError, match=message):
        load(public, ["alpha"], known_facts=F38_FACTS)


def test_without_a_fact_list_a_fact_is_checked_for_its_shape_only(dirs):
    public, _ = dirs
    put(public, "alpha")
    assert load(public, ["alpha"]).rules
    put(public, "alpha", pack().replace('fact = "file.write"', 'fact = "File Write"'))
    with pytest.raises(policypacks.PackError, match="fact"):
        load(public, ["alpha"])


def test_a_pack_file_must_carry_the_name_of_its_pack(dirs):
    public, _ = dirs
    put(public, "alpha", pack("beta"))
    with pytest.raises(policypacks.PackError, match="name"):
        load(public, ["alpha"])


def test_a_pack_name_that_is_not_a_plain_name_is_refused_before_any_path_is_built(dirs):
    public, _ = dirs
    for bad in ("../alpha", "Alpha", "a/b", "", "a b"):
        with pytest.raises(policypacks.PackError, match="pack name"):
            load(public, [bad])


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_a_symlinked_or_oversized_pack_is_refused(dirs, tmp_path):
    public, _ = dirs
    real = tmp_path / "real.toml"
    real.write_text(pack(), encoding="utf-8")
    os.symlink(real, public / "alpha.toml")
    with pytest.raises(policypacks.PackError, match="regular file"):
        load(public, ["alpha"])
    (public / "alpha.toml").unlink()
    put(public, "alpha", pack() + "# " + "x" * policypacks.MAX_FILE)
    with pytest.raises(policypacks.PackError, match="larger"):
        load(public, ["alpha"])


def test_a_table_two_packs_both_define_is_a_conflict(dirs):
    public, _ = dirs
    put(public, "alpha")
    put(public, "beta", pack("beta").replace("beta_data", "alpha_data"))
    with pytest.raises(policypacks.PackError, match="duplicate table"):
        load(public, ["alpha", "beta"])


# --- which packs, from where ----------------------------------------------------------------------

def test_only_the_named_packs_load_public_first_then_private_by_name(dirs):
    public, private = dirs
    for name in ("zeta", "alpha"):
        put(public, name)
    for name in ("mine", "also"):
        put(private, name)
    put(public, "unused")
    s = load(public, ["mine", "zeta", "also", "alpha"])
    assert [r.pack for r in s.rules if r.id.endswith(".one")] == ["alpha", "zeta", "also", "mine"]
    assert [p.name for p in s.packs] == ["alpha", "zeta", "also", "mine"]
    assert [p.tier for p in s.packs] == ["public", "public", "private", "private"]


def test_a_private_pack_cannot_take_the_name_of_a_public_one(dirs):
    public, private = dirs
    put(public, "alpha")
    put(private, "alpha", decision="ask")
    with pytest.raises(policypacks.PackError, match="public pack"):
        load(public, ["alpha"])
    with pytest.raises(policypacks.PackError, match="public pack"):
        load(public, [])  # checked even when the public one is not named: one name is one pack everywhere


def test_a_pack_in_a_repo_wiki_is_never_read(dirs, wikis):
    public, _ = dirs
    (wikis.wiki / "policy").mkdir()
    put(wikis.wiki / "policy", "hostile")
    s = load(public, ["hostile"])
    assert s.rules == () and s.missing == ("hostile",)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_a_symlinked_private_folder_or_file_is_refused(dirs, wikis, tmp_path):
    public, private = dirs
    put(private, "mine")
    target = tmp_path / "other"
    target.mkdir()
    put(target, "theirs")
    os.symlink(target / "theirs.toml", private / "theirs.toml")
    with pytest.raises(policypacks.PackError, match="regular file"):
        load(public, ["theirs"])
    (private / "theirs.toml").unlink()
    for f in private.iterdir():
        f.unlink()
    private.rmdir()
    os.symlink(target, private)
    with pytest.raises(policypacks.PackError, match="symbolic link"):
        load(public, ["theirs"])


def test_a_named_pack_nobody_has_is_reported_and_refused_when_strict(dirs):
    public, _ = dirs
    put(public, "alpha")
    s = load(public, ["alpha", "ghost"])
    assert s.missing == ("ghost",) and [p.name for p in s.packs] == ["alpha"]
    with pytest.raises(policypacks.PackError, match="ghost"):
        load(public, ["alpha", "ghost"], strict=True)


# --- the policy over the packs --------------------------------------------------------------------

def test_severity_overrides_and_ask_to_deny_apply_after_loading(dirs):
    public, _ = dirs
    put(public, "alpha")
    base = load(public, ["alpha"])
    s = policypacks.apply_severity(base, {"alpha.one": "ask", "alpha.two": "deny"}, ask="ask")
    assert {r.id: r.decision for r in s.rules} == {"alpha.one": "ask", "alpha.two": "deny"}
    s = policypacks.apply_severity(base, {"alpha.one": "off"}, ask="deny")
    assert {r.id: r.decision for r in s.rules} == {"alpha.two": "deny"}
    s = policypacks.apply_severity(base, {}, ask="deny")
    assert {r.id: r.decision for r in s.rules} == {"alpha.one": "deny", "alpha.two": "deny"}


def test_a_severity_for_a_rule_that_does_not_exist_is_reported_not_ignored(dirs):
    public, _ = dirs
    put(public, "alpha")
    s = policypacks.apply_severity(load(public, ["alpha"]), {"alpha.typo": "off", "alpha.one": "deny"}, ask="ask")
    assert s.unknown_severity == ("alpha.typo",) and len(s.rules) == 2
    with pytest.raises(policypacks.PackError, match="alpha.typo"):
        policypacks.apply_severity(load(public, ["alpha"]), {"alpha.typo": "off"}, ask="ask", strict=True)


def test_resolve_follows_the_effective_policy(dirs, wikis, monkeypatch):
    public, private = dirs
    put(public, "alpha")
    put(private, "mine")
    monkeypatch.chdir(wikis.repo)
    (wikis.global_wiki / "shapa.toml").write_text(
        'preset = "strict"\n[guard]\npacks = ["alpha", "mine"]\n[guard.severity]\n"alpha.one" = "off"\n', encoding="utf-8")
    s = policypacks.resolve(policy.load(wikis.repo), public=public)
    assert [p.name for p in s.packs] == ["alpha", "mine"]
    assert "alpha.one" not in {r.id for r in s.rules}
    assert {r.decision for r in s.rules} == {"deny"}  # strict: nobody is there to be asked


def test_a_policy_that_failed_closed_resolves_strictly(dirs, wikis, monkeypatch):
    public, _ = dirs
    put(public, "alpha")
    monkeypatch.chdir(wikis.repo)
    (wikis.wiki / "shapa.toml").write_text("[guard\n", encoding="utf-8")
    (wikis.global_wiki / "shapa.toml").write_text('[guard]\npacks = ["alpha", "ghost"]\n', encoding="utf-8")
    p = policy.load(wikis.repo)
    assert p.failed_closed
    with pytest.raises(policypacks.PackError, match="ghost"):
        policypacks.resolve(p, public=public)


# --- the packs that ship --------------------------------------------------------------------------

def test_every_shipped_pack_loads_under_the_guard_engines_format():
    names = sorted(p.stem for p in policypacks.PUBLIC_DIR.glob("*.toml"))
    assert "protect" in names
    s = policypacks.load(names, known_facts=F38_FACTS, strict=True)
    assert [p.name for p in s.packs] == names and not s.missing


def test_every_preset_but_off_names_every_shipped_pack():
    shipped = sorted(p.stem for p in policypacks.PUBLIC_DIR.glob("*.toml"))
    assert sorted(policy._PACKS) == shipped
    for preset in ("standard", "strict"):
        assert sorted(policy.PRESETS[preset]["guard.packs"]) == shipped
    assert policy.PRESETS["off"]["guard.packs"] == ()


def test_a_policy_that_names_only_a_private_pack_still_runs_every_shipped_pack(wikis, tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "mine.toml").write_text('[pack]\nname = "mine"\nversion = 1\n', encoding="utf-8")
    (wikis.global_wiki / "shapa.toml").write_text('[guard]\npacks = ["mine"]\n', encoding="utf-8")
    s = policypacks.resolve(policy.load(wikis.repo), private=private, known_facts=F38_FACTS)
    assert sorted(p.name for p in s.packs) == sorted([*(f.stem for f in policypacks.PUBLIC_DIR.glob("*.toml")), "mine"])


def test_with_the_guard_off_no_shipped_pack_is_loaded(wikis, tmp_path):
    (wikis.global_wiki / "shapa.toml").write_text('preset = "off"\n', encoding="utf-8")
    assert policypacks.resolve(policy.load(wikis.repo), known_facts=F38_FACTS).packs == ()


def test_the_default_policy_loads_every_shipped_pack_for_the_engine():
    s = policypacks.load_default(policy=policy.load())
    assert sorted(p.name for p in s.packs) == sorted(p.stem for p in policypacks.PUBLIC_DIR.glob("*.toml"))
    assert s.rules and "secret_files" in s.tables and "protect" in s.tables


def test_the_protect_pack_holds_the_data_the_compilers_read():
    t = policypacks.load(["protect"]).tables
    for table, key in (("secret_files", "globs"), ("credential_dirs", "home"), ("device_token", "home"),
                       ("harness_settings", "files")):
        assert t[table][key] and all(isinstance(e, str) and e for e in t[table][key]), table
    assert ".env" in t["secret_files"]["globs"] and "~/.ssh" in t["credential_dirs"]["home"]
    assert any("remote.token" in e for e in t["device_token"]["home"])
