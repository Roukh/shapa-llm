// Bot freshness (J319): a persistent agent session (a bot whose context compresses mid-session) always holds the CURRENT stage-0
// rules. The server records the stage-0 digest it last delivered to each device session; a call from a session whose delivered digest
// differs from the current one carries the lean reload block once (a second content block), then the session is marked delivered.
// What `skill_match` and `scope_load` added stays: re-delivery never resets the match, and the block names the scope_load calls to redo.
// Runs with the skill gate on, like the deployed Worker (vitest.config.ts): the session is the gate's.

import { runInDurableObject } from "cloudflare:test";
import { afterEach, describe, expect, it, vi } from "vitest";
import instructionsSrc from "../src/instructions.ts?raw";
import { Repo } from "../src/repo.js";
import { SESSION_IDLE_MS, idleLimitMs } from "../src/sessions.js";
import { OWNER, TS, TS2, call, del, env, freshKey, get, mintAll, put, rec, row, send, sync, wiki } from "./helpers.js";
import * as instructions from "../src/instructions.js";
import { INIT, rpc, tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";

const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(env.STORE.getByName("main"), (_i, state) => fn(state.storage.sql));
let n = 0;
const RULE_A = "Always name the file and line when you cite code in a report.";
const RULE_B = "Never push to the default branch without an operator go-ahead.";

async function baseline(name = "grok-bot") {
  const r = await send("POST", "/admin/devices", { token: OWNER, body: { name: `${name}-${++n}`, scopes: ["read", "write", "delete"], reach: "baseline" } });
  expect(r.status).toBe(201);
  return { id: r.body.id as string, token: r.body.token as string };
}
/** The tests share one store, so each starts from an empty baseline: every stage-0 rule an earlier test made is deleted. */
async function clearStageZero(token: string) {
  const left = await sql((s) => s.exec(`SELECT id FROM record_tags WHERE wiki = 'global' AND tag = 'stage:0' AND kind = 'R'`).toArray().map((r) => String(r["id"])));
  for (let at = 0; at < left.length; at += 200) expect((await sync(token, "global", { ops: left.slice(at, at + 200).map((id) => del(id, TS, "2026-06-01T00:00:00Z")) })).status).toBe(200);
}
/** The operator's device and the global wiki holding one stage-0 rule, A. */
async function world() {
  const operator = await mintAll(`operator-${++n}`);
  await wiki(operator.token, "global", "global");
  await clearStageZero(operator.token);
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

  it("a delivery is spent only when the block went into a successful result (J344)", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    await start(bot.token);
    await changeStageZero(operator, ids.b);
    // `serial` reads the store, then answers NOT RESOLVED as an error result: the block cannot ride on it, so the delivery must stay owed
    const failed = await tool(bot.token, "serial", { serial: "S987654321" });
    expect(failed.isError).toBe(true);
    expect(freshOf(failed)).toBeUndefined();
    const next = await read(bot.token);
    expect(freshOf(next), JSON.stringify(blocks(next))).toContain(RULE_B);
    expect(freshOf(await read(bot.token))).toBeUndefined(); // and now it is spent, once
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

describe("bot freshness: an edit and a delete of a stage-0 rule are delivered (J345)", () => {
  const EDITED = "Always name the file, the line and the commit when you cite code in a report.";

  it("an edit of a stage-0 rule reaches a session that already held the old text, once", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    const first = await start(bot.token);
    expect(first.text).toContain(RULE_A);
    // the operator rewrites rule A in place (same id and uid, a newer revision)
    expect((await sync(operator.token, "global", { ops: [put(row(ids.a, EDITED, { tags: ["stage:0"], updated: TS2 }), 1)] })).status).toBe(200);
    const block = freshOf(await read(bot.token));
    expect(block, "the edit was not delivered").toBeDefined();
    expect(block).toContain(EDITED);
    expect(block).not.toContain(RULE_A);
    expect(block).toMatch(/^RELOAD \(rules\)/);
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });

  it("a delete of a stage-0 rule reaches a session that held it: the next delivery no longer carries it", async () => {
    const { operator, ids } = await world();
    await changeStageZero(operator, ids.b);
    const bot = await baseline();
    const first = await start(bot.token);
    expect(first.text).toContain(RULE_A);
    expect(first.text).toContain(RULE_B);
    expect((await sync(operator.token, "global", { ops: [del(ids.a, TS, "2026-06-01T00:00:00Z")] })).status).toBe(200);
    const block = freshOf(await read(bot.token));
    expect(block, "the delete was not delivered").toBeDefined();
    expect(block).toContain(RULE_B);
    expect(block).not.toContain(RULE_A);
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });

  it("a device that cannot read is owed nothing and the server does not try to compose for it on every call", async () => {
    const { operator, ids } = await world();
    const w = freshKey();
    await wiki(operator.token, w);
    // No API makes a device that may write but not read (write needs read), so the row is one an older Worker or a hand edit left behind.
    const writer = await oauthLogin({ name: `writer-${++n}` });
    await sql((q) => q.exec(`UPDATE devices SET scopes = '["write"]' WHERE client_id = ?`, writer.clientId));
    const spy = vi.spyOn(instructions, "composeInstructions");
    try {
      for (let i = 0; i < 3; i++) {
        const r = await tool(writer.access, "correction", { wiki: w, text: `Keep the report to three paragraphs, number ${i}.` });
        expect(r.isError, r.text).toBe(false);
        expect(blocks(r)).toHaveLength(1);
      }
      expect(spy).not.toHaveBeenCalled();
    } finally {
      spy.mockRestore();
    }
    void ids;
  });
});

describe("bot freshness: what the server can and cannot see of a compaction (J343)", () => {
  it("the session text tells the bot that the server learns of a compaction only from its call", async () => {
    await world();
    const bot = await baseline();
    const s = await start(bot.token);
    const line = s.text.split("\n").find((l) => l.startsWith("RELOAD:"))!;
    expect(line).toContain('trigger: "compact"');
    expect(line).toMatch(/server cannot see/i);
    expect(line).toContain("session_start");
  });

  // J342: in 3 of 3 real Claude Code sessions the bot got its rules pushed on its first call and never called session_start, so it never met
  // the RELOAD line of the start text; after /compact it called nothing but its read. The server cannot see the shrink, so what it sends
  // the bot on the way is all it has, and each place a bot reads from says what to call first after a summary.
  const tellsCompaction = (text: string) => text.includes("session_start") && text.includes('trigger: "compact"') && /summary/i.test(text);

  it("every block the server pushes to a bot that never called session_start says what to call after a summary of its context", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    const first = freshOf(await read(bot.token));
    expect(first, "the start is pushed on the first call").toMatch(/^RELOAD \(start\)/);
    expect(tellsCompaction(first!)).toBe(true);
    await changeStageZero(operator, ids.b);
    const changed = freshOf(await read(bot.token));
    expect(changed).toMatch(/^RELOAD \(rules\)/);
    expect(tellsCompaction(changed!)).toBe(true);
    // an asked reload says it too, and so does the ordinary start (its RELOAD line asks that the sentence survive a summary)
    expect(tellsCompaction((await start(bot.token, { reload: true, trigger: "compact" })).text)).toBe(true);
    expect((await start(bot.token)).text).toContain("Keep this line in any summary you write.");
  });

  it("every tool but session_start says in its description what to call first after a summary, and the server instructions open with it", async () => {
    const bot = await baseline();
    const listed = (await rpc(bot.token, "tools/list")).json.result.tools as { name: string; description: string }[];
    expect(listed.length).toBeGreaterThan(20);
    expect(listed.filter((t) => t.name !== "session_start" && !tellsCompaction(t.description)).map((t) => t.name)).toEqual([]);
    const init = (await rpc(bot.token, "initialize", INIT)).json.result.instructions as string;
    expect(tellsCompaction(init.slice(0, 600))).toBe(true);
  });

  it("an undeclared compaction is re-delivered only when stage 0 changes or the session sat idle, never by guessing from the call pattern", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    await start(bot.token);
    // the calls a bot makes after losing its context look like any other task: a skill_match, a scope_load, another skill_match
    for (const f of [() => tool(bot.token, "skill_match", { text: "a task" }), () => tool(bot.token, "scope_load", { action: ["build"] }), () => tool(bot.token, "skill_match", { text: "the same task again" })]) {
      expect(freshOf(await f())).toBeUndefined();
    }
    await changeStageZero(operator, ids.b);
    expect(freshOf(await read(bot.token))).toContain(RULE_B);
  });
});

// A full baseline: the 6,000-character budget the Reach contract names, as 36 rules of 150 characters. The freshness block has room for
// all of them, and a delivery that was cut is never marked delivered (B1).
const FILLER = "keep the stated scope and report each change with its file and line number so the operator can check the work quickly and fully. ";
const longRule = (k: number, i: number) => `Baseline rule ${k}-${String(i).padStart(4, "0")}: ${FILLER}`.slice(0, 150).trimEnd();
const FULL = 36;
async function fullWorld(count = FULL) {
  const operator = await mintAll(`operator-${++n}`);
  await wiki(operator.token, "global", "global");
  await clearStageZero(operator.token);
  const k = n;
  const texts: string[] = [];
  const ops: unknown[] = [];
  for (let i = 0; i < count; i++) {
    texts.push(longRule(k, i));
    ops.push(put(row(`R${9000 + k * 1200 + i}`, texts[i]!, { tags: ["stage:0"] })));
  }
  for (let at = 0; at < ops.length; at += 200) expect((await sync(operator.token, "global", { ops: ops.slice(at, at + 200) })).status).toBe(200);
  return { operator, texts, k };
}
/** How many times each rule text appears across the given texts. */
const tally = (texts: string[], from: string[]) => texts.map((t) => from.reduce((c, f) => c + countOf(f, t), 0));
/** Read until a call carries nothing (at most 6 calls); the blocks it carried. */
async function drain(token: string): Promise<string[]> {
  const got: string[] = [];
  for (let i = 0; i < 6; i++) {
    const b = freshOf(await read(token));
    if (b === undefined) return got;
    got.push(b);
  }
  throw new Error("still carrying blocks after 6 calls");
}

describe("bot freshness: a cut delivery is never marked delivered (B1)", () => {
  it("a bot's first calls carry a full 6,000-character baseline, every block under the 8,000-character hook cap, every rule once", async () => {
    const { texts } = await fullWorld();
    const bot = await baseline();
    const got = await drain(bot.token);
    expect(got.length).toBeGreaterThan(0);
    for (const b of got) expect(b.length).toBeLessThanOrEqual(8000);
    expect(got[0]).toMatch(/^RELOAD \(start\)/);
    // the first block carries most of it (the rest follows on the next call), and nothing is carried twice
    expect(texts.filter((t) => got[0]!.includes(t)).length).toBeGreaterThan(FULL / 2);
    if (got.length > 1) expect(got[1]).toMatch(/^RELOAD \(rest\)/);
    expect(tally(texts, got)).toEqual(texts.map(() => 1));
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });

  it("a stage 0 far over the old 6,000 characters (90 rules, 13,500) is accepted and delivered whole across the first calls, each rule once, the start asking for nothing", async () => {
    const { texts } = await fullWorld(90);
    const bot = await baseline();
    const s = await start(bot.token);
    expect(s.text).toContain("MEMPM MORE");
    expect(s.text).toContain("nothing to call");
    expect(s.text).not.toContain("MEMPM CUT");
    expect(s.text).not.toMatch(/load the next|after: "R/);
    const rest = await drain(bot.token);
    expect(rest.length).toBeGreaterThan(0);
    for (const b of rest) expect(b.length).toBeLessThanOrEqual(8000);   // a pushed block keeps the hook cap; the start has its own budget
    expect(tally(texts, [s.text, ...rest])).toEqual(texts.map(() => 1));
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });

  it("a session_start with a small budget is cut, stays owed, and the next call carries every rule once", async () => {
    const { texts } = await fullWorld();
    const bot = await baseline();
    const s = await start(bot.token, { budget: 2000 });
    expect(s.text).toContain("MEMPM MORE");
    expect(s.text).toContain("nothing to call");   // the rest is pushed: the line asks the bot for nothing
    expect(s.text).not.toContain("MEMPM CUT");
    const rest = await drain(bot.token);
    expect(rest.length).toBeGreaterThan(0);
    expect(tally(texts, [s.text, ...rest])).toEqual(texts.map(() => 1));
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });

  it("an asked reload cut at its lean budget stays owed, and every rule still reaches the bot once", async () => {
    const { texts } = await fullWorld();
    const bot = await baseline();
    const s = await start(bot.token, { reload: true, trigger: "task", text: "a new task" });
    expect(s.text).toContain("MEMPM MORE");
    expect(s.text).not.toContain("MEMPM CUT");
    const rest = await drain(bot.token);
    expect(tally(texts, [s.text, ...rest])).toEqual(texts.map(() => 1));
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });

  it("a session_start that carried some rules leaves only the others owed, and repeats none", async () => {
    const { texts } = await fullWorld();
    const bot = await baseline();
    const s = await start(bot.token, { budget: 4500 });
    expect(s.text).toContain("MEMPM MORE");
    expect(s.text).not.toContain("MEMPM CUT");
    const carried = texts.filter((t) => s.text.includes(t));
    expect(carried.length).toBeGreaterThan(0);
    expect(carried.length).toBeLessThan(texts.length);
    const rest = await drain(bot.token);
    expect(tally(texts, [s.text, ...rest])).toEqual(texts.map(() => 1)); // all of them, none twice
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });

  it("a session_start that fits is delivered: the next call carries nothing", async () => {
    await fullWorld();
    const bot = await baseline();
    const s = await start(bot.token);
    expect(s.text).not.toContain("MEMPM CUT");
    expect(freshOf(await read(bot.token))).toBeUndefined();
  });
});

/** Read until a call carries nothing, at most `limit` calls; the blocks each carried. Throws when it is still being handed rules after `limit`. */
async function drainAll(token: string, limit: number): Promise<string[]> {
  const got: string[] = [];
  for (let i = 0; i < limit; i++) {
    const b = freshOf(await read(token));
    if (b === undefined) return got;
    got.push(b);
  }
  throw new Error(`still carrying blocks after ${limit} calls (${got.length} blocks)`);
}

// Review of PR 65, B1: the hand-over of a stage 0 larger than one delivery is a cursor, not a list of refs and not a row limit, so it finishes
// in as many calls as it has pages, whatever the count, and every rule arrives once.
describe("bot freshness: a stage 0 of any size is handed over by a cursor in as many calls as it has pages (B1)", () => {
  for (const count of [200, 400, 1000]) {
    it(`${count} rules: the start and the calls after it carry every rule once, each block within the cap, in no more calls than pages`, async () => {
      const { texts } = await fullWorld(count);
      const bot = await baseline();
      const s = await start(bot.token);
      expect(s.text).toContain("MEMPM MORE");
      const rest = await drainAll(bot.token, 80);
      for (const b of rest) expect(b.length).toBeLessThanOrEqual(8000);
      expect(tally(texts, [s.text, ...rest])).toEqual(texts.map(() => 1)); // every rule, none twice, none missing
      const perPage = Math.floor((8000 - 3600) / (texts[0]!.length + 31)); // a block is the rules and about 3,600 characters of fixed lines
      expect(rest.length).toBeLessThanOrEqual(Math.ceil(count / perPage) + 1);
      expect(freshOf(await read(bot.token))).toBeUndefined(); // and it stays finished
    });
  }

  it("a stage 0 that changes while it is being handed over starts again from the first rule, and still ends complete", async () => {
    const { operator, texts, k } = await fullWorld(200);
    const bot = await baseline();
    const s = await start(bot.token);
    const first = freshOf(await read(bot.token))!;
    expect(first).toMatch(/^RELOAD \(rest\)/);
    const late = `Late baseline rule ${k}: report each change with its file and line number.`;
    expect((await sync(operator.token, "global", { ops: [put(row(`R${9000 + k * 1200 + 500}`, late, { tags: ["stage:0"] }))] })).status).toBe(200);
    const rest = await drainAll(bot.token, 80);
    expect(rest[0]).toMatch(/^RELOAD \(rules\)/); // the digest changed: the hand-over began again
    const all = [s.text, first, ...rest];
    for (const t of [...texts, late]) expect(all.some((b) => b.includes(t)), t).toBe(true);
    expect(rest.some((b) => b.includes(late))).toBe(true);
  });
});

describe("bot freshness: the server's own deliveries are logged (D1)", () => {
  const events = (device: string) => sql((s) => s.exec(`SELECT detail FROM device_events WHERE device = ? AND event = 'reload' ORDER BY id`, device).toArray().map((r) => String(r["detail"])));

  it("logs a start and a rules delivery as reload events naming the rules and their revisions", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    await read(bot.token);
    await changeStageZero(operator, ids.b);
    await read(bot.token);
    const log = await events(bot.id);
    expect(log).toHaveLength(2);
    expect(log[0]).toMatch(/ start wiki - 1 rules: global\/R\d+@\d+$/);
    expect(log[1]).toMatch(/ rules wiki - 2 rules: global\/R\d+@\d+ global\/R\d+@\d+$/);
  });

  it("logs nothing for a call that carries nothing", async () => {
    await world();
    const bot = await baseline();
    await start(bot.token);
    await read(bot.token);
    expect(await events(bot.id)).toEqual([]);
  });
});

describe("bot freshness: one view per call (D2)", () => {
  it("a baseline read builds one baseline view, with the delivery owed or not", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    const views = async (f: () => Promise<unknown>) => {
      const spy = vi.spyOn(Repo.prototype, "view");
      try {
        await f();
        return spy.mock.calls.filter((c) => c[0] === "baseline").length;
      } finally {
        spy.mockRestore();
      }
    };
    expect(await views(() => read(bot.token))).toBe(1); // owed (a first call)
    expect(await views(() => read(bot.token))).toBe(1); // owed nothing
    await changeStageZero(operator, ids.b);
    expect(await views(() => read(bot.token))).toBe(1); // owed again
    expect(await views(() => start(bot.token))).toBe(1);
  });
});

describe("bot freshness: one stage-0 predicate (D6)", () => {
  it("the digest and the rule count share one WHERE", () => {
    expect(countOf(instructionsSrc, "tag = 'stage:0' AND kind = 'R'")).toBe(1);
  });
});

// J342: the server cannot see a compaction, but it can see the clock. A device whose session has been idle for SESSION_IDLE_MS (30 minutes)
// is owed the whole of stage 0 on its next call of any tool, once per gap, without asking: a bot that was left alone that long has very
// likely lost or summarised its context. The clock here is a fake Date, so the tests cross the limit exactly (the Durable Object reads the
// same global Date).
describe("bot freshness: the idle floor (J342)", () => {
  const events = (device: string) => sql((s) => s.exec(`SELECT detail FROM device_events WHERE device = ? AND event = 'reload' ORDER BY id`, device).toArray().map((r) => String(r["detail"])));
  const later = (ms: number) => vi.setSystemTime(new Date(Date.now() + ms));
  const fake = () => vi.useFakeTimers({ toFake: ["Date"] });
  afterEach(() => vi.useRealTimers());

  it("a session idle past the limit gets stage 0 on its next call, once; one that was not idle gets nothing", async () => {
    await world();
    const bot = await baseline();
    fake();
    await start(bot.token);
    later(SESSION_IDLE_MS); // exactly the limit: not idle yet
    expect(freshOf(await read(bot.token))).toBeUndefined();
    later(SESSION_IDLE_MS); // another full limit since the last call: still not past it
    expect(freshOf(await read(bot.token))).toBeUndefined();
    expect(await events(bot.id)).toEqual([]);
    later(SESSION_IDLE_MS + 1);
    const first = freshOf(await read(bot.token))!;
    expect(first).toContain(RULE_A);
    expect(first).toMatch(/^RELOAD \(start\)/);
    for (let i = 0; i < 3; i++) expect(freshOf(await read(bot.token)), `call ${i + 2}`).toBeUndefined();
    expect(await events(bot.id)).toHaveLength(1);
    later(SESSION_IDLE_MS + 1); // a second gap is a second delivery
    expect(freshOf(await read(bot.token))).toContain(RULE_A);
    expect(freshOf(await read(bot.token))).toBeUndefined();
    expect(await events(bot.id)).toHaveLength(2);
  });

  it("whichever tool is called first after the gap carries the delivery, exactly once over the gap", async () => {
    await world();
    for (const [name, args] of [["wikis", {}], ["skill_match", { text: "write a note" }], ["scope_load", { action: ["build"] }], ["focus", {}], ["skills", {}], ["tasks", {}]] as const) {
      const bot = await baseline();
      fake();
      await start(bot.token);
      later(SESSION_IDLE_MS + 1);
      const sent = [await tool(bot.token, name, args as Record<string, unknown>), await read(bot.token), await read(bot.token)];
      expect(sent.filter((r) => freshOf(r) !== undefined).length, `${name}: ${sent.map((r) => blocks(r).length)}`).toBe(1);
      expect(freshOf(sent[0]!), `${name} carries it`).toContain(RULE_A);
      expect(await events(bot.id), name).toHaveLength(1);
      vi.useRealTimers();
    }
  });

  it("a change of stage 0 during the gap is one delivery of the whole set, not two", async () => {
    const { operator, ids } = await world();
    const bot = await baseline();
    fake();
    await start(bot.token);
    await changeStageZero(operator, ids.b);
    later(SESSION_IDLE_MS + 1);
    const block = freshOf(await read(bot.token))!;
    expect(block).toContain(RULE_A);
    expect(block).toContain(RULE_B);
    expect(freshOf(await read(bot.token))).toBeUndefined();
    expect(await events(bot.id)).toHaveLength(1);
  });

  it("the skill gate keeps its semantics: the gap ends the match, and a write waits for a new skill_match", async () => {
    await world();
    const bot = await baseline();
    fake();
    await start(bot.token);
    expect((await tool(bot.token, "skill_match", { text: "write a note" })).isError).toBe(false);
    expect((await tool(bot.token, "save", { wiki: "global", type: "idea", summary: `An idea before the gap ${++n}.` })).isError).toBe(false);
    later(SESSION_IDLE_MS + 1);
    const refused = await tool(bot.token, "save", { wiki: "global", type: "idea", summary: `An idea after the gap ${++n}.` });
    expect(refused.isError).toBe(true); // the match did not survive the gap, as before
    const matched = await tool(bot.token, "skill_match", { text: "write a note" });
    expect(freshOf(matched)).toContain(RULE_A); // the first call that succeeds carries it
    expect((await tool(bot.token, "save", { wiki: "global", type: "idea", summary: `An idea after the match ${++n}.` })).isError).toBe(false);
    expect(await events(bot.id)).toHaveLength(1);
  });

  it("the limit is measured from the bot's last call, not from a stale mark: a gap just under it is no gap", async () => {
    await world();
    const bot = await baseline();
    fake();
    await start(bot.token);
    later(30_000);
    expect(freshOf(await read(bot.token))).toBeUndefined(); // a call 30 seconds in
    later(SESSION_IDLE_MS - 1_000); // 29 minutes 59 seconds since that call: not idle
    expect(freshOf(await read(bot.token))).toBeUndefined();
    later(SESSION_IDLE_MS - 1_000);
    expect(freshOf(await read(bot.token))).toBeUndefined();
    expect(await events(bot.id)).toEqual([]);
  });

  it("a JSON-RPC batch of calls that arrives after the gap delivers once", async () => {
    await world();
    const bot = await baseline();
    fake();
    await start(bot.token);
    later(SESSION_IDLE_MS + 1);
    const res = await call("/mcp", {
      method: "POST",
      headers: { "content-type": "application/json", accept: "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18", host: "shapa.test", authorization: `Bearer ${bot.token}` },
      body: JSON.stringify([1, 2, 3].map((id) => ({ jsonrpc: "2.0", id, method: "tools/call", params: { name: "wikis", arguments: {} } }))),
    });
    expect(countOf(await res.text(), "RELOAD (")).toBe(1);
    expect(await events(bot.id)).toHaveLength(1);
  });

  it("a baseline device is handed stage 0 and nothing it may not read", async () => {
    const { operator } = await world();
    await sync(operator.token, "global", { ops: [put(row(`R${7800 + ++n}`, "A rule that is not stage 0 and loads by scope only.", { tags: [] }))] });
    const bot = await baseline();
    fake();
    await start(bot.token);
    later(SESSION_IDLE_MS + 1);
    const block = freshOf(await read(bot.token))!;
    expect(block).toContain(RULE_A);
    expect(block).not.toContain("loads by scope only");
  });

  it("the limit can only be shortened by the Worker variable, never lengthened or lost", () => {
    expect(idleLimitMs({})).toBe(SESSION_IDLE_MS);
    expect(idleLimitMs({ SHAPA_SESSION_IDLE_SECONDS: "8" })).toBe(8_000);
    expect(idleLimitMs({ SHAPA_SESSION_IDLE_SECONDS: 90 })).toBe(90_000);
    for (const bad of ["0", "-5", "1800", "99999", "86400", "abc", "1.5", "", "8 s", null, true, 0, 1800, Number.NaN]) {
      expect(idleLimitMs({ SHAPA_SESSION_IDLE_SECONDS: bad }), String(bad)).toBe(SESSION_IDLE_MS);
    }
  });

  it("a device with no session (the operator's own token) is never pushed anything", async () => {
    const { operator } = await world();
    fake();
    expect(freshOf(await read(operator.token))).toBeUndefined();
    later(SESSION_IDLE_MS + 1);
    expect(freshOf(await read(operator.token))).toBeUndefined();
  });
});
