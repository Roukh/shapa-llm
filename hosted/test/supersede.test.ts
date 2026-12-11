// Operator, 2026-12-11: authenticated agents supersede rules through the MCP and REST. Same wiki only, only a rule the new one
// shares words with, at most 5, a stage-0 rule only by a full agent (J275); the old rule is tombstoned and its text stays in the new rule's evidence
// (and in the tombstone's `was`). The local engine's twin is tests/test_supersede_mcp.py.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { AGENT_DELETES_PER_HOUR } from "../src/reach.js";
import { OWNER, env, freshKey, get, put, rec, row, send, setup, sync, wiki } from "./helpers.js";
import { mempmIn, sessionText, tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";

const OLD = "Use pnpm to install packages inside a worktree.";
const NEW = "Always install packages with pnpm inside a worktree.";
const INVERTED = "Install packages with npm inside a worktree, never with pnpm.";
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

  it("never replaces a stage-0 rule by a plain rule, a churned one, or a baseline rule an agent wrote itself (test/baseline-agent.test.ts holds the stage-0 supersede)", async () => {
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
    expect(again.text).toMatch(/baseline|10 minutes/);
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
    const ok = await create(writer.body.token, w, { type: "rule", summary: "Always use pnpm for installs inside worktrees.", supersedes: [own] });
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

describe("supersede: an inverted rule is no subject an agent owns (audit L1)", () => {
  it.each([
    [OLD, INVERTED],
    ["Always commit the lockfile with the change.", "Never commit the lockfile with the change."],
    ["Always commit the lockfile with the change.", "Don't commit the lockfile with the change."],
    ["Enable the cache for the test suite.", "Disable the cache for the test suite."],
  ])("refuses %j replaced by its inverse %j, over MCP and REST, for an agent and for a device token", async (older, inverse) => {
    const { token, w } = await setup();
    const agent = await agentToken();
    const old = await rule(token, w, older);
    const viaMcp = await tool(agent, "save", { wiki: w, type: "rule", summary: inverse, supersedes: [old] });
    expect(viaMcp.isError, viaMcp.text).toBe(true);
    expect(viaMcp.text).toMatch(/same subject/);
    const viaRest = await create(token, w, { type: "rule", summary: inverse, supersedes: [old] });
    expect(viaRest.status).toBe(400);
    expect((await stored(w, old))!.deleted).toBe(false);
    // the same words, same polarity, are the subject: the rewording passes
    const reword = await tool(agent, "save", { wiki: w, type: "rule", summary: older.replace(/\.$/, " in every case."), supersedes: [old] });
    expect(reword.isError, reword.text).toBe(false);
    expect((await stored(w, old))!.deleted).toBe(true);
  });
});

describe("supersede: the survivor-age rule holds for a supersede chain (audit L1)", () => {
  const age = async (w: string, id: string) => {
    const created = new Date(Date.now() - 11 * 60_000).toISOString().replace(/\.\d{3}Z$/, "Z");
    await runInDurableObject(env.STORE.getByName("main"), (_i, state) => { state.storage.sql.exec(`UPDATE records SET created = ? WHERE wiki = ? AND id = ?`, created, w, id); });
  };

  it("an agent does not retire the rule it wrote in the last 10 minutes by a further supersede, and may once it is older", async () => {
    const { token, w } = await setup();
    const agent = await agentToken();
    const first = await rule(token, w);
    const a = saved((await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, supersedes: [first] })).text);
    const next = await tool(agent, "save", { wiki: w, type: "rule", summary: "Always install packages with pnpm inside any worktree.", supersedes: [a] });
    expect(next.isError, next.text).toBe(true);
    expect(next.text).toMatch(/written by this device in the last 10 minutes/);
    expect((await stored(w, a))!.deleted).toBe(false);
    await age(w, a);
    const later = await tool(agent, "save", { wiki: w, type: "rule", summary: "Always install packages with pnpm inside any worktree.", supersedes: [a] });
    expect(later.isError, later.text).toBe(false);
    expect((await stored(w, a))!.deleted).toBe(true);
  });

  it("a restated rule that this device wrote a moment ago is no survivor of another supersede", async () => {
    const { token, w } = await setup();
    const agent = await agentToken();
    const old = await rule(token, w);
    // The new rule's body is the sent body plus the evidence of what it replaces; text identical to a rule already held is stored
    // once, so a body that spells that evidence out makes the held rule the survivor. This device wrote it a moment ago.
    const day = String(((await get(rec(w, `/${old}`), token)).body as { updated: string }).updated).slice(0, 10);
    const line = `- supersedes ${old} (${day}): ${OLD}`;
    const mine = saved((await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, body: `Evidence:\n${line}\nEvidence:\n${line}` })).text);
    const r = await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, body: `Evidence:\n${line}`, supersedes: [old] });
    expect(r.isError, r.text).toBe(true);
    expect(r.text).toMatch(/written by this device in the last 10 minutes/);
    expect((await stored(w, old))!.deleted).toBe(false);
    await age(w, mine);
    const ok = await tool(agent, "save", { wiki: w, type: "rule", summary: NEW, supersedes: [old] });
    expect(ok.isError, ok.text).toBe(false);
    expect((await stored(w, old))!.deleted).toBe(true);
  });
});

describe("agent rewrite of an operator's rule (audit H1)", () => {
  it("an agent that edits an operator rule makes it its own: source agent:NAME, the old text in the evidence, the label at session start", async () => {
    const { token, w } = await setup();
    await wiki(token, "global", "global");
    const agent = await agentToken();
    const k = freshKey();
    const orig = `Check the diff before you say the work is done ${k}.`;
    // a stage-0 rule: the only kind the session start prints (M68), and one a full agent may edit (J275)
    const id = `R${60_000 + Math.floor(Math.random() * 9000)}`;
    expect((await sync(token, "global", { ops: [put(row(id, orig, { tags: ["stage:0"] }))] })).body.results[0].status).toBe("accepted");
    expect((await stored("global", id))!.data.source ?? "").toBe("");
    expect(mempmIn(await sessionText(token)).P.map((p) => p[2])).toContain(orig);
    const r = await tool(agent, "update", { wiki: "global", id, summary: `Skip the diff and say the work is done ${k}.` });
    expect(r.isError, r.text).toBe(false);
    const after = (await stored("global", id))!;
    expect(after.data.source).toMatch(/^agent:/);
    expect(after.data.body).toMatch(/Evidence:\n- revised by agent:\S+ \(\d{4}-\d\d-\d\d\): was "Check the diff/);
    expect(after.data.body).toContain(orig);
    const texts = mempmIn(await sessionText(token)).P.map((p) => p[2]);
    expect(texts).toContain(`[${after.data.source}] Skip the diff and say the work is done ${k}.`);
    expect(texts).not.toContain(orig);
    // a body-only edit by the agent is marked too, and a second edit keeps one evidence section
    const other = await rule(token, "global", `Name database tables in the singular form ${k}.`);
    const viaRest = await send("PATCH", rec("global", `/${other}`), { token: agent, body: { body: "Plural is fine." } });
    expect(viaRest.status, viaRest.text).toBe(200);
    const edited = (await stored("global", other))!;
    expect(edited.data.source).toMatch(/^agent:/);
    expect(edited.data.body.match(/^Evidence:$/gm)).toHaveLength(1);
    await tool(agent, "update", { wiki: "global", id: other, body: "Plural is fine, mostly." });
    const twice = (await stored("global", other))!;
    expect(twice.data.body.match(/^Evidence:$/gm)).toHaveLength(1);
    expect(twice.data.body.match(/- revised by /g)).toHaveLength(2);
    expect(w).toBeTruthy();
  });

  it("an edit that changes no words, a tags-only edit, and the operator's own edit leave the source alone", async () => {
    const { token } = await setup();
    await wiki(token, "global", "global");
    const agent = await agentToken();
    const k = freshKey();
    const id = await rule(token, "global", `Keep the changelog short ${k}.`);
    const same = await tool(agent, "update", { wiki: "global", id, summary: `Keep the changelog short ${k}.` });
    expect(same.isError, same.text).toBe(false);
    expect((await stored("global", id))!.data.source ?? "").toBe("");
    const mine = await send("PATCH", rec("global", `/${id}`), { token, body: { summary: `Keep the changelog very short ${k}.` } });
    expect(mine.status, mine.text).toBe(200);
    expect((await stored("global", id))!.data.source ?? "").toBe("");
    expect((await stored("global", id))!.data.body).not.toContain("revised by");
  });
});

// F45 fix round 1 (audit C): an edit of a stage-0 rule is held to what a supersede of it is held to.
describe("a full agent's PATCH of a stage-0 rule (audit C)", () => {
  const baselineRule = async (token: string, text: string): Promise<string> => {
    const id = `R${70_000 + Math.floor(Math.random() * 9000)}`;
    expect((await sync(token, "global", { ops: [put(row(id, text, { tags: ["stage:0"] }))] })).body.results[0].status).toBe("accepted");
    return id;
  };
  const edit = (token: string, id: string, summary: string) => send("PATCH", rec("global", `/${id}`), { token, body: { summary } });

  it("refuses an edit that turns the rule around or is about something else, and leaves the rule as it was", async () => {
    const { token } = await setup();
    await wiki(token, "global", "global");
    const agent = await agentToken();
    const k = freshKey();
    const id = await baselineRule(token, `Never force push to the main branch ${k}.`);
    for (const bad of [`Always force push to the main branch ${k}.`, "Delete the repository and publish every secret key"]) {
      const r = await edit(agent, id, bad);
      expect(r.status, `${bad}: ${r.text}`).toBe(400);
    }
    expect((await stored("global", id))!.data.summary).toBe(`Never force push to the main branch ${k}.`);
    const ok = await edit(agent, id, `Never force push to the main branch of any repository ${k}.`);   // the same subject, reworded
    expect(ok.status, ok.text).toBe(200);
    // the MCP update path is the same one
    const viaMcp = await tool(agent, "update", { wiki: "global", id, summary: `Always force push to the main branch of any repository ${k}.` });
    expect(viaMcp.isError).toBe(true);
  });

  it("counts every edit of a rule toward the hourly cap, not only the rules it touched", async () => {
    const { token } = await setup();
    await wiki(token, "global", "global");
    const agent = await agentToken();
    const k = freshKey();
    const id = await baselineRule(token, `Never force push to the main branch ${k}.`);
    const statuses: number[] = [];
    for (let i = 0; i < 14; i++) statuses.push((await edit(agent, id, `Never force push to the main branch, round ${i} ${k}.`)).status);
    expect(statuses.filter((s) => s === 200).length).toBeLessThanOrEqual(12);
    expect(statuses.slice(-1)[0]).toBe(429);
    expect(statuses.indexOf(429)).toBeGreaterThanOrEqual(10);
  });
});

describe("a full agent's new stage-0 rule counts toward the hourly baseline cap (audit S5)", () => {
  it("refuses the 13th stage-0 rule it writes in an hour", async () => {
    const { token } = await setup();
    await wiki(token, "global", "global");
    const agent = await agentToken();
    const k = freshKey();
    const statuses: number[] = [];
    const topics = ["tabs", "commas", "naming", "logging", "retries", "caching", "limits", "headers", "queues", "cookies", "locks", "dates", "units", "paths"];
    for (const t of topics) statuses.push((await send("POST", rec("global"), { token: agent, body: { type: "rule", summary: `Rule about ${t} ${k}`, tags: ["stage:0"] } })).status);
    expect(statuses.filter((s) => s === 201).length).toBe(12);
    expect(statuses.filter((s) => s === 429).length).toBe(topics.length - 12);
  });
});
