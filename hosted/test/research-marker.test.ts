// Notes under research/ never carry the access marker stage:0 (operator, 2026-12-10, option A): the Worker never adds it,
// strips it on any write or sync by any device, and a one-time relabel takes it off the notes already stored. Every other
// note keeps the marker contract (note-access.test.ts).

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { RESEARCH_MARKER_KEY, migrate } from "../src/schema.js";
import { OWNER, TS, env, freshKey, get, put, rec, send, setup, sync } from "./helpers.js";
import { tool } from "./mcp-helpers.js";

const create = (token: string, w: string, body: Record<string, unknown>) => send("POST", rec(w), { token, body });
const patch = (token: string, w: string, ref: string, body: Record<string, unknown>) => send("PATCH", rec(w, `/${encodeURIComponent(ref)}`), { token, body });
const read = (token: string, w: string, ref: string) => get(rec(w, `/${encodeURIComponent(ref)}`), token);
const note = (path: string, extra: Record<string, unknown> = {}) => ({ type: "note", path, body: `body of ${path}`, ...extra });
const wireNote = (id: string, body: string, updated = TS) => ({ id, uid: "", kind: "N", created: "", updated, deleted: false, data: { body }, tags: [] as string[], links: [] });

async function world() {
  const { token: op, w } = await setup();
  const r = await send("POST", "/admin/devices", { token: OWNER, body: { name: `outside-${freshKey()}`, scopes: ["read", "write", "delete"], reach: "baseline" } });
  expect(r.status).toBe(201);
  return { op, w, base: r.body.token as string };
}

/** What the store holds for one note, read straight from the Durable Object. */
async function stored(w: string, id: string) {
  return runInDurableObject(env.STORE.getByName("main"), (_i, state) => {
    const r = state.storage.sql.exec(`SELECT tags, rev, base_vis, updated, device FROM records WHERE wiki = ? AND id = ?`, w, id).toArray()[0];
    const idx = state.storage.sql.exec(`SELECT tag FROM record_tags WHERE wiki = ? AND id = ?`, w, id).toArray().map((t) => t["tag"] as string);
    return r ? { tags: JSON.parse(r["tags"] as string) as string[], rev: r["rev"] as number, vis: r["base_vis"] as number, updated: r["updated"] as string, device: r["device"] as string, indexed: idx } : null;
  });
}

describe("research notes never carry the access marker", () => {
  it("drops stage:0 asked for by a full device on create, with a notice, and keeps it on every other note", async () => {
    const { op, w, base } = await world();
    const k = freshKey();
    const r = await create(op, w, note(`research/r-${k}.md`, { tags: ["stage:0", `t-${k}`] }));
    expect(r.status).toBe(201);
    expect(r.body.tags).toEqual([`t-${k}`]);
    expect(r.headers.get("x-shapa-notice")).toContain("research/");
    expect((await stored(w, `research/r-${k}.md`))?.indexed).toEqual([`t-${k}`]);
    expect((await read(base, w, `research/r-${k}.md`)).status).toBe(404);
    // the carve-out is research alone: arch/ and root notes keep the marker and stay readable
    for (const path of [`arch/a-${k}.md`, `root-${k}.md`]) {
      const ok = await create(op, w, note(path, { tags: ["stage:0"] }));
      expect(ok.body.tags).toEqual(["stage:0"]);
      expect(ok.headers.get("x-shapa-notice")).toBeNull();
      expect((await read(base, w, path)).status).toBe(200);
    }
  });

  it("drops stage:0 on PATCH and through MCP save and update, whoever the full device is", async () => {
    const { op, w, base } = await world();
    const k = freshKey();
    const id = `research/p-${k}.md`;
    expect((await create(op, w, note(id))).status).toBe(201);
    const p = await patch(op, w, id, { tags: ["stage:0", `t-${k}`] });
    expect(p.status).toBe(200);
    expect(p.body.tags).toEqual([`t-${k}`]);
    expect(p.headers.get("x-shapa-notice")).toContain("research/");
    expect((await read(base, w, id)).status).toBe(404);
    const m = `research/m-${k}.md`;
    expect((await tool(op, "save", { wiki: w, type: "note", path: m, body: "x", tags: ["stage:0"] })).text).toContain(`Saved ${m}`);
    expect((await stored(w, m))?.tags).toEqual([]);
    // an arch note takes and drops the marker as before
    const a = `arch/p-${k}.md`;
    await create(op, w, note(a));
    expect((await patch(op, w, a, { tags: ["stage:0"] })).body.tags).toEqual(["stage:0"]);
    expect((await read(base, w, a)).status).toBe(200);
  });

  it("gives a baseline device's research note no marker (it keeps it for every other note), and it cannot set one", async () => {
    const { op, w, base } = await world();
    const k = freshKey();
    const id = `research/b-${k}.md`;
    const made = await create(base, w, note(id, { tags: ["stage:0"] }));
    expect(made.status).toBe(201);
    expect(made.body.tags).toEqual([]);
    expect((await stored(w, id))?.vis).toBe(0);
    expect((await read(base, w, id)).status).toBe(404); // no marker, so the baseline device does not read it back
    expect((await read(op, w, id)).status).toBe(200); // the operator does
    // it cannot reach the note to edit it or set the marker there
    expect((await patch(base, w, id, { tags: ["stage:0"] })).status).toBe(404);
    expect((await stored(w, id))?.tags).toEqual([]);
    // every non-research note: the marker is added automatically; the device may take it off (T123), and the note leaves its view
    const a = await create(base, w, note(`arch/b-${k}.md`));
    expect(a.body.tags).toEqual(["stage:0"]);
    expect((await read(base, w, `arch/b-${k}.md`)).status).toBe(200);
    expect((await patch(base, w, `arch/b-${k}.md`, { tags: [] })).status).toBe(200);
    expect((await read(base, w, `arch/b-${k}.md`)).status).toBe(404);
    const root = await create(base, w, note(`b-${k}.md`));
    expect(root.body.tags).toEqual(["stage:0"]);
    // the same through the baseline device's MCP save: a research note comes out unmarked, an arch note marked
    const viaMcp = `research/mcp-${k}.md`;
    await tool(base, "save", { wiki: w, type: "note", path: viaMcp, body: "x", tags: ["stage:0"] });
    expect((await stored(w, viaMcp))?.tags).toEqual([]);
    await tool(base, "save", { wiki: w, type: "note", path: `arch/mcp-${k}.md`, body: "x" });
    expect((await stored(w, `arch/mcp-${k}.md`))?.tags).toEqual(["stage:0"]);
  });

  it("strips a marker a sync put would carry over, and a note synced into research starts with none", async () => {
    const { op, w } = await world();
    const k = freshKey();
    const id = `research/s-${k}.md`;
    expect((await sync(op, w, { ops: [put(wireNote(id, "v1"))] })).body.results[0].status).toBe("accepted");
    expect((await stored(w, id))?.tags).toEqual([]);
    // a sync never changes a note's tags (it keeps the stored ones), so a stored marker would survive an edit: the store drops it
    await runInDurableObject(env.STORE.getByName("main"), (_i, state) => {
      state.storage.sql.exec(`UPDATE records SET tags = '["stage:0"]' WHERE wiki = ? AND id = ?`, w, id);
    });
    const res = await sync(op, w, { ops: [put({ ...wireNote(id, "v2", "2026-02-01T00:00:00Z"), tags: ["stage:0"] }, 1)] });
    expect(res.body.results[0].status).toBe("accepted");
    expect((await stored(w, id))?.tags).toEqual([]);
    expect((await stored(w, id))?.indexed).toEqual([]);
    // a note put straight into research with a marker of its own is stored without it
    const res2 = await sync(op, w, { ops: [put({ ...wireNote(`research/s2-${k}.md`, "x"), tags: ["stage:0"] })] });
    expect(res2.body.results[0].status).toBe("accepted");
    expect((await stored(w, `research/s2-${k}.md`))?.tags).toEqual([]);
  });

  it("treats a note moved into and out of research/ by its new path alone", async () => {
    const { op, w, base } = await world();
    const k = freshKey();
    // out of arch/ into research/: the new note has no marker, and the old one is gone
    expect((await create(op, w, note(`arch/mv-${k}.md`, { tags: ["stage:0"] }))).status).toBe(201);
    expect((await read(base, w, `arch/mv-${k}.md`)).status).toBe(200);
    const into = await create(op, w, note(`research/mv-${k}.md`, { tags: ["stage:0"] }));
    expect(into.body.tags).toEqual([]);
    expect((await send("DELETE", rec(w, `/${encodeURIComponent(`arch/mv-${k}.md`)}`), { token: op })).status).toBe(200);
    expect((await read(base, w, `research/mv-${k}.md`)).status).toBe(404);
    // out of research/ to the root: the marker can be set there again, it is never inherited
    const out = await create(op, w, note(`mv-${k}.md`));
    expect(out.body.tags).toEqual([]);
    expect((await patch(op, w, `mv-${k}.md`, { tags: ["stage:0"] })).body.tags).toEqual(["stage:0"]);
    expect((await read(base, w, `mv-${k}.md`)).status).toBe(200);
  });
});

describe("what is no research note", () => {
  it("refuses every look-alike path as a note id, so none is a way around the folder test", async () => {
    const { op, w } = await world();
    const k = freshKey();
    const paths = [
      `Research/x-${k}.md`, `RESEARCH/x-${k}.md`, `./research/x-${k}.md`, `research/../x-${k}.md`, `research//x-${k}.md`, `/research/x-${k}.md`,
      `research%2Fx-${k}.md`, `research%2fx-${k}.md`, `research\\x-${k}.md`, `research∕x-${k}.md`, `research／x-${k}.md`,
      `rеsearch/x-${k}.md`, `research​/x-${k}.md`, `research/x-${k}.md\u0000`, `research/x-${k}.md\n`, ` research/x-${k}.md`,
      `research/sub/x-${k}.md`, `arch/../research/x-${k}.md`,
    ];
    for (const p of paths) {
      const r = await create(op, w, note(p, { tags: ["stage:0"] }));
      expect(r.status, JSON.stringify(p)).toBeGreaterThanOrEqual(400);
      expect(r.status, JSON.stringify(p)).toBeLessThan(500);
    }
    // through sync too
    const res = await sync(op, w, { ops: paths.map((p) => put({ ...wireNote(p, "x"), tags: ["stage:0"] })) });
    for (const r of res.body.results) expect(r.status, r.id).toBe("rejected");
    const listed = (await get(rec(w, "?kind=N"), op)).body.records as { id: string }[];
    expect(listed.filter((r) => r.id.includes(`x-${k}`))).toEqual([]);
  });
});

describe("the one-time relabel", () => {
  it("takes the marker off the stored research notes once, hides them from a baseline device, and is idempotent", async () => {
    const { op, w, base } = await world();
    const k = freshKey();
    const research = [`research/old1-${k}.md`, `research/old2-${k}.md`];
    for (const id of research) await create(op, w, note(id, { tags: [`gone-${k}`] }));
    await create(op, w, note(`arch/keep-${k}.md`, { tags: ["stage:0", `keep-${k}`] }));
    await create(op, w, note(`root-${k}.md`, { tags: ["stage:0"] }));
    await create(op, w, note(`research/none-${k}.md`));
    const stub = env.STORE.getByName("main");
    // a store as it was before the rule: research notes carrying the marker, visible to a baseline device, the flag missing
    await runInDurableObject(stub, (_i, state) => {
      const sql = state.storage.sql;
      for (const id of research) {
        sql.exec(`UPDATE records SET tags = ?, base_vis = 1 WHERE wiki = ? AND id = ?`, JSON.stringify([`gone-${k}`, "stage:0"].sort()), w, id);
        sql.exec(`INSERT OR IGNORE INTO record_tags (wiki, tag, id, kind, open, vis, rank, seq, rev)
                  SELECT wiki, 'stage:0', id, 'N', 0, 1, 1000, seq, rev FROM records WHERE wiki = ? AND id = ?`, w, id);
        sql.exec(`UPDATE record_tags SET vis = 1 WHERE wiki = ? AND id = ?`, w, id);
      }
      sql.exec(`DELETE FROM meta WHERE key = ?`, RESEARCH_MARKER_KEY);
    });
    for (const id of research) expect((await read(base, w, id)).status).toBe(200);
    const before = await Promise.all(research.map((id) => stored(w, id)));
    const archBefore = await stored(w, `arch/keep-${k}.md`);
    const count = await runInDurableObject(stub, (_i, state) => {
      migrate(state.storage.sql);
      expect(state.storage.sql.exec(`SELECT 1 FROM meta WHERE key = ?`, RESEARCH_MARKER_KEY).toArray()).toHaveLength(1);
      return Number(state.storage.sql.exec(`SELECT value FROM meta WHERE key = 'rev'`).one()["value"]);
    });
    for (const [i, id] of research.entries()) {
      const now = await stored(w, id);
      expect(now?.tags, id).toEqual([`gone-${k}`]);
      expect(now?.vis, id).toBe(0);
      expect(now?.indexed.sort(), id).toEqual([`gone-${k}`]);
      expect(now!.rev, id).toBeGreaterThan(before[i]!.rev); // a syncing device pulls the change
      expect(now?.updated, id).toBe(before[i]!.updated); // the content is as it was
      expect(now?.device, id).toBe(before[i]!.device);
      expect((await read(base, w, id)).status, id).toBe(404);
      expect((await read(op, w, id)).status, id).toBe(200);
    }
    // nothing else moved: the arch and root notes keep the marker and the baseline device still reads them
    expect(await stored(w, `arch/keep-${k}.md`)).toEqual(archBefore);
    expect((await stored(w, `root-${k}.md`))?.tags).toEqual(["stage:0"]);
    expect((await read(base, w, `arch/keep-${k}.md`)).status).toBe(200);
    expect((await read(base, w, `root-${k}.md`)).status).toBe(200);
    // the tag counts a baseline device sees follow
    expect((await get(`/v1/tags?wiki=${w}&system=1`, base)).text).not.toContain(`gone-${k}`);
    expect((await get(`/v1/tags?wiki=${w}&system=1`, op)).text).toContain(`gone-${k}`);
    expect((await get(rec(w, "?kind=N"), base)).body.records.map((r: { id: string }) => r.id).sort()).toEqual([`arch/keep-${k}.md`, `root-${k}.md`]);
    // idempotent: a second run, and a run with the flag removed, find nothing and bump nothing
    const after = await runInDurableObject(stub, (_i, state) => {
      const sql = state.storage.sql;
      migrate(sql);
      sql.exec(`DELETE FROM meta WHERE key = ?`, RESEARCH_MARKER_KEY);
      migrate(sql);
      return Number(sql.exec(`SELECT value FROM meta WHERE key = 'rev'`).one()["value"]);
    });
    expect(after).toBe(count);
  });
});
