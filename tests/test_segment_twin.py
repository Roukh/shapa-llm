"""The Worker's segment starts (hosted/src/segment.ts) and the local engine's (shapa/segment.py) pick the same records in the same order.

``hosted/test/segment-cases.json`` holds the records and the expected order; this replays it through ``segment.collect``, and
``hosted/test/session-segments.test.ts`` replays it through the Worker's ``session_start`` with a role and a service."""

import json
import re
from pathlib import Path

import pytest

from shapa import config, db, segment, skills, workflow

CASES = json.loads((Path(__file__).resolve().parent.parent / "hosted" / "test" / "segment-cases.json").read_text(encoding="utf-8"))
KEY = "demo"
TOKEN = re.compile(r"\b[GR]-[A-Z0-9]+(?:-[A-Z0-9]+)*\b")


@pytest.fixture
def loaded(wikis):
    """The cases' records written into the global wiki and the repo wiki, in the order of the list."""
    conns = {"global": wikis.conn(wikis.global_wiki), "repo": wikis.conn(wikis.wiki)}
    for rec in CASES["records"]:
        conn, tags = conns[rec["wiki"]], [t.replace("{KEY}", KEY) for t in rec["tags"]]
        if rec["type"] in ("rule", "memory"):
            db.add_row(conn, "R" if rec["type"] == "rule" else "M", rec["text"], "", tags=tags, privileged=True)
        elif rec["type"] == "skill":
            doc = skills.add_version(conn, rec["text"], rec["description"], rec["body"], new=True, active=True, privileged=True).doc_id
            db.retag(conn, doc, add=tags, privileged=True)
        else:
            workflow.add_version(conn, rec["text"], rec["body"], new=True, active=True, privileged=True, segment=tags)
    for conn in conns.values():
        conn.close()
    return [config.WikiRoot(path=wikis.wiki, kind="repo"), config.WikiRoot(path=wikis.global_wiki, kind="global")]


def tokens_of(recs) -> list[str]:
    """The record names of each listed record, in the order the engine lists them."""
    out = []
    for rec in recs:
        found = [t for t in TOKEN.findall(rec.text) if t != "G-STAGE0"]
        assert len(found) == 1, (rec.id, rec.text)
        out.append(found[0])
    return out


@pytest.mark.parametrize("case", CASES["cases"], ids=[c["name"] for c in CASES["cases"]])
def test_the_local_engine_picks_the_records_the_cases_name_in_the_cases_order(loaded, case):
    if case["role"] == "orchestrator":
        recs = segment.collect(loaded, main=True, project_key=KEY)
    else:
        recs = segment.collect(loaded, service=case["service"])
    assert tokens_of(recs) == case["tokens"]


def test_the_segment_heading_is_the_workers():
    src = (Path(__file__).resolve().parent.parent / "hosted" / "src" / "segment.ts").read_text(encoding="utf-8")
    found = re.search(r'SEGMENT_HEADING =\s*"((?:[^"\\]|\\.)*)"', src)
    assert found and json.loads(f'"{found.group(1)}"') == segment.HEADING
