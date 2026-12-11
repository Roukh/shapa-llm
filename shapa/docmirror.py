"""``shapa doc mirror`` - one wiki document (by alias) and one file of the repo kept as the same text.

Use it where a list has two homes that must not drift: the wiki document is what a hosted agent device edits
(and every device syncs), the file is what the repo's own code or plugin reads. The mapping is one table of the
repo wiki, ``<repo wiki>/mirrors.toml``::

    [[mirror]]
    alias = "hook-types"
    file = "product/pkg/skills/write-script/hooks.md"

A run compares three things: the file, the document body and the BASE both had at the last mirror (their two
revs, kept in the wiki database's ``meta`` table under ``docmirror:<alias>``, so the base is committed with the
document it describes). A rev is the first 12 hex digits of SHA-256 over the text stripped of surrounding
whitespace, so equal text always has equal revs, on either side:

* only the file changed -> the document takes the file's text (a new rev);
* only the document changed -> the file is rewritten with the document's text;
* both changed to different text -> the NEWER edit wins (the file's mtime against the document's ``updated``;
  a tie goes to the document) and the loser's text is kept as a conflict copy, a document of its own
  (alias ``ALIAS.conflict.STAMP``), written before anything is overwritten, so no edit is ever silently lost;
* one side missing -> it is made from the other (a deleted file comes back, a deleted document is re-created);
* nothing changed -> nothing is written, not even the database.

The file is untrusted input: a path inside the repo only, no ``..``, no symlink in any component, no ``.git``
and not the wiki itself, a regular UTF-8 file of at most one document's size; it is read without following
links and replaced atomically. What goes into the wiki passes the FULL personal-data gate (an unprivileged
writer: the file may be edited by anyone), so a file holding personal data is refused and neither side changes.

Both directions run only from the repo's primary checkout on its default branch: a linked worktree or a feature
branch holds an older or unreviewed copy of the file, which must not overwrite the document, and a document
change must not be written into a branch's tree. Elsewhere every change is reported as skipped. Only text files
are mirrored (``TEXT_EXTENSIONS``), an executable file is refused and a written file never carries an exec bit. The automatic run (:func:`auto`, from ``shapa commit --hook`` at SessionStart and SessionEnd) is
bounded, never raises and prints nothing when nothing changed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from shapa import config, db

CONFIG_NAME = "mirrors.toml"
META_PREFIX = "docmirror:"
SOURCE = "docmirror"
ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
_PART_RE = re.compile(r"^[A-Za-z0-9_@+][A-Za-z0-9_@+.-]*$")
MAX_MIRRORS = 20
MAX_PATH = 240
TEXT_EXTENSIONS = (".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv")
AUTO_BUDGET_S = 4.0


class MirrorError(db.LedgerError):
    """A mirror that cannot run as asked; the message starts ``doc mirror:`` and names the cause."""

    def __init__(self, text: str):
        super().__init__(f"doc mirror: {text}")


@dataclass
class Result:
    alias: str
    file: str
    action: str = "unchanged"
    doc_id: str = ""
    doc_rev: str = ""
    file_rev: str = ""
    in_sync: bool = False
    conflict_copy: str = ""
    winner: str = ""
    error: str = ""
    detail: str = ""
    dry_run: bool = False

    @property
    def changed(self) -> bool:
        return self.action not in ("unchanged", "nothing", "skipped") and not self.error

    def as_dict(self) -> dict:
        return {"alias": self.alias, "file": self.file, "action": self.action, "doc_id": self.doc_id,
                "doc_rev": self.doc_rev, "file_rev": self.file_rev, "in_sync": self.in_sync,
                "conflict_copy": self.conflict_copy, "winner": self.winner, "error": self.error,
                "detail": self.detail, "dry_run": self.dry_run}

    def line(self) -> str:
        if self.error:
            return f"{self.alias}: {self.error}"
        if self.action == "skipped":
            return f"{self.alias}: skipped, {self.detail}"
        if self.conflict_copy:
            return (f"{self.alias}: CONFLICT, the {self.winner} edit won, the other kept as "
                    f"{self.conflict_copy}")
        return f"{self.alias}: {self.action} (rev {self.doc_rev or self.file_rev})"


def rev(text: str | None) -> str:
    """The rev of a text: 12 hex digits of its SHA-256, surrounding whitespace ignored; empty for no text."""
    if text is None:
        return ""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:12]


# --- the repo and the path -------------------------------------------------------------------------

def repo_dir(wiki_root) -> Path:
    return Path(os.path.realpath(wiki_root)).parent


def safe_path(wiki_root, rel: str) -> Path:
    """The absolute path of *rel* inside the repo of *wiki_root*, or :class:`MirrorError`. Checked on the
    names first (no absolute path, ``..``, odd characters, ``.git``, the wiki) and then on disk: no component
    that exists may be a symlink, and a file that exists must be a regular file."""
    if not isinstance(rel, str) or not rel or len(rel) > MAX_PATH or "\x00" in rel or "\\" in rel:
        raise MirrorError("the file must be a relative path of the repo (forward slashes, up to 240 characters)")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise MirrorError(f"{rel!r} is outside the repo: give a path relative to the repo's top level")
    parts = rel.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise MirrorError(f"{rel!r} is outside the repo: no empty, . or .. parts")
        if not _PART_RE.match(part):
            raise MirrorError(f"{rel!r}: {part!r} has characters a mirrored path may not carry "
                              "(letters, digits, _ @ + . - only)")
    if not parts[-1].lower().endswith(TEXT_EXTENSIONS):
        raise MirrorError(f"{rel!r}: only text files are mirrored ({', '.join(TEXT_EXTENSIONS)})")
    top = repo_dir(wiki_root)
    wiki_name = Path(os.path.realpath(wiki_root)).name
    if parts[0] in (".git", wiki_name) or ".git" in parts:
        raise MirrorError(f"{rel!r} is inside .git or the wiki itself: it cannot be mirrored")
    cur = top
    for i, part in enumerate(parts):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise MirrorError(f"cannot examine {rel!r}: {exc.strerror or exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise MirrorError(f"{rel!r} passes through a symlink ({'/'.join(parts[:i + 1])}): never followed")
        last = i == len(parts) - 1
        if last and not stat.S_ISREG(st.st_mode):
            raise MirrorError(f"{rel!r} is not a regular file")
        if last and st.st_mode & 0o111:
            raise MirrorError(f"{rel!r} is executable: an executable file is never mirrored")
        if not last and not stat.S_ISDIR(st.st_mode):
            raise MirrorError(f"{rel!r}: {'/'.join(parts[:i + 1])} is not a directory")
    target = top.joinpath(*parts)
    return target


def _read_file(path: Path) -> tuple[str, float] | None:
    """``(text, mtime)`` of the file, ``None`` when it does not exist. Never follows a symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise MirrorError(f"cannot read {path.name}: {exc.strerror or exc} (a symlink is never followed)") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MirrorError(f"{path.name} is not a regular file")
        if st.st_size > db.DOC_BODY_MAX:
            raise MirrorError(f"{path.name} is larger than {db.DOC_BODY_MAX} bytes")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            raw = fh.read(db.DOC_BODY_MAX + 1)
    finally:
        os.close(fd)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MirrorError(f"{path.name} is not valid UTF-8") from exc
    if "\x00" in text:
        raise MirrorError(f"{path.name} holds NUL bytes: not a text file")
    return text, st.st_mtime


def _write_file(path: Path, text: str, expect_rev: str | None) -> None:
    """Replace *path* with *text* atomically (a temp file beside it, then a rename). *expect_rev* is the rev the
    file was decided on: when the file changed since, nothing is written and the next run decides again."""
    now = _read_file(path)
    if (rev(now[0]) if now else "") != (expect_rev or ""):
        raise MirrorError(f"{path.name} changed while it was being mirrored: run again")
    if now and os.lstat(path).st_mode & 0o111:
        raise MirrorError(f"{path.name} is executable: an executable file is never mirrored")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".docmirror-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text.strip() + "\n")
        # never an exec bit (or setuid/setgid), whatever the old file had: the file is text for the repo to read
        os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode) & 0o666 if path.exists() else 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- the mapping -----------------------------------------------------------------------------------

def check_alias(alias: str) -> str:
    if not isinstance(alias, str) or not ALIAS_RE.match(alias):
        raise MirrorError(f"alias {alias!r}: lowercase letters, digits, . _ - only, up to 40 characters")
    return alias


def load_config(wiki_root) -> tuple[list[tuple[str, str]], list[str]]:
    """``([(alias, file), ...], warnings)`` from ``<wiki>/mirrors.toml``; an unreadable file or a bad entry is
    a warning, never an exception (the automatic run must not fail a session)."""
    path = Path(wiki_root) / CONFIG_NAME
    warnings: list[str] = []
    if not path.is_file() or path.is_symlink():
        return [], warnings
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return [], [f"{CONFIG_NAME} is unreadable: {type(exc).__name__}"]
    items = data.get("mirror", [])
    out: list[tuple[str, str]] = []
    aliases: set[str] = set()
    files: set[str] = set()
    for entry in items[:MAX_MIRRORS] if isinstance(items, list) else []:
        if not isinstance(entry, dict):
            continue
        alias, rel = entry.get("alias"), entry.get("file")
        try:
            check_alias(alias)
            safe_path(wiki_root, rel)
        except db.LedgerError as exc:
            warnings.append(str(exc))
            continue
        if alias in aliases or rel in files:
            warnings.append(f"doc mirror: {alias!r} or {rel!r} is listed twice in {CONFIG_NAME}: the first is used")
            continue
        aliases.add(alias)
        files.add(rel)
        out.append((alias, rel))
    return out, warnings


def save_mapping(wiki_root, alias: str, rel: str) -> None:
    """Add or replace the entry for *alias* in ``mirrors.toml`` (the caller has checked both values)."""
    current, _ = load_config(wiki_root)
    entries = [(a, f) for a, f in current if a != alias and f != rel] + [(alias, rel)]
    if len(entries) > MAX_MIRRORS:
        raise MirrorError(f"at most {MAX_MIRRORS} mirrors per wiki")
    text = "# written by `shapa doc mirror --save`: one wiki document kept equal to one file of the repo\n"
    for a, f in entries:
        text += f"\n[[mirror]]\nalias = {json.dumps(a)}\nfile = {json.dumps(f)}\n"
    path = Path(wiki_root) / CONFIG_NAME
    if path.is_symlink():
        raise MirrorError(f"{CONFIG_NAME} is a symlink: never followed")
    # mkstemp: a fresh O_EXCL file, so a symlink planted at a fixed temp name is never written through
    fd, tmp = tempfile.mkstemp(prefix=".mirrors-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- the base --------------------------------------------------------------------------------------

def _load_state(conn, alias: str) -> dict | None:
    r = conn.execute("SELECT value FROM meta WHERE key = ?", (META_PREFIX + alias,)).fetchone()
    if not r:
        return None
    try:
        data = json.loads(r[0])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _save_state(conn, alias: str, rel: str, doc_id: str, file_rev: str, doc_rev: str) -> None:
    value = json.dumps({"file": rel, "doc": doc_id, "uid": db.uid_of(conn, doc_id) or "", "file_rev": file_rev,
                        "doc_rev": doc_rev, "synced": db.now_iso()}, sort_keys=True)
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (META_PREFIX + alias, value))


# --- one mirror ------------------------------------------------------------------------------------

def _title_of(text: str, alias: str) -> str:
    for line in text.strip().splitlines()[:30]:
        if line.startswith("# "):
            return line[2:].strip() or alias
    return alias


def _stamp(now: datetime) -> str:
    return now.strftime("%Y%m%d%H%M%S")


def _keep_copy(conn, alias: str, text: str, side: str, now: datetime) -> str:
    """The losing text as a document of its own, FIRST (a refusal here stops the whole mirror). Returns its alias."""
    stamp = _stamp(now)
    for n in range(0, 50):
        suffix = stamp if n == 0 else f"{stamp}-{n}"
        copy_alias = f"{alias}.conflict.{suffix}"
        if conn.execute("SELECT 1 FROM docs WHERE alias = ?", (copy_alias,)).fetchone():
            continue
        db.add_doc(conn, f"{alias} conflict copy ({side} text, {suffix})", text,
                   tags=[f"project:{alias}-conflict-{suffix}"], alias=copy_alias, source=SOURCE + ":conflict",
                   now=now, privileged=False)
        return copy_alias
    raise MirrorError("too many conflict copies of one second")


def _file_side_allowed(top: Path) -> str:
    """``""`` when the file may be read into the wiki here, else the reason it may not."""
    from shapa import commit, ledger

    if not (top / ".git").is_dir():
        return "this is a linked worktree or has no .git directory: the primary checkout mirrors file edits"
    if commit._mid_operation(top / ".git"):
        return "a merge, rebase or similar is in progress"
    branch = commit._git(top, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
    base = ledger.default_branch(top)
    if not branch or branch != base:
        return f"HEAD is {branch or '(detached)'}, not the default branch {base}: file edits are mirrored from there"
    return ""


def sync_one(conn, wiki_root, alias: str, rel: str, *, dry_run: bool = False,
             now: datetime | None = None, file_side: bool | None = None) -> Result:
    """Mirror one alias with one file; see the module text. *file_side* overrides the primary-checkout test."""
    now = now or datetime.now(timezone.utc)
    res = Result(alias, rel, dry_run=dry_run)
    check_alias(alias)
    path = safe_path(wiki_root, rel)
    top = repo_dir(wiki_root)

    with db.write(conn):
        doc = db.get_doc(conn, alias)
        if doc is not None:
            if doc.alias != alias or any(t in db.RESERVED_DOC_TAGS for t in doc.tags):
                raise MirrorError(f"{alias!r} names a focus, skill or node document: not mirrored")
        got = _read_file(path)
        text = got[0].strip() if got else None
        file_mtime = got[1] if got else 0.0
        if text == "":
            raise MirrorError(f"{rel} is empty: nothing is mirrored from or over an empty file")
        fr = rev(text) if text is not None else ""
        dr = rev(doc.body) if doc is not None else ""
        if doc is not None and not doc.body.strip():
            raise MirrorError(f"document {alias!r} is empty: nothing is mirrored from or over an empty document")
        state = _load_state(conn, alias)
        res.doc_id = doc.id if doc else ""

        def done(action: str, doc_after=None, *, save: bool = True, file_text: str | None = None,
                 file_expect: str | None = None) -> Result:
            res.action = action
            if dry_run:
                res.doc_rev, res.file_rev = dr, fr
                res.in_sync = bool(dr) and dr == fr
                return res
            d = doc_after if doc_after is not None else doc
            res.doc_id = d.id if d else res.doc_id
            new_doc_rev = rev(d.body) if d is not None else ""
            new_file_rev = rev(file_text) if file_text is not None else fr
            if save and d is not None:
                _save_state(conn, alias, rel, d.id, new_file_rev, new_doc_rev)
            if file_text is not None:  # last, so a failed file write rolls the database back
                _write_file(path, file_text, file_expect)
            res.doc_rev, res.file_rev = new_doc_rev, new_file_rev
            res.in_sync = bool(new_doc_rev) and new_doc_rev == new_file_rev
            return res

        if text is None and doc is None:
            return done("nothing", save=False)
        if doc is None:
            reason = _gate(file_side, top)
            if reason:
                return _skip(res, reason, fr, dr)
            if dry_run:
                return done("created-doc")
            new_id = db.add_doc(conn, _title_of(text, alias), text, tags=[f"project:{alias}"], alias=alias,
                                source=SOURCE, now=now, privileged=False)
            return done("created-doc", db.get_doc(conn, new_id))
        if text is None:
            reason = _gate(file_side, top)
            if reason:
                return _skip(res, reason, fr, dr)
            if dry_run:
                return done("created-file")
            return done("created-file", file_text=doc.body, file_expect="")
        if fr == dr:
            if state and state.get("file_rev") == fr and state.get("doc_rev") == dr and state.get("doc") == doc.id:
                return done("unchanged", save=False)
            return done("adopted", save=not dry_run)
        file_changed = state is None or fr != state.get("file_rev")
        doc_changed = state is None or dr != state.get("doc_rev") or doc.id != state.get("doc")
        if not file_changed and not doc_changed:
            return done("unchanged", save=False)  # the text differs only by what the gate masked: stable
        if doc_changed and not file_changed:
            reason = _gate(file_side, top)
            if reason:
                return _skip(res, reason, fr, dr)
            if dry_run:
                return done("wrote-file")
            return done("wrote-file", file_text=doc.body, file_expect=fr)
        reason = _gate(file_side, top)
        if reason:
            return _skip(res, reason, fr, dr)
        if not doc_changed:
            if dry_run:
                return done("updated-doc")
            updated = db.update_doc(conn, doc.id, body=text, privileged=False)
            return done("updated-doc", updated)
        # both changed: the newer edit wins, the other is kept first
        doc_time = db._parse_iso(doc.updated)
        file_time = datetime.fromtimestamp(file_mtime, timezone.utc).replace(microsecond=0)
        file_wins = doc_time is not None and file_time > doc_time
        res.winner = "file" if file_wins else "document"
        if dry_run:
            res.conflict_copy = "(would be kept)"
            return done("conflict")
        if file_wins:
            res.conflict_copy = _keep_copy(conn, alias, doc.body, "document", now)
            updated = db.update_doc(conn, doc.id, body=text, privileged=False)
            return done("conflict", updated)
        res.conflict_copy = _keep_copy(conn, alias, text, "file", now)
        return done("conflict", file_text=doc.body, file_expect=fr)


def _gate(file_side: bool | None, top: Path) -> str:
    if file_side is True:
        return ""
    if file_side is False:
        return "this checkout does not mirror (the primary checkout on its default branch does)"
    return _file_side_allowed(top)


def _skip(res: Result, reason: str, fr: str, dr: str) -> Result:
    res.action = "skipped"
    res.detail = reason
    res.doc_rev, res.file_rev, res.in_sync = dr, fr, bool(dr) and dr == fr
    return res


# --- many ------------------------------------------------------------------------------------------

def run_all(wiki_root, *, only: str | None = None, extra: tuple[str, str] | None = None, dry_run: bool = False,
            deadline: float | None = None, file_side: bool | None = None) -> list[Result]:
    """Run every mapping of *wiki_root* (or just *only*; *extra* is one not saved yet). A failing mirror is its
    own result with ``error`` set; the others still run."""
    pairs, warnings = load_config(wiki_root)
    if extra:
        pairs = [p for p in pairs if p[0] != extra[0] and p[1] != extra[1]] + [extra]
    if only:
        pairs = [p for p in pairs if p[0] == only]
    out: list[Result] = []
    if not pairs:
        return out
    conn = db.connect(wiki_root, busy_ms=1000 if deadline is not None else None)
    if conn is None:
        raise MirrorError(f"{wiki_root} has no database yet")
    try:
        for alias, rel in pairs:
            if deadline is not None and time.monotonic() > deadline:
                break
            try:
                out.append(sync_one(conn, wiki_root, alias, rel, dry_run=dry_run, file_side=file_side))
            except db.LedgerError as exc:
                out.append(Result(alias, rel, error=str(exc).removeprefix("doc mirror: "), dry_run=dry_run))
            except OSError as exc:
                out.append(Result(alias, rel, error=f"{exc.strerror or type(exc).__name__}", dry_run=dry_run))
    finally:
        conn.close()
    return out


def auto(cwd=None, *, budget: float = AUTO_BUDGET_S) -> list[Result]:
    """The quiet, bounded run of ``shapa commit --hook``: every mapping of the repo wiki, only when the repo wiki
    has a ``mirrors.toml`` and a database. Never raises."""
    out: list[Result] = []
    try:
        deadline = time.monotonic() + budget
        for wr in config.wiki_roots(cwd):
            if wr.kind != "repo":
                continue
            root = Path(wr.path)
            if not (root / CONFIG_NAME).is_file() or not db.exists(root):
                continue
            out.extend(run_all(root, deadline=deadline))
    except Exception:
        pass
    return out
