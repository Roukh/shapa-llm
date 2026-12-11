// Removing a hosted wiki (F44, J281): `DELETE /admin/wikis/{key}`, the owner key plus a one-time code, nothing else. It exists for the
// stray wiki a clone once registered; every other way a wiki is removed would be a way for a device to remove one.

import { runInDurableObject } from "cloudflare:test";
import { beforeEach, describe, expect, it } from "vitest";
import { OWNER, TS, env, freshKey, freshTotp, get, mintAll, put, rec, send, sync, uidOf, wiki } from "./helpers.js";
import { tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";

const stub = () => env.STORE.getByName("main");
const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(stub(), (_i, state) => fn(state.storage.sql));
const n = (table: string, where = "1 = 1", ...args: SqlStorageValue[]) => sql((s) => Number(s.exec(`SELECT COUNT(*) AS n FROM ${table} WHERE ${where}`, ...args).one()["n"]));
beforeEach(() => sql((s) => s.exec(`DELETE FROM attempts`)));

const remove = (key: string, opts: { token?: string; force?: boolean; noTotp?: boolean } = {}) =>
  send("DELETE", `/admin/wikis/${key}${opts.force ? "?force=1" : ""}`, { token: opts.token ?? OWNER, ...(opts.noTotp ? { noTotp: true } : {}) });

const nodeDoc = (id: string, key: string) => ({
  id, uid: uidOf(id, TS), kind: "D", created: TS, updated: TS, deleted: false,
  data: { title: `node: ${key}`, body: JSON.stringify({ key, path: ["tools"], type: "service" }), alias: `node:${key}`, mime: "application/json", source: "node" },
  tags: ["shapa-node"], links: [],
});

/** A stray wiki with records of several kinds, tags and a link, registered by a device. */
async function stray() {
  const d = await mintAll("stray-device");
  const k = freshKey();
  await wiki(d.token, k);
  await send("POST", rec(k), { token: d.token, body: { type: "memory", summary: "A memory of the stray wiki.", tags: ["topic-x"] } });
  await send("POST", rec(k), { token: d.token, body: { type: "feature", title: "A feature of the stray wiki" } });
  return { d, k };
}

describe("DELETE /admin/wikis/{key}", () => {
  it("removes a wiki and everything it holds in one go, and says how many records went", async () => {
    const { d, k } = await stray();
    const other = freshKey();
    await wiki(d.token, other);
    await send("POST", rec(other), { token: d.token, body: { type: "memory", summary: "A memory of another wiki, kept.", tags: ["topic-x"] } });
    expect(await n("records", "wiki = ?", k)).toBe(2);
    const r = await remove(k);
    expect(r.status).toBe(200);
    expect(r.body).toMatchObject({ removed: k, records: 2, node: false });
    for (const table of ["records", "record_tags", "record_links", "tag_counts", "counters"]) expect(await n(table, "wiki = ?", k), table).toBe(0);
    expect(await n("wikis", "key = ?", k)).toBe(0);
    expect(await n("fts", "rowid IN (SELECT seq FROM records WHERE wiki = ?)", k)).toBe(0);
    expect((await get("/v1/wikis", d.token)).body.wikis.map((w: { key: string }) => w.key)).not.toContain(k);
    expect(await n("records", "wiki = ?", other)).toBe(1); // another wiki is untouched
    expect(await n("record_tags", "wiki = ?", other)).toBeGreaterThan(0);
    expect((await remove(k)).status).toBe(404); // gone
  });

  it("is logged as a device event, with the key and the count, and never says what the records held", async () => {
    const { k } = await stray();
    expect((await remove(k)).status).toBe(200);
    const events = (await send("GET", "/admin/events?limit=20", { token: OWNER })).body.events as { event: string; detail: string }[];
    const e = events.find((x) => x.detail.includes(k));
    expect(e).toBeDefined();
    expect(e!.event).toBe("delete");
    expect(e!.detail).toContain("2 records");
    expect(e!.detail).not.toContain("A memory of the stray wiki");
  });

  it("needs the owner key AND a one-time code: no key, a device token, an OAuth grant, a missing or a used code all refuse and remove nothing", async () => {
    const { d, k } = await stray();
    const grant = await oauthLogin({ name: "Grok Bot" });
    expect((await send("DELETE", `/admin/wikis/${k}`)).status).toBe(401);
    for (const token of [d.token, grant.access, "wrong-key"]) expect([401, 403], token.slice(0, 6)).toContain((await remove(k, { token })).status);
    const noCode = await remove(k, { noTotp: true });
    expect(noCode.status).toBe(401);
    expect(noCode.text).toMatch(/one-time code/);
    expect((await send("DELETE", `/admin/wikis/${k}`, { token: OWNER, headers: { "x-shapa-totp": "000000" } })).status).toBe(401);
    expect(await n("wikis", "key = ?", k)).toBe(1);
    expect(await n("records", "wiki = ?", k)).toBe(2);
  });

  it("refuses the global wiki, even with force, and a key that is no wiki key", async () => {
    await send("PUT", "/v1/wikis/global", { token: (await mintAll("g")).token, body: { name: "global", kind: "global", origin: "" } });
    const g = await remove("global", { force: true });
    expect(g.status).toBe(409);
    expect(g.text).toMatch(/global/);
    expect(await n("wikis", "key = 'global'")).toBe(1);
    expect((await send("DELETE", "/admin/wikis/Bad%20Key", { token: OWNER })).status).toBe(400);
    expect((await remove("never-registered-1")).status).toBe(404);
  });

  it("refuses a wiki a registered node names unless force is given, then removes the wiki and the node", async () => {
    const op = await mintAll("operator-cli");
    await wiki(op.token, "global", "global");
    const { d, k } = await stray();
    expect((await sync(op.token, "global", { ops: [put(nodeDoc("D41", k))] })).body.results[0].status).toBe("accepted");
    const refused = await remove(k);
    expect(refused.status).toBe(409);
    expect(refused.text).toMatch(/node|hierarchy/);
    expect(refused.text).toMatch(/force/);
    expect(await n("wikis", "key = ?", k)).toBe(1);
    const forced = await remove(k, { force: true });
    expect(forced.status).toBe(200);
    expect(forced.body).toMatchObject({ removed: k, node: true });
    expect(await n("wikis", "key = ?", k)).toBe(0);
    // The node document is tombstoned (a sync carries the deletion to the operator), not left to name a wiki that is gone.
    const node = await get(rec("global", "/D41"), op.token);
    expect([404, 410, 200]).toContain(node.status);
    expect(await n("records", "wiki = 'global' AND alias = ? AND deleted = 0", `node:${k}`)).toBe(0);
    expect(await n("records", "wiki = 'global' AND id = 'D41' AND deleted = 1")).toBe(1);
    void d;
  });

  it("is atomic: a failure part-way leaves the wiki as it was", async () => {
    const { k } = await stray();
    // A trigger that refuses the last delete makes the transaction fail after the others ran.
    await sql((s) => s.exec(`CREATE TRIGGER block_wiki_delete BEFORE DELETE ON wikis BEGIN SELECT RAISE(ABORT, 'blocked'); END`));
    try {
      expect((await remove(k)).status).toBeGreaterThanOrEqual(400);
      expect(await n("wikis", "key = ?", k)).toBe(1);
      expect(await n("records", "wiki = ?", k)).toBe(2);
      expect(await n("record_tags", "wiki = ?", k)).toBeGreaterThan(0);
    } finally {
      await sql((s) => s.exec(`DROP TRIGGER block_wiki_delete`));
    }
    expect((await remove(k)).status).toBe(200);
  });

  it("a device that holds the wiki cannot remove it by any other route (REST delete of the wiki, MCP, sync)", async () => {
    const { d, k } = await stray();
    for (const [m, p] of [["DELETE", `/v1/wikis/${k}`], ["DELETE", `/admin/wikis/${k}`]] as const) {
      expect([401, 403, 404, 405], `${m} ${p}`).toContain((await send(m, p, { token: d.token })).status);
    }
    expect((await tool(d.token, "delete", { id: k, wiki: k })).isError).toBe(true);
    expect(await n("wikis", "key = ?", k)).toBe(1);
  });
});

// One owner key and ONE code remove several wikis (J310): `POST /admin/wikis/remove {keys, force?}`.
describe("POST /admin/wikis/remove", () => {
  const batch = (keys: unknown, opts: { token?: string; force?: boolean; noTotp?: boolean; headers?: Record<string, string> } = {}) =>
    send("POST", "/admin/wikis/remove", {
      token: opts.token ?? OWNER, body: { keys, ...(opts.force ? { force: true } : {}) },
      ...(opts.noTotp ? { noTotp: true } : {}), ...(opts.headers ? { headers: opts.headers } : {}),
    });

  it("removes several wikis with one code and answers each key's result", async () => {
    const a = await stray();
    const b = freshKey();
    await wiki(a.d.token, b);
    await send("POST", rec(b), { token: a.d.token, body: { type: "memory", summary: "A memory of the second stray wiki." } });
    const kept = freshKey();
    await wiki(a.d.token, kept);
    const r = await batch([a.k, b, "never-registered-9"]);
    expect(r.status).toBe(200);
    expect(r.body.results).toEqual([
      { key: a.k, status: "removed", records: 2, node: false },
      { key: b, status: "removed", records: 1, node: false },
      { key: "never-registered-9", status: "not_found", records: 0, node: false, message: expect.stringContaining("no wiki") },
    ]);
    for (const k of [a.k, b]) {
      expect(await n("wikis", "key = ?", k)).toBe(0);
      expect(await n("records", "wiki = ?", k)).toBe(0);
    }
    expect(await n("wikis", "key = ?", kept)).toBe(1);
  });

  it("checks the code once: a second batch with the same code is refused and removes nothing", async () => {
    const a = await stray();
    const b = await stray();
    const hdr = { "x-shapa-totp": await freshTotp() };
    expect((await batch([a.k], { headers: hdr })).status).toBe(200);
    const replay = await batch([b.k], { headers: hdr });
    expect(replay.status).toBe(401);
    expect(await n("wikis", "key = ?", b.k)).toBe(1);
    expect(await n("records", "wiki = ?", b.k)).toBe(2);
  });

  it("uses one code for a batch of many wikis, with one device event for each wiki removed", async () => {
    const keys: string[] = [];
    const d = await mintAll("batch-device");
    for (let i = 0; i < 3; i++) {
      const k = freshKey();
      await wiki(d.token, k);
      keys.push(k);
    }
    const before = await n("device_events", "event = 'delete'");
    const r = await batch(keys);
    expect(r.body.results.map((x: { status: string }) => x.status)).toEqual(["removed", "removed", "removed"]);
    expect(await n("device_events", "event = 'delete'")).toBe(before + 3);
  });

  it("refuses the global wiki inside a batch and still removes the others; a tree-named wiki needs force", async () => {
    const op = await mintAll("operator-cli");
    await wiki(op.token, "global", "global");
    const { k } = await stray();
    const named = await stray();
    expect((await sync(op.token, "global", { ops: [put(nodeDoc("D42", named.k))] })).body.results[0].status).toBe("accepted");
    const r = await batch(["global", k, named.k]);
    expect(r.status).toBe(200);
    const by = Object.fromEntries(r.body.results.map((x: { key: string; status: string }) => [x.key, x]));
    expect(by["global"].status).toBe("refused");
    expect(by["global"].message).toMatch(/global/);
    expect(by[k].status).toBe("removed");
    expect(by[named.k].status).toBe("refused");
    expect(by[named.k].message).toMatch(/force/);
    expect(await n("wikis", "key = 'global'")).toBe(1);
    expect(await n("wikis", "key = ?", named.k)).toBe(1);
    const forced = await batch([named.k], { force: true });
    expect(forced.body.results[0]).toMatchObject({ key: named.k, status: "removed", node: true });
  });

  it("an empty list, a list over 50, a duplicate and a bad key are 400s that use no code", async () => {
    for (const keys of [[], Array.from({ length: 51 }, (_, i) => `w${i}`), ["dup-a", "dup-a"], ["Bad Key"], "f1", [1]]) {
      const hdr = { "x-shapa-totp": await freshTotp() };
      const r = await batch(keys, { headers: hdr });
      expect(r.status, JSON.stringify(keys).slice(0, 40)).toBe(400);
      expect((await batch(["never-registered-8"], { headers: hdr })).status).toBe(200); // the code was never consumed
    }
  });

  it("accepts exactly 50 keys", async () => {
    const r = await batch(Array.from({ length: 50 }, (_, i) => `absent-${i}`));
    expect(r.status).toBe(200);
    expect(r.body.results).toHaveLength(50);
  });

  it("needs the owner key AND a code: a device token, an OAuth grant, no code and a wrong code remove nothing", async () => {
    const { d, k } = await stray();
    const grant = await oauthLogin({ name: "Grok Bot" });
    expect((await send("POST", "/admin/wikis/remove", { body: { keys: [k] } })).status).toBe(401);
    for (const token of [d.token, grant.access, "wrong-key"]) expect([401, 403], token.slice(0, 6)).toContain((await batch([k], { token })).status);
    const noCode = await batch([k], { noTotp: true });
    expect(noCode.status).toBe(401);
    expect(noCode.text).toMatch(/one-time code/);
    expect((await batch([k], { headers: { "x-shapa-totp": "000000" } })).status).toBe(401);
    expect(await n("wikis", "key = ?", k)).toBe(1);
  });

  it("one wiki failing part-way is rolled back alone; the others are still removed", async () => {
    const bad = await stray();
    const good = await stray();
    await sql((s) => s.exec(`CREATE TRIGGER block_one BEFORE DELETE ON wikis WHEN OLD.key = '${bad.k}' BEGIN SELECT RAISE(ABORT, 'blocked'); END`));
    try {
      const r = await batch([bad.k, good.k]);
      expect(r.status).toBe(200);
      expect(r.body.results[0]).toMatchObject({ key: bad.k, status: "error" });
      expect(r.body.results[1]).toMatchObject({ key: good.k, status: "removed" });
      expect(await n("records", "wiki = ?", bad.k)).toBe(2);
      expect(await n("wikis", "key = ?", good.k)).toBe(0);
    } finally {
      await sql((s) => s.exec(`DROP TRIGGER block_one`));
    }
  });
});
