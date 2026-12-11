"""Behavior test of the document mirror (T156): a wiki document with an alias and a file of the repo stay one
text, whichever side is edited, and nothing is lost when both are.

Behavior-test style (tests/behavior/PROTOCOL.md): the code under test runs as real `python -m shapa` processes in a
throwaway HOME, global wiki and git repository; grading reads recorded state only (the wiki database through a
read-only connection, the file's bytes, git's own status), never what a command printed. Rule R200: this test
must have been seen failing before the build (`shapa doc mirror` did not exist) and passing after.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ALIAS = "hook-types"
REL = "plugin/skills/write-script/hooks.md"
LEAK = "alice.smith" + chr(64) + "gmail.com"   # built at runtime: a real-looking address a test file may not hold

V1 = "# Hook formats\n\nF1. Hard outcome from a tiny input.\nF2. Count and speed promise.\n"
V2 = V1 + "F3. AI-slop fear, then the fix.\n"            # an edit made on the wiki side (the bot)
V3 = V1 + "F4. Everyone does it, nobody checks.\n"       # an edit made in the repo file


class World:
    """One HOME, one global wiki, one git repo with a repo wiki; every shapa call is a subprocess."""

    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.repo = root / "repo"
        self.global_wiki = root / "global"
        (self.home / ".shapa").mkdir(parents=True)
        (self.home / ".shapa" / "config.json").write_text(json.dumps({"memory": str(self.global_wiki)}))
        gitcfg = root / "gitconfig"
        gitcfg.write_text("[user]\n\tname = T\n\temail = t@example.com\n")
        self.env = {**os.environ, "HOME": str(self.home), "PYTHONPATH": str(REPO), "GIT_CONFIG_GLOBAL": str(gitcfg),
                    "GIT_CONFIG_NOSYSTEM": "1", "SHAPA_REGISTRY": str(root / "wikis.json"),
                    "SHAPA_REMOTE_DIR": str(root / "remote"), "SHAPA_SKILLS_DIR": str(root / "no-skills"),
                    "SHAPA_UPKEEP": "0", "SHAPA_METRICS": "0"}
        self.env.pop("SHAPA_MEMORY", None)
        from shapa import db

        self.wiki = self.repo / ".shapa"
        for w in (self.global_wiki, self.wiki):
            w.mkdir(parents=True)
            (w / "AGENTS.md").write_text("# marker\n")
            db.connect(w, create=True).close()
        self.git("init", "-q", "-b", "main")
        (self.repo / REL).parent.mkdir(parents=True)
        self.write_file(V1)
        self.git("add", REL, ".shapa/AGENTS.md")
        self.git("commit", "-q", "-m", "seed")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True,
                              env=self.env, timeout=30)

    def shapa(self, *args, stdin=None):
        return subprocess.run([sys.executable, "-m", "shapa", *args], capture_output=True, text=True,
                              cwd=self.repo, env=self.env, input=stdin or "", timeout=60)

    def hook(self):
        return self.shapa("commit", "--hook", stdin=json.dumps({"cwd": str(self.repo), "session_id": "s"}))

    # recorded state, read-only
    @property
    def file(self) -> Path:
        return self.repo / REL

    def write_file(self, text: str, mtime: float | None = None):
        self.file.write_text(text, encoding="utf-8")
        if mtime is not None:
            os.utime(self.file, (mtime, mtime))

    def file_text(self) -> str:
        return self.file.read_text(encoding="utf-8")

    def docs(self) -> dict[str, dict]:
        c = sqlite3.connect(f"file:{self.wiki / 'shapa.db'}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        try:
            return {r["id"]: dict(r) for r in c.execute("SELECT * FROM docs")}
        finally:
            c.close()

    def doc(self, alias=ALIAS) -> dict | None:
        return next((d for d in self.docs().values() if d["alias"] == alias), None)

    def bodies(self) -> list[str]:
        return [d["body"] for d in self.docs().values()]

    def status(self) -> dict:
        r = self.shapa("doc", "mirror", "--status", "--json")
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)["mirrors"][0]


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def link(w: World):
    """Wire the mirror the way an operator does: one command, which also keeps the mapping in the repo wiki."""
    r = w.shapa("doc", "mirror", ALIAS, "--file", REL, "--save")
    assert r.returncode == 0, r.stdout + r.stderr
    return r


def test_first_run_makes_the_document_from_the_file_with_matching_revs(w):
    link(w)
    doc = w.doc()
    assert doc is not None and doc["body"] == V1.strip()
    s = w.status()
    assert s["doc_rev"] == s["file_rev"] and s["in_sync"] is True
    assert (w.wiki / "mirrors.toml").is_file()


def test_an_edit_of_the_document_reaches_the_file(w):
    link(w)
    assert w.shapa("doc", "edit", ALIAS, "--body", V2.strip()).returncode == 0   # what the bot's write ends as
    assert w.file_text() == V1                                                  # not yet: nothing ran
    w.hook()                                                                    # the session hook
    assert w.file_text().strip() == V2.strip()
    s = w.status()
    assert s["doc_rev"] == s["file_rev"] and s["in_sync"] is True
    assert "hooks.md" in w.git("status", "--porcelain").stdout                  # a working-tree change to commit


def test_an_edit_of_the_file_reaches_the_document(w):
    link(w)
    before = w.doc()
    w.write_file(V3)
    w.hook()
    after = w.doc()
    assert after["body"] == V3.strip() and after["id"] == before["id"]
    s = w.status()
    assert s["doc_rev"] == s["file_rev"] and s["in_sync"] is True


def test_a_second_run_with_nothing_changed_writes_nothing(w):
    link(w)
    docs_before = w.docs()
    mtime = w.file.stat().st_mtime_ns
    r = w.hook()
    assert "mirror" not in r.stdout                      # silent on no change
    assert w.docs() == docs_before                       # no document written or touched
    assert w.file.stat().st_mtime_ns == mtime
    r2 = w.shapa("doc", "mirror", "--json")
    assert json.loads(r2.stdout)["mirrors"][0]["action"] == "unchanged"


def test_both_sides_edited_the_newer_edit_wins_and_the_other_is_kept(w):
    link(w)
    w.shapa("doc", "edit", ALIAS, "--body", V2.strip())
    w.write_file(V3, mtime=time.time() + 3600)          # the file edit is the newer one
    r = w.hook()
    assert w.doc()["body"] == V3.strip()                # the file won
    kept = [d for d in w.docs().values() if d["alias"] != ALIAS]
    assert any(d["body"] == V2.strip() for d in kept), "the losing document text was lost"
    assert w.status()["in_sync"] is True
    assert "conflict" in r.stdout.lower()                # the hook says so, in one line


def test_both_sides_edited_and_the_document_is_newer(w):
    link(w)
    w.write_file(V3, mtime=time.time() - 3600)          # the file edit is the older one
    w.shapa("doc", "edit", ALIAS, "--body", V2.strip())
    w.hook()
    assert w.file_text().strip() == V2.strip()          # the document won
    assert any(d["body"] == V3.strip() for d in w.docs().values() if d["alias"] != ALIAS), "the file text was lost"
    assert w.doc()["body"] == V2.strip()


def test_personal_data_in_the_file_is_refused_and_both_sides_stay_as_they_were(w):
    link(w)
    w.write_file(V1 + "ask " + LEAK + " about it\n")
    r = w.shapa("doc", "mirror")
    assert r.returncode != 0
    assert w.doc()["body"] == V1.strip()
    assert LEAK not in "".join(w.bodies())
    assert LEAK in w.file_text()              # the file is the author's: never rewritten on a refusal


def test_a_symlinked_file_is_never_followed(w):
    outside = w.root / "outside.md"
    outside.write_text("secret outside text\n")
    w.file.unlink()
    w.file.symlink_to(outside)
    r = w.shapa("doc", "mirror", ALIAS, "--file", REL, "--save")
    assert r.returncode != 0 and "symlink" in r.stderr.lower()      # refused for that reason, not for any
    assert w.doc() is None
    assert outside.read_text() == "secret outside text\n"
    assert not (w.wiki / "mirrors.toml").exists()
    w.file.unlink()
    w.write_file(V1)
    assert w.shapa("doc", "mirror", ALIAS, "--file", REL, "--save").returncode == 0   # the same call, a plain file


def test_a_path_outside_the_repo_is_refused(w):
    for bad in ("../outside.md", str(w.root / "x.md"), ".git/config", ".shapa/shapa.db"):
        r = w.shapa("doc", "mirror", ALIAS, "--file", bad, "--save")
        assert r.returncode != 0 and "doc mirror" in r.stderr, bad
    assert w.doc() is None
    assert w.shapa("doc", "mirror", ALIAS, "--file", REL, "--save").returncode == 0   # control: a repo file works
