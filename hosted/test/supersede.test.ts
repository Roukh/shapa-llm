// Operator, 2026-12-11: authenticated agents supersede rules through the MCP and REST. Same wiki only, only a rule the new one
// shares words with, at most 5, never a stage-0 rule; the old rule is tombstoned and its text stays in the new rule's evidence
// (and in the tombstone's `was`). The local engine's twin is tests/test_supersede_mcp.py.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { AGENT_DELETES_PER_HOUR } from "../src/reach.js";
import { OWNER, env, freshKey, put, rec, row, send, setup, sync, wiki } from "./helpers.js";
import { tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";

const OLD = "Use pnpm to install packages inside a worktree.";
const NEW = "Install packages with npm inside a worktree, never with pnpm.";
const create = (token: string, w: string, body: Record<string, unknown>) => send("POST", rec(w), { token, body });
const saved = (text: string): string => /^Saved (\S+)/.exec(text)![1]!;

/** An authenticated agent with full reach (an OAuth grant the owner approved with the second factor): it reads every rule. */
async function agentToken(): Promise<string> {
  return (await oauthLogin({ scopes: ["read", "write"], name: `agent-${freshKey()}` })).access;
}

/** A baseline agent: it reads stage 0 only, so it cannot even see a plain rule to supersede. */
async function baselineAgent(): Promise<string> {
  const r = await send("POST", "/admin/devices", { token: OWNER, body: { name: `base-${freshKey()}`, scopes: ["read", "write"], reach: "baseline" } });
  expect(r.status).toBe(201);
  return r.body.token;
}

async function stored(w: string, id: string) {
  return runInDurableObject(env.STORE.getByName("main"), (_i, state) => {
    const r = state.storage.sql.exec(`SELECT id, deleted, device, data, tags FROM records WHERE wiki = ? AND id = ?`, w, id).toArray()[0];
    return r ? { deleted: r["deleted"] === 1, device: r["device"] as string, data: JSON.parse(r["data"] as string), tags: JSON.parse(r["tags"] as string) as string[] } : null;
  });
}

/** The operator's rule `OLD` in wiki `w`, written by `token`. */
async function rule(token: string, w: string, summary = OLD, tags: string[] = []): Promise<string> {
  const r = await create(token, w, { type: "rule", summary, ...(tags.length ? { tags } : {}) });
  expect(r.status, r.text).toBe(201);
  return r.body.id;
}

describe("supersede: through the MCP save", () => {
  it("an agent device replaces a near rule of the same wiki; the old one is a tombstone with its text, the new keeps it in its evidence", async () => {
    const { token, w } = await setup();
    const agent = await agentToken();
    const old = await rule(token, w);
    const r = await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, supersedes: [old] });
    expect(r.isError, r.text).toBe(false);
    expect(r.text).toContain(`Superseded ${old}`);
    const id = saved(r.text);
    const gone = await stored(w, old);
    expect(gone).toMatchObject({ deleted: true, data: { survivor: id, was: { data: { summary: OLD } } } });   // restorable from the tombstone
    const fresh = await stored(w, id);
    expect(fresh!.data.body).toContain(`- supersedes ${old} (`);
    expect(fresh!.data.body).toContain(OLD);
    expect(fresh!.data.source).toMatch(/^agent:/);
  });

  it("refuses a rule of another wiki, a rule it shares no words with, a missing one and a non-rule", async () => {
    const { token, w } = await setup();
    const other = await setup();
    const agent = await agentToken();
    await rule(other.token, other.w, "Use npm for every install.");
    const elsewhere = await rule(other.token, other.w);          // R2 there; this wiki holds no R2
    const unrelated = await rule(token, w, "Name database tables in the singular form.");
    const mem = await create(token, w, { type: "memory", summary: "pnpm is slow inside a worktree" });
    for (const [ref, why] of [
      [`${other.w}/${elsewhere}`, /own wiki/], [elsewhere, /no rule|not found/], [unrelated, /same subject/], ["R99999", /no rule|not found/], [mem.body.id, /R<n>/],
    ] as const) {
      const r = await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, supersedes: [ref] });
      expect(r.isError, ref).toBe(true);
      expect(r.text, ref).toMatch(why);
    }
    expect((await stored(other.w, elsewhere))!.deleted).toBe(false);
    expect((await stored(w, unrelated))!.deleted).toBe(false);
  });

  it("never replaces a stage-0 rule, a churned one, or a baseline rule an agent wrote itself", async () => {
    const { token, w } = await setup();
    await wiki(token, "global", "global");
    const agent = await agentToken();
    const base = await rule(token, "global", OLD, []);
    await sync(token, "global", { ops: [put(row("R7701", OLD, { tags: ["stage:0"] })), put(row("R7702", OLD, { tags: ["principle", "churn"] }))] });
    for (const ref of ["R7701", "R7702"]) {
      const r = await tool(agent, "save", { wiki: "global", type: "rule", summary: NEW, supersedes: [ref] });
      expect(r.isError, ref).toBe(true);
      expect(r.text, ref).toMatch(/baseline|enforcement/);
      expect((await stored("global", ref))!.deleted).toBe(false);
    }
    // an agent's own stage-0 rule is baseline until the operator adopts it
    const mine = await tool(agent, "save", { wiki: "global", type: "rule", summary: "Check the diff before you say the work is done.", tags: ["stage:0"] });
    expect(mine.isError, mine.text).toBe(false);
    const again = await tool(agent, "save", { wiki: "global", type: "rule", summary: "Check the whole diff before you call the work done.", supersedes: [saved(mine.text)] });
    expect(again.isError).toBe(true);
    expect(again.text).toMatch(/baseline/);
    expect(base).toMatch(/^R/);
    expect(w).toBeTruthy();
  });

  it("gives a baseline agent no rule to supersede: it cannot read the plain ones, and stage 0 is the operator's", async () => {
    const { token, w } = await setup();
    await wiki(token, "global", "global");
    const base = await baselineAgent();
    const plain = await rule(token, w);
    await sync(token, "global", { ops: [put(row("R7711", OLD, { tags: ["stage:0"] }))] });
    for (const [where, ref] of [[w, plain], ["global", "R7711"]] as const) {
      const r = await tool(base, "save", { wiki: where, type: "rule", summary: NEW, supersedes: [ref] });
      expect(r.isError, ref).toBe(true);
      expect((await stored(where, ref))!.deleted).toBe(false);
    }
  });

  it("restating a rule replaces it once, and a lookalike id is no rule id", async () => {
    const { token, w } = await setup();
    const agent = await agentToken();
    const old = await rule(token, w);
    const same = await tool(agent, "save", { wiki: w, type: "rule", summary: OLD, supersedes: [old, old, `${w}/${old}`] });
    expect(same.isError, same.text).toBe(false);
    expect(same.text).toContain(`Superseded ${old}`);                       // restating a rule replaces it, once
    expect((await stored(w, old))!.deleted).toBe(true);
    const fresh = await rule(token, w, "Keep every endpoint answer in JSON form.");
    for (const ref of ["r1", "R01", " R1x", "R1/../R1"]) {
      expect((await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, supersedes: [ref] })).isError, ref).toBe(true);
    }
    expect((await stored(w, fresh))!.deleted).toBe(false);
  });

  it("refuses more than five at once and allows five", async () => {
    const { token, w } = await setup();
    const agent = await agentToken();
    const olds: string[] = [];
    for (let i = 0; i < 6; i++) olds.push(await rule(token, w, `Use pnpm to install packages inside worktree number ${i}.`));
    const six = await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, supersedes: olds });
    expect(six.isError).toBe(true);
    expect(six.text).toMatch(/at most 5/);
    for (const id of olds) expect((await stored(w, id))!.deleted).toBe(false);
    const five = await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, supersedes: olds.slice(0, 5) });
    expect(five.isError, five.text).toBe(false);
    for (const id of olds.slice(0, 5)) expect((await stored(w, id))!.deleted).toBe(true);
    expect((await stored(w, olds[5]!))!.deleted).toBe(false);
  });

  it("counts a supersede against the agent's hourly delete cap", async () => {
    const { token, w } = await setup();
    const agent = await agentToken();
    const keep = await rule(token, w, "Keep every survivor around for the cap test.");
    for (let i = 0; i < AGENT_DELETES_PER_HOUR - 2; i++) {
      const id = await rule(token, w, `Zebra ${i} quartz${i} marmalade${i} pennant${i}.`);
      const r = await tool(agent, "delete", { wiki: w, id, survivor: keep });
      expect(r.isError, r.text).toBe(false);
    }
    const olds: string[] = [];
    for (let i = 0; i < 3; i++) olds.push(await rule(token, w, `Use pnpm to install packages inside worktree number ${i}.`));
    const over = await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, supersedes: olds });
    expect(over.isError).toBe(true);
    expect(over.text).toMatch(/last hour/);
    for (const id of olds) expect((await stored(w, id))!.deleted).toBe(false);
    const two = await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, supersedes: olds.slice(0, 2) });
    expect(two.isError, two.text).toBe(false);
  });
});

describe("supersede: through REST and for other devices", () => {
  it("REST create takes supersedes and answers with the new rule; a device token replaces only rules it wrote unless it holds the delete scope", async () => {
    const { token, w } = await setup();
    const writer = await send("POST", "/admin/devices", { token: OWNER, body: { name: `w-${freshKey()}`, scopes: ["read", "write"] } });
    expect(writer.status).toBe(201);
    const old = await rule(token, w);
    const denied = await create(writer.body.token, w, { type: "rule", summary: NEW, supersedes: [old] });
    expect(denied.status).toBe(403);
    expect((await stored(w, old))!.deleted).toBe(false);
    const own = await rule(writer.body.token, w, "Use pnpm for installs inside worktrees.");
    const ok = await create(writer.body.token, w, { type: "rule", summary: "Install packages with npm inside worktrees, never with pnpm.", supersedes: [own] });
    expect(ok.status, ok.text).toBe(201);
    expect((await stored(w, own))!.deleted).toBe(true);
    // the operator's own device token (the delete scope) replaces any rule
    const op = await create(token, w, { type: "rule", summary: NEW, supersedes: [old] });
    expect(op.status, op.text).toBe(201);
    expect((await stored(w, old))!.deleted).toBe(true);
  });

  it("supersedes on anything but a rule, with a malformed name, or listing more than twenty, is a 400", async () => {
    const { token, w } = await setup();
    const old = await rule(token, w);
    for (const body of [
      { type: "memory", summary: "pnpm in a worktree", supersedes: [old] },
      { type: "rule", summary: NEW, supersedes: ["not a rule id"] },
      { type: "rule", summary: NEW, supersedes: Array.from({ length: 21 }, (_, i) => `R${i + 1}`) },
    ]) {
      const r = await create(token, w, body);
      expect(r.status, JSON.stringify(body)).toBe(400);
    }
    expect((await stored(w, old))!.deleted).toBe(false);
  });
});
