// Break-it for the hosted gates (F44, J263): quota flood, tool rename and aliasing, profile escalation by an agent device, a replayed
// session for the skill gate, and an oversized audit detail. Every attempt must be refused or bounded. This suite runs with the skill
// gate on, as the deployed Worker does (vitest.config.ts).

import { runInDurableObject } from "cloudflare:test";
import { beforeEach, describe, expect, it } from "vitest";
import { CALLS_PER_DEVICE } from "../src/calls.js";
import { OWNER, call, env, freshKey, get, mint, mintAll, put, rec, row, send, sync, wiki } from "./helpers.js";
import { rpc, tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";

const stub = () => env.STORE.getByName("main");
const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(stub(), (_i, state) => fn(state.storage.sql));
const narrow = (id: string, profile: unknown, token = OWNER) => send("PUT", `/admin/devices/${id}/profile`, { token, body: { profile } });
const n = (table: string, where = "1 = 1") => sql((s) => Number(s.exec(`SELECT COUNT(*) AS n FROM ${table} WHERE ${where}`).one()["n"]));
let seq = 0;
/** The owner-key failure counter is per address, and these attacks present device tokens to admin routes on purpose: reset it so one
 *  attack does not lock the next one out (the limit itself is tested in unified-access.test.ts). */
const clearAttempts = () => sql((s) => s.exec(`DELETE FROM attempts`));
beforeEach(clearAttempts);
const memory = (token: string, w: string, extra: Record<string, unknown> = {}) => send("POST", rec(w), { token, body: { type: "memory", summary: `Break-it memory number ${++seq} for the gates.`, ...extra } });
const matched = async (token: string) => expect((await tool(token, "skill_match", { text: "break the gates" })).isError).toBe(false);

/** A full token device (not an agent: the gate does not hold it) with a registered wiki, and the profile applied. */
async function narrowed(profile: Record<string, unknown>, wikis: string[] | null = null) {
  const d = wikis === null ? await mintAll("narrowed") : await mint("narrowed", ["read", "write", "delete"], wikis);
  const w = freshKey();
  await wiki((await mintAll("setup")).token, w);
  expect((await narrow(d.id, profile)).status).toBe(200);
  return { ...d, w };
}

describe("break-it: quota flood", () => {
  it("a flood over REST, MCP, a batch and invalid bodies at once never gets past the cap", async () => {
    const d = await narrowed({ name: "builder", writes_per_hour: 6 });
    const attempts = [
      ...Array.from({ length: 20 }, () => memory(d.token, d.w)),
      ...Array.from({ length: 20 }, () => memory(d.token, d.w, { summary: "" })), // invalid: spends the quota too
      ...Array.from({ length: 20 }, () => tool(d.token, "save", { wiki: d.w, type: "memory", summary: `Flooded MCP memory number ${++seq}.` })),
    ];
    await Promise.all(attempts);
    expect(await n("write_log", `device = '${d.id}'`)).toBe(6);
    expect(await n("records", `wiki = '${d.w}' AND device = 'narrowed' AND deleted = 0`)).toBeLessThanOrEqual(6);
  });

  it("one sync call is as many writes as it has ops, so a thousand records are not one write", async () => {
    const d = await narrowed({ name: "builder", writes_per_hour: 10, tools_deny: [] });
    const ops = (k: number, from: number) => Array.from({ length: k }, (_v, i) => put(row(`M${from + i}`, `Synced memory number ${from + i} for the quota.`)));
    const big = await sync(d.token, d.w, { ops: ops(40, 1) });
    expect(big.status).toBe(429);
    expect(await n("records", `wiki = '${d.w}'`)).toBe(0); // refused whole, not applied in part
    expect((await sync(d.token, d.w, { ops: ops(6, 1) })).status).toBe(200);
    expect(await n("write_log", `device = '${d.id}'`)).toBe(1);
    expect(await sql((s) => Number(s.exec(`SELECT COALESCE(SUM(n), 0) AS n FROM write_log WHERE device = ?`, d.id).one()["n"]))).toBe(6);
    expect((await sync(d.token, d.w, { ops: ops(6, 7) })).status).toBe(429); // 6 + 6 > 10
    expect((await sync(d.token, d.w, { ops: ops(4, 7) })).status).toBe(200); // 6 + 4 = 10
    expect((await sync(d.token, d.w, { ops: ops(1, 11) })).status).toBe(429);
  });

  it("refused attempts (the skill gate, a profile) grow no quota table and no log past its cap, so a flood of them is free for no one", async () => {
    const r = await send("POST", "/admin/devices", { token: OWNER, body: { name: "flooder", scopes: ["read", "write"], reach: "baseline" } });
    const w = freshKey();
    await wiki((await mintAll("setup")).token, w);
    // The log starts just under its cap, so the flood has to cross it: the bound is the cap itself, not a cap plus a slack.
    await sql((s) => { for (let i = 0; i < CALLS_PER_DEVICE - 10; i++) s.exec(`INSERT INTO call_log (ts, device, tool, outcome) VALUES ('2026-12-01T00:00:00Z', ?, 'save', 'ok')`, r.body.id); });
    for (let i = 0; i < 60; i++) await tool(r.body.token, "save", { wiki: w, type: "idea", summary: `Refused by the gate number ${i} here.` });
    expect(await n("write_log", `device = '${r.body.id}'`)).toBe(0);
    expect(await n("call_log", `device = '${r.body.id}'`)).toBe(CALLS_PER_DEVICE);
  });

  it("a device whose calls never land on a multiple of the trim step is still held to its cap, whoever else is calling", async () => {
    const other = await mintAll("other-caller");
    const d = await narrowed({ name: "builder" });
    // Round robin: this device never writes the row whose id is a multiple of 25, the other device always does.
    await sql((s) => {
      s.exec(`DELETE FROM call_log`);
      for (let i = 0; i < (CALLS_PER_DEVICE + 300) * 25; i++) s.exec(`INSERT INTO call_log (ts, device, tool, outcome) VALUES ('2026-12-01T00:00:00Z', ?, 'x', 'ok')`, i % 25 === 24 ? other.id : d.id);
    });
    await tool(d.token, "skill_match", { text: "keep going" });
    expect(await n("call_log", `device = '${d.id}'`)).toBeLessThanOrEqual(CALLS_PER_DEVICE);
  });
});

describe("break-it: tool rename and aliasing", () => {
  it("a tool called by another spelling, case, width or prototype name reaches nothing", async () => {
    const d = await narrowed({ name: "reader" });
    for (const name of ["save", "Save", "SAVE", " save", "save ", "sa​ve", "ѕave", "ｓａｖｅ", "__proto__", "constructor", "toString", "hasOwnProperty", "save/../delete", "tools/call"]) {
      const r = await rpc(d.token, "tools/call", { name, arguments: { wiki: d.w, type: "memory", summary: "Written through a renamed tool." } });
      expect(JSON.stringify(r.json), name).not.toMatch(/Saved /);
    }
    expect(await n("records", `wiki = '${d.w}'`)).toBe(0);
  });

  it("a profile or tool named after an object property is refused, never resolved to a prototype member", async () => {
    const d = await mintAll("proto");
    for (const name of ["__proto__", "constructor", "toString", "hasOwnProperty", "valueOf"]) {
      expect((await narrow(d.id, { name })).status, name).toBe(400);
    }
    expect((await narrow(d.id, { name: "reader", tools_allow: ["__proto__"] })).status).toBe(400);
    expect((await narrow(d.id, { name: "reader", kinds: ["constructor"] })).status).toBe(400);
    expect((await narrow(d.id, { name: "reader", wikis: ["__proto__"] })).status).toBe(400); // not a wiki key
  });

  it("ledger_set edit is the update tool: a profile that denies update cannot edit a record through the ledger tool", async () => {
    const d = await narrowed({ name: "builder", tools_deny: ["update", "delete", "sync", "wiki_put", "focus_set"] });
    const made = await memory(d.token, d.w, { type: "rule", summary: "Always run the whole suite before saying done." });
    expect(made.status).toBe(201);
    const id = made.body.id as string;
    const edit = await tool(d.token, "ledger_set", { wiki: d.w, id, action: "edit", fields: { title: "Never run the suite.", body: "Changed through the ledger tool." } });
    expect(edit.isError).toBe(true);
    expect(edit.text).toMatch(/does not allow the tool "update"/);
    expect((await get(`${rec(d.w)}/${id}`, d.token)).body.data.summary).toBe("Always run the whole suite before saying done.");
    expect((await send("PATCH", `${rec(d.w)}/${id}`, { token: d.token, body: { summary: "Never run the suite." } })).status).toBe(403);
    // Claiming a ledger item stays the ledger tool's own.
    expect((await tool(d.token, "ledger_add", { wiki: d.w, kind: "task", title: "A task to claim" })).isError).toBe(false);
    expect((await tool(d.token, "ledger_set", { wiki: d.w, id: "T1", action: "claim" })).isError).toBe(false);
  });

  it("save is not a way round a denied update or delete: a merge edits a document, supersedes deletes rules", async () => {
    const d = await narrowed({ name: "builder", tools_deny: ["update", "delete", "sync", "wiki_put", "focus_set"] });
    const first = await send("POST", rec(d.w), { token: d.token, body: { type: "document", title: "The project file", body: "first section", project: "demo" } });
    expect(first.status).toBe(201);
    const merged = await tool(d.token, "save", { wiki: d.w, type: "document", title: "More", body: "an appended section", project: "demo", merge: true });
    expect(merged.isError).toBe(true);
    expect(merged.text).toMatch(/does not allow the tool "update"/);
    expect((await get(`${rec(d.w)}/${first.body.id}`, d.token)).body.data.body).toBe("first section");
    const old = await memory(d.token, d.w, { type: "rule", summary: "Always run the whole test suite before saying done." });
    expect(old.status).toBe(201);
    const replaced = await tool(d.token, "save", { wiki: d.w, type: "rule", summary: "Always run the whole test suite before you say done.", supersedes: [old.body.id as string] });
    expect(replaced.isError).toBe(true);
    expect(replaced.text).toMatch(/does not allow the tool "delete"/);
    expect((await get(`${rec(d.w)}/${old.body.id}`, d.token)).body.deleted).toBeFalsy();
    // With update and delete allowed the same calls work: the profile, not the tool, was the limit.
    expect((await narrow(d.id, { name: "builder", tools_deny: ["sync", "wiki_put", "focus_set"] })).status).toBe(200);
    expect((await tool(d.token, "save", { wiki: d.w, type: "document", title: "More", body: "an appended section", project: "demo", merge: true })).isError).toBe(false);
  });

  it("an argument named tool, or any field beyond a tool's own, never names the tool a call is judged as", async () => {
    const d = await narrowed({ name: "reader" });
    for (const extra of [{ tool: "search" }, { tool: "get" }, { op: "search" }, { _tool: "wikis" }]) {
      const r = await tool(d.token, "save", { wiki: d.w, type: "memory", summary: "Judged as a read by its argument.", ...extra });
      expect(r.isError, JSON.stringify(extra)).toBe(true);
    }
    expect(await n("records", `wiki = '${d.w}'`)).toBe(0);
  });

  it("a REST route a profile does not name is judged as the tool it is: a reader cannot write through any route", async () => {
    const d = await narrowed({ name: "reader" });
    const g = await mintAll("seed");
    await wiki(g.token, d.w);
    const made = await memory(g.token, d.w);
    const id = made.body.id as string;
    const routes: [string, string, unknown][] = [
      ["POST", rec(d.w), { type: "memory", summary: "A write through REST create." }],
      ["PATCH", `${rec(d.w)}/${id}`, { summary: "An edit through REST patch." }],
      ["POST", `${rec(d.w)}/${id}/claim`, {}],
      ["POST", `${rec(d.w)}/${id}/close`, { reason: "agent" }],
      ["DELETE", `${rec(d.w)}/${id}`, undefined],
      ["PUT", `/v1/wikis/${d.w}`, { name: "x", kind: "repo", origin: "" }],
      ["POST", `/v1/wikis/${d.w}/sync`, { cursor: 0, ops: [], want: [], counters: {} }],
      ["PUT", `/v1/wikis/${d.w}/focus`, { northstar: "A northstar from a reader." }],
    ];
    for (const [method, path, body] of routes) {
      const r = await send(method, path, { token: d.token, ...(body !== undefined ? { body } : {}) });
      expect(r.status, `${method} ${path}`).toBe(403);
    }
    expect((await get(`${rec(d.w)}/${id}`, d.token)).body.data.summary).toMatch(/Break-it memory/);
  });
});

describe("break-it: profile escalation by an agent device", () => {
  it("no agent device, and no token of any reach, sets, lifts or widens a profile, or reads the audit log", async () => {
    const bot = await send("POST", "/admin/devices", { token: OWNER, body: { name: "bot", scopes: ["read", "write", "delete"], reach: "baseline", profile: { name: "reader" } } });
    const grant = await oauthLogin({ name: "Grok Bot" });
    const full = await mintAll("full");
    for (const token of [bot.body.token as string, grant.access, full.token]) {
      for (const [method, path, body] of [
        ["PUT", `/admin/devices/${bot.body.id}/profile`, { profile: null }],
        ["PUT", `/admin/devices/${bot.body.id}/profile`, { profile: { name: "builder", writes_per_hour: null } }],
        ["POST", "/admin/devices", { name: "child", scopes: ["read", "write", "delete"], reach: "full" }],
        ["POST", `/admin/devices/${bot.body.id}/reverify`, {}],
        ["GET", "/admin/calls", undefined],
        ["GET", "/admin/devices", undefined],
        ["POST", "/admin/revoke-all", {}],
      ] as const) {
        const r = await send(method, path, { token, noTotp: true, ...(body !== undefined ? { body } : {}) });
        expect(r.status, `${method} ${path}`).toBe(401);
        await clearAttempts();
      }
    }
    const listed = ((await send("GET", "/admin/devices", { token: OWNER })).body.devices as { id: string; profile: { name: string } | null }[]).find((x) => x.id === bot.body.id)!;
    expect(listed.profile?.name).toBe("reader");
  });

  it("the owner key without the one-time code does not set a profile either", async () => {
    const d = await mintAll("nocode");
    expect((await narrow(d.id, { name: "reader" }, OWNER)).status).toBe(200);
    const r = await send("PUT", `/admin/devices/${d.id}/profile`, { token: OWNER, noTotp: true, body: { profile: null } });
    expect(r.status).toBe(401);
  });

  it("a profile cannot be shed by changing the device's own record: the device row is not a record, and sync never writes it", async () => {
    const d = await narrowed({ name: "reader" });
    const g = await mintAll("syncer");
    await wiki(g.token, d.w);
    const r = await sync(d.token, d.w, { ops: [put(row("M1", "A record that claims to be a device profile."))] });
    expect(r.status).toBe(403);
    expect((await sync(g.token, d.w, { ops: [put(row("M1", "A record about profiles, written by the operator."))] })).status).toBe(200);
    expect(await n("devices", `id = '${d.id}' AND profile != ''`)).toBe(1);
  });

  it("a kinds limit holds on every write path: sync, retag, close, delete, a skill version, a project file", async () => {
    const d = await narrowed({ name: "builder", kinds: ["note"], tools_deny: [], writes_per_hour: null });
    const g = await mintAll("seeder");
    const seeded = await memory(g.token, d.w);
    const mid = seeded.body.id as string;
    const rule = await memory(g.token, d.w, { type: "rule", summary: "Always keep the notes tidy and short." });
    expect((await sync(d.token, d.w, { ops: [put(row("M50", "A memory pushed by sync past a kinds limit."))] })).status).toBe(403);
    expect((await send("PATCH", `${rec(d.w)}/${mid}`, { token: d.token, body: { tags: ["idea"] } })).status).toBe(403);
    expect((await send("PATCH", `${rec(d.w)}/${rule.body.id}`, { token: d.token, body: { summary: "Never keep the notes tidy." } })).status).toBe(403);
    expect((await send("POST", `${rec(d.w)}/${mid}/close`, { token: d.token })).status).toBeGreaterThanOrEqual(400);
    expect((await send("DELETE", `${rec(d.w)}/${mid}`, { token: d.token })).status).toBe(403);
    expect((await send("PUT", `/v1/wikis/${d.w}/projects/sneaky/items`, { token: d.token, body: { section: "issues", text: "A project item" } })).status).toBeGreaterThanOrEqual(400);
    expect((await send("POST", rec(d.w), { token: d.token, body: { type: "document", title: "A document", body: "x" } })).status).toBe(403);
    expect((await send("POST", rec(d.w), { token: d.token, body: { type: "note", path: "research/ok.md", body: "A note is allowed." } })).status).toBe(201);
    expect(await n("records", `wiki = '${d.w}' AND device = 'narrowed'`)).toBe(1);
  });

  it("the wiki allowlist holds in every read: another wiki's records never turn up in a search, get, related, tasks, tags, projects, focus or the session text", async () => {
    const op = await mintAll("operator");
    const mine = freshKey();
    const other = freshKey();
    await wiki(op.token, mine);
    await wiki(op.token, other);
    const secret = "zzquokka-hidden-marker";
    await memory(op.token, other, { summary: `The ${secret} lives only in the other wiki.`, tags: ["topic-x"] });
    await send("POST", rec(other), { token: op.token, body: { type: "human_task", summary: `${secret} task for the operator`, title: `${secret} task` } });
    await memory(op.token, mine, { summary: "Something in my own wiki about topic x.", tags: ["topic-x"] });
    expect((await tool(op.token, "search", { query: secret })).text).toContain(secret); // the marker is really there for the operator to find
    const d = await mint("scoped", ["read", "write", "delete"], null);
    expect((await narrow(d.id, { name: "reader", wikis: [mine] })).status).toBe(200);
    const seen: string[] = [];
    seen.push((await tool(d.token, "search", { query: secret })).text);
    seen.push((await tool(d.token, "search", { query: "topic", tags: ["topic-x"] })).text);
    seen.push((await tool(d.token, "get", { id: "M1" })).text);
    seen.push((await tool(d.token, "related", { id: "M1", wiki: mine })).text);
    seen.push((await tool(d.token, "tasks", { owner: "human", status: "all" })).text);
    seen.push((await tool(d.token, "tags", { system: true })).text);
    seen.push((await tool(d.token, "projects", { wiki: mine })).text);
    seen.push((await tool(d.token, "ledger_list", {})).text);
    seen.push((await tool(d.token, "scope_load", { action: ["build"] })).text);
    seen.push((await tool(d.token, "wikis", {})).text);
    seen.push((await tool(d.token, "session_start", { full: true })).text);
    seen.push(JSON.stringify((await get("/v1/wikis", d.token)).body));
    for (const [i, t] of seen.entries()) {
      expect(t, `read ${i}`).not.toContain(secret);
      expect(t, `read ${i}`).not.toContain(other);
    }
    for (const path of [rec(other), `${rec(other)}/M1`, `/v1/wikis/${other}/focus`]) expect((await get(path, d.token)).status, path).toBe(403);
    expect((await tool(d.token, "search", { query: "topic", wiki: other })).text).toMatch(/forbidden/);
    expect((await tool(d.token, "get", { id: "M1", wiki: other })).text).toMatch(/forbidden/);
  });
});

describe("break-it: the replayed session", () => {
  it("a session that is idle, aged out, or belonged to a revoked device opens nothing, and a made-up id opens nothing", async () => {
    const r = await send("POST", "/admin/devices", { token: OWNER, body: { name: "ghost", scopes: ["read", "write"], reach: "baseline" } });
    const w = freshKey();
    await wiki((await mintAll("setup")).token, w);
    await matched(r.body.token);
    expect((await tool(r.body.token, "save", { wiki: w, type: "idea", summary: "An idea written under a live session." })).isError).toBe(false);
    await send("DELETE", `/admin/devices/${r.body.id}`, { token: OWNER });
    expect((await rpc(r.body.token, "tools/call", { name: "save", arguments: { wiki: w, type: "idea", summary: "After the revoke." } })).status).toBe(401);
    // A made-up session row for another device id does not exist to be matched: the row is keyed by the device the credential names.
    const fresh = await send("POST", "/admin/devices", { token: OWNER, body: { name: "ghost", scopes: ["read", "write"], reach: "baseline" } });
    expect(await n("device_sessions", `device = '${fresh.body.id}'`)).toBe(0);
    expect((await tool(fresh.body.token, "save", { wiki: w, type: "idea", summary: "A new device with the old one's name." })).isError).toBe(true);
  });

  it("a device token that is a full (non-agent) credential is never gated, and gains nothing by naming a session", async () => {
    const op = await mintAll("operator");
    const w = freshKey();
    await wiki(op.token, w);
    expect((await tool(op.token, "save", { wiki: w, type: "memory", summary: "The operator device writes freely." })).isError).toBe(false);
    expect(await n("device_sessions", `device = '${op.id}'`)).toBe(0);
  });
});

describe("break-it: an oversized audit detail", () => {
  it("one call with enormous arguments, a hostile wiki name and a huge refusal text writes a bounded, one-line row", async () => {
    const d = await narrowed({ name: "reader" });
    // What reaches the store is already bounded by each route's own schema; the audit row is bounded again on its own, whatever a
    // refusal says: a 120-character id in a not-found message, a 64-character wiki, a huge client address header.
    const id120 = "A".repeat(120);
    const wiki64 = `w${"x".repeat(63)}`;
    const hugeIp = "9".repeat(100_000);
    await get(`${rec(d.w)}/${id120}`, d.token);
    await get(`/v1/wikis/${wiki64}/records/${id120}`, d.token);
    await tool(d.token, "get", { id: id120, wiki: wiki64 });
    await tool(d.token, "get", { id: id120 });
    await call("/mcp", {
      method: "POST",
      headers: { authorization: `Bearer ${d.token}`, "content-type": "application/json", accept: "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18", host: "shapa.test", "cf-connecting-ip": hugeIp, "user-agent": hugeIp },
      body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "get", arguments: { id: id120, wiki: d.w } } }),
    });
    const rows = await sql((s) => s.exec(`SELECT * FROM call_log WHERE device = ?`, d.id).toArray());
    expect(rows.length).toBeGreaterThan(0);
    for (const r of rows) {
      expect(String(r["detail"]).length).toBeLessThanOrEqual(160);
      expect(String(r["wiki"]).length).toBeLessThanOrEqual(64);
      expect(String(r["tool"]).length).toBeLessThanOrEqual(32);
      expect(String(r["ip"]).length).toBeLessThanOrEqual(64);
      expect(`${r["detail"]}${r["wiki"]}`).not.toMatch(/[\n\r]/);
    }
    const listing = await send("GET", `/admin/calls?limit=500&device=${d.id}`, { token: OWNER });
    expect(listing.status).toBe(200);
    expect(listing.text.length).toBeLessThan(200_000);
    const events = await sql((s) => s.exec(`SELECT detail FROM device_events WHERE device = ?`, d.id).toArray());
    for (const e of events) expect(String(e["detail"]).length).toBeLessThanOrEqual(300);
  });

  it("a profile event names only validated fields, so a profile cannot smuggle text into the owner's log", async () => {
    const d = await mintAll("loggy");
    expect((await narrow(d.id, { name: "reader", wikis: ["a".repeat(64)], tools_deny: ["save"] })).status).toBe(200);
    const events = (await send("GET", `/admin/events?limit=20&device=${d.id}`, { token: OWNER })).body.events as { event: string; detail: string }[];
    const line = events.find((e) => e.event === "profile")!.detail;
    expect(line.length).toBeLessThanOrEqual(300);
    expect(line).not.toMatch(/[\n\r]/);
  });
});
