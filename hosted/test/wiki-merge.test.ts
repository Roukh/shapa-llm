// Merging a hosted wiki into its repo's live wiki (J322): `POST /admin/wikis/merge`, the owner key plus ONE one-time code for every pair.
// By record uid: copied, duplicate (same content), and for a uid both hold with other content the NEWEST version wins (replaced: SRC's
// is newer and takes DST's place; kept: DST's is newer or equal and stays). The losing version is a tombstone row of DST that holds
// it whole (`data.was`), never a live record. Then the copy is removed.

import { runInDurableObject } from "cloudflare:test";
import { beforeEach, describe, expect, it } from "vitest";
import { OWNER, TS, TS2, TS3, del, env, freshKey, freshTotp, get, job, mintAll, put, rec, row, send, sync, uidOf, wiki } from "./helpers.js";
import { oauthLogin } from "./oauth-helpers.js";
import { BY_UID_SQL } from "../src/repo.js";
import { MAX_MERGE_RECORDS, historyKey } from "../src/wikimerge.js";

const stub = () => env.STORE.getByName("main");
const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(stub(), (_i, state) => fn(state.storage.sql));
const n = (table: string, where = "1 = 1", ...args: SqlStorageValue[]) => sql((s) => Number(s.exec(`SELECT COUNT(*) AS n FROM ${table} WHERE ${where}`, ...args).one()["n"]));
beforeEach(() => sql((s) => s.exec(`DELETE FROM attempts`)));

interface Pair { src: string; into: string }
const merge = (pairs: Pair[], opts: { dry?: boolean; force?: boolean; token?: string; noTotp?: boolean; headers?: Record<string, string> } = {}) =>
  send("POST", "/admin/wikis/merge", {
    token: opts.token ?? OWNER, body: { pairs, ...(opts.dry ? { dry_run: true } : {}), ...(opts.force ? { force: true } : {}) },
    ...(opts.noTotp ? { noTotp: true } : {}), ...(opts.headers ? { headers: opts.headers } : {}),
  });

const note = (id: string, body: string, updated = TS) => ({ id, uid: "", kind: "N", created: "", updated, deleted: false, data: { body }, tags: [], links: [] });

/** A copy (SRC) and a live wiki (DST) that between them hold every case of the merge. */
async function pair() {
  const d = await mintAll("merger");
  const src = freshKey();
  const dst = freshKey();
  await wiki(d.token, src);
  await wiki(d.token, dst);
  // DST: M1 (same as SRC's), M2 (SRC's differs, same time), M4 (SRC's is newer), M6 (DST's is newer), M5 (only here), R1, F1 and J1
  // (other records under the same ids), M7 deleted here; the notes c (SRC's is newer) and d (DST's is newer).
  const dstOps = [
    put(row("M1", "Shared memory.")), put(row("M2", "DST says this.")), put(row("M5", "Only in the live wiki.")),
    put(row("R1", "The live wiki's own rule.")), put(job("F1", "The live wiki's own feature")), put(job("J1", "The live wiki's own job", "F1")), put(row("M7", "Deleted in the live wiki on purpose.")),
    put(note("arch/b.md", "# B\nlive\n")), put(row("M4", "Old text in the live wiki.")), put(row("M6", "Newer live text.", { updated: TS2 })),
    put(note("arch/c.md", "# C\nold live\n")), put(note("arch/d.md", "# D\nnewer live\n", TS2)),
  ];
  const dstRes = (await sync(d.token, dst, { ops: dstOps })).body.results;
  expect(dstRes.filter((r: { status: string }) => r.status !== "accepted"), "dst setup").toEqual([]);
  expect((await sync(d.token, dst, { ops: [del("M7", TS, "2026-02-01T00:00:00Z")] })).body.results[0].status).toBe("accepted");
  // SRC: the same M1, a different M2, M3 only here (links to its R1), an R1, F1 and J1 that are other records, J2 under that F1,
  // M7 that DST deleted, M9 deleted here, two notes (one already in DST with the same text).
  const srcOps = [
    put(row("M1", "Shared memory.")), put(row("M2", "SRC says that.")),
    put(row("R1", "The copy's own rule.", { created: TS2 })),
    put(row("M3", "Only in the copy.", { links: [["R1", "about"]] })),
    put(job("F1", "The copy's own feature", null, { created: TS2 })), put(job("J1", "The copy's own job", "F1", { created: TS2 })),
    put(job("J2", "A job under the copy's feature", "F1")),
    put(row("M7", "Deleted in the live wiki on purpose.")), put(row("M9", "Deleted in the copy.")),
    put(note("arch/a.md", "# A\ncopy\n")), put(note("arch/b.md", "# B\nlive\n")),
    put(row("M4", "Newer text from the copy.", { updated: TS2, tags: ["from-copy"], links: [["R1", "about"]] })), put(row("M6", "Older copy text.")),
    put(note("arch/c.md", "# C\nnewer copy\n", TS2)), put(note("arch/d.md", "# D\nolder copy\n")),
  ];
  const srcRes = (await sync(d.token, src, { ops: srcOps })).body.results;
  expect(srcRes.filter((r: { status: string }) => r.status !== "accepted"), "src setup").toEqual([]);
  expect((await sync(d.token, src, { ops: [del("M9", TS, "2026-02-01T00:00:00Z")] })).body.results[0].status).toBe("accepted");
  return { d, src, dst };
}

interface History { survivor: string; survivor_uid?: string; was: { data: Record<string, any>; tags: string[]; alias: string; links: unknown[] }; merged: { src: string; id: string; uid: string; kind: string; created: string; updated: string; outcome: string; lost: string; key: string } }
/** The tombstone rows a merge wrote into DST for the losing versions (`data.was` is the version, `data.merged` says whose it was). */
const history = (w: string): Promise<History[]> =>
  sql((s) => s.exec(`SELECT data FROM records WHERE wiki = ? AND deleted = 1 AND json_extract(data, '$.merged') IS NOT NULL ORDER BY seq`, w).toArray().map((r) => JSON.parse(r["data"] as string) as History));

const live = (w: string, where = "1 = 1", ...a: SqlStorageValue[]) =>
  sql((s) => s.exec(`SELECT id, uid, kind, alias, data, tags, links FROM records WHERE wiki = ? AND deleted = 0 AND ${where} ORDER BY seq`, w, ...a).toArray());

describe("POST /admin/wikis/merge", () => {
  it("copies what DST lacks, drops what is equal, lets the newest version win a conflict and keeps the loser as a tombstone, then removes the copy", async () => {
    const { src, dst } = await pair();
    const r = await merge([{ src, into: dst }]);
    expect(r.status).toBe(200);
    const res = r.body.results[0];
    expect(res).toMatchObject({ src, into: dst, status: "merged", dry_run: false, relabelled: 3, refused_total: 0 });
    expect(res.counts.memory).toEqual({ copied: 1, duplicate: 1, replaced: 1, kept: 2, tombstoned: 1 });
    expect(res.counts.rule).toEqual({ copied: 1, duplicate: 0, replaced: 0, kept: 0, tombstoned: 0 });
    expect(res.counts.feature).toEqual({ copied: 1, duplicate: 0, replaced: 0, kept: 0, tombstoned: 0 });
    expect(res.counts.job).toEqual({ copied: 2, duplicate: 0, replaced: 0, kept: 0, tombstoned: 0 });
    expect(res.counts.note).toEqual({ copied: 1, duplicate: 1, replaced: 0, kept: 2, tombstoned: 0 });
    expect(res.totals).toEqual({ copied: 6, duplicate: 2, replaced: 1, kept: 4, tombstoned: 1 });
    expect(res.removed).toEqual({ records: 14, node: false });
    expect(res.history).toHaveLength(5);
    expect(res).not.toHaveProperty("conflict_documents");

    // The copy is gone.
    expect(await n("wikis", "key = ?", src)).toBe(0);
    expect(await n("records", "wiki = ?", src)).toBe(0);

    const m = (id: string) => live(dst, "id = ?", id).then((x) => x[0]);
    // The record only the copy held is in DST with its uid kept; its link follows the relabelled rule.
    const m3 = (await m("M3"))!;
    expect(m3["uid"]).toBe(uidOf("M3", TS));
    expect(JSON.parse(m3["data"] as string).summary).toBe("Only in the copy.");
    // DST's own records are untouched where DST's version is newer or equal, and replaced in place (id, uid kept) where SRC's is newer.
    expect(JSON.parse((await m("M2"))!["data"] as string).summary).toBe("DST says this.");
    expect(JSON.parse((await m("M6"))!["data"] as string).summary).toBe("Newer live text.");
    const m4 = (await m("M4"))!;
    expect(m4["uid"]).toBe(uidOf("M4", TS));
    expect(JSON.parse(m4["data"] as string).summary).toBe("Newer text from the copy.");
    expect(JSON.parse(m4["tags"] as string)).toEqual(["from-copy"]);
    expect(await n("records", "wiki = ? AND uid = ?", dst, uidOf("M4", TS))).toBe(1);
    expect(JSON.parse((await m("R1"))!["data"] as string).summary).toBe("The live wiki's own rule.");
    expect(JSON.parse((await m("J1"))!["data"] as string).title).toBe("The live wiki's own job");
    expect(JSON.parse((await m("F1"))!["data"] as string).title).toBe("The live wiki's own feature");
    // Ids that collided were relabelled; the uid, the link and the parent follow.
    const rules = await live(dst, "kind = 'R'");
    expect(rules).toHaveLength(2);
    const movedRule = rules.find((x) => x["uid"] === uidOf("R1", TS2))!;
    expect(movedRule["id"]).not.toBe("R1");
    expect(JSON.parse(m3["links"] as string)).toEqual([[movedRule["id"], "about"]]);
    expect(JSON.parse(m4["links"] as string)).toEqual([[movedRule["id"], "about"]]); // a replaced record's links follow the relabelled ids too
    const feats = await live(dst, "kind = 'F'");
    const movedFeature = feats.find((x) => x["uid"] === uidOf("F1", TS2))!;
    expect(movedFeature["id"]).not.toBe("F1");
    const jobs = await live(dst, "kind = 'J'");
    expect(jobs).toHaveLength(3);
    const movedJob = jobs.find((x) => x["uid"] === uidOf("J1", TS2))!;
    const child = jobs.find((x) => x["uid"] === uidOf("J2", TS))!;
    expect(movedJob["id"]).not.toBe("J1");
    for (const j of [movedJob, child]) expect(JSON.parse(j["data"] as string).parent).toBe(movedFeature["id"]); // the parent follows the new id
    // A uid DST deleted is not copied back, and a record the copy had deleted is not replayed.
    expect(await n("records", "wiki = ? AND uid = ? AND deleted = 0", dst, uidOf("M7", TS))).toBe(0);
    expect(await n("records", "wiki = ? AND uid = ?", dst, uidOf("M9", TS))).toBe(0);
    // Notes are by path: the new one is copied, the equal one is one note.
    const notes = await live(dst, "kind = 'N'");
    expect(notes.map((x) => x["id"]).sort()).toEqual(["arch/a.md", "arch/b.md", "arch/c.md", "arch/d.md"]);
    const body = (id: string) => JSON.parse(notes.find((x) => x["id"] === id)!["data"] as string).body;
    expect(body("arch/c.md")).toBe("# C\nold live\n"); // a note is never replaced, even by a later stamp: DST's stays
    expect(body("arch/d.md")).toBe("# D\nnewer live\n"); // DST's note is newer: it stays
    // No conflict document: nothing live holds a losing version. Each loser is ONE tombstone row of DST with the version whole.
    expect(await live(dst, "kind = 'D'")).toHaveLength(0);
    const lost = await history(dst);
    expect(lost.map((h) => `${h.merged.id}:${h.merged.lost}:${h.merged.outcome}`).sort()).toEqual([
      "M2:src:kept", "M4:dst:replaced", "M6:src:kept", "arch/c.md:src:kept", "arch/d.md:src:kept",
    ]);
    const by = (id: string) => lost.find((h) => h.merged.id === id)!;
    expect(by("M2")).toMatchObject({ merged: { src, uid: uidOf("M2", TS), kind: "M" }, survivor: "M2", survivor_uid: uidOf("M2", TS), was: { data: { summary: "SRC says that." } } });
    expect(by("M4").was.data.summary).toBe("Old text in the live wiki."); // DST's old version, whole
    expect(by("M6").was.data.summary).toBe("Older copy text.");
    expect(by("arch/c.md").was.data.body).toBe("# C\nnewer copy\n"); // the copy's differing note, whole
    expect(by("arch/d.md").was.data.body).toBe("# D\nolder copy\n");
    expect(await n("records", "wiki = ? AND deleted = 0 AND tags LIKE '%merge-conflict%'", dst)).toBe(0);
    // Every id is unique and every record is reachable through the API.
    expect((await get(rec(dst, "/M3"), (await mintAll("reader")).token)).status).toBe(200);
  });

  it("is logged as a merge event with the counts and never what the records held, then as the removal's delete event", async () => {
    const { src, dst } = await pair();
    expect((await merge([{ src, into: dst }])).status).toBe(200);
    const events = (await send("GET", "/admin/events?limit=20", { token: OWNER })).body.events as { event: string; detail: string }[];
    const e = events.find((x) => x.event === "merge" && x.detail.includes(src));
    expect(e).toBeDefined();
    expect(e!.detail).toContain(dst);
    expect(e!.detail).toMatch(/6 copied, 2 duplicate, 1 replaced, 4 kept, 1 deleted there, 3 relabelled/);
    expect(e!.detail).not.toContain("Only in the copy");
    expect(events.some((x) => x.event === "delete" && x.detail.includes(src))).toBe(true);
  });

  it("a dry run returns the counts per kind and writes nothing; the real run then does what it said", async () => {
    const { src, dst } = await pair();
    const snapshot = () =>
      sql((s) => ({
        rev: s.exec(`SELECT value FROM meta WHERE key = 'rev'`).one()["value"],
        records: s.exec(`SELECT wiki, id, uid, rev, deleted, data, tags, links FROM records ORDER BY seq`).toArray(),
        counters: s.exec(`SELECT * FROM counters ORDER BY wiki, kind`).toArray(),
        wikis: s.exec(`SELECT key FROM wikis ORDER BY key`).toArray(),
        tags: s.exec(`SELECT wiki, tag, bucket, n FROM tag_counts ORDER BY wiki, tag, bucket`).toArray(),
        events: s.exec(`SELECT COUNT(*) AS n FROM device_events WHERE event IN ('merge', 'delete')`).one()["n"],
      }));
    const before = await snapshot();
    const dry = await merge([{ src, into: dst }], { dry: true });
    expect(dry.status).toBe(200);
    expect(dry.body.results[0]).toMatchObject({ status: "dry_run", dry_run: true, relabelled: 3, refused_total: 0, history: [] });
    expect(dry.body.results[0].totals).toEqual({ copied: 6, duplicate: 2, replaced: 1, kept: 4, tombstoned: 1 });
    expect(dry.body.results[0].removed).toBeUndefined();
    expect(await snapshot()).toEqual(before);
    const real = await merge([{ src, into: dst }]);
    expect(real.body.results[0].totals).toEqual(dry.body.results[0].totals);
    expect(real.body.results[0].counts).toEqual(dry.body.results[0].counts);
    expect(await n("wikis", "key = ?", src)).toBe(0);
  });

  it("one code merges several pairs, and a second merge of an already merged copy finds nothing to remove", async () => {
    const a = await pair();
    const b = await pair();
    const r = await merge([{ src: a.src, into: a.dst }, { src: b.src, into: b.dst }, { src: "never-registered-7", into: a.dst }]);
    expect(r.status).toBe(200);
    expect(r.body.results.map((x: { status: string }) => x.status)).toEqual(["merged", "merged", "not_found"]);
    expect(await n("wikis", "key IN (?, ?)", a.src, b.src)).toBe(0);
    expect((await merge([{ src: a.src, into: a.dst }])).body.results[0].status).toBe("not_found");
  });

  it("a merge that is run again after a failed removal writes no second history row and replaces nothing twice", async () => {
    const { src, dst } = await pair();
    await sql((s) => s.exec(`CREATE TRIGGER block_wiki_gone BEFORE DELETE ON wikis WHEN OLD.key = '${src}' BEGIN SELECT RAISE(ABORT, 'blocked'); END`));
    try {
      const first = await merge([{ src, into: dst }]);
      expect(first.body.results[0].status).toBe("merged");
      expect(first.body.results[0].message).toMatch(/not removed/);
      expect(await n("wikis", "key = ?", src)).toBe(1);
      expect(await history(dst)).toHaveLength(5);
    } finally {
      await sql((s) => s.exec(`DROP TRIGGER block_wiki_gone`));
    }
    const again = await merge([{ src, into: dst }]);
    expect(again.body.results[0].status).toBe("merged");
    expect(again.body.results[0].removed).toBeDefined();
    expect(again.body.results[0].history).toEqual([]); // the 3 kept losers are already there; the 2 replaced records are now duplicates
    expect(again.body.results[0].totals).toMatchObject({ replaced: 0 });
    expect(await history(dst)).toHaveLength(5);
    expect(await n("wikis", "key = ?", src)).toBe(0);
  });

  it("checks the code once: a replayed code is refused and merges nothing", async () => {
    const a = await pair();
    const b = await pair();
    const hdr = { "x-shapa-totp": await freshTotp() };
    expect((await merge([{ src: a.src, into: a.dst }], { headers: hdr })).status).toBe(200);
    const replay = await merge([{ src: b.src, into: b.dst }], { headers: hdr });
    expect(replay.status).toBe(401);
    expect(await n("wikis", "key = ?", b.src)).toBe(1);
    expect(await n("records", "wiki = ? AND id = 'M3'", b.dst)).toBe(0);
  });

  it("needs the owner key AND a code: a device token, an OAuth grant, no code and a wrong code merge nothing", async () => {
    const { d, src, dst } = await pair();
    const grant = await oauthLogin({ name: "Grok Bot" });
    expect((await send("POST", "/admin/wikis/merge", { body: { pairs: [{ src, into: dst }] } })).status).toBe(401);
    for (const token of [d.token, grant.access, "wrong-key"]) expect([401, 403], token.slice(0, 6)).toContain((await merge([{ src, into: dst }], { token })).status);
    const noCode = await merge([{ src, into: dst }], { noTotp: true });
    expect(noCode.status).toBe(401);
    expect(noCode.text).toMatch(/one-time code/);
    expect((await merge([{ src, into: dst }], { headers: { "x-shapa-totp": "000000" } })).status).toBe(401);
    expect(await n("wikis", "key = ?", src)).toBe(1);
    expect(await n("records", "wiki = ? AND id = 'M3'", dst)).toBe(0);
  });

  it("refuses the global wiki on either side and a wiki merged into itself, before a code is used", async () => {
    const { d, src, dst } = await pair();
    await send("PUT", "/v1/wikis/global", { token: d.token, body: { name: "global", kind: "global", origin: "" } });
    for (const pairs of [[{ src: "global", into: dst }], [{ src, into: "global" }], [{ src, into: src }]]) {
      const hdr = { "x-shapa-totp": await freshTotp() };
      const r = await merge(pairs, { headers: hdr });
      expect(r.status, JSON.stringify(pairs)).toBe(400);
      expect(r.text).toMatch(/global|itself/);
      expect((await merge([{ src: "never-registered-6", into: dst }], { dry: true, headers: hdr })).status).toBe(200); // the code was not consumed
    }
    expect(await n("wikis", "key IN ('global', ?, ?)", src, dst)).toBe(3);
    expect(await n("records", "wiki = ? AND id = 'M3'", dst)).toBe(0);
  });

  it("the store itself refuses the global wiki and a self merge when it is called without the route's list check", async () => {
    const { src, dst } = await pair();
    await sql((s) => s.exec(`INSERT OR IGNORE INTO wikis (key, name, kind, origin, created) VALUES ('global', 'global', 'global', '', '${TS}')`));
    type Out = { value: { status: string; message: string }[] };
    const out = (await runInDurableObject(stub(), (i) => (i as unknown as { mergeWikis(p: Pair[], dry: boolean, force: boolean): Out }).mergeWikis([{ src: "global", into: dst }, { src, into: "global" }, { src, into: src }], false, false))) as Out;
    expect(out.value.map((x: { status: string }) => x.status)).toEqual(["refused", "refused", "refused"]);
    expect(out.value[0]!.message).toMatch(/global/);
    expect(out.value[2]!.message).toMatch(/itself/);
    expect(await n("wikis", "key IN ('global', ?, ?)", src, dst)).toBe(3);
    expect(await n("records", "wiki = ? AND id = 'M3'", dst)).toBe(0);
  });

  it("a malformed list is a 400: empty, over 20, a source twice, a wiki that is source and destination, an extra field", async () => {
    const bad: unknown[] = [
      [], Array.from({ length: 21 }, (_, i) => ({ src: `s${i}`, into: "d0" })),
      [{ src: "a1", into: "b1" }, { src: "a1", into: "b2" }], [{ src: "a1", into: "b1" }, { src: "b1", into: "c1" }],
      [{ src: "a1", into: "b1", extra: 1 }], [{ src: "Bad Key", into: "b1" }], "a1",
    ];
    for (const pairs of bad) {
      const hdr = { "x-shapa-totp": await freshTotp() };
      const r = await send("POST", "/admin/wikis/merge", { token: OWNER, body: { pairs }, headers: hdr });
      expect(r.status, JSON.stringify(pairs).slice(0, 50)).toBe(400);
    }
  });

  it("a failure part-way leaves both wikis exactly as they were", async () => {
    const { src, dst } = await pair();
    const snapshot = () =>
      sql((s) => ({
        records: s.exec(`SELECT wiki, id, uid, rev, deleted, data, tags, links FROM records ORDER BY seq`).toArray(),
        counters: s.exec(`SELECT * FROM counters ORDER BY wiki, kind`).toArray(),
        tags: s.exec(`SELECT wiki, tag, bucket, n FROM tag_counts ORDER BY wiki, tag, bucket`).toArray(),
        wikis: s.exec(`SELECT key FROM wikis ORDER BY key`).toArray(),
        merges: s.exec(`SELECT COUNT(*) AS n FROM device_events WHERE event = 'merge'`).one()["n"],
      }));
    const before = await snapshot();
    // The insert of the record only the copy holds fails after other records of the copy were already written.
    await sql((s) => s.exec(`CREATE TRIGGER block_m3 BEFORE INSERT ON records WHEN NEW.wiki = '${dst}' AND NEW.id = 'M3' BEGIN SELECT RAISE(ABORT, 'blocked'); END`));
    try {
      const r = await merge([{ src, into: dst }]);
      expect(r.status).toBe(200);
      expect(r.body.results[0]).toMatchObject({ status: "error" });
      expect(r.body.results[0].message).toMatch(/rolled back/);
      expect(await snapshot()).toEqual(before);
    } finally {
      await sql((s) => s.exec(`DROP TRIGGER block_m3`));
    }
    // The copy was not removed, and a merge that can run does.
    expect((await merge([{ src, into: dst }])).body.results[0].status).toBe("merged");
  });

  it("a failure in one pair is rolled back alone; the other pair still merges", async () => {
    const bad = await pair();
    const good = await pair();
    await sql((s) => s.exec(`CREATE TRIGGER block_m3b BEFORE INSERT ON records WHEN NEW.wiki = '${bad.dst}' AND NEW.id = 'M3' BEGIN SELECT RAISE(ABORT, 'blocked'); END`));
    try {
      const r = await merge([{ src: bad.src, into: bad.dst }, { src: good.src, into: good.dst }]);
      expect(r.body.results.map((x: { status: string }) => x.status)).toEqual(["error", "merged"]);
      expect(await n("wikis", "key = ?", bad.src)).toBe(1);
      expect(await n("wikis", "key = ?", good.src)).toBe(0);
    } finally {
      await sql((s) => s.exec(`DROP TRIGGER block_m3b`));
    }
  });

  it("holds the copied records to the personal-data and stage-0 gates: a refused record refuses the whole pair, and the dry run lists it", async () => {
    const { src, dst } = await pair();
    const raw = (id: string, data: object, tags: string[], kind = "M") =>
      sql((s) => s.exec(
        `INSERT INTO records (wiki, id, uid, kind, created, updated, rev, deleted, device, alias, data, tags, links, base_vis) VALUES (?, ?, ?, ?, ?, ?, 1, 0, 'legacy', '', ?, ?, '[]', 1)`,
        src, id, uidOf(id, TS), kind, TS, TS, JSON.stringify(data), JSON.stringify(tags),
      ));
    // Stored before the gate existed: a person's identity number, and a stage-0 rule in a repo wiki.
    await raw("M40", { summary: "The client's ssn 123-45-6789 is on file.", body: "", alias: null, source: "", session: "" }, []);
    await raw("R40", { summary: "A repo wiki has no stage zero.", body: "", alias: null, source: "", session: "" }, ["stage:0"], "R");
    const dry = await merge([{ src, into: dst }], { dry: true });
    const res = dry.body.results[0];
    expect(res.status).toBe("dry_run");
    expect(res.refused_total).toBe(2);
    expect(res.refused.map((x: { id: string }) => x.id).sort()).toEqual(["M40", "R40"]);
    expect(JSON.stringify(res)).not.toContain("123-45-6789"); // the reason names a category, never the value
    const before = await n("records", "wiki = ?", dst);
    const real = await merge([{ src, into: dst }]);
    expect(real.body.results[0]).toMatchObject({ status: "refused", refused_total: 2 });
    expect(real.body.results[0].message).toMatch(/nothing was merged/);
    expect(JSON.stringify(real.body)).not.toContain("123-45-6789");
    expect(await n("records", "wiki = ?", dst)).toBe(before);
    expect(await n("wikis", "key = ?", src)).toBe(1);
    expect(await n("records", "wiki = ? AND deleted = 0", src)).toBeGreaterThan(9);
  });

  it("a wiki a repo node names needs force: refused before anything is copied, then merged and its node document removed", async () => {
    const op = await mintAll("operator-cli");
    await wiki(op.token, "global", "global");
    const { src, dst } = await pair();
    const nodeDoc = {
      id: "D77", uid: uidOf("D77", TS), kind: "D", created: TS, updated: TS, deleted: false,
      data: { title: `node: ${src}`, body: JSON.stringify({ key: src, path: ["tools"], type: "service" }), alias: `node:${src}`, mime: "application/json", source: "node" },
      tags: ["shapa-node"], links: [],
    };
    expect((await sync(op.token, "global", { ops: [put(nodeDoc)] })).body.results[0].status).toBe("accepted");
    const refused = await merge([{ src, into: dst }]);
    expect(refused.body.results[0]).toMatchObject({ status: "refused" });
    expect(refused.body.results[0].message).toMatch(/force/);
    expect(await n("records", "wiki = ? AND id = 'M3'", dst)).toBe(0);
    expect(await n("wikis", "key = ?", src)).toBe(1);
    const forced = await merge([{ src, into: dst }], { force: true });
    expect(forced.body.results[0]).toMatchObject({ status: "merged", removed: { node: true } });
    expect(await n("records", "wiki = 'global' AND alias = ? AND deleted = 0", `node:${src}`)).toBe(0);
  });

  it("copies an alias unless a live record of DST holds it", async () => {
    const d = await mintAll("alias-merger");
    const src = freshKey();
    const dst = freshKey();
    await wiki(d.token, src);
    await wiki(d.token, dst);
    await sync(d.token, dst, { ops: [put(row("M1", "Holds the alias.", { data: { summary: "Holds the alias.", body: "", alias: "shared-name", source: "", session: "" } }))] });
    await sync(d.token, src, {
      ops: [
        put(row("M2", "Wants it.", { data: { summary: "Wants it.", body: "", alias: "shared-name", source: "", session: "" } })),
        put(row("M3", "Free alias.", { data: { summary: "Free alias.", body: "", alias: "free-name", source: "", session: "" } })),
      ],
    });
    expect((await merge([{ src, into: dst }])).body.results[0].status).toBe("merged");
    expect(await n("records", "wiki = ? AND alias = 'shared-name' AND deleted = 0", dst)).toBe(1);
    expect(await n("records", "wiki = ? AND alias = 'free-name' AND deleted = 0", dst)).toBe(1);
    expect(await n("records", "wiki = ? AND id = 'M2' AND deleted = 0", dst)).toBe(1); // the record still moved
  });

  const version = (kind: "skill" | "workflow", id: string, created: string, name: string, v: number, status: string) => ({
    id, uid: uidOf(id, created), kind: "D", created, updated: created, deleted: false,
    data: {
      title: `${name} v${v}`, alias: `${kind}:${name}.v${v}`, mime: "text/markdown", source: `mirror:${created}`,
      body: kind === "skill" ? `---\nname: ${name}\ndescription: Deploy things carefully.\n---\nStep list ${created}.` : `- [ ] check ${created}\n- [ ] ship`,
    },
    tags: [kind, `${kind}:${name}`, `v:${v}`, `status:${status}`], links: [],
  });
  const tagsOf = (rows: Record<string, SqlStorageValue>[], uid: string) => {
    const r = rows.find((x) => x["uid"] === uid);
    return r ? (JSON.parse(r["tags"] as string) as string[]).filter((t) => t.startsWith("v:") || t.startsWith("status:")).sort() : null;
  };

  it("never leaves two active versions of one skill or workflow: the live wiki's stays active, the copy's comes in as previous above the existing numbers", async () => {
    const d = await mintAll("version-merger");
    const src = freshKey();
    const dst = freshKey();
    await wiki(d.token, src);
    await wiki(d.token, dst);
    const dstOps = [
      put(version("skill", "D1", TS, "deploy-x", 1, "active")), put(version("workflow", "D2", TS, "ship-it", 1, "active")),
    ];
    const srcOps = [
      put(version("skill", "D1", TS2, "deploy-x", 1, "active")), put(version("skill", "D2", TS2, "deploy-x", 2, "previous")),
      put(version("skill", "D3", TS2, "other-y", 1, "active")), put(version("workflow", "D4", TS2, "ship-it", 1, "active")),
    ];
    for (const [w, ops] of [[dst, dstOps], [src, srcOps]] as const) {
      const res = (await sync(d.token, w, { ops })).body.results;
      expect(res.filter((r: { status: string }) => r.status !== "accepted"), `${w} setup`).toEqual([]);
    }
    const dry = await merge([{ src, into: dst }], { dry: true });
    expect(dry.body.results[0]).toMatchObject({ status: "dry_run", demoted: 2 });
    const r = await merge([{ src, into: dst }]);
    expect(r.body.results[0]).toMatchObject({ status: "merged", demoted: 2, refused_total: 0 });
    const docs = await live(dst, "kind = 'D'");
    // The live wiki's versions are untouched and still the only active ones of their names.
    expect(tagsOf(docs, uidOf("D1", TS))).toEqual(["status:active", "v:1"]);
    expect(tagsOf(docs, uidOf("D2", TS))).toEqual(["status:active", "v:1"]);
    // The copy's versions come in as previous, numbered above what the live wiki holds (and above each other).
    expect(tagsOf(docs, uidOf("D1", TS2))).toEqual(["status:previous", "v:2"]);
    expect(tagsOf(docs, uidOf("D2", TS2))).toEqual(["status:previous", "v:3"]);
    expect(tagsOf(docs, uidOf("D4", TS2))).toEqual(["status:previous", "v:2"]);
    // A name the live wiki does not hold keeps its version and status: nothing is renumbered without a reason.
    expect(tagsOf(docs, uidOf("D3", TS2))).toEqual(["status:active", "v:1"]);
    for (const name of ["skill:deploy-x", "workflow:ship-it"]) {
      const active = docs.filter((x) => (JSON.parse(x["tags"] as string) as string[]).includes(name) && (JSON.parse(x["tags"] as string) as string[]).includes("status:active"));
      expect(active, name).toHaveLength(1);
    }
    // The alias follows the new number, so it never names a version the record is not.
    expect(docs.find((x) => x["uid"] === uidOf("D1", TS2))!["alias"]).toBe("skill:deploy-x.v2");
  });

  it("keeps the record's own author on a copy: the device that wrote it is still its last writer", async () => {
    const { src, dst } = await pair();
    await sql((s) => s.exec(`UPDATE records SET device = 'dev-author-1' WHERE wiki = ? AND id = 'M3'`, src));
    await sql((s) => s.exec(`UPDATE records SET device = 'dev-author-2' WHERE wiki = ? AND id = 'R1'`, src)); // relabelled: it collides with DST's R1
    expect((await merge([{ src, into: dst }])).body.results[0].status).toBe("merged");
    const dev = (uid: string) => sql((s) => s.exec(`SELECT device FROM records WHERE wiki = ? AND uid = ?`, dst, uid).one()["device"]);
    expect(await dev(uidOf("M3", TS))).toBe("dev-author-1");
    expect(await dev(uidOf("R1", TS2))).toBe("dev-author-2");
    // What the merge itself wrote (a history row) is the merge's: the admin's.
    expect(await sql((s) => s.exec(`SELECT device FROM records WHERE wiki = ? AND kind = 'D' AND deleted = 1 LIMIT 1`, dst).one()["device"])).toBe("admin");
  });

  // --- the newest version wins; the loser is a tombstone row; break-it ---------------------------------------------------------------

  const mdata = (summary: string) => ({ summary, body: "", alias: null, source: "", session: "" });
  /** A record stored the way an older Worker could have stored it (no gate, any stamp): the merge must hold it to today's rules. */
  const rawPut = (w: string, id: string, kind: string, created: string, updated: string, data: object, tags: string[] = [], links: unknown[] = []) =>
    sql((s) => s.exec(
      `INSERT INTO records (wiki, id, uid, kind, created, updated, rev, deleted, device, alias, data, tags, links, base_vis) VALUES (?, ?, ?, ?, ?, ?, 1, 0, 'legacy', '', ?, ?, ?, 1)`,
      w, id, kind === "N" ? "" : uidOf(id, created), kind, created, updated, JSON.stringify(data), JSON.stringify(tags), JSON.stringify(links),
    ));
  const summaryOf = (w: string, id: string) => sql((s) => JSON.parse(s.exec(`SELECT data FROM records WHERE wiki = ? AND id = ? AND deleted = 0`, w, id).one()["data"] as string).summary as string);
  async function twoWikis() {
    const d = await mintAll("newest");
    const src = freshKey();
    const dst = freshKey();
    await wiki(d.token, src);
    await wiki(d.token, dst);
    return { d, src, dst };
  }

  it("the newer version wins whichever wiki it came from, and the loser is kept whole in a tombstone row that holds no live record", async () => {
    const { d, src, dst } = await twoWikis();
    await sync(d.token, dst, { ops: [put(row("M1", "Live, older.")), put(row("M2", "Live, newer.", { updated: TS3 }))] });
    await sync(d.token, src, { ops: [put(row("M1", "Copy, newer.", { updated: TS2, tags: ["t1"] })), put(row("M2", "Copy, older.", { updated: TS2 }))] });
    const r = (await merge([{ src, into: dst }])).body.results[0];
    expect(r.totals).toMatchObject({ replaced: 1, kept: 1, copied: 0 });
    expect(await summaryOf(dst, "M1")).toBe("Copy, newer.");
    expect(await summaryOf(dst, "M2")).toBe("Live, newer.");
    // The replaced record keeps its id and uid and takes SRC's stamp, so a device that syncs sees an edit it can pull.
    const stored = await sql((s) => s.exec(`SELECT uid, updated, rev FROM records WHERE wiki = ? AND id = 'M1'`, dst).one());
    expect(stored["uid"]).toBe(uidOf("M1", TS));
    expect(stored["updated"]).toBe(TS2);
    const lost = await history(dst);
    expect(lost.map((h) => h.was.data.summary).sort()).toEqual(["Copy, older.", "Live, older."]);
    // The history row is a deleted record of kind D under a fresh id and a uid of its own: it can never be the record it holds.
    const rows = await sql((s) => s.exec(`SELECT id, uid, kind, deleted, tags, alias FROM records WHERE wiki = ? AND json_extract(data, '$.merged') IS NOT NULL`, dst).toArray());
    expect(rows.map((x) => x["id"]).sort()).toEqual([...r.history].sort());
    for (const x of rows) {
      expect(x).toMatchObject({ kind: "D", deleted: 1, tags: "[]", alias: "" });
      expect(String(x["uid"])).toMatch(/^mrg-[0-9a-f]{16}$/);
      expect([uidOf("M1", TS), uidOf("M2", TS)]).not.toContain(x["uid"]);
    }
    expect(await n("fts", "rowid IN (SELECT seq FROM records WHERE wiki = ? AND deleted = 1)", dst)).toBe(0); // nothing to find by search
  });

  it("an equal stamp keeps DST's version", async () => {
    const { d, src, dst } = await twoWikis();
    await sync(d.token, dst, { ops: [put(row("M1", "Live."))] });
    await sync(d.token, src, { ops: [put(row("M1", "Copy."))] });
    expect((await merge([{ src, into: dst }])).body.results[0].totals).toMatchObject({ replaced: 0, kept: 1 });
    expect(await summaryOf(dst, "M1")).toBe("Live.");
    expect((await history(dst)).map((h) => h.was.data.summary)).toEqual(["Copy."]);
  });

  it("several pairs into one wiki apply in order: a later copy is compared with the wiki as the earlier merges left it", async () => {
    for (const order of [["a", "b"], ["b", "a"]] as const) {
      const d = await mintAll("ordered");
      const dst = freshKey();
      const copies = { a: freshKey(), b: freshKey() };
      for (const w of [dst, copies.a, copies.b]) await wiki(d.token, w);
      await sync(d.token, dst, { ops: [put(row("M1", "from the live wiki"))] });
      await sync(d.token, copies.a, { ops: [put(row("M1", "from A", { updated: TS2 }))] });
      await sync(d.token, copies.b, { ops: [put(row("M1", "from B", { updated: TS3 }))] });
      const r = (await merge(order.map((k) => ({ src: copies[k], into: dst })))).body.results;
      expect(await summaryOf(dst, "M1"), order.join()).toBe("from B");
      expect(r.map((x: { totals: { replaced: number } }) => x.totals.replaced), order.join()).toEqual(order[0] === "a" ? [1, 1] : [1, 0]);
      expect((await history(dst)).map((h) => h.was.data.summary).sort(), order.join()).toEqual(["from A", "from the live wiki"]);
    }
  });

  it("merging a copy into B and then B's older copy again changes nothing and adds no second history row for the same text", async () => {
    const d = await mintAll("again");
    const [a, b, c] = [freshKey(), freshKey(), freshKey()];
    for (const w of [a, b, c]) await wiki(d.token, w);
    await sync(d.token, b, { ops: [put(row("M1", "The original."))] });
    await sync(d.token, c, { ops: [put(row("M1", "The original."))] }); // an earlier copy of B's own record
    await sync(d.token, a, { ops: [put(row("M1", "Edited in A.", { updated: TS2 }))] });
    expect((await merge([{ src: a, into: b }])).body.results[0].totals).toMatchObject({ replaced: 1 });
    expect(await summaryOf(b, "M1")).toBe("Edited in A.");
    // The older copy is equal to what B held before: it is older than what B holds now, so it stays out.
    expect((await merge([{ src: c, into: b }])).body.results[0].totals).toMatchObject({ replaced: 0, duplicate: 0, kept: 1 });
    expect(await summaryOf(b, "M1")).toBe("Edited in A.");
    expect((await history(b)).map((h) => h.was.data.summary)).toEqual(["The original."]); // one row, the same text from either side
    // And merging A's text once more is a duplicate: nothing replaced, nothing written.
    const a2 = freshKey();
    await wiki(d.token, a2);
    await sync(d.token, a2, { ops: [put(row("M1", "Edited in A.", { updated: TS2 }))] });
    expect((await merge([{ src: a2, into: b }])).body.results[0].totals).toMatchObject({ duplicate: 1, replaced: 0, kept: 0 });
  });

  it("a SRC stamp in the future never wins (the API clamps one, so a stored one is forged): DST stays, SRC's text goes to history, and it is counted", async () => {
    const { d, src, dst } = await twoWikis();
    await sync(d.token, dst, { ops: [put(row("M1", "Honest live text."))] });
    await rawPut(src, "M1", "M", TS, "2099-01-01T00:00:00Z", mdata("Forged future text."));
    const dry = (await merge([{ src, into: dst }], { dry: true })).body.results[0];
    expect(dry).toMatchObject({ status: "dry_run", future_dated: 1 });
    expect(dry.totals).toMatchObject({ replaced: 0, kept: 1 });
    const real = (await merge([{ src, into: dst }])).body.results[0];
    expect(real).toMatchObject({ status: "merged", future_dated: 1 });
    expect(await summaryOf(dst, "M1")).toBe("Honest live text.");
    expect((await history(dst)).map((h) => h.was.data.summary)).toEqual(["Forged future text."]);
  });

  it("a newer SRC version that fails the personal-data or the tag gates refuses the whole pair: DST keeps its record and SRC stays", async () => {
    const { d, src, dst } = await twoWikis();
    await sync(d.token, dst, { ops: [put(row("M1", "Clean live text.")), put(row("M2", "Another live text.")), put(row("M3", "A third.")), put(row("M4", "Fine live."))] });
    await rawPut(src, "M1", "M", TS, TS2, mdata("The client's ssn 123-45-6789 is on file."));
    await rawPut(src, "M2", "M", TS, TS2, mdata("A repo wiki has no stage zero."), ["stage:0"]);
    await rawPut(src, "M3", "M", TS, TS2, mdata("Imitates a system tag."), ["Stage:0 "]);
    await rawPut(src, "M4", "M", TS, TS2, mdata("A harmless newer text."));
    const dry = (await merge([{ src, into: dst }], { dry: true })).body.results[0];
    expect(dry.refused_total).toBeGreaterThanOrEqual(2);
    expect(dry.refused.map((x: { id: string }) => x.id)).toEqual(expect.arrayContaining(["M1", "M2"]));
    expect(JSON.stringify(dry)).not.toContain("123-45-6789");
    const real = (await merge([{ src, into: dst }])).body.results[0];
    expect(real.status).toBe("refused");
    expect(real.message).toMatch(/nothing was merged/);
    expect(await summaryOf(dst, "M1")).toBe("Clean live text.");
    expect(await summaryOf(dst, "M4")).toBe("Fine live."); // the harmless one was not applied either: the pair is refused whole
    expect(await history(dst)).toHaveLength(0);
    expect(await n("wikis", "key = ?", src)).toBe(1);
  });

  it("a record that is stage-0 or carries a reserved tag on either side is never replaced: DST's stays, SRC's text goes to history", async () => {
    const { d, src, dst } = await twoWikis();
    const skillDst = version("skill", "D1", TS, "deploy-x", 1, "active");
    const skillSrc = { ...version("skill", "D1", TS, "deploy-x", 1, "active"), updated: TS3, data: { ...skillDst.data, body: "---\nname: deploy-x\ndescription: Deploy things carefully.\n---\nChanged by the copy." } };
    await sync(d.token, dst, { ops: [put(skillDst), put({ id: "D2", uid: uidOf("D2", TS), kind: "D", created: TS, updated: TS, deleted: false, data: { title: "Plain doc", body: "live body", alias: null, mime: "text/markdown", source: "" }, tags: [], links: [] }), put(row("M5", "A memory."))] });
    await sync(d.token, src, { ops: [put(skillSrc)] });
    // The copy's D2 is newer and carries the focus tag (an older Worker stored it); its M5 is a rule under the same uid (another kind).
    await rawPut(src, "D2", "D", TS, TS3, { title: "Plain doc", body: "copy body", alias: null, mime: "text/markdown", source: "" }, ["focus"]);
    await sql((s) => s.exec(`INSERT INTO records (wiki, id, uid, kind, created, updated, rev, deleted, device, alias, data, tags, links, base_vis) VALUES (?, 'R9', ?, 'R', ?, ?, 1, 0, 'legacy', '', ?, '[]', '[]', 1)`, src, uidOf("M5", TS), TS, TS3, JSON.stringify(mdata("A rule under the memory's uid."))));
    const r = (await merge([{ src, into: dst }])).body.results[0];
    expect(r).toMatchObject({ status: "merged", refused_total: 0 });
    expect(r.totals).toMatchObject({ replaced: 0, kept: 3, copied: 0 });
    const docs = await live(dst, "kind = 'D'");
    const skill = docs.find((x) => x["id"] === "D1")!;
    expect(JSON.parse(skill["data"] as string).body).not.toContain("Changed by the copy"); // never activated from a merge
    expect(JSON.parse(skill["tags"] as string)).toContain("status:active");
    expect(JSON.parse(docs.find((x) => x["id"] === "D2")!["data"] as string).body).toBe("live body");
    expect(JSON.parse(docs.find((x) => x["id"] === "D2")!["tags"] as string)).toEqual([]);
    expect(await summaryOf(dst, "M5")).toBe("A memory.");
    expect((await history(dst)).map((h) => h.merged.outcome)).toEqual(["kept", "kept", "kept"]);
  });

  it("a note DST deleted is not brought back, and a note of SRC never replaces DST's (a research note included: it gains no access marker)", async () => {
    const { d, src, dst } = await twoWikis();
    await sync(d.token, dst, { ops: [put(note("arch/t.md", "gone on purpose")), put(note("research/r.md", "old research")), put(note("arch/u.md", "live u"))] });
    expect((await sync(d.token, dst, { ops: [del("arch/t.md", "", "2026-02-01T00:00:00Z", null, "")] })).body.results[0].status).toBe("accepted");
    await sync(d.token, src, { ops: [put(note("arch/t.md", "a newer copy", TS3)), put(note("arch/u.md", "newer u", TS3))] });
    await rawPut(src, "research/r.md", "N", "", TS3, { body: "new research" }, ["stage:0"]);
    const r = (await merge([{ src, into: dst }])).body.results[0];
    expect(r.counts.note).toEqual({ copied: 0, duplicate: 0, replaced: 0, kept: 2, tombstoned: 1 });
    const notes = await live(dst, "kind = 'N'");
    expect(notes.map((x) => x["id"]).sort()).toEqual(["arch/u.md", "research/r.md"]);
    expect(JSON.parse(notes.find((x) => x["id"] === "arch/u.md")!["data"] as string).body).toBe("live u");
    const research = notes.find((x) => x["id"] === "research/r.md")!;
    expect(JSON.parse(research["data"] as string).body).toBe("old research");
    expect(JSON.parse(research["tags"] as string)).toEqual([]);
    expect((await history(dst)).map((h) => h.was.data.body).sort()).toEqual(["new research", "newer u"]);
  });

  it("an edit of SRC made after DST deleted the record is kept as a history row and stays deleted; an older or equal one needs no row", async () => {
    const { d, src, dst } = await twoWikis();
    await sync(d.token, dst, { ops: [put(row("M7", "Created here.")), put(row("M8", "Created here too.")), put(note("arch/g.md", "live g")), put(note("arch/h.md", "live h"))] });
    expect((await sync(d.token, dst, { ops: [del("M7", TS, TS2), del("M8", TS, TS2), del("arch/g.md", "", TS2, null, ""), del("arch/h.md", "", TS2, null, "")] })).body.results.map((x: { status: string }) => x.status)).toEqual(["accepted", "accepted", "accepted", "accepted"]);
    await sync(d.token, src, { ops: [
      put(row("M7", "Edited after the delete.", { updated: TS3 })), put(row("M8", "Edited before the delete.", { updated: TS })),
      put(note("arch/g.md", "note edited after the delete", TS3)), put(note("arch/h.md", "note edited before the delete", TS)),
    ] });
    const dry = (await merge([{ src, into: dst }], { dry: true })).body.results[0];
    expect(dry.edited_after_delete).toBe(2);
    expect(dry.history).toEqual([]);
    const r = (await merge([{ src, into: dst }])).body.results[0];
    expect(r.status).toBe("merged");
    expect(r.totals).toMatchObject({ copied: 0, tombstoned: 4 });
    expect(r.edited_after_delete).toBe(2);
    expect(r.history).toHaveLength(2);
    // They stay deleted: no live record holds either text.
    expect(await live(dst, "kind IN ('M', 'N')")).toHaveLength(0);
    // The text of the edit made after the delete is in a history row, as SRC's version; the older ones are not.
    const lost = await history(dst);
    expect(lost.map((h) => `${h.merged.id}:${h.merged.lost}:${h.merged.outcome}`).sort()).toEqual(["M7:src:tombstoned", "arch/g.md:src:tombstoned"]);
    expect(lost.find((h) => h.merged.id === "M7")!.was.data.summary).toBe("Edited after the delete.");
    expect(lost.find((h) => h.merged.id === "arch/g.md")!.was.data.body).toBe("note edited after the delete");
  });

  it("a record edited after the delete that fails the personal-data gate refuses the pair, since its text would enter DST in a history row", async () => {
    const { d, src, dst } = await twoWikis();
    await sync(d.token, dst, { ops: [put(row("M7", "Created here."))] });
    await sync(d.token, dst, { ops: [del("M7", TS, TS2)] });
    await rawPut(src, "M7", "M", TS, TS3, mdata("my card is 4111 1111 1111 1111"));
    const r = (await merge([{ src, into: dst }])).body.results[0];
    expect(r.status).toBe("refused");
    expect(await n("wikis", "key = ?", src)).toBe(1);
  });

  it("never replaces a note, whatever the stamps: a stale clone checked out later keeps the live note and its text goes to history", async () => {
    const { d, src, dst } = await twoWikis();
    // DST's note was edited last; SRC's file only has a LATER mtime because the clone was checked out afterwards.
    await sync(d.token, dst, { ops: [put(note("arch/live.md", "the current text", TS))] });
    await sync(d.token, src, { ops: [put(note("arch/live.md", "an older text from a later checkout", TS3))] });
    const r = (await merge([{ src, into: dst }])).body.results[0];
    expect(r.counts.note).toEqual({ copied: 0, duplicate: 0, replaced: 0, kept: 1, tombstoned: 0 });
    const notes = await live(dst, "kind = 'N'");
    expect(JSON.parse(notes[0]!["data"] as string).body).toBe("the current text");
    const lost = await history(dst);
    expect(lost.map((h) => `${h.merged.id}:${h.merged.lost}:${h.merged.outcome}`)).toEqual(["arch/live.md:src:kept"]);
    expect(lost[0]!.was.data.body).toBe("an older text from a later checkout");
  });

  it("a loser too large to keep as a tombstone row refuses the pair instead of being cut", async () => {
    const { d, src, dst } = await twoWikis();
    await sync(d.token, dst, { ops: [put(row("M1", "Live."))] });
    await rawPut(src, "M1", "M", TS, TS, { summary: "Huge older copy.", body: "a".repeat(996_000), alias: null, source: "", session: "" });
    const r = (await merge([{ src, into: dst }])).body.results[0];
    expect(r.status).toBe("refused");
    expect(r.refused[0]).toMatchObject({ id: "M1" });
    expect(r.refused[0].reason).toMatch(/too large/);
    expect(await n("wikis", "key = ?", src)).toBe(1);
    expect(await history(dst)).toHaveLength(0);
  });

  it("a replaced record keeps its own alias, drops one another live record of DST holds, and the record still moves", async () => {
    const { d, src, dst } = await twoWikis();
    const aliased = (id: string, text: string, alias: string, over: Record<string, unknown> = {}) => row(id, text, { data: { summary: text, body: "", alias, source: "", session: "" }, ...over });
    await sync(d.token, dst, { ops: [put(aliased("M1", "Holds the alias.", "shared-name")), put(aliased("M2", "Old M2.", "m2-name")), put(row("M3", "Old M3."))] });
    await sync(d.token, src, {
      ops: [put(aliased("M2", "New M2.", "m2-name", { updated: TS2 })), put(aliased("M3", "New M3.", "shared-name", { updated: TS2 }))],
    });
    expect((await merge([{ src, into: dst }])).body.results[0].totals).toMatchObject({ replaced: 2 });
    expect(await summaryOf(dst, "M2")).toBe("New M2.");
    expect(await n("records", "wiki = ? AND id = 'M2' AND alias = 'm2-name' AND deleted = 0", dst)).toBe(1);
    expect(await summaryOf(dst, "M3")).toBe("New M3.");
    expect(await n("records", "wiki = ? AND alias = 'shared-name' AND deleted = 0", dst)).toBe(1);
    expect(await n("records", "wiki = ? AND id = 'M1' AND alias = 'shared-name' AND deleted = 0", dst)).toBe(1);
  });

  it("history rows take ids that no copied document of SRC is about to keep", async () => {
    const { d, src, dst } = await twoWikis();
    const doc = (id: string) => ({ id, uid: uidOf(id, TS), kind: "D", created: TS, updated: TS, deleted: false, data: { title: `Doc ${id}`, body: id, alias: null, mime: "text/markdown", source: "" }, tags: [], links: [] });
    await sync(d.token, dst, { ops: [put(row("M1", "Live."))] });
    await sync(d.token, src, { ops: [put(doc("D1")), put(doc("D2")), put(doc("D3")), put(row("M1", "Copy."))] });
    const r = (await merge([{ src, into: dst }])).body.results[0];
    expect(r).toMatchObject({ status: "merged", relabelled: 0 });
    expect((await live(dst, "kind = 'D'")).map((x) => x["id"]).sort()).toEqual(["D1", "D2", "D3"]);
    expect(r.history).toHaveLength(1);
    expect(["D1", "D2", "D3"]).not.toContain(r.history[0]);
  });

  it("refuses a request whose sources are too large for one invocation before it uses the code, and says how to split it", async () => {
    const { src, dst } = await twoWikis();
    await sql((s) => {
      for (let i = 0; i < MAX_MERGE_RECORDS + 1; i++) {
        s.exec(
          `INSERT INTO records (wiki, id, uid, kind, created, updated, rev, deleted, device, alias, data, tags, links, base_vis) VALUES (?, ?, ?, 'M', ?, ?, 1, 0, 'legacy', '', '{}', '[]', '[]', 1)`,
          src, `M${i + 1}`, `bulk${String(i).padStart(12, "0")}`, TS, TS,
        );
      }
    });
    const hdr = { "x-shapa-totp": await freshTotp() };
    const r = await merge([{ src, into: dst }], { headers: hdr });
    expect(r.status).toBe(400);
    expect(r.text).toMatch(/too large for one request/);
    expect(r.text).toMatch(/fewer wikis/);
    // The code was not used, and nothing was touched.
    expect((await merge([{ src: "never-registered-9", into: dst }], { dry: true, headers: hdr })).status).toBe(200);
    expect(await n("wikis", "key = ?", src)).toBe(1);
    expect(await n("records", "wiki = ?", dst)).toBe(0);
  });

  it("looks a record up by uid through the uid index, so a merge costs the records it holds and not their square", async () => {
    const plan = await sql((s) => s.exec(`EXPLAIN QUERY PLAN ${BY_UID_SQL}`, "w", "u").toArray().map((r) => String(r["detail"])).join(" | "));
    expect(plan).toMatch(/records_uid/);
    expect(plan).not.toMatch(/SCAN/);
  });

  it("a record that takes the uid a history row would have cannot make the loser's version vanish, in either order", async () => {
    for (const squatFirst of [true, false]) {
      const { d, src, dst } = await twoWikis();
      await sync(d.token, dst, { ops: [put(row("M1", "Live, the version only a history row will keep."))] });
      const lostData = { summary: "Copy that loses (same stamp, so DST stays).", body: "", alias: null, source: "", session: "" };
      const squat = `mrg-${historyKey({ kind: "M", uid: uidOf("M1", TS), id: "M1", alias: "", data: lostData, tags: [], links: [] } as never)}`;
      const ops = [put(row("M1", lostData.summary)), put({ ...row("M9", "A record that chose the uid of a history row."), uid: squat })];
      await sync(d.token, src, { ops: squatFirst ? [ops[1], ops[0]] : ops });
      const r = (await merge([{ src, into: dst }])).body.results[0];
      expect(r, `squatFirst=${squatFirst}`).toMatchObject({ status: "merged" });
      expect(await summaryOf(dst, "M9")).toBe("A record that chose the uid of a history row.");
      expect(await n("records", "wiki = ? AND uid = ? AND deleted = 0", dst, squat)).toBe(1);
      expect((await history(dst)).map((h) => h.was.data.summary), `squatFirst=${squatFirst}`).toEqual([lostData.summary]);
      expect(squat, "the uid the record chose is the one the history row would have had").toBe(`mrg-${(await history(dst))[0]!.merged.key}`);
      expect(await n("records", "wiki = ? AND deleted = 1 AND json_extract(data, '$.merged') IS NOT NULL", dst)).toBe(1);
    }
  });
});
