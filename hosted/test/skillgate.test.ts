// The skill gate (F44, J262): an agent device's writes are refused until `skill_match` has run in its current session. The session is
// the SERVER's, keyed by the authenticated device, so there is no id in any request to replay. This suite runs with the gate on, as
// the deployed Worker does (vitest.config.ts); every other suite runs with it off.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { SKILL_GATE_ENFORCED } from "../src/instructions.js";
import { SESSION_IDLE_MS, SESSION_MAX_MS } from "../src/sessions.js";
import { SKILL_GATE_REFUSAL } from "../src/store.js";
import { OWNER, call, env, freshKey, get, mintAll, rec, send, wiki } from "./helpers.js";
import { rpc, sessionText, tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";

const stub = () => env.STORE.getByName("main");
const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(stub(), (_i, state) => fn(state.storage.sql));
const narrow = (id: string, profile: unknown) => send("PUT", `/admin/devices/${id}/profile`, { token: OWNER, body: { profile } });

async function baseline(name = "bot") {
  const r = await send("POST", "/admin/devices", { token: OWNER, body: { name, scopes: ["read", "write", "delete"], reach: "baseline" } });
  expect(r.status).toBe(201);
  return { id: r.body.id as string, token: r.body.token as string };
}
async function world() {
  const operator = await mintAll("operator-cli");
  const w = freshKey();
  await wiki(operator.token, w);
  return { operator, w };
}
let n = 0;
const save = (token: string, w: string) => tool(token, "save", { wiki: w, type: "idea", summary: `A gated memory number ${++n} for the test.` });
const restSave = (token: string, w: string) => send("POST", rec(w), { token, body: { type: "idea", summary: `A gated REST memory number ${++n} for the test.` } });
const match = (token: string, text = "write a memory about the gate") => tool(token, "skill_match", { text });
const callsOf = async (device: string) => ((await send("GET", `/admin/calls?limit=100&device=${device}`, { token: OWNER })).body.calls as { tool: string; outcome: string; session: string; code: string }[]).reverse();

describe("skill gate: who is held, and what is held", () => {
  it("holds an agent device (a baseline device, an OAuth grant) and never the operator's own device token", async () => {
    const { operator, w } = await world();
    expect((await save(operator.token, w)).isError).toBe(false); // a device token: not an agent
    const bot = await baseline();
    const grant = await oauthLogin({ name: "Grok Bot" });
    for (const token of [bot.token, grant.access]) {
      const refused = await save(token, w);
      expect(refused.isError).toBe(true);
      expect(refused.text).toBe(`forbidden: ${SKILL_GATE_REFUSAL}`);
    }
    const rest = await restSave(bot.token, w);
    expect(rest.status).toBe(403);
    expect(rest.body.error.message).toBe(SKILL_GATE_REFUSAL);
  });

  it("holds every write tool, and lets reads, skill_match, session_start and a correction through", async () => {
    const { w } = await world();
    const bot = await baseline();
    for (const [name, args] of [
      ["save", { wiki: w, type: "idea", summary: "An idea that waits." }],
      ["update", { wiki: w, id: "M1", summary: "An edit that waits." }],
      ["delete", { wiki: w, id: "M1", survivor: "M2" }],
      ["ledger_add", { wiki: w, kind: "task", title: "A task that waits" }],
      ["ledger_set", { wiki: w, id: "T1", action: "claim" }],
      ["project_new", { key: "gated-one", wiki: w }],
      ["project_add", { key: "gated-one", section: "issues", text: "waits", wiki: w }],
      ["workflow_create", { name: "gated-flow", body: "- [ ] step", wiki: w }],
      ["focus_set", { wiki: w, northstar: "A northstar that waits." }],
    ] as const) {
      const r = await tool(bot.token, name, { ...args });
      expect(r.text, name).toMatch(/skill gate|forbidden/);
      expect(r.isError, name).toBe(true);
    }
    for (const [name, args] of [["search", { query: "anything" }], ["wikis", {}], ["tasks", {}], ["ledger_list", {}], ["focus", { wiki: w }], ["session_start", {}]] as const) {
      expect((await tool(bot.token, name, { ...args })).isError, name).toBe(false);
    }
    // The one write the gate never holds is a correction, from an agent device that may file one (a full grant; a baseline device may not).
    const grant = await oauthLogin({ name: "Corrector Bot" });
    expect((await save(grant.access, w)).text).toBe(`forbidden: ${SKILL_GATE_REFUSAL}`);
    expect((await tool(grant.access, "correction", { wiki: w, text: "The operator told me to match skills first." })).isError).toBe(false);
    expect((await match(bot.token)).isError).toBe(false);
  });
});

describe("skill gate: the session", () => {
  it("opens with skill_match, closes with the next session_start, and begins again with another skill_match", async () => {
    const { w } = await world();
    const bot = await baseline();
    expect((await save(bot.token, w)).isError).toBe(true);
    await tool(bot.token, "session_start", {});
    expect((await save(bot.token, w)).isError).toBe(true); // a session alone is not a match
    expect((await match(bot.token)).isError).toBe(false);
    expect((await save(bot.token, w)).isError).toBe(false);
    expect((await restSave(bot.token, w)).status).toBe(201);
    await tool(bot.token, "session_start", { wiki: w, reload: true, trigger: "task", text: "a new task" });
    expect((await save(bot.token, w)).isError).toBe(true); // a new session needs its own match
    expect((await match(bot.token, "a new task")).isError).toBe(false);
    expect((await save(bot.token, w)).isError).toBe(false);
  });

  it("a skill_match before session_start counts for the session it made, and the start then begins a fresh one", async () => {
    const { w } = await world();
    const bot = await baseline();
    await match(bot.token);
    expect((await save(bot.token, w)).isError).toBe(false);
    await tool(bot.token, "session_start", {});
    expect((await save(bot.token, w)).isError).toBe(true);
  });

  it("ends after the idle time and after the longest a match is good for", async () => {
    const { w } = await world();
    const bot = await baseline();
    await match(bot.token);
    expect((await save(bot.token, w)).isError).toBe(false);
    await sql((s) => s.exec(`UPDATE device_sessions SET last = ? WHERE device = ?`, Date.now() - SESSION_IDLE_MS - 1000, bot.id));
    expect((await save(bot.token, w)).isError).toBe(true); // idle too long: the session is over
    await match(bot.token);
    expect((await save(bot.token, w)).isError).toBe(false);
    await sql((s) => s.exec(`UPDATE device_sessions SET matched = ?, started = ? WHERE device = ?`, Date.now() - SESSION_MAX_MS - 1000, Date.now() - SESSION_MAX_MS - 2000, bot.id));
    expect((await save(bot.token, w)).isError).toBe(true); // a match is not good for days, however often the device calls
    await match(bot.token);
    expect((await save(bot.token, w)).isError).toBe(false);
  });

  it("a skill_match that is not allowed, or that fails, does not satisfy the gate", async () => {
    const { w } = await world();
    const bot = await baseline();
    await narrow(bot.id, { name: "builder", tools_deny: ["skill_match", "delete", "focus_set", "sync", "wiki_put"] });
    expect((await match(bot.token)).isError).toBe(true); // the profile denies the tool
    expect((await save(bot.token, w)).text).toMatch(/skill gate/);
    await narrow(bot.id, { name: "builder" });
    expect((await tool(bot.token, "skill_match", { text: "" })).isError).toBe(true); // an empty task is refused by the tool's own schema
    expect((await save(bot.token, w)).text).toMatch(/skill gate/);
    expect((await match(bot.token)).isError).toBe(false);
    expect((await save(bot.token, w)).isError).toBe(false);
  });

  it("is per device: another device of the same app is not matched by this one", async () => {
    const { w } = await world();
    const a = await oauthLogin({ name: "Cursor A" });
    const b = await oauthLogin({ name: "Cursor B" });
    await match(a.access);
    expect((await save(a.access, w)).isError).toBe(false);
    expect((await save(b.access, w)).isError).toBe(true);
  });

  it("a refused write spends no quota, is logged as a gate refusal with the server's session, and the writes after the match are counted", async () => {
    const { w } = await world();
    const bot = await baseline();
    await narrow(bot.id, { name: "builder", writes_per_hour: 2 });
    for (let i = 0; i < 6; i++) expect((await save(bot.token, w)).isError).toBe(true);
    expect(await sql((s) => Number(s.exec(`SELECT COUNT(*) AS n FROM write_log WHERE device = ?`, bot.id).one()["n"]))).toBe(0);
    await match(bot.token);
    expect((await save(bot.token, w)).isError).toBe(false);
    expect((await save(bot.token, w)).isError).toBe(false);
    expect((await save(bot.token, w)).text).toMatch(/rate_limited/);
    const log = await callsOf(bot.id);
    expect(log.filter((c) => c.outcome === "gate").length).toBe(6);
    expect(log.filter((c) => c.outcome === "gate").every((c) => c.tool === "save" && c.code === "forbidden")).toBe(true);
    expect(log.filter((c) => c.outcome === "quota").length).toBe(1);
  });
});

describe("skill gate: the session id is the server's, so it cannot be replayed", () => {
  it("another device that presents a matched device's session in every way a request can carry one is still refused", async () => {
    const { w } = await world();
    const victim = await baseline("victim");
    const thief = await baseline("thief");
    await tool(victim.token, "session_start", {});
    await match(victim.token);
    expect((await save(victim.token, w)).isError).toBe(false);
    const sessionId = (await callsOf(victim.id)).find((c) => c.session)!.session;
    expect(sessionId).toMatch(/^[0-9a-f]{8}$/);
    const headers = { "mcp-session-id": sessionId, "x-shapa-session": sessionId, "x-session-id": sessionId, cookie: `session=${sessionId}` };
    const asThief = async (name: string, args: Record<string, unknown>, extra: Record<string, unknown> = {}) => {
      const res = await call("/mcp", {
        method: "POST",
        headers: { "content-type": "application/json", accept: "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18", host: "shapa.test", authorization: `Bearer ${thief.token}`, ...headers },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name, arguments: { ...args, ...extra }, _meta: { sessionId, session: sessionId, "io.modelcontextprotocol/session": sessionId } } }),
      });
      return res.text();
    };
    for (const extra of [{}, { session: sessionId }, { session_id: sessionId }, { sessionId }]) {
      const out = await asThief("save", { wiki: w, type: "idea", summary: "An idea the thief writes with a stolen session." }, extra);
      expect(out, JSON.stringify(extra)).not.toMatch(/Saved /);
    }
    expect((await restSave(thief.token, w)).status).toBe(403);
    const rest = await send("POST", rec(w), { token: thief.token, headers, body: { type: "idea", summary: "A REST idea with the stolen headers." } });
    expect(rest.status).toBe(403);
    expect((await save(victim.token, w)).isError).toBe(false); // the victim is unaffected
  });

  it("a session id the device was told or that it guessed opens nothing: skill_match is the only thing that matches", async () => {
    const { w } = await world();
    const bot = await baseline();
    await tool(bot.token, "session_start", {});
    const id = (await callsOf(bot.id)).find((c) => c.session)!.session;
    const r = await rpc(bot.token, "tools/call", { name: "save", arguments: { wiki: w, type: "idea", summary: "Matched by my own say-so.", matched: true, session: id, skill_match: true } });
    expect(JSON.stringify(r.json)).not.toMatch(/Saved /);
  });
});

describe("skill gate: the policy is in the session text, and a profile is stated", () => {
  it("says on an agent device that writes are refused until skill_match, in the start text and in a reload", async () => {
    const { operator } = await world();
    const bot = await baseline();
    const grant = await oauthLogin({ name: "Claude chat" });
    for (const token of [bot.token, grant.access]) {
      expect(await sessionText(token)).toContain(SKILL_GATE_ENFORCED);
      expect(await sessionText(token, { reload: true, trigger: "task", text: "write something" })).toContain(SKILL_GATE_ENFORCED);
    }
    expect(await sessionText(operator.token)).not.toContain("SKILL GATE ENFORCED");
  });

  it("states a profile the owner set, and nothing when there is none", async () => {
    const bot = await baseline();
    expect(await sessionText(bot.token)).not.toContain("PROFILE ");
    await narrow(bot.id, { name: "scribe", writes_per_hour: 7, wikis: ["global"] });
    const text = await sessionText(bot.token);
    const line = text.split("\n").find((l) => l.startsWith("PROFILE "))!;
    expect(line).toMatch(/^PROFILE scribe \(set by the operator; calls outside it are refused\): tools /);
    expect(line).toContain("7 writes an hour at most");
    expect(line).toContain("wikis global");
    expect(line).toContain("memory, idea, decision, issue, document, note");
    expect(line.length).toBeLessThanOrEqual(900);
    expect(text.indexOf("PROFILE scribe")).toBeGreaterThan(text.indexOf("SKILL GATE: before any build"));
  });
});

describe("skill gate: a reload and a hostile name stay inside the budget", () => {
  it("never cuts the gate lines out of a small budget", async () => {
    const bot = await baseline();
    const text = await sessionText(bot.token, { budget: 2000 });
    expect(text).toContain(SKILL_GATE_ENFORCED);
    expect(text.length).toBeLessThanOrEqual(2000 + 200);
  });
});

describe("skill gate: a plain REST read is never held", () => {
  it("reads over REST without any match", async () => {
    const { w } = await world();
    const bot = await baseline();
    expect((await get(rec(w), bot.token)).status).toBe(200);
  });
});
