// Merging a hosted wiki into its repo's live wiki (J322): `POST /admin/wikis/merge`, the owner key plus ONE one-time code for every pair.
// By record uid: copied, duplicate (same content), conflict (DST's version stays, SRC's is kept as a document); then the copy is removed.

import { runInDurableObject } from "cloudflare:test";
import { beforeEach, describe, expect, it } from "vitest";
import { OWNER, TS, TS2, del, env, freshKey, freshTotp, get, job, mintAll, put, rec, row, send, sync, uidOf, wiki } from "./helpers.js";
import { oauthLogin } from "./oauth-helpers.js";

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

const note = (id: string, body: string) => ({ id, uid: "", kind: "N", created: "", updated: TS, deleted: false, data: { body }, tags: [], links: [] });

/** A copy (SRC) and a live wiki (DST) that between them hold every case of the merge. */
async function pair() {
  const d = await mintAll("merger");
  const src = freshKey();
  const dst = freshKey();
  await wiki(d.token, src);
  await wiki(d.token, dst);
  // DST: M1 (same as SRC's), M2 (SRC's differs), M5 (only here), R1, F1 and J1 (other records under the same ids), M7 deleted here.
  const dstOps = [
    put(row("M1", "Shared memory.")), put(row("M2", "DST says this.")), put(row("M5", "Only in the live wiki.")),
    put(row("R1", "The live wiki's own rule.")), put(job("F1", "The live wiki's own feature")), put(job("J1", "The live wiki's own job", "F1")), put(row("M7", "Deleted in the live wiki on purpose.")),
    put(note("arch/b.md", "# B\nlive\n")),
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
  ];
  const srcRes = (await sync(d.token, src, { ops: srcOps })).body.results;
  expect(srcRes.filter((r: { status: string }) => r.status !== "accepted"), "src setup").toEqual([]);
  expect((await sync(d.token, src, { ops: [del("M9", TS, "2026-02-01T00:00:00Z")] })).body.results[0].status).toBe("accepted");
  return { d, src, dst };
}

const live = (w: string, where = "1 = 1", ...a: SqlStorageValue[]) =>
  sql((s) => s.exec(`SELECT id, uid, kind, alias, data, tags, links FROM records WHERE wiki = ? AND deleted = 0 AND ${where} ORDER BY seq`, w, ...a).toArray());

describe("POST /admin/wikis/merge", () => {
  it("copies what DST lacks, drops what is equal, keeps both sides of a conflict, then removes the copy", async () => {
    const { src, dst } = await pair();
    const r = await merge([{ src, into: dst }]);
    expect(r.status).toBe(200);
    const res = r.body.results[0];
    expect(res).toMatchObject({ src, into: dst, status: "merged", dry_run: false, relabelled: 3, refused_total: 0 });
    expect(res.counts.memory).toEqual({ copied: 1, duplicate: 1, conflict: 1, tombstoned: 1 });
    expect(res.counts.rule).toEqual({ copied: 1, duplicate: 0, conflict: 0, tombstoned: 0 });
    expect(res.counts.feature).toEqual({ copied: 1, duplicate: 0, conflict: 0, tombstoned: 0 });
    expect(res.counts.job).toEqual({ copied: 2, duplicate: 0, conflict: 0, tombstoned: 0 });
    expect(res.counts.note).toEqual({ copied: 1, duplicate: 1, conflict: 0, tombstoned: 0 });
    expect(res.totals).toEqual({ copied: 6, duplicate: 2, conflict: 1, tombstoned: 1 });
    expect(res.removed).toEqual({ records: 10, node: false });
    expect(res.conflict_documents).toHaveLength(1);

    // The copy is gone.
    expect(await n("wikis", "key = ?", src)).toBe(0);
    expect(await n("records", "wiki = ?", src)).toBe(0);

    const m = (id: string) => live(dst, "id = ?", id).then((x) => x[0]);
    // The record only the copy held is in DST with its uid kept; its link follows the relabelled rule.
    const m3 = (await m("M3"))!;
    expect(m3["uid"]).toBe(uidOf("M3", TS));
    expect(JSON.parse(m3["data"] as string).summary).toBe("Only in the copy.");
    // DST's own records are untouched, and the conflict kept DST's version.
    expect(JSON.parse((await m("M2"))!["data"] as string).summary).toBe("DST says this.");
    expect(JSON.parse((await m("R1"))!["data"] as string).summary).toBe("The live wiki's own rule.");
    expect(JSON.parse((await m("J1"))!["data"] as string).title).toBe("The live wiki's own job");
    expect(JSON.parse((await m("F1"))!["data"] as string).title).toBe("The live wiki's own feature");
    // Ids that collided were relabelled; the uid, the link and the parent follow.
    const rules = await live(dst, "kind = 'R'");
    expect(rules).toHaveLength(2);
    const movedRule = rules.find((x) => x["uid"] === uidOf("R1", TS2))!;
    expect(movedRule["id"]).not.toBe("R1");
    expect(JSON.parse(m3["links"] as string)).toEqual([[movedRule["id"], "about"]]);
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
    expect((await live(dst, "kind = 'N'")).map((x) => x["id"]).sort()).toEqual(["arch/a.md", "arch/b.md"]);
    // SRC's version of the conflicting memory is kept as a document of DST, whole.
    const docs = await live(dst, "kind = 'D'");
    expect(docs).toHaveLength(1);
    const doc = JSON.parse(docs[0]!["data"] as string);
    expect(JSON.parse(docs[0]!["tags"] as string)).toEqual(["merge-conflict"]);
    expect(doc.title).toContain("M2");
    expect(JSON.parse(doc.body)).toMatchObject({ wiki: src, id: "M2", uid: uidOf("M2", TS), data: { summary: "SRC says that." } });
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
    expect(e!.detail).toMatch(/6 copied, 2 duplicate, 1 conflict, 1 deleted there, 3 relabelled/);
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
    expect(dry.body.results[0]).toMatchObject({ status: "dry_run", dry_run: true, relabelled: 3, refused_total: 0, conflict_documents: [] });
    expect(dry.body.results[0].totals).toEqual({ copied: 6, duplicate: 2, conflict: 1, tombstoned: 1 });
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

  it("a merge that is run again after a failed removal stores no second conflict document", async () => {
    const { src, dst } = await pair();
    await sql((s) => s.exec(`CREATE TRIGGER block_wiki_gone BEFORE DELETE ON wikis WHEN OLD.key = '${src}' BEGIN SELECT RAISE(ABORT, 'blocked'); END`));
    try {
      const first = await merge([{ src, into: dst }]);
      expect(first.body.results[0].status).toBe("merged");
      expect(first.body.results[0].message).toMatch(/not removed/);
      expect(await n("wikis", "key = ?", src)).toBe(1);
      expect(await n("records", "wiki = ? AND kind = 'D' AND deleted = 0", dst)).toBe(1);
    } finally {
      await sql((s) => s.exec(`DROP TRIGGER block_wiki_gone`));
    }
    const again = await merge([{ src, into: dst }]);
    expect(again.body.results[0].status).toBe("merged");
    expect(again.body.results[0].removed).toBeDefined();
    expect(await n("records", "wiki = ? AND kind = 'D' AND deleted = 0", dst)).toBe(1);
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
    // What the merge itself wrote (the conflict document) is the merge's: the admin's.
    expect(await sql((s) => s.exec(`SELECT device FROM records WHERE wiki = ? AND kind = 'D'`, dst).one()["device"])).toBe("admin");
  });
});
