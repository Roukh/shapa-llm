"""``shapa doc mirror`` (shapa/docmirror.py): the decision matrix, the path rules, the gate, the hook."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from shapa import commit, db, docmirror
from shapa.docmirror import MirrorError, rev

REL = "plugin/hooks.md"
LEAK = "bob.jones" + chr(64) + "gmail.com"   # built at runtime: a real-looking address a test file may not hold
A = "# Hooks\n\nF1. one\n"
B = A + "F2. two\n"
C = A + "F3. three\n"


@pytest.fixture
def env(wikis):
    f = wikis.repo / REL
    f.parent.mkdir(parents=True)
    f.write_text(A, encoding="utf-8")

    class E:
        w = wikis
        file = f

        def conn(self):
            return db.connect(wikis.wiki)

        def sync(self, **kw):
            kw.setdefault("file_side", True)
            c = db.connect(wikis.wiki)
            try:
                return docmirror.sync_one(c, wikis.wiki, "hook-types", REL, **kw)
            finally:
                c.close()

        def doc(self, alias="hook-types"):
            c = db.connect(wikis.wiki)
            try:
                return db.get_doc(c, alias)
            finally:
                c.close()

        def edit_doc(self, body, when=None):
            c = db.connect(wikis.wiki)
            try:
                db.update_doc(c, "hook-types", body=body, privileged=True)
                if when:
                    c.execute("UPDATE docs SET updated = ? WHERE alias = 'hook-types'", (db.now_iso(when),))
            finally:
                c.close()

        def set_mtime(self, when: datetime):
            os.utime(f, (when.timestamp(), when.timestamp()))

    return E()


def test_rev_ignores_surrounding_whitespace_and_is_12_hex():
    assert rev(" a\n") == rev("a") and len(rev("a")) == 12 and rev("a") != rev("b") and rev(None) == ""


def test_first_run_creates_the_document_under_its_own_project_key(env):
    r = env.sync()
    assert r.action == "created-doc" and r.in_sync and r.doc_rev == r.file_rev == rev(A)
    d = env.doc()
    assert d.body == A.strip() and d.title == "Hooks" and "project:hook-types" in d.tags and d.source == "docmirror"


def test_second_run_is_a_no_op_and_writes_nothing(env):
    env.sync()
    d1 = env.doc()
    stamp = env.file.stat().st_mtime_ns
    r = env.sync()
    assert r.action == "unchanged" and not r.changed
    assert env.doc().updated == d1.updated and env.file.stat().st_mtime_ns == stamp


def test_doc_edit_rewrites_the_file_and_file_edit_rewrites_the_doc(env):
    env.sync()
    env.edit_doc(B)
    assert env.sync().action == "wrote-file" and env.file.read_text() == B.strip() + "\n"
    env.file.write_text(C, encoding="utf-8")
    r = env.sync()
    assert r.action == "updated-doc" and env.doc().body == C.strip() and r.in_sync


def test_dry_run_writes_nothing_and_reports_the_pending_action(env):
    env.sync()
    env.edit_doc(B)
    r = env.sync(dry_run=True)
    assert r.action == "wrote-file" and env.file.read_text() == A
    assert env.sync().action == "wrote-file"


def test_a_deleted_file_comes_back_and_a_deleted_document_is_recreated(env):
    env.sync()
    env.file.unlink()
    assert env.sync().action == "created-file" and env.file.read_text() == A.strip() + "\n"
    c = env.conn()
    db.delete(c, ["D1"])
    c.close()
    r = env.sync()
    assert r.action == "created-doc" and env.doc().body == A.strip()


def test_equal_text_with_no_base_is_adopted_not_rewritten(env):
    c = env.conn()
    db.add_doc(c, "Hooks", A, alias="hook-types", tags=["project:hook-types"], privileged=True)
    c.close()
    stamp = env.file.stat().st_mtime_ns
    assert env.sync().action == "adopted" and env.file.stat().st_mtime_ns == stamp
    assert env.sync().action == "unchanged"


def test_conflict_newer_file_wins_and_the_document_text_is_kept(env):
    env.sync()
    now = datetime.now(timezone.utc)
    env.edit_doc(B, when=now - timedelta(hours=2))
    env.file.write_text(C, encoding="utf-8")
    env.set_mtime(now)
    r = env.sync(now=now)
    assert r.action == "conflict" and r.winner == "file" and env.doc().body == C.strip()
    copy = env.doc(r.conflict_copy)
    assert copy.body == B.strip() and copy.source == "docmirror:conflict" and copy.alias.startswith("hook-types.conflict.")
    assert env.sync().action == "unchanged"


def test_conflict_newer_document_wins_and_the_file_text_is_kept(env):
    env.sync()
    now = datetime.now(timezone.utc)
    env.file.write_text(C, encoding="utf-8")
    env.set_mtime(now - timedelta(hours=2))
    env.edit_doc(B, when=now)
    r = env.sync(now=now)
    assert r.winner == "document" and env.file.read_text() == B.strip() + "\n"
    assert env.doc(r.conflict_copy).body == C.strip()


def test_conflict_tie_goes_to_the_document(env):
    env.sync()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    env.edit_doc(B, when=now)
    env.file.write_text(C, encoding="utf-8")
    env.set_mtime(now)
    assert env.sync(now=now).winner == "document"


def test_two_conflicts_in_one_second_keep_both_copies(env):
    env.sync()
    now = datetime.now(timezone.utc)
    seen = []
    for text in (B, C):
        env.edit_doc(text, when=now - timedelta(hours=1))
        env.file.write_text(text + "x\n", encoding="utf-8")
        env.set_mtime(now)
        seen.append(env.sync(now=now).conflict_copy)
    assert len(set(seen)) == 2


def test_personal_data_in_the_file_is_refused_in_both_directions_and_nothing_changes(env):
    env.sync()
    bad = A + "mail " + LEAK + "\n"
    env.file.write_text(bad, encoding="utf-8")
    with pytest.raises(db.LedgerError):
        env.sync()
    assert env.doc().body == A.strip() and env.file.read_text() == bad
    # a conflict whose DOCUMENT wins must not copy the file's personal data into the wiki either
    env.edit_doc(B, when=datetime.now(timezone.utc) + timedelta(hours=1))
    with pytest.raises(db.LedgerError):
        env.sync()
    assert env.file.read_text() == bad and env.doc().body == B.strip()
    assert not [d for d in db.documents(env.conn()) if "conflict" in (d.alias or "")]


def test_a_file_that_is_empty_or_not_text_is_refused(env):
    env.sync()
    for raw in (b"", b"   \n", b"\xff\xfe\x00bad", b"has\x00nul"):
        env.file.write_bytes(raw)
        with pytest.raises(MirrorError):
            env.sync()
    assert env.doc().body == A.strip()


def test_a_failed_file_write_rolls_the_document_back(env, monkeypatch):
    env.sync()
    env.edit_doc(B)
    state_before = None

    def boom(*a, **k):
        raise MirrorError("disk full")

    monkeypatch.setattr(docmirror, "_write_file", boom)
    with pytest.raises(MirrorError):
        env.sync()
    c = env.conn()
    state_before = c.execute("SELECT value FROM meta WHERE key = 'docmirror:hook-types'").fetchone()[0]
    c.close()
    assert json.loads(state_before)["doc_rev"] == rev(A)       # the base did not move
    monkeypatch.undo()
    assert env.sync().action == "wrote-file"


def test_a_file_edited_during_the_run_is_not_overwritten(env, monkeypatch):
    env.sync()
    env.edit_doc(B)
    real = docmirror._write_file

    def racing(path, text, expect):
        path.write_text(C, encoding="utf-8")                    # the author saves in the middle of the run
        return real(path, text, expect)

    monkeypatch.setattr(docmirror, "_write_file", racing)
    with pytest.raises(MirrorError, match="changed while"):
        env.sync()
    assert env.file.read_text() == C


def test_outside_the_primary_checkout_neither_direction_runs(env):
    env.sync()
    env.file.write_text(C, encoding="utf-8")
    r = env.sync(file_side=False)
    assert r.action == "skipped" and env.doc().body == A.strip() and env.file.read_text() == C
    env.file.write_text(A, encoding="utf-8")
    env.edit_doc(B)
    r = env.sync(file_side=False)   # document to file is gated too: a branch's tree is not written from the wiki
    assert r.action == "skipped" and env.file.read_text() == A and env.doc().body == B.strip()
    assert env.sync(file_side=False, dry_run=True).action == "skipped"
    env.file.unlink()
    assert env.sync(file_side=False).action == "skipped" and not env.file.exists()
    c = env.conn()
    db.delete(c, ["D1"])
    c.close()
    env.file.write_text(A, encoding="utf-8")
    assert env.sync(file_side=False).action == "skipped" and env.doc() is None


def test_a_document_edit_is_not_written_to_a_feature_branch_by_the_real_gate(env):
    git = lambda *a: subprocess.run(["git", "-C", str(env.w.repo), *a], capture_output=True, text=True, check=True)  # noqa: E731
    git("init", "-q", "-b", "main")
    git("add", REL)
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "s")
    env.sync(file_side=None)
    env.edit_doc(B)
    git("checkout", "-q", "-b", "feature")
    r = env.sync(file_side=None)
    assert r.action == "skipped" and "not the default branch" in r.detail and env.file.read_text() == A
    git("checkout", "-q", "main")
    assert env.sync(file_side=None).action == "wrote-file" and env.file.read_text().strip() == B.strip()


def test_an_executable_target_is_refused_and_a_written_file_never_gets_an_exec_bit(env, monkeypatch):
    os.chmod(env.file, 0o755)
    with pytest.raises(MirrorError, match="executable"):
        docmirror.safe_path(env.w.wiki, REL)
    with pytest.raises(MirrorError, match="executable"):
        env.sync()
    assert env.doc() is None and os.stat(env.file).st_mode & 0o111
    os.chmod(env.file, 0o664)
    env.sync()
    env.edit_doc(B)
    os.chmod(env.file, 0o664 | 0o2000)
    env.sync()
    assert env.file.read_text().strip() == B.strip() and os.stat(env.file).st_mode & 0o7111 == 0
    # an exec bit that appears between the decision and the write is still refused
    env.edit_doc(C)
    real, calls = docmirror._read_file, []

    def racy(path):
        calls.append(1)
        got = real(path)
        if len(calls) == 2:   # the second read is the write step's own
            os.chmod(path, 0o755)
        return got

    monkeypatch.setattr(docmirror, "_read_file", racy)
    with pytest.raises(MirrorError, match="executable"):
        env.sync()
    assert env.file.read_text().strip() == B.strip()


@pytest.mark.parametrize("rel", ["a/run.sh", "a/tool.py", "a/hook", "a/x.md.exe", "a/Makefile", "a/x.MDX", "a/x.js"])
def test_only_text_extensions_are_mirrored(env, rel):
    with pytest.raises(MirrorError, match="only text files"):
        docmirror.safe_path(env.w.wiki, rel)


@pytest.mark.parametrize("rel", ["a/x.md", "a/x.txt", "a/x.json", "a/x.yaml", "a/x.yml", "a/x.toml", "a/x.csv", "a/X.MD"])
def test_the_text_allowlist_accepts(env, rel):
    docmirror.safe_path(env.w.wiki, rel)


def test_the_primary_checkout_on_the_default_branch_is_the_only_file_side(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git = lambda *a, cwd=repo: subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, check=True)  # noqa: E731
    git("init", "-q", "-b", "main")
    (repo / "f").write_text("x")
    git("add", "f")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "s")
    assert docmirror._file_side_allowed(repo) == ""
    git("checkout", "-q", "-b", "feature")
    assert "not the default branch" in docmirror._file_side_allowed(repo)
    git("checkout", "-q", "main")
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", str(wt), "-b", "other")
    assert "worktree" in docmirror._file_side_allowed(wt)


@pytest.mark.parametrize("rel", ["../x.md", "/etc/passwd", "a//b.md", "./a.md", "a/./b.md", ".git/config", "x/.git/y",
                                 ".shapa/shapa.db", "a b.md", "a\\b.md", "C:/x.md", "é.md", "a/\x00b", "", "a" * 300])
def test_unsafe_paths_are_refused(env, rel):
    with pytest.raises(MirrorError):
        docmirror.safe_path(env.w.wiki, rel)


def test_a_symlink_anywhere_in_the_path_is_refused(env):
    outside = env.w.tmp / "outside"
    outside.mkdir()
    (outside / "x.md").write_text("o")
    (env.w.repo / "link").symlink_to(outside)
    with pytest.raises(MirrorError, match="symlink"):
        docmirror.safe_path(env.w.wiki, "link/x.md")
    (env.w.repo / "plugin" / "f.md").symlink_to(outside / "x.md")
    with pytest.raises(MirrorError, match="symlink"):
        docmirror.safe_path(env.w.wiki, "plugin/f.md")
    assert (outside / "x.md").read_text() == "o"


def test_a_directory_is_not_a_file_to_mirror(env):
    (env.w.repo / "plugin" / "dir.md").mkdir()
    with pytest.raises(MirrorError, match="regular"):
        docmirror.safe_path(env.w.wiki, "plugin/dir.md")


def test_alias_rules_and_reserved_documents(env):
    for bad in ("D1", "Has.Caps", "", "a b", "x" * 41, "node:x", "../a"):
        with pytest.raises(MirrorError):
            docmirror.check_alias(bad)
    c = env.conn()
    db.add_doc(c, "S", "body", alias="skill-ish", tags=["skill", "skill:x"], system=True)
    c.close()
    with pytest.raises(MirrorError, match="focus, skill or node"):
        c = env.conn()
        try:
            docmirror.sync_one(c, env.w.wiki, "skill-ish", REL, file_side=True)
        finally:
            c.close()


def test_config_roundtrip_dedupe_and_bad_entries(env):
    docmirror.save_mapping(env.w.wiki, "hook-types", REL)
    docmirror.save_mapping(env.w.wiki, "other", "plugin/other.md")
    docmirror.save_mapping(env.w.wiki, "hook-types", "plugin/moved.md")   # the alias moves, no second entry
    pairs, warns = docmirror.load_config(env.w.wiki)
    assert pairs == [("other", "plugin/other.md"), ("hook-types", "plugin/moved.md")] and warns == []
    (env.w.wiki / docmirror.CONFIG_NAME).write_text(
        '[[mirror]]\nalias = "ok"\nfile = "a.md"\n[[mirror]]\nalias = "bad"\nfile = "../x"\n'
        '[[mirror]]\nalias = "ok"\nfile = "b.md"\n[[mirror]]\nalias = "Caps"\nfile = "c.md"\n', encoding="utf-8")
    pairs, warns = docmirror.load_config(env.w.wiki)
    assert pairs == [("ok", "a.md")] and len(warns) == 3
    (env.w.wiki / docmirror.CONFIG_NAME).write_text("not = [toml", encoding="utf-8")
    assert docmirror.load_config(env.w.wiki)[0] == []


def test_save_mapping_never_writes_through_a_planted_symlink(env, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    planted = env.w.wiki / (docmirror.CONFIG_NAME + ".tmp")   # the name the old code wrote to
    planted.symlink_to(victim)
    docmirror.save_mapping(env.w.wiki, "hook-types", REL)
    assert victim.read_text() == "keep" and planted.is_symlink()
    assert docmirror.load_config(env.w.wiki)[0] == [("hook-types", REL)]
    assert not [p for p in env.w.wiki.iterdir() if p.name.startswith(".mirrors-")]
    assert os.stat(env.w.wiki / docmirror.CONFIG_NAME).st_mode & 0o111 == 0
    (env.w.wiki / docmirror.CONFIG_NAME).unlink()
    (env.w.wiki / docmirror.CONFIG_NAME).symlink_to(victim)
    with pytest.raises(MirrorError, match="symlink"):
        docmirror.save_mapping(env.w.wiki, "other", "plugin/other.md")
    assert victim.read_text() == "keep"


def test_run_all_keeps_going_when_one_mirror_fails(env):
    (env.w.repo / "plugin" / "two.md").write_text("# Two\n\ntext\n", encoding="utf-8")
    (env.w.wiki / docmirror.CONFIG_NAME).write_text(
        '[[mirror]]\nalias = "one"\nfile = "plugin/hooks.md"\n[[mirror]]\nalias = "two"\nfile = "plugin/two.md"\n',
        encoding="utf-8")
    env.file.write_bytes(b"\xff\xff")
    out = docmirror.run_all(env.w.wiki, file_side=True)
    assert [r.alias for r in out] == ["one", "two"] and out[0].error and out[1].action == "created-doc"


def test_auto_is_silent_without_a_config_and_never_raises(wikis, monkeypatch):
    assert docmirror.auto(wikis.repo) == []
    (wikis.wiki / docmirror.CONFIG_NAME).write_text('[[mirror]]\nalias = "x"\nfile = "nope.md"\n')
    assert [r.action for r in docmirror.auto(wikis.repo)] == ["nothing"]
    monkeypatch.setattr(docmirror, "load_config", lambda *a: 1 / 0)
    assert docmirror.auto(wikis.repo) == []


def test_the_commit_hook_line_is_empty_when_nothing_moved_and_one_line_when_something_did(env, monkeypatch):
    docmirror.save_mapping(env.w.wiki, "hook-types", REL)
    monkeypatch.setattr(docmirror, "_file_side_allowed", lambda top: "")
    first = commit._mirror_docs(env.w.repo)
    assert first and first.startswith("shapa: doc mirror hook-types: created-doc") and "\n" not in first
    assert commit._mirror_docs(env.w.repo) is None
    env.edit_doc(B)
    assert "wrote-file" in commit._mirror_docs(env.w.repo)
