// Bot freshness (J319): a persistent agent session (a bot whose context compresses mid-session) always holds the CURRENT stage-0
// rules. The server records the stage-0 digest it last delivered to each device session; a call from a session whose delivered digest
// differs from the current one carries the lean reload block once (a second content block), then the session is marked delivered.
// What `skill_match` and `scope_load` added stays: re-delivery never resets the match, and the block names the scope_load calls to redo.
// Runs with the skill gate on, like the deployed Worker (vitest.config.ts): the session is the gate's.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { SESSION_IDLE_MS } from "../src/sessions.js";
import { OWNER, call, env, freshKey, get, mintAll, put, rec, row, send, sync, wiki } from "./helpers.js";
import { rpc, tool } from "./mcp-helpers.js";

const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(env.STORE.getByName("main"), (_i, state) => fn(state.storage.sql));
let n = 0;
const RULE_A = "Always name the file and line when you cite code in a report.";
const RULE_B = "Never push to the default branch without an operator go-ahead.";

async function baseline(name = "grok-bot") {
  const r = await send("POST", "/admin/devices", { token: OWNER, body: { name: `${name}-${++n}`, scopes: ["read", "write", "delete"], reach: "baseline" } });
  expect(r.status).toBe(201);
  return { id: r.body.id as string, token: r.body.token as string };
}
/** The operator's device and the global wiki holding one stage-0 rule, A. */
async function world() {
  const operator = await mintAll(`operator-${++n}`);
  await wiki(operator.token, "global", "global");
  const ids = { a: `R${7700 + n * 10}`, b: `R${7700 + n * 10 + 1}` };
  await sync(operator.token, "global", { ops: [put(row(ids.a, RULE_A, { tags: ["stage:0"] }))] });
  return { operator, ids };
}
/** The operator (another device) adds a second stage-0 rule: stage 0 changed. */
const changeStageZero = (operator: { token: string }, id: string) => sync(operator.token, "global", { ops: [put(row(id, RULE_B, { tags: ["stage:0"] }))] });

const blocks = (r: { raw: { content?: { text?: string }[] } }): string[] => (r.raw.content ?? []).map((c) => c.text ?? "");
/** The re-delivered stage-0 block of a call's result: a content block after the tool's own, opening like a reload. */
const freshOf = (r: { raw: { content?: { text?: string }[] } }): string | undefined => blocks(r).slice(1).find((t) => t.startsWith("RELOAD ("));
const start = (token: string, o: Record<string, unknown> = {}) => tool(token, "session_start", o);
const read = (token: string) => tool(token, "wikis", {});
const countOf = (text: string, needle: string) => text.split(needle).length - 1;

describe("bot freshness: stage 0 follows a persistent session", () => {
  it("a session that was handed stage 0 at its start carries nothing on later calls", async () => {
    const { } = await world();
    const bot = await baseline();
    const s = await start(bot.token);
    expect(s.text).toContain(RULE_A);
    for (let i = 0; i < 4; i++) {
      const r = await read(bot.token);
      expect(blocks(r)).toHaveLength(1);
      expect(freshOf(r)).toBeUndefined();
    }
  });

  it("carries the new stage 0 on the next call after another device changes it, exactly once", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    await start(bot.token);
    expect((await changeStageZero(operator, ids.b)).status).toBe(200);
    const next = await read(bot.token);
    const block = freshOf(next)!;
    expect(block, JSON.stringify(blocks(next))).toBeDefined();
    expect(block).toContain(RULE_B);
    expect(block).toContain(RULE_A);
    expect(block).toMatch(/^RELOAD \(rules\)/);
    for (let i = 0; i < 4; i++) expect(freshOf(await read(bot.token)), `call ${i + 2}`).toBeUndefined(); // not on every call
    // and a tool that is not a read carries it the same way, once (a second change)
    const third = `R${7700 + n * 10 + 2}`;
    await sync(operator.token, "global", { ops: [put(row(third, "Run the tests before every commit.", { tags: ["stage:0"] }))] });
    const again = await tool(bot.token, "skill_match", { text: "write a memory" });
    expect(freshOf(again)).toContain("Run the tests before every commit.");
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });

  it("a session that never called session_start gets stage 0 on its first call, then nothing", async () => {
    await world();
    const bot = await baseline();
    const first = await read(bot.token);
    expect(freshOf(first)).toContain(RULE_A);
    expect(freshOf(first)).toMatch(/^RELOAD \(start\)/);
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });

  it("a compact reload always re-delivers, whether or not stage 0 changed", async () => {
    await world();
    const bot = await baseline();
    await start(bot.token);
    const r = await start(bot.token, { reload: true, trigger: "compact" });
    expect(r.text).toMatch(/^RELOAD \(compact\)/);
    expect(r.text).toContain(RULE_A);
    expect(freshOf(r)).toBeUndefined(); // the reload IS the delivery: no second copy appended
    expect(freshOf(await read(bot.token))).toBeUndefined();
    const again = await start(bot.token, { reload: true, trigger: "compact" });
    expect(again.text).toContain(RULE_A);
  });

  it("an idle session re-delivers: past the idle limit the next call is a new session", async () => {
    await world();
    const bot = await baseline();
    await start(bot.token);
    expect(freshOf(await read(bot.token))).toBeUndefined();
    await sql((s) => s.exec(`UPDATE device_sessions SET last = ? WHERE device = ?`, Date.now() - SESSION_IDLE_MS - 1000, bot.id));
    expect(freshOf(await read(bot.token))).toContain(RULE_A);
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });
});

describe("bot freshness: what scope_load and skill_match added stays", () => {
  it("a re-delivery inside a live session keeps the skill match and names the scope_load calls to redo", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    await start(bot.token);
    expect((await tool(bot.token, "skill_match", { text: "write a memory about the gate" })).isError).toBe(false);
    expect((await tool(bot.token, "scope_load", { action: ["build"], folder: ["hosted/src"] })).isError).toBe(false);
    await changeStageZero(operator, ids.b);
    const save = await tool(bot.token, "save", { wiki: "global", type: "idea", summary: `An idea written after a re-delivery number ${++n}.` });
    expect(save.isError, save.text).toBe(false); // the write still passes: the match survived
    const block = freshOf(save)!;
    expect(block).toContain(RULE_B);
    expect(block).toContain('scope_load {"action":["build"],"folder":["hosted/src"]}');
    expect(block).not.toContain("no scope_load");
  });

  it("says in one line that the server knows no scope when none was loaded", async () => {
    await world();
    const bot = await baseline();
    const block = freshOf(await read(bot.token))!;
    const lines = block.split("\n").filter((l) => l.includes("no scope_load"));
    expect(lines).toHaveLength(1);
  });

  it("a compact reload names the scope_load calls of the session, and a task reload forgets them", async () => {
    await world();
    const bot = await baseline();
    await start(bot.token);
    await tool(bot.token, "scope_load", { action: ["review"] });
    await tool(bot.token, "scope_load", { action: ["review"] }); // the same scope twice is listed once
    const compact = await start(bot.token, { reload: true, trigger: "compact" });
    expect(countOf(compact.text, 'scope_load {"action":["review"]}')).toBe(1);
    const task = await start(bot.token, { reload: true, trigger: "task", text: "a new task" });
    expect(task.text).not.toContain('"action":["review"]');
    expect(task.text).toContain("no scope_load");
  });
});

describe("bot freshness: break-it", () => {
  it("one device's call never marks another device delivered", async () => {
    const { operator, ids } = await world();
    const a = await baseline("bot-a");
    const b = await baseline("bot-b");
    await start(a.token);
    await start(b.token);
    await changeStageZero(operator, ids.b);
    expect(freshOf(await read(a.token))).toContain(RULE_B); // a is told...
    expect(freshOf(await read(b.token))).toContain(RULE_B); // ...and b still is: a's delivery was not b's
    expect(freshOf(await read(a.token))).toBeUndefined();
    expect(freshOf(await read(b.token))).toBeUndefined();
  });

  it("a forged header, argument or session id suppresses nothing", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    await start(bot.token);
    await changeStageZero(operator, ids.b);
    const sessionId = (await sql((s) => s.exec(`SELECT session FROM device_sessions WHERE device = ?`, bot.id).one()["session"])) as string;
    const forged = { "mcp-session-id": sessionId, "x-shapa-session": sessionId, "x-shapa-stage0": "current", "x-shapa-delivered": "true", cookie: `session=${sessionId}; delivered=1` };
    const res = await call("/mcp", {
      method: "POST",
      headers: { "content-type": "application/json", accept: "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18", host: "shapa.test", authorization: `Bearer ${bot.token}`, ...forged },
      body: JSON.stringify({
        jsonrpc: "2.0", id: 1, method: "tools/call",
        params: { name: "wikis", arguments: { stage0: "current", delivered: true, digest: "x", fresh: false }, _meta: { delivered: true, stage0: "current", sessionId } },
      }),
    });
    expect(await res.text()).toContain(RULE_B);
  });

  it("is only for the MCP: a REST call neither carries the block nor marks the session delivered", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    await start(bot.token);
    await changeStageZero(operator, ids.b);
    const w = freshKey();
    await wiki(operator.token, w);
    expect((await get(rec(w), bot.token)).status).toBe(200);
    expect(freshOf(await read(bot.token))).toContain(RULE_B); // the REST read could not carry it, so it did not spend it
  });

  it("never reaches the operator's own device token, which holds no session", async () => {
    const { operator, ids } = await world();
    await changeStageZero(operator, ids.b);
    const r = await read(operator.token);
    expect(freshOf(r)).toBeUndefined();
    expect(await sql((s) => Number(s.exec(`SELECT COUNT(*) AS n FROM device_sessions WHERE device = ?`, operator.id).one()["n"]))).toBe(0);
  });

  it("a refused call carries nothing and spends nothing", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    await start(bot.token);
    await changeStageZero(operator, ids.b);
    const refused = await tool(bot.token, "save", { wiki: "global", type: "idea", summary: "A write the gate refuses before skill_match." });
    expect(refused.isError).toBe(true);
    expect(blocks(refused)).toHaveLength(1);
    expect(freshOf(await read(bot.token))).toContain(RULE_B); // still owed
  });

  it("a JSON-RPC batch of two reads delivers once", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    await start(bot.token);
    await changeStageZero(operator, ids.b);
    const res = await call("/mcp", {
      method: "POST",
      headers: { "content-type": "application/json", accept: "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18", host: "shapa.test", authorization: `Bearer ${bot.token}` },
      body: JSON.stringify([1, 2].map((id) => ({ jsonrpc: "2.0", id, method: "tools/call", params: { name: "wikis", arguments: {} } }))),
    });
    expect(countOf(await res.text(), "RELOAD (rules)")).toBe(1);
    void rpc;
  });
});
