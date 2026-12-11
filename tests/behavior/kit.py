"""Behavior-test kit: a throwaway shapa install and readers of the state it ends in.

Nothing here touches a real wiki. A `Sandbox` owns one temp directory that holds

- ``home/``      the HOME every shapa process sees (so ``~/.shapa/config.json``, the registry, the harness
                 state and the remote state are all private),
- ``bin/shapa``  a launcher that pins those environment variables and runs THIS checkout's code,
- ``global/``    the global wiki, ``skills/`` the global skill library (mirrored into it),
- ``projects/``  one git repository per project, each with its own repo wiki.

Grading never reads an agent's words. `snapshot` reads the wiki databases (rows, tags, links, tombstones,
documents, ledger items) read-only, `diff` compares two snapshots, `metric_events` reads the derived index's
raw events.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SEED_WHY = "Why: seeded by the behavior-test harness."


@dataclass
class Skill:
    name: str
    description: str
    body: str
    category: str = "ops"


@dataclass
class Project:
    name: str
    files: dict[str, str] = field(default_factory=dict)
    rules: list[str] = field(default_factory=list)
    memories: list[str] = field(default_factory=list)
    #: rule text -> the scope tag it carries (``action:build``): only a tagged rule reaches an agent, through the scoped load
    rule_scopes: dict[str, str] = field(default_factory=dict)


@dataclass
class Seed:
    stage0: list[str] = field(default_factory=list)
    global_rules: list[str] = field(default_factory=list)
    skills: list[Skill] = field(default_factory=list)
    projects: list[Project] = field(default_factory=list)


class SandboxError(RuntimeError):
    pass


def pick_python() -> str:
    """The interpreter shapa runs under in a sandbox. ``$BEHAVIOR_PYTHON`` wins; else the operator's installed
    tool when it carries the semantic extra (so recall is fused, as in a real install), else this interpreter.
    Either way the code under test is this checkout (PYTHONPATH), never the installed copy."""
    import importlib.util
    import shutil as _sh
    if os.environ.get("BEHAVIOR_PYTHON"):
        return os.environ["BEHAVIOR_PYTHON"]
    tool = _sh.which("shapa")
    if tool:
        try:
            first = Path(tool).resolve().read_text(encoding="utf-8", errors="ignore").splitlines()[0]
        except (OSError, IndexError):
            first = ""
        py = first[2:].strip() if first.startswith("#!") else ""
        if py and Path(py).exists() and subprocess.run(
                [py, "-c", "import model2vec"], capture_output=True, timeout=30).returncode == 0:
            return py
    return sys.executable


class Sandbox:
    """One private shapa world. Build it once, run any number of sessions in its projects."""

    def __init__(self, seed: Seed, base: str | Path | None = None, label: str = "bt"):
        self.seed = seed
        self.root = Path(tempfile.mkdtemp(prefix=f"shapa-behavior-{label}-", dir=base)).resolve()
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.skills_dir = self.root / "skills"
        self.global_wiki = self.root / "global"
        self.projects_dir = self.root / "projects"
        self.launcher = self.bin / "shapa"
        self.python = pick_python()
        self.seed_commit: dict[str, str] = {}
        #: The source tree the launcher runs. A world is always BUILT with this checkout; a replay may point it at another
        #: (a clean extract of main, ``--code DIR``) to show that a check fails on the code without the change.
        self.code = REPO

    # ---- environment -------------------------------------------------------------------------

    def env(self) -> dict[str, str]:
        """The environment every shapa process in this sandbox runs with (the launcher sets it too)."""
        e = dict(os.environ)
        for k in [k for k in e if k.startswith("SHAPA_")]:
            del e[k]
        e.pop("CLAUDE_PROJECT_DIR", None)   # the host session's launch directory is never a sandbox's
        e.update({
            "SHAPA_REAP_WITHIN": str(self.root),   # a lifecycle reap in here reaches this world's processes only
            "HOME": str(self.home),
            "SHAPA_HOME": str(self.home / ".shapa"),
            "SHAPA_REGISTRY": str(self.home / "wikis.json"),
            "SHAPA_REMOTE_DIR": str(self.home / "remote"),
            "SHAPA_SKILLS_DIR": str(self.skills_dir),
            "SHAPA_UPKEEP": "0",
            "SHAPA_CLASSIFY_MODEL": "0",     # a replay never makes a model call
            "SHAPA_LEARNING": "1",
            "SHAPA_INLINE_SNAPSHOT": "1",
            "PYTHONPATH": str(self.code),
            "BEHAVIOR_CODE": str(self.code),
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
        })
        # the host may inject git config through the environment; a sandbox git sees only its own file
        for k in [k for k in e if k == "GIT_CONFIG_COUNT" or k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]:
            del e[k]
        return e

    def shapa(self, *args: str, cwd: str | Path | None = None, check: bool = True,
              timeout: int = 60, stdin: str | None = None) -> subprocess.CompletedProcess:
        """Run the sandbox launcher; *stdin* is a hook command's payload, none otherwise."""
        r = subprocess.run([str(self.launcher), *args], cwd=str(cwd or self.root), env=self.env(),
                           capture_output=True, text=True, timeout=timeout, input=stdin,
                           stdin=subprocess.DEVNULL if stdin is None else None)
        if check and r.returncode != 0:
            raise SandboxError(f"shapa {' '.join(args)} -> {r.returncode}\n{r.stdout}\n{r.stderr}")
        return r

    def use_code(self, code: str | Path | None) -> "Sandbox":
        """Run every later shapa process of this sandbox from *code* (a source tree holding ``shapa/``); None is this checkout."""
        self.code = Path(code).resolve() if code else REPO
        return self

    def git(self, project: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(self.project_dir(project)), env=self.env(),
                              capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)

    def project_dir(self, name: str) -> Path:
        return self.projects_dir / name

    def repo_wiki(self, name: str) -> Path:
        return self.project_dir(name) / ".shapa"

    # ---- build -------------------------------------------------------------------------------

    def build(self) -> "Sandbox":
        for d in (self.home, self.bin, self.skills_dir, self.projects_dir):
            d.mkdir(parents=True, exist_ok=True)
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Behavior Test\n\temail = behavior-test@example.com\n"
            "[init]\n\tdefaultBranch = main\n", encoding="utf-8")
        self.launcher.write_text(
            "#!/bin/sh\n"
            f"export HOME='{self.home}' SHAPA_HOME='{self.home}/.shapa' SHAPA_REGISTRY='{self.home}/wikis.json'\n"
            f"export SHAPA_REMOTE_DIR='{self.home}/remote' SHAPA_SKILLS_DIR='{self.skills_dir}' SHAPA_UPKEEP=0\n"
            f"export SHAPA_REAP_WITHIN='{self.root}'\n"
            "unset CLAUDE_PROJECT_DIR\n"
            f"export PYTHONPATH=\"${{BEHAVIOR_CODE:-{REPO}}}\" HF_HOME='{os.environ.get('HF_HOME') or Path.home() / '.cache' / 'huggingface'}' "
            "HF_HUB_OFFLINE=1\n"
            "unset SHAPA_MEMORY\n"
            f"exec '{self.python}' -P -m shapa \"$@\"\n", encoding="utf-8")
        self.launcher.chmod(0o755)

        self.shapa("init", "--global", str(self.global_wiki), "--no-git")
        for text in self.seed.stage0:
            self.shapa("save", "--scope", "global", "--type", "rule", "--summary", text, "--body", SEED_WHY, "--tags", "stage:0")
        for text in self.seed.global_rules:
            self.shapa("save", "--scope", "global", "--type", "rule", "--summary", text, "--body", SEED_WHY)
        for sk in self.seed.skills:
            d = self.skills_dir / sk.category / sk.name
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(
                f"---\nname: {sk.name}\ndescription: {sk.description}\n---\n{sk.body}\n", encoding="utf-8")
        if self.seed.skills:
            self.shapa("skill", "mirror")
        for p in self.seed.projects:
            self._build_project(p)
        return self

    def _build_project(self, p: Project) -> None:
        d = self.project_dir(p.name)
        d.mkdir(parents=True, exist_ok=True)
        for rel, text in p.files.items():
            f = d / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
        self.git(p.name, "init", "-q", "-b", "main")
        self.git(p.name, "config", "user.name", "Behavior Test")
        self.git(p.name, "config", "user.email", "behavior-test@example.com")
        self.shapa("init", cwd=d)
        for text in p.rules:
            tags = ("--tags", p.rule_scopes[text]) if text in p.rule_scopes else ()
            self.shapa("save", "--scope", "repo", "--type", "rule", "--summary", text, "--body", SEED_WHY, *tags, cwd=d)
        for text in p.memories:
            self.shapa("save", "--scope", "repo", "--type", "memory", "--summary", text, "--body", SEED_WHY, cwd=d)
        self.git(p.name, "add", "-A")
        r = self.git(p.name, "commit", "-q", "-m", "seed")
        if r.returncode != 0:
            raise SandboxError(f"seed commit failed: {r.stdout}{r.stderr}")
        self.seed_commit[p.name] = self.git(p.name, "rev-parse", "HEAD").stdout.strip()

    def fresh_checkout(self, project: str) -> None:
        """Put the project's files back to the seed (no trace of an earlier session's work to infer from) and
        keep its wiki exactly as the earlier session left it."""
        d = self.project_dir(project)
        keep = self.root / f"keep-wiki-{project}"
        shutil.rmtree(keep, ignore_errors=True)
        shutil.copytree(d / ".shapa", keep)
        self.git(project, "reset", "-q", "--hard", self.seed_commit[project])
        self.git(project, "clean", "-fdxq")
        shutil.rmtree(d / ".shapa", ignore_errors=True)
        shutil.copytree(keep, d / ".shapa")
        shutil.rmtree(keep)

    @classmethod
    def adopt(cls, root: str | Path, seed: Seed) -> "Sandbox":
        """Re-open a sandbox built earlier (a manual driver's session ran in it meanwhile)."""
        sb = cls.__new__(cls)
        sb.seed, sb.root = seed, Path(root).resolve()
        sb.home, sb.bin, sb.skills_dir = sb.root / "home", sb.root / "bin", sb.root / "skills"
        sb.global_wiki, sb.projects_dir, sb.launcher = sb.root / "global", sb.root / "projects", sb.bin / "shapa"
        sb.python, sb.seed_commit, sb.code = sys.executable, {}, REPO
        return sb

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    # ---- wiki state --------------------------------------------------------------------------

    def snapshot(self, project: str | None = None) -> dict:
        snap = {"global": read_wiki(self.global_wiki)}
        if project:
            snap["repo"] = read_wiki(self.repo_wiki(project))
        return snap

    def events(self, project: str | None = None, kind: str | None = None) -> list[dict]:
        out = metric_events(self.global_wiki, kind)
        if project:
            out += metric_events(self.repo_wiki(project), kind)
        return sorted(out, key=lambda e: (e["ts"], e["id"]))


def _ro(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    # immutable=0 + a copy would lose WAL pages; a read-only URI sees them.
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _h(*parts: object) -> str:
    return hashlib.sha256("\n".join(str(p) for p in parts).encode()).hexdigest()[:12]


def read_wiki(wiki: Path) -> dict:
    """Every row of one wiki database: ``rows`` (M/R/I), ``items`` (ledger F/J/T), ``docs``, ``tombstones``,
    ``links``. Each record carries its tags and a content ``rev`` (changes when the text or status does)."""
    out: dict = {"rows": {}, "items": {}, "docs": {}, "tombstones": {}, "links": []}
    conn = _ro(wiki / "shapa.db")
    if conn is None:
        return out
    try:
        tags: dict[str, list[str]] = {}
        for r in conn.execute("SELECT id, tag FROM tags"):
            tags.setdefault(r["id"], []).append(r["tag"])
        for r in conn.execute("SELECT id, kind, alias, summary, body, source, session, hash, created, updated FROM mri"):
            out["rows"][r["id"]] = {**dict(r), "tags": sorted(tags.get(r["id"], [])),
                                    "rev": _h(r["summary"], r["body"], sorted(tags.get(r["id"], [])))}
        for r in conn.execute("SELECT id, kind, parent, title, body, status, closed_reason, alias, claimed_by, "
                              "created, updated, closed FROM items"):
            out["items"][r["id"]] = {**dict(r), "tags": sorted(tags.get(r["id"], [])),
                                     "rev": _h(r["title"], r["body"], r["status"])}
        for r in conn.execute("SELECT id, alias, title, body, source, hash, created, updated FROM docs"):
            out["docs"][r["id"]] = {**dict(r), "tags": sorted(tags.get(r["id"], [])),
                                    "rev": _h(r["title"], r["body"])}
        for r in conn.execute("SELECT id, kind, created, deleted_at, uid FROM tombstones"):
            out["tombstones"][r["id"]] = dict(r)
        out["links"] = [tuple(r) for r in conn.execute("SELECT src, dst, rel FROM links")]
    finally:
        conn.close()
    return out


def diff(before: dict, after: dict) -> dict:
    """What a session did to the wikis, per wiki: records ``added``, ``changed`` (rev differs), ``removed``
    (gone, with the tombstone when one was written) and new links."""
    res: dict = {}
    for wiki in after:
        b, a = before.get(wiki) or {}, after[wiki]
        w: dict = {}
        for table in ("rows", "items", "docs"):
            old, new = b.get(table, {}), a.get(table, {})
            w[table] = {
                "added": {k: v for k, v in new.items() if k not in old},
                "changed": {k: {"from": old[k], "to": v} for k, v in new.items() if k in old and old[k]["rev"] != v["rev"]},
                "removed": {k: v for k, v in old.items() if k not in new},
            }
        w["tombstones"] = {k: v for k, v in a.get("tombstones", {}).items() if k not in b.get("tombstones", {})}
        w["links"] = [l for l in a.get("links", []) if l not in set(b.get("links", []))]
        res[wiki] = w
    return res


def metric_events(wiki: Path, kind: str | None = None) -> list[dict]:
    conn = _ro(wiki / ".shapa-index.db")
    if conn is None:
        return []
    try:
        sql = "SELECT id, ts, kind, session, ref, val, data FROM m_events"
        args: tuple = ()
        if kind:
            sql += " WHERE kind = ?"
            args = (kind,)
        return [{**dict(r), "wiki": wiki.name} for r in conn.execute(sql, args)]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


# ---- the machine side of a session: processes, stub dirs, scratch (read only) ------------------------------

def processes_in(root: Path) -> list[dict]:
    """This user's live processes whose working directory is inside *root*, from /proc: ``pid``, ``cwd``,
    ``argv``. The test's own process is left out; a zombie has no readable working directory and is not listed."""
    out = []
    me = os.getpid()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            cwd = os.readlink(entry / "cwd")
            argv = [a.decode(errors="replace") for a in (entry / "cmdline").read_bytes().split(b"\0") if a]
        except OSError:
            continue
        if Path(cwd).is_relative_to(root):
            out.append({"pid": int(entry.name), "cwd": cwd, "argv": argv})
    return out


def stub_dirs(project: Path) -> list[str]:
    """Sandbox stub leftovers under a project (walks no symlink): empty ``.claude`` dirs, HEAD-less empty ``.git``
    dirs and empty ``!``-named entries, as paths relative to the project."""
    found = []
    for dirpath, dirnames, filenames in os.walk(project, followlinks=False):
        if ".git" in dirnames and (Path(dirpath) == project):
            dirnames.remove(".git")           # the project's own repository is never a stub
        for name in dirnames + filenames:
            p = Path(dirpath, name)
            if p.is_symlink():
                continue
            if name in (".claude", ".git") or name.startswith("!"):
                empty = all(f.stat().st_size == 0 for f in p.rglob("*") if f.is_file()) if p.is_dir() else (
                    p.stat().st_size == 0)
                if empty and not (name == ".git" and (p / "HEAD").exists()):
                    found.append(str(p.relative_to(project)))
    return sorted(found)


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
