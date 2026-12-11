"""``shapa classify`` - give every rule, memory, skill and workflow its action, service and folder scopes.

Run by ``shapa update`` (step ``classify``) on every trusted wiki, and by hand. It only ADDS tags, through the privileged
local ``db.retag`` (so every guard of the tag writer still applies), never changes a text, never deletes or drops a
record, and writes nothing when nothing changes (a second run is a no-op). No model is called.

What it looks at: rules and memories (summary and the start of the body), the ACTIVE version of each skill (its name and
description) and workflow (its name and checklist), of one wiki; never a record at stage 0 (the operator's baseline: the
session start already carries it), an issue, a task or a plain document.

``action:NAME`` for a record with no action tag: the text is scored against the fixed description of each action
(:data:`ACTION_TEXT`) with BM25 (``shapa/bm25.py``, the engine's one implementation) and, when ``[semantic]`` is installed, by
cosine of vectors. The best action is assigned only when ALL of these hold: it shares at least :data:`MIN_WORDS` distinct
words with its description, its BM25 score is at least :data:`FLOOR`, it beats the second best by the factor
:data:`MARGIN`, and, with vectors, the nearest description by cosine is the same action. Anything else is UNCLEAR: left
as it is and reported with the reason, never guessed.

``folder:PATH`` and ``service:NAME`` for a record with neither: only from evidence in the text. A repo-relative path the
text names that exists in the wiki's checkout (a file's folder, or a folder) is a folder (at most :data:`MAX_FOLDERS` of
them; more is a broad rule, reported as unclear), and the service of that path (``scope.service_of``) a service. A path that
does not exist, points outside the repo, is a URL or is a symlink is no evidence. A global wiki has no checkout, so it gets
actions only.

Stage: a rule or memory keeps the stage it has or none; stage 0 is never invented. The version of a skill or workflow that
replaced another keeps what the old one carried (action, service, folder and a stage above 0), when the new one has none
of that family; a baseline stage is only reported (``shapa stage set`` is the operator's).

CLI::

    shapa classify [--dry-run] [--json] [--scope global|repo|all] [--wiki PATH]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path

from shapa import bm25, config, db

#: The fixed description of each action, the text a record is scored against. One list, in the order of :data:`db.ACTIONS`.
ACTION_TEXT = {
    "build": "build builds compile compiler bundle bundler install dependencies package lockfile typecheck typescript "
             "transpile artifacts toolchain implement implementation refactor module function code edit feature",
    "review": "review reviews reviewer diff pull request feedback approve comments audit inspect blame changes critique findings",
    "test": "test tests testing unit integration suite pytest vitest coverage assertion fixture failing flaky regression "
            "verify verification check",
    "deploy": "deploy deploys deployment release publish ship production staging rollout rollback worker cloudflare wrangler "
              "migrate infrastructure environment secrets",
    "commit": "commit commits git branch merge push rebase message squash tag pull history conventional",
    "research": "research investigate search lookup documentation sources browse compare evidence docs links web fetch read source",
    "write": "write writing prose documentation readme copy wording sentences paragraphs summary tone words text style",
    "plan": "plan planning design architecture options decide scope roadmap breakdown tasks priorities approach strategy spec",
}
FLOOR = 3.0        # BM25 score the best action must reach
MARGIN = 1.5       # ... and its lead over the second best
MIN_WORDS = 2      # distinct words the text shares with the best action's description
EVIDENCE_LEAD = 3  # ... and at least this many times the distinct words of any other action
MAX_FOLDERS = 3    # folders one record may be scoped to by evidence
TEXT_MAX = 1500    # characters of a body scored
SCAN_MAX = 20000   # characters of a text scanned for paths
_PATH = re.compile(r"(?<![\w./:@~-])((?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*)")

assert tuple(ACTION_TEXT) == db.ACTIONS


@dataclass
class Change:
    id: str
    wiki: str
    added: list[str]
    why: str
    text: str


@dataclass
class Unclear:
    id: str
    wiki: str
    reason: str
    text: str


@dataclass
class Report:
    wiki: str
    scanned: int = 0
    changes: list[Change] = field(default_factory=list)
    unclear: list[Unclear] = field(default_factory=list)
    refused: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"wiki": self.wiki, "scanned": self.scanned,
                "changes": [{"id": c.id, "added": c.added, "why": c.why, "text": c.text} for c in self.changes],
                "unclear": [{"id": u.id, "reason": u.reason, "text": u.text} for u in self.unclear], "refused": self.refused}


# --- the score ---------------------------------------------------------------------------------------------

_DOCS = {a: bm25.words(t) for a, t in ACTION_TEXT.items()}
_VECTORS: dict[str, list[float]] = {}


def _nearest_by_vector(text: str) -> str | None:
    """The action whose description is nearest to *text* by cosine, or ``None`` without ``[semantic]``."""
    try:
        from shapa import embed

        if not embed.available():
            return None
        if not _VECTORS:
            for a, t in ACTION_TEXT.items():
                _VECTORS[a] = embed.embed_one(t)
        vec = embed.embed_one(text)
        return max(_VECTORS, key=lambda a: (embed.cosine(vec, _VECTORS[a]), a))
    except Exception:
        return None


def score(text: str, vectors: bool = True) -> tuple[str | None, str]:
    """``(action, why)`` for *text*: the action when the five conditions of the module text hold, else ``None`` and the reason."""
    text = str(text or "")[:SCAN_MAX]
    query = bm25.words(text)
    if not query:
        return None, "no word that names an action"
    scores = bm25.bm25_scores(text, _DOCS)
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    (best, s1), (_, s2) = ranked[0], ranked[1]
    shared = [w for w in dict.fromkeys(query) if w in set(_DOCS[best])]
    if len(shared) < MIN_WORDS:
        return None, f"too little evidence: {len(shared)} word(s) of {best}" if shared else "no word that names an action"
    if s1 < FLOOR:
        return None, f"weak: {best} scores {s1:.1f}, under {FLOOR}"
    if s2 > 0 and s1 < s2 * MARGIN:
        runner = ranked[1][0]
        return None, f"ambiguous: {best} and {runner} are too close ({s1:.1f} against {s2:.1f})"
    # a text that names another action as well is about more than one: the best must have at least EVIDENCE_LEAD times the
    # distinct words of any other action's description (a lone word of another action is enough to refuse a thin lead)
    qset = set(query)
    for other, doc in _DOCS.items():
        n = len(qset & set(doc))
        if other != best and n and len(shared) < EVIDENCE_LEAD * n:
            return None, f"mixed: {best} ({len(shared)} words) and {other} ({n} word{'s' if n != 1 else ''})"
    if vectors:
        near = _nearest_by_vector(text)
        if near is not None and near != best:
            return None, f"words say {best}, meaning says {near}"
    return best, "matches: " + ", ".join(shared[:6])


# --- evidence of a folder and a service ---------------------------------------------------------------------

def checkout_of(wiki_path) -> Path | None:
    """The checkout a repo wiki belongs to: its parent, when that holds a ``.git``; the global wiki has none."""
    p = Path(wiki_path)
    if p.name in config.WIKI_DIRNAMES and (p.parent / ".git").exists():
        return p.parent
    return None


def mentioned_folders(text: str, root: Path) -> list[str]:
    """The folders a text names by an existing repo-relative path, in the order they appear."""
    out: list[str] = []
    for m in _PATH.finditer(str(text or "")[:SCAN_MAX]):
        raw = m.group(1).rstrip(".,;:)").strip("/")
        if not raw or raw.startswith(("http", ".git", ".shapa")) or any(p in ("", ".", "..") for p in raw.split("/")):
            continue
        target = root.joinpath(*raw.split("/"))
        try:
            if target.is_symlink() or any(root.joinpath(*raw.split("/")[:i]).is_symlink() for i in range(1, len(raw.split("/")))):
                continue
            if target.is_dir():
                folder = raw
            elif target.is_file():
                folder = "/".join(raw.split("/")[:-1])
            else:
                continue
        except OSError:
            continue
        if folder and db._FOLDER_RE.fullmatch(folder) and len(db.FOLDER_PREFIX + folder) <= 80 and folder not in out:
            out.append(folder)
    return out


# --- the records ---------------------------------------------------------------------------------------------------

@dataclass
class Item:
    id: str
    kind: str          # rule | memory | skill | workflow
    text: str
    tags: list[str]
    name: str = ""
    version: int = 0


def _skill_workflow_items(conn: sqlite3.Connection) -> tuple[list[Item], dict[str, list[tuple[int, str, list[str]]]]]:
    """The ACTIVE version of every skill and workflow, and every version's ``(number, id, tags)`` by ``kind:name``."""
    items: list[Item] = []
    versions: dict[str, list[tuple[int, str, list[str]]]] = {}
    ids = [r[0] for r in conn.execute("SELECT DISTINCT id FROM tags WHERE tag IN (?, ?) AND id >= 'D' AND id < 'E'",
                                      (db.SKILL_TAG, db.WORKFLOW_TAG))]
    for rid in ids:
        tags = db._tags_of(conn, rid)
        what = "workflow" if db.WORKFLOW_TAG in tags else "skill"
        prefix = "workflow:" if what == "workflow" else "skill:"
        name = next((t[len(prefix):] for t in tags if t.startswith(prefix)), "")
        ver = next((t[2:] for t in tags if t.startswith("v:")), "")
        if not name or not ver.isdigit():
            continue
        versions.setdefault(f"{what}:{name}", []).append((int(ver), rid, tags))
        if "status:active" not in tags:
            continue
        doc = db.get_doc(conn, rid)
        if doc is None:
            continue
        if what == "skill":
            from shapa import skills

            fields, _ = skills._split(doc.body)
            text = f"{name.replace('-', ' ')}. {skills._description(fields.get('description', ''))}"
        else:
            text = f"{name.replace('-', ' ')}\n" + "\n".join(doc.body.splitlines()[:40])
        items.append(Item(rid, what, text[:TEXT_MAX], tags, name, int(ver)))
    return items, versions


def _items(conn: sqlite3.Connection) -> tuple[list[Item], dict]:
    out: list[Item] = []
    for r in db.rows(conn):
        if r.kind in ("R", "M"):
            out.append(Item(r.id, db.KIND_NAMES[r.kind], f"{r.summary}\n{r.body[:TEXT_MAX]}", list(r.tags)))
    more, versions = _skill_workflow_items(conn)
    return out + more, versions


def _short(text: str) -> str:
    return " ".join(str(text).split())[:70]


def classify_conn(conn: sqlite3.Connection, label: str, checkout: Path | None, *, dry_run: bool = False,
                  vectors: bool = True) -> Report:
    """Classify one open wiki database. With *dry_run* nothing is written and the report says what would be."""
    rep = Report(label)
    items, versions = _items(conn)
    for it in items:
        if f"{db.STAGE_PREFIX}0" in it.tags:
            continue
        rep.scanned += 1
        add: list[str] = []
        why: list[str] = []
        have = db.scope_tags_of(it.tags)
        # --- carried from the version this one replaced (a skill or a workflow only)
        if it.kind in ("skill", "workflow"):
            older = [v for v in versions.get(f"{it.kind}:{it.name}", []) if v[0] < it.version]
            if older:
                prev_n, _, prev_tags = max(older)
                prev = db.scope_tags_of(prev_tags)
                for fam, prefix in (("action", db.ACTION_PREFIX), ("service", db.SERVICE_PREFIX), ("folder", db.FOLDER_PREFIX)):
                    if prev[fam] and not have[fam]:
                        add += [prefix + v for v in prev[fam]]
                        have[fam] = prev[fam]
                        why.append(f"kept from v{prev_n}")
                if db.stage_of(prev_tags) not in (None, 0) and db.stage_of(it.tags) is None:
                    add.append(f"{db.STAGE_PREFIX}{db.stage_of(prev_tags)}")
                    why.append(f"stage kept from v{prev_n}")
                elif db.stage_of(prev_tags) == 0 and db.stage_of(it.tags) is None and db.STAGE_PROPOSED not in it.tags:
                    rep.unclear.append(Unclear(it.id, label, f"v{prev_n} was baseline (stage 0): `shapa stage set {it.id} 0` is the operator's", _short(it.text)))
        # --- the action
        if not have["action"]:
            action, reason = score(it.text, vectors)
            if action:
                add.append(db.ACTION_PREFIX + action)
                why.append(reason)
            else:
                rep.unclear.append(Unclear(it.id, label, reason, _short(it.text)))
        # --- the folders and the service, from evidence in the text
        if checkout is not None and not have["folder"] and not have["service"]:
            from shapa import scope

            folders = mentioned_folders(it.text, checkout)
            if len(folders) > MAX_FOLDERS:
                rep.unclear.append(Unclear(it.id, label, f"names {len(folders)} folders: too broad to scope", _short(it.text)))
            elif folders:
                svcs = []
                for f in folders:
                    s = scope.service_of(f + "/x", checkout)
                    if s and s not in svcs:
                        svcs.append(s)
                add += [db.FOLDER_PREFIX + f for f in folders] + [db.SERVICE_PREFIX + s for s in svcs]
                why.append("names " + ", ".join(folders))
        add = [t for t in dict.fromkeys(add) if t not in it.tags]
        if not add:
            continue
        change = Change(it.id, label, add, "; ".join(why), _short(it.text))
        if not dry_run:
            try:
                db.retag(conn, it.id, add=add, privileged=True)
            except db.LedgerError as exc:
                rep.refused.append({"id": it.id, "wanted": add, "reason": str(exc)[:160]})
                continue
        rep.changes.append(change)
    return rep


def classify_wiki(path, *, dry_run: bool = False, label: str | None = None, vectors: bool = True) -> Report:
    """Classify the wiki at *path* (a ``.shapa`` or ``shapa`` directory, or the global wiki)."""
    p = Path(path)
    conn = db.connect(p)
    try:
        return classify_conn(conn, label or p.name, checkout_of(p), dry_run=dry_run, vectors=vectors)
    finally:
        conn.close()


def render(rep: Report, *, unclear_shown: int = 12) -> list[str]:
    lines = [f"{c.wiki} {c.id} +{' +'.join(c.added)}  ({c.why})  {c.text}" for c in rep.changes]
    lines += [f"{rep.wiki} {r['id']} refused: {r['reason']}" for r in rep.refused]
    for u in rep.unclear[:unclear_shown]:
        lines.append(f"{u.wiki} {u.id} unclear: {u.reason}  {u.text}")
    if len(rep.unclear) > unclear_shown:
        lines.append(f"{rep.wiki} ... and {len(rep.unclear) - unclear_shown} more unclear (all of them with --json)")
    lines.append(f"{rep.wiki}: {rep.scanned} scanned, {len(rep.changes)} changed, {len(rep.unclear)} unclear, {len(rep.refused)} refused")
    return lines


def run_classify(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="shapa classify", description="Give every rule, memory, skill and workflow its action, "
                                "service and folder scopes; unclear ones are reported and left.")
    p.add_argument("--cwd", default=None)
    p.add_argument("--dry-run", action="store_true", dest="dry_run", help="say what would change, write nothing")
    p.add_argument("--json", action="store_true")
    p.add_argument("--scope", choices=["global", "repo", "all"], default="all")
    p.add_argument("--wiki", action="append", default=None, help="a wiki directory (instead of the ones in scope)")
    args = p.parse_args(argv)
    if args.wiki:
        targets = [(Path(w), Path(w).name) for w in args.wiki]
    else:
        targets = [(Path(wr.path), wr.kind) for wr in config.wiki_roots(args.cwd)
                   if wr.kind in ("global", "repo") and args.scope in ("all", wr.kind) and db.exists(wr.path)]
    reports = [classify_wiki(path, dry_run=args.dry_run, label=label) for path, label in targets]
    if args.json:
        print(json.dumps({"dry_run": args.dry_run, "wikis": [r.as_dict() for r in reports]}, indent=2))
    else:
        for r in reports:
            for line in render(r):
                print(("would " if args.dry_run and not line.startswith(f"{r.wiki}:") and " unclear" not in line and " refused" not in line
                       and "... and" not in line else "") + line)
        if not reports:
            print("no wiki to classify")
    return 0


def main(argv: list[str] | None = None) -> None:
    from shapa.ledger import run

    run(run_classify, list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    main()
