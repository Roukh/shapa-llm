"""``shapa scope`` - where a rule, memory, skill version or workflow applies.

A scope is a tag, and a record may carry several: ``action:NAME`` (what an agent is doing, NAME one of
:data:`shapa.db.ACTIONS`), ``service:NAME`` (a service folder of the repo) and ``folder:PATH`` (repo-relative);
``project:KEY`` is the project scope that already existed. The tags are guarded in ``db.check_scope_tags``;
this module is the one record-level change (the classifier in ``shapa/classify.py`` writes through it too).

CLI::

    shapa scope add ID action|service|folder VALUE [--scope global|repo]
    shapa scope drop ID action|service|folder VALUE [--scope ...]
    shapa scope list [--scope ...] [--json]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from shapa import db
from shapa.ledger import _connect, _subcommand_adder, run, scoped_root

FAMILIES = {"action": db.ACTION_PREFIX, "service": db.SERVICE_PREFIX, "folder": db.FOLDER_PREFIX}


def _resolve(conn: sqlite3.Connection, ident: str) -> str:
    """The id behind *ident*: a row or document id or alias, or ``skill:NAME`` (its active version)."""
    from shapa import stages

    return stages._resolve(conn, ident)


def tag_of(family: str, value: str) -> str:
    if family not in FAMILIES:
        raise db.LedgerError(f"a scope is one of {', '.join(FAMILIES)} (got {family!r})")
    return FAMILIES[family] + str(value or "").strip()


def add_scope(conn: sqlite3.Connection, ident: str, family: str, value: str, *, privileged: bool = True) -> str:
    """Give a record one more scope tag (an existing one is kept); returns its id."""
    tag = tag_of(family, value)
    rid = _resolve(conn, ident)
    if not db.takes_scope(rid[:1], db._tags_of(conn, rid)):
        raise db.LedgerError("a scope applies to rules, memories, skill versions and workflows only")
    db.retag(conn, rid, add=[tag], privileged=privileged)
    return rid


def drop_scope(conn: sqlite3.Connection, ident: str, family: str, value: str, *, privileged: bool = True) -> str:
    tag = tag_of(family, value)
    rid = _resolve(conn, ident)
    db.retag(conn, rid, drop=[tag], privileged=privileged)
    return rid


def _summary(conn: sqlite3.Connection, rid: str) -> str:
    if rid[:1] == db.DOC_KIND:
        d = db.get_doc(conn, rid)
        return d.title if d else ""
    r = conn.execute("SELECT summary FROM mri WHERE id = ?", (rid,)).fetchone()
    return r[0] if r else ""


def listing(conn: sqlite3.Connection) -> dict:
    """Every record that carries a scope tag, with its scopes."""
    ids: dict[str, list[str]] = {}
    for prefix in FAMILIES.values():
        for rid, tag in conn.execute("SELECT id, tag FROM tags WHERE tag >= ? AND tag < ?",
                                     (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1))):
            ids.setdefault(rid, []).append(tag)
    records = [{"id": rid, "scopes": sorted(tags), "summary": _summary(conn, rid)} for rid, tags in ids.items()]
    records.sort(key=lambda r: ("RMD".find(r["id"][:1]), int(r["id"][1:] or 0)))
    return {"actions": list(db.ACTIONS), "records": records}


def run_scope(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="shapa scope", description="Where a rule, memory, skill or workflow applies: "
                                "an action, a service or a folder.")
    p.add_argument("--cwd", default=None)
    sub = p.add_subparsers(dest="cmd")
    add = _subcommand_adder(sub)
    scope_kw = dict(choices=["repo", "global"], default="global")
    for name, text in (("add", "give a record one more scope"), ("drop", "take one scope off a record")):
        c = add(name, help=text)
        c.add_argument("id")
        c.add_argument("family", choices=list(FAMILIES))
        c.add_argument("value")
        c.add_argument("--scope", **scope_kw)
    ls = add("list", help="the records that carry a scope")
    ls.add_argument("--scope", **scope_kw)
    ls.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    cmd = args.cmd or "list"
    conn = _connect(scoped_root(getattr(args, "scope", "global"), args.cwd))
    try:
        if cmd == "add":
            print(f"{add_scope(conn, args.id, args.family, args.value)} {tag_of(args.family, args.value)}")
        elif cmd == "drop":
            print(f"{drop_scope(conn, args.id, args.family, args.value)} dropped {tag_of(args.family, args.value)}")
        else:
            data = listing(conn)
            if getattr(args, "json", False):
                print(json.dumps(data, indent=2))
            else:
                for r in data["records"]:
                    print(f"{r['id']} {' '.join(r['scopes'])} {r['summary']}")
                if not data["records"]:
                    print("no record carries a scope")
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> None:
    run(run_scope, list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    main()
