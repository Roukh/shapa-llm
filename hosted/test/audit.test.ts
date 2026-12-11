// The per-call audit log (F44, J260): every call a device makes is a row (tool, wiki, outcome, where from), nothing secret is in it,
// and it is bounded without ever pushing a security event or another device's calls out.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { CALLS_MAX_ROWS, CALLS_PER_DEVICE, Calls } from "../src/calls.js";
import { OWNER, env, freshKey, get, mintAll, rec, send, wiki } from "./helpers.js";
import { tool } from "./mcp-helpers.js";

const stub = () => env.STORE.getByName("main");
const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(stub(), (_i, state) => fn(state.storage.sql));
type Call = { id: number; ts: string; device: string; tool: string; wiki: string; outcome: string; code: string; detail: string; ip: string; session: string };
const calls = async (q = "") => (await send("GET", `/admin/calls?limit=500${q}`, { token: OWNER })).body.calls as Call[];
const narrow = (id: string, profile: unknown) => send("PUT", `/admin/devices/${id}/profile`, { token: OWNER, body: { profile } });
const n = (table: string, where = "1 = 1") => sql((s) => Number(s.exec(`SELECT COUNT(*) AS n FROM ${table} WHERE ${where}`).one()["n"]));

async function device() {
  const d = await mintAll("audited");
  const w = freshKey();
  await wiki(d.token, w);
  return { ...d, w };
}

describe("call audit: what is logged", () => {
  it("logs every call with its tool, wiki and outcome: a read, a write, an error, a refusal and a refused write", async () => {
    const d = await device();
    await get(rec(d.w), d.token);
    await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: "A line for the audit log test." } });
    await get(`${rec(d.w)}/M99`, d.token);
    await tool(d.token, "search", { query: "audit" });
    await narrow(d.id, { name: "scribe", tools_deny: ["delete"], tools_allow: null, writes_per_hour: 1 });
    await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: "The one write the cap lets through." } });
    await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: "A second write that the cap refuses." } });
    await send("DELETE", `${rec(d.w)}/M1`, { token: d.token });
    const mine = (await calls(`&device=${d.id}`)).reverse();
    const brief = mine.map((c) => `${c.tool}:${c.outcome}${c.code ? `:${c.code}` : ""}`);
    expect(brief).toEqual(["wiki_put:ok", "list:ok", "save:ok", "record:error:not_found", "search:ok", "save:ok", "save:quota:rate_limited", "delete:denied:forbidden"]);
    expect(mine.every((c) => c.device === d.id && c.ts && c.ip !== undefined)).toBe(true);
    expect(mine.filter((c) => c.wiki === d.w).length).toBeGreaterThanOrEqual(5);
    expect((await calls(`&device=${d.id}&outcome=quota`)).map((c) => c.tool)).toEqual(["save"]);
  });

  it("names the MCP tool a call came through, not the store method behind it", async () => {
    const d = await device();
    await tool(d.token, "ledger_add", { wiki: d.w, kind: "task", title: "A task for the audit log" });
    await tool(d.token, "ledger_set", { wiki: d.w, id: "T1", action: "claim" });
    expect((await calls(`&device=${d.id}`)).map((c) => c.tool).reverse()).toEqual(["wiki_put", "ledger_add", "ledger_set"]);
  });

  it("holds no token, no owner key, no record text and no body: the tool, the wiki, the outcome and the first words of a refusal only", async () => {
    const d = await device();
    const secretish = "zq-distinctive-summary-text-9876";
    await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: secretish, body: "a long body of text, also distinctive 12345" } });
    await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: `${secretish} my password is hunter2hunter2` } });
    const text = JSON.stringify(await calls(`&device=${d.id}`));
    for (const leak of [secretish, "distinctive 12345", "hunter2", d.token, d.token.split("_")[2]!, OWNER]) expect(text).not.toContain(leak);
  });

  it("a call refused before it reaches a device (a revoked or unknown credential) is not a device's call", async () => {
    const d = await device();
    const before = await n("call_log", `device = '${d.id}'`);
    await send("DELETE", `/admin/devices/${d.id}`, { token: OWNER });
    expect((await get(rec(d.w), d.token)).status).toBe(401);
    expect(await n("call_log", `device = '${d.id}'`)).toBe(before);
  });

  it("is the owner's: a device token never reads it, and the security events do not carry it", async () => {
    const d = await device();
    await get(rec(d.w), d.token);
    expect((await send("GET", "/admin/calls", { token: d.token })).status).toBe(401);
    expect((await send("GET", "/admin/calls")).status).toBe(401);
    expect((await send("GET", "/admin/calls?limit=501", { token: OWNER })).status).toBe(400);
    expect((await send("GET", "/admin/calls?outcome=bogus", { token: OWNER })).status).toBe(400);
    const events = (await send("GET", "/admin/events?limit=500", { token: OWNER })).body.events as { event: string }[];
    expect(events.some((e) => e.event === "call")).toBe(false);
  });
});

describe("call audit: bounded, and never at the cost of another log", () => {
  it("keeps a device's newest rows, so a device that calls in a loop evicts only its own history", async () => {
    const a = await device();
    const b = await device();
    await get(rec(b.w), b.token);
    const keep = await n("call_log", `device = '${b.id}'`);
    await sql((s) => {
      for (let i = 0; i < CALLS_PER_DEVICE + 150; i++) s.exec(`INSERT INTO call_log (ts, device, tool, outcome) VALUES ('2026-12-01T00:00:00Z', ?, 'search', 'ok')`, a.id);
    });
    for (let i = 0; i < 30; i++) await get(rec(a.w), a.token); // a trim runs every 25th row
    expect(await n("call_log", `device = '${a.id}'`)).toBeLessThanOrEqual(CALLS_PER_DEVICE + 25);
    expect(await n("call_log", `device = '${a.id}'`)).toBeGreaterThan(CALLS_PER_DEVICE - 5);
    expect(await n("call_log", `device = '${b.id}'`)).toBe(keep);
  });

  it("never crowds out a security event: a flood of calls leaves device_events as it was, and the overall cap and age drop only calls", async () => {
    const d = await device();
    await send("DELETE", `/admin/devices/${(await device()).id}`, { token: OWNER }); // a revocation is a security event
    const events = await n("device_events");
    await sql((s) => {
      for (let i = 0; i < 400; i++) s.exec(`INSERT INTO call_log (ts, device, tool, outcome) VALUES ('2026-01-01T00:00:00Z', ?, 'search', 'ok')`, `f${i}`);
    });
    await get(rec(d.w), d.token);
    await calls(); // listing prunes: the January rows are older than the age limit
    expect(await n("call_log", `ts < '2026-02-01'`)).toBe(0);
    expect(await n("device_events")).toBeGreaterThanOrEqual(events);
    await sql((s) => {
      s.exec(`DELETE FROM call_log`);
      for (let i = 0; i < CALLS_MAX_ROWS + 300; i++) s.exec(`INSERT INTO call_log (ts, device, tool, outcome) VALUES (?, ?, 'search', 'ok')`, new Date().toISOString().replace(/\.\d{3}Z$/, "Z"), `g${i % 40}`);
    });
    await calls();
    expect(await n("call_log")).toBeLessThanOrEqual(CALLS_MAX_ROWS);
    expect(await n("device_events")).toBeGreaterThanOrEqual(events);
  });

  it("cuts every field to its width and turns control characters into spaces, so one call cannot write a huge or forged line", async () => {
    await runInDurableObject(stub(), (_i, state) => {
      const log = new Calls(state.storage.sql);
      const huge = `${"x".repeat(100_000)}\n2026-01-01T00:00:00Z FORGED \u001b[31mred\u2028line`;
      log.add({ device: "d".repeat(500), tool: huge, wiki: huge, outcome: "error", code: huge, detail: `first\nsecond ${huge}`, session: huge }, { ip: huge, country: huge, asn: "", ua: huge });
      const row = state.storage.sql.exec(`SELECT * FROM call_log ORDER BY id DESC LIMIT 1`).one();
      expect(String(row["detail"]).length).toBeLessThanOrEqual(160);
      expect(String(row["wiki"]).length).toBeLessThanOrEqual(64);
      expect(String(row["tool"]).length).toBeLessThanOrEqual(32);
      expect(String(row["code"]).length).toBeLessThanOrEqual(24);
      expect(String(row["device"]).length).toBeLessThanOrEqual(16);
      expect(String(row["ip"]).length).toBeLessThanOrEqual(64);
      expect(String(row["country"]).length).toBeLessThanOrEqual(4);
      expect(String(row["session"]).length).toBeLessThanOrEqual(12);
      expect(String(row["detail"])).toBe("first second " + "x".repeat(160 - "first second ".length));
      for (const col of ["detail", "wiki", "tool", "code"]) expect(String(row[col])).not.toMatch(/[\n\r\u001b\u2028]/);
    });
  });

  it("the daily alarm trims the log too", async () => {
    await sql((s) => s.exec(`INSERT INTO call_log (ts, device, tool, outcome) VALUES ('2020-01-01T00:00:00Z', 'oldoldoldoldold1', 'search', 'ok')`));
    await runInDurableObject(stub(), async (instance) => {
      await instance.alarm();
    });
    expect(await n("call_log", `device = 'oldoldoldoldold1'`)).toBe(0);
  });
});
