"""``shapa connect`` core: detection, the staged dry run, --check, the lock, the originals kept for a byte-identical
uninstall, and the shapa invocation. The wirers here are fakes; the real ones have their own test files."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

import pytest

from shapa import connect, harness
from tests.connectkit import box  # noqa: F401  (fixture)


class FakeWirer(connect.Wirer):
    """Writes one JSON file under its root, keeping what is already in it."""

    def __init__(self, hid: str, root: Path, **extra):
        self.id = hid
        self._root = root
        self.extra = extra

    def root(self):
        return self._root

    def paths(self, ctx):
        return [self._root / "settings.json"]

    def wire(self, ctx, report):
        path = self._root / "settings.json"
        text = ctx.fs.read_text(path)
        data = json.loads(text) if text else {}
        data["wired"] = ctx.invocation
        data.update(self.extra)
        ctx.fs.stage(path, json.dumps(data, indent=2) + "\n")

    def unwire(self, ctx, report):
        path = self._root / "settings.json"
        text = ctx.fs.read_text(path)
        if text:
            data = json.loads(text)
            data.pop("wired", None)
            ctx.stage(path, json.dumps(data, indent=2) + "\n")


@pytest.fixture
def fake(box, monkeypatch):  # noqa: F811
    wirers = {"claude-code": FakeWirer("claude-code", box.claude), "codex": FakeWirer("codex", box.codex)}
    monkeypatch.setattr(connect, "WIRERS", wirers)
    monkeypatch.setattr(connect, "EXTRAS", [])
    monkeypatch.setattr(connect, "WIRER_MODULES", ())
    box.shapa_bin()
    return box


def opts(**kw) -> connect.Opts:
    return connect.Opts(prompt_mode="skip", no_install=True, **kw)


def go(**kw):
    return connect.run(opts(**kw))


# --- detection -------------------------------------------------------------------------------------------------

def test_a_harness_is_detected_by_its_binary_or_its_config_folder(fake):
    reports, status = go()
    assert status == 0 and reports[0].action == "skipped"  # nothing detected: nothing is written
    assert not connect.state_path().exists()
    fake.stub("codex")
    fake.claude.mkdir()
    reports, status = go()
    assert [r.harness for r in reports] == ["claude-code", "codex"] and status == 0
    assert all(r.action == "wired" for r in reports)


def test_connect_reads_the_harness_tables_of_harness_py_and_keeps_none_of_its_own(fake):
    assert all(h in harness.BINARIES for h in connect.HARNESSES)  # one table of binaries
    assert connect.normalize("Qwen") == "qwen-code" and connect.normalize("claude") == "claude-code"  # one table of spellings
    assert connect.CORE == harness.SUPPORTED
    assert not hasattr(connect, "ALIASES") and not hasattr(connect, "BINARIES")


def test_harness_names_are_checked_and_an_explicit_one_is_wired_even_when_not_detected(fake):
    reports, status = go(harnesses=["claude"])
    assert [r.harness for r in reports] == ["claude-code"] and status == 0
    assert (fake.claude / "settings.json").is_file()
    reports, status = go(harnesses=["nope"])
    assert status == 1 and reports[0].action == "refused" and "unknown harness" in reports[0].reason


# --- the dry run and the check ---------------------------------------------------------------------------------

def test_a_dry_run_shows_the_diff_and_writes_nothing_at_all(fake):
    fake.claude.mkdir()
    (fake.claude / "settings.json").write_text('{"model": "x"}\n')
    before = fake.snapshot()
    reports, status = go(dry_run=True)
    assert status == 0 and reports[0].action == "wired"
    assert '+  "wired": "shapa"' in reports[0].diff and "settings.json" in reports[0].changes[0]
    assert fake.snapshot() == before and not connect.state_path().exists()


def test_check_is_clean_only_when_a_run_would_write_nothing(fake):
    fake.claude.mkdir()
    _, status = go(check=True)
    assert status == 1  # not connected yet
    assert go()[1] == 0
    reports, status = go(check=True)
    assert status == 0 and all(r.action == "unchanged" for r in reports)
    data = json.loads((fake.claude / "settings.json").read_text())
    data["wired"] = "elsewhere"
    (fake.claude / "settings.json").write_text(json.dumps(data))
    _, status = go(check=True)
    assert status == 1


def test_check_writes_nothing_even_when_it_finds_a_difference(fake):
    fake.claude.mkdir()
    before = fake.snapshot()
    go(check=True)
    assert fake.snapshot() == before and not connect.state_path().exists()


def test_a_second_run_changes_nothing_and_leaves_the_state_byte_identical(fake):
    fake.claude.mkdir()
    (fake.claude / "settings.json").write_text('{"model": "x"}')
    go()
    first = fake.snapshot()
    reports, status = go()
    assert status == 0 and all(r.action == "unchanged" for r in reports) and fake.snapshot() == first


# --- uninstall -------------------------------------------------------------------------------------------------

def test_uninstall_puts_back_every_file_byte_for_byte_and_removes_what_connect_created(fake):
    fake.claude.mkdir()
    odd = b'{"model":   "x",\n\t"z": [1,2]}'  # not json.dumps formatting: only an exact restore keeps it
    (fake.claude / "settings.json").write_bytes(odd)
    before = fake.snapshot()
    go()
    assert fake.snapshot() != before
    go()  # a second run keeps the first run's originals
    reports, status = go(uninstall=True)
    assert status == 0
    assert fake.snapshot() == before
    assert (fake.claude / "settings.json").read_bytes() == odd
    assert not (fake.codex).exists() and not (fake.shapa / "connect").exists() and not connect.state_path().exists()


def test_a_file_edited_since_is_not_restored_over_the_edit(fake):
    fake.claude.mkdir()
    (fake.claude / "settings.json").write_text('{"model": "x"}\n')
    go()
    path = fake.claude / "settings.json"
    data = json.loads(path.read_text())
    data["added_later"] = 1
    path.write_text(json.dumps(data, indent=2) + "\n")
    reports, status = go(uninstall=True)
    after = json.loads(path.read_text())
    assert status == 0 and after == {"model": "x", "added_later": 1}  # shapa's key out, the operator's later edit kept
    assert (fake.shapa / "connect" / "orig.kept").is_dir()
    assert any("edited since" in n for r in reports for n in r.notes)


def test_an_edit_made_between_two_runs_survives_the_uninstall(fake):
    path = fake.claude / "settings.json"
    fake.claude.mkdir()
    path.write_text('{"model": "x"}\n')
    go()
    data = json.loads(path.read_text())
    data["added_between"] = 1  # the operator's edit, after the first run and before the second
    path.write_text(json.dumps(data, indent=2) + "\n")
    go()  # as `shapa update` would
    reports, status = go(uninstall=True)
    assert status == 0
    assert json.loads(path.read_text()) == {"model": "x", "added_between": 1}
    assert any("edited since" in n for r in reports for n in r.notes)


def test_a_rerun_never_replaces_the_kept_original(fake):
    path = fake.claude / "settings.json"
    fake.claude.mkdir()
    path.write_bytes(b'{"model":  "x"}')
    go()
    kept = fake.shapa / "connect" / "orig"
    first = {p.name: p.read_bytes() for p in kept.iterdir()}
    path.write_text(path.read_text().replace("}", ', "later": 2}', 1))
    go()
    assert {p.name: p.read_bytes() for p in kept.iterdir()} == first


def test_uninstall_with_nothing_recorded_does_nothing(fake):
    reports, status = go(uninstall=True)
    assert status == 0 and not connect.state_path().exists()


def test_a_dry_run_uninstall_writes_nothing(fake):
    fake.claude.mkdir()
    go()
    before = fake.snapshot()
    reports, status = go(uninstall=True, dry_run=True)
    assert status == 0 and fake.snapshot() == before and connect.state_path().is_file()


# --- refusals --------------------------------------------------------------------------------------------------

def test_a_symlinked_config_refuses_that_harness_names_the_file_and_the_other_is_wired(fake):
    fake.claude.mkdir()
    real = fake.root / "elsewhere.json"
    real.write_text("{}")
    (fake.claude / "settings.json").symlink_to(real)
    fake.codex.mkdir()
    reports, status = go()
    by = {r.harness: r for r in reports}
    assert status == 1 and by["claude-code"].action == "refused" and "symlink" in by["claude-code"].reason
    assert by["codex"].action == "wired" and real.read_text() == "{}"


def test_a_broken_connect_toml_is_an_error_not_a_default(fake):
    fake.claude.mkdir()
    fake.shapa.mkdir(exist_ok=True)
    (fake.shapa / "connect.toml").write_text("legacy_hooks = [\n")
    before = fake.snapshot()
    reports, status = go()
    assert status == 1 and "connect.toml" in reports[0].reason and fake.snapshot() == before


def test_a_non_list_legacy_setting_is_refused(fake):
    fake.shapa.mkdir(exist_ok=True)
    (fake.shapa / "connect.toml").write_text('legacy_hooks = "x"\n')
    ctx = connect.Ctx(opts())
    ctx.conf = connect.load_conf()
    with pytest.raises(connect.ConnectError):
        connect.legacy_markers(ctx)


def test_a_held_lock_is_a_refusal_with_a_way_out(fake, monkeypatch):
    monkeypatch.setattr(harness, "LOCK_WAIT", 0.2)
    fake.claude.mkdir()
    fake.shapa.mkdir(exist_ok=True)
    fh = open(fake.shapa / "connect.lock", "a+")
    fcntl.flock(fh, fcntl.LOCK_EX)
    try:
        reports, status = go()
    finally:
        fh.close()
    assert status == 1 and "holds the lock" in reports[0].reason and "connect.lock" in reports[0].hint


def test_a_shapa_home_inside_a_git_work_tree_is_refused(fake, monkeypatch):
    repo = fake.root / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("SHAPA_HOME", str(repo / "home"))
    reports, status = go()
    assert status == 1 and "git work tree" in reports[0].reason


# --- the shapa invocation --------------------------------------------------------------------------------------

def test_hooks_start_shapa_by_name_when_it_is_on_the_path(fake):
    fake.claude.mkdir()
    go()
    assert json.loads((fake.claude / "settings.json").read_text())["wired"] == "shapa"


def test_without_shapa_on_the_path_an_absolute_command_is_used_and_said(fake, monkeypatch):
    (fake.bin / "shapa").unlink()
    fake.claude.mkdir()
    reports, _ = go()
    wired = json.loads((fake.claude / "settings.json").read_text())["wired"]
    assert wired.endswith("-m shapa") and os.path.isabs(wired.split()[0].strip("'"))
    assert any("not on PATH" in n for r in reports for n in r.notes)


def test_uv_installs_a_persistent_shapa_when_it_is_missing(fake, monkeypatch):
    (fake.bin / "shapa").unlink()
    fake.stub("uv")
    calls = []

    def runner(argv, timeout):
        calls.append(argv)
        if argv[:3] == ["uv", "tool", "install"]:
            fake.shapa_bin()  # what the install puts on the path
            return 0, "", ""
        return 1, "", ""

    fake.claude.mkdir()
    reports, status = connect.run(connect.Opts(prompt_mode="skip", runner=runner))
    assert status == 0 and calls[0][:4] == ["uv", "tool", "install", "--force"] and "git+https" in calls[0][4]
    assert json.loads((fake.claude / "settings.json").read_text())["wired"] == "shapa"


def test_check_and_dry_run_never_install_anything(fake):
    (fake.bin / "shapa").unlink()
    fake.stub("uv")
    calls = []
    fake.claude.mkdir()
    for kw in ({"check": True}, {"dry_run": True}):
        connect.run(connect.Opts(prompt_mode="skip", runner=lambda a, t: calls.append(a) or (0, "", ""), **kw))
    assert calls == []


@pytest.mark.parametrize("bad", ["", "   ", "a\nb", "x" * 401])
def test_a_shapa_override_that_is_not_a_command_is_refused(fake, bad):
    fake.claude.mkdir()
    reports, status = go(shapa=bad)
    assert status == 1 and "--shapa" in reports[0].reason


def test_the_state_file_and_the_kept_originals_are_private(fake):
    fake.claude.mkdir()
    (fake.claude / "settings.json").write_text('{"token": "secret"}')
    go()
    assert oct(connect.state_path().stat().st_mode & 0o777) == "0o600"
    kept = list((fake.shapa / "connect" / "orig").iterdir())
    assert kept and all(oct(p.stat().st_mode & 0o777) == "0o600" for p in kept)


# --- the command line ------------------------------------------------------------------------------------------

def test_the_command_line_runs_check_dry_run_and_json(fake, capsys):
    fake.claude.mkdir()
    with pytest.raises(SystemExit) as stop:
        connect.main(["--harness", "claude", "--dry-run", "--prompt-mode", "skip", "--json", "--no-install"])
    out = json.loads(capsys.readouterr().out)
    assert stop.value.code == 0 and out["reports"][0]["harness"] == "claude-code" and out["ok"] is True
    with pytest.raises(SystemExit) as stop:
        connect.main(["--check", "--uninstall"])
    assert stop.value.code == 2
    with pytest.raises(SystemExit) as stop:
        connect.main(["--harness", "nope"])
    assert stop.value.code == 1 and "unknown harness" in capsys.readouterr().out
