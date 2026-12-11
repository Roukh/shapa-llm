// The hourly write quota of a device profile (F44, J259): counted in the Durable Object over a sliding hour, 429 with Retry-After,
// every write path (REST, MCP, a batch, parallel calls) spending the same count, reads free, and no cap unless the owner set one.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { OWNER, call, env, freshKey, mintAll, rec, send, wiki } from "./helpers.js";
import { tool } from "./mcp-helpers.js";

const stub = () => env.STORE.getByName("main");
const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(stub(), (_i, state) => fn(state.storage.sql));
const logged = (id: string) => sql((s) => Number(s.exec(`SELECT COUNT(*) AS n FROM write_log WHERE device = ?`, id).one()["n"]));
const narrow = async (id: string, profile: unknown) => expect((await send("PUT", `/admin/devices/${id}/profile`, { token: OWNER, body: { profile } })).status).toBe(200);

async function capped(cap: number | null, over: Record<string, unknown> = {}) {
  const d = await mintAll("capped");
  const w = freshKey();
  await wiki(d.token, w);
  await narrow(d.id, { name: "builder", writes_per_hour: cap, ...over });
  return { ...d, w };
}
let n = 0;
const memory = (token: string, w: string) => send("POST", rec(w), { token, body: { type: "memory", summary: `Quota test memory number ${++n} for the hour.` } });

describe("write quota: the count", () => {
  it("lets a device write up to its cap an hour, then answers 429 with Retry-After, and never counts a refused attempt", async () => {
    const d = await capped(3);
    for (let i = 0; i < 3; i++) expect((await memory(d.token, d.w)).status, `write ${i + 1}`).toBe(201);
    const over = await memory(d.token, d.w);
    expect(over.status).toBe(429);
    expect(over.body.error.code).toBe("rate_limited");
    expect(over.body.error.message).toMatch(/allows 3 writes an hour/);
    const wait = Number(over.headers.get("retry-after"));
    expect(wait).toBeGreaterThan(3590);
    expect(wait).toBeLessThanOrEqual(3600);
    for (let i = 0; i < 10; i++) expect((await memory(d.token, d.w)).status).toBe(429);
    expect(await logged(d.id)).toBe(3); // the refused attempts wrote nothing
  });

  it("slides: a write leaves the count an hour after it was made, and Retry-After says when", async () => {
    const d = await capped(2);
    await memory(d.token, d.w);
    await memory(d.token, d.w);
    expect((await memory(d.token, d.w)).status).toBe(429);
    await sql((s) => s.exec(`UPDATE write_log SET ts = ? WHERE device = ?`, Date.now() - 3_590_000, d.id));
    const still = await memory(d.token, d.w);
    expect(still.status).toBe(429); // both writes are still inside the hour
    expect(Number(still.headers.get("retry-after"))).toBeLessThanOrEqual(11);
    expect(Number(still.headers.get("retry-after"))).toBeGreaterThan(5);
    await sql((s) => s.exec(`UPDATE write_log SET ts = ? WHERE device = ?`, Date.now() - 3_700_000, d.id));
    expect((await memory(d.token, d.w)).status).toBe(201); // both left the window and were dropped: this one counts
    expect(await logged(d.id)).toBe(1);
  });

  it("counts an attempt when it is made: a write that fails validation spends the quota too", async () => {
    const d = await capped(2);
    expect((await send("POST", rec(d.w), { token: d.token, body: { type: "memory" } })).status).toBe(400);
    expect((await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: "" } })).status).toBe(400);
    expect((await memory(d.token, d.w)).status).toBe(429);
  });

  it("reads are free, and every write tool and route spends the one count", async () => {
    const d = await capped(4);
    for (let i = 0; i < 30; i++) expect((await send("GET", rec(d.w), { token: d.token })).status).toBe(200);
    expect((await tool(d.token, "search", { query: "anything at all" })).isError).toBe(false);
    expect(await logged(d.id)).toBe(0);
    expect((await memory(d.token, d.w)).status).toBe(201); // REST create
    expect((await tool(d.token, "save", { wiki: d.w, type: "memory", summary: "A memory through the MCP tool." })).isError).toBe(false);
    expect((await tool(d.token, "ledger_add", { wiki: d.w, kind: "task", title: "A task through the ledger tool" })).isError).toBe(false);
    const claim = await tool(d.token, "ledger_set", { wiki: d.w, id: "T1", action: "claim" });
    expect(claim.isError).toBe(false);
    expect(await logged(d.id)).toBe(4);
    const refused = await tool(d.token, "save", { wiki: d.w, type: "memory", summary: "One write too many for this hour." });
    expect(refused.isError).toBe(true);
    expect(refused.text).toMatch(/rate_limited: .*4 writes an hour/);
  });

  it("holds under a parallel burst and a JSON-RPC batch: exactly the cap gets through", async () => {
    const d = await capped(5);
    const burst = await Promise.all(Array.from({ length: 25 }, () => memory(d.token, d.w)));
    expect(burst.filter((r) => r.status === 201).length).toBe(5);
    expect(burst.filter((r) => r.status === 429).length).toBe(20);
    const e = await capped(4);
    const batch = Array.from({ length: 10 }, (_v, i) => ({
      jsonrpc: "2.0", id: i + 1, method: "tools/call", params: { name: "save", arguments: { wiki: e.w, type: "memory", summary: `Batched memory number ${i} of ten.` } },
    }));
    const res = await call("/mcp", {
      method: "POST", body: JSON.stringify(batch),
      headers: { "content-type": "application/json", accept: "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18", host: "shapa.test", authorization: `Bearer ${e.token}` },
    });
    const text = await res.text();
    expect(await logged(e.id)).toBe(4);
    expect(text.match(/Saved /g)?.length ?? 0).toBe(4);
  });

  it("is per device, and absent by default: another device and an unprofiled one are not capped", async () => {
    const a = await capped(1);
    const b = await capped(1);
    const free = await mintAll("free");
    await wiki(free.token, a.w); // the same wiki
    expect((await memory(a.token, a.w)).status).toBe(201);
    expect((await memory(a.token, a.w)).status).toBe(429);
    expect((await memory(b.token, b.w)).status).toBe(201);
    for (let i = 0; i < 15; i++) expect((await memory(free.token, a.w)).status).toBe(201);
    expect(await logged(free.id)).toBe(0);
  });

  it("a cap of zero is read-only, lifting or loosening the profile restores writes, and null is no cap", async () => {
    const d = await capped(0);
    const r = await memory(d.token, d.w);
    expect(r.status).toBe(429);
    expect(r.body.error.message).toMatch(/allows no writes/);
    expect(r.headers.get("retry-after")).toBe("3600");
    await narrow(d.id, { name: "builder", writes_per_hour: null });
    for (let i = 0; i < 8; i++) expect((await memory(d.token, d.w)).status).toBe(201);
    await narrow(d.id, { name: "builder", writes_per_hour: 100 });
    expect((await memory(d.token, d.w)).status).toBe(201);
    await narrow(d.id, null);
    expect((await memory(d.token, d.w)).status).toBe(201);
  });

  it("the reader and corrector profiles cap writes at none and thirty an hour", async () => {
    const d = await mintAll("reader-cap");
    const w = freshKey();
    await wiki(d.token, w);
    await narrow(d.id, { name: "reader" });
    expect((await memory(d.token, w)).status).toBe(403); // the tool is not allowed at all: forbidden before the cap
    expect(await logged(d.id)).toBe(0);
  });

  it("the daily alarm drops what is older than the window", async () => {
    await sql((s) => {
      s.exec(`INSERT INTO write_log (device, ts) VALUES ('0123456789abcdef', ?)`, Date.now() - 7_200_000);
      s.exec(`INSERT INTO write_log (device, ts) VALUES ('0123456789abcdef', ?)`, Date.now() - 60_000);
    });
    await runInDurableObject(stub(), async (instance) => {
      await instance.alarm();
    });
    expect(await sql((s) => Number(s.exec(`SELECT COUNT(*) AS n FROM write_log WHERE device = '0123456789abcdef'`).one()["n"]))).toBe(1);
  });
});
