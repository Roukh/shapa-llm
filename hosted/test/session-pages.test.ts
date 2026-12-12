// The session start never cuts a load silently (J319 part 1): `full: true` delivers every rule of the wiki in scope across pages, and an asked
// reload delivers every stage-0 rule across pages; a MORE line names the call that loads the next page. The default start stays lean.
// The fixture is the size of the real getreely wiki (about 110 rules in the repo wiki, and a 36-rule stage-0 baseline of 150 characters each:
// the 6,000-character budget), where `session_start {full: true, budget: 40000}` cut 55 to 59 rules and a reload cut 24 to 26.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { TS, del, env, freshKey, mintAll, put, row, send, sync, wiki } from "./helpers.js";
import { tool } from "./mcp-helpers.js";

const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(env.STORE.getByName("main"), (_i, state) => fn(state.storage.sql));
let n = 0;
const countOf = (text: string, needle: string) => text.split(needle).length - 1;

const FILLER = "keep the stated scope and report each change with its file and line number so the operator can check the work quickly and fully. ";
const stageRule = (k: number, i: number) => `Baseline rule ${k}-${String(i).padStart(2, "0")}: ${FILLER}`.slice(0, 150).trimEnd();
const repoRule = (k: number, i: number) => `Getreely rule ${k}-${String(i).padStart(3, "0")}: ${FILLER}`.slice(0, 150).trimEnd();
const STAGE_RULES = 36;
const REPO_RULES = 110;

async function clearStageZero(token: string) {
  const left = await sql((s) => s.exec(`SELECT id FROM record_tags WHERE wiki = 'global' AND tag = 'stage:0' AND kind = 'R'`).toArray().map((r) => String(r["id"])));
  if (left.length) expect((await sync(token, "global", { ops: left.map((id) => del(id, TS, "2026-06-01T00:00:00Z")) })).status).toBe(200);
}

/** A global wiki with a full 36-rule stage-0 baseline, and a repo wiki with 110 rules (and one live feature). */
async function world() {
  const operator = await mintAll(`operator-${++n}`);
  await wiki(operator.token, "global", "global");
  await clearStageZero(operator.token);
  const key = `getreely${freshKey().replace(/[^a-z0-9]/g, "")}`;
  await wiki(operator.token, key);
  const k = n;
  const stage = Array.from({ length: STAGE_RULES }, (_, i) => stageRule(k, i));
  const repo = Array.from({ length: REPO_RULES }, (_, i) => repoRule(k, i));
  expect((await sync(operator.token, "global", { ops: stage.map((t, i) => put(row(`R${9000 + k * 100 + i}`, t, { tags: ["stage:0"] }))) })).status).toBe(200);
  expect((await sync(operator.token, key, { ops: repo.map((t, i) => put(row(`R${100 + i}`, t))) })).status).toBe(200);
  return { operator, key, stage, repo };
}
/** How many times each text appears across the given texts. */
const tally = (texts: string[], from: string[]) => texts.map((t) => from.reduce((c, f) => c + countOf(f, t), 0));
const start = (token: string, o: Record<string, unknown>) => tool(token, "session_start", o);

describe("full start: every rule of the wiki in scope, across pages (J319)", () => {
  /** Follow the MORE lines from page 1 to the last page, calling exactly what each names. */
  async function follow(token: string, args: Record<string, unknown>): Promise<string[]> {
    const pages: string[] = [];
    let call: Record<string, unknown> = args;
    for (let i = 0; i < 20; i++) {
      const r = await start(token, call);
      expect(r.isError, r.text).toBe(false);
      pages.push(r.text);
      const more = r.text.split("\n").find((l) => l.startsWith("FULL START MORE:"));
      if (!more) return pages;
      expect(more).toContain("full: true");
      expect(more).toContain(`page: ${i + 2}`);
      call = { ...args, page: i + 2 };
    }
    throw new Error("more than 20 pages");
  }

  it("at the largest budget the start carries all of the wiki's rules and cuts none (before: ...and 55 more)", async () => {
    const { operator, key, repo } = await world();
    const pages = await follow(operator.token, { wiki: key, full: true, budget: 40000 });
    const all = pages.join("\n");
    expect(all).not.toMatch(/…and \d+ more/);
    expect(tally(repo, pages)).toEqual(repo.map(() => 1));
    for (const p of pages) expect(p.length).toBeLessThanOrEqual(40000);
  });

  it("at a small budget the rules go on later pages, each page within its room, each rule once, the MORE line naming the next call", async () => {
    const { operator, key, repo } = await world();
    const pages = await follow(operator.token, { wiki: key, full: true, budget: 3000 });
    expect(pages.length).toBeGreaterThan(2);
    for (const p of pages) expect(p.length).toBeLessThanOrEqual(6100);
    expect(tally(repo, pages)).toEqual(repo.map(() => 1));
    expect(pages.at(-1)).not.toContain("FULL START MORE");
    expect(pages[0]).toContain(`session_start {full: true, wiki: "${key}", budget: 3000, page: 2}`);
    expect(pages.join("\n")).not.toMatch(/…and \d+ more/);
  });

  it("a later page is the rest alone: no new session start, none of the start text", async () => {
    const { operator, key } = await world();
    const second = await start(operator.token, { wiki: key, full: true, budget: 3000, page: 2 });
    expect(second.isError, second.text).toBe(false);
    expect(second.text).toMatch(/^FULL START, page 2 of \d+/);
    expect(second.text).not.toContain("PRECEDENCE");
  });

  it("the default start stays lean: stage 0 and no other rule of the wiki", async () => {
    const { operator, key, repo } = await world();
    const r = await start(operator.token, { wiki: key });
    expect(r.text).not.toContain("FULL START");
    for (const t of repo.slice(0, 5)) expect(r.text).not.toContain(t);
  });

  it("refuses a page past the end, and a page that no start has", async () => {
    const { operator, key } = await world();
    expect((await start(operator.token, { wiki: key, full: true, budget: 40000, page: 4 })).isError).toBe(true);
    const lean = await start(operator.token, { wiki: key, page: 2 });
    expect(lean.isError).toBe(true);
    expect(lean.text).toMatch(/page continues/);
  });
});

describe("reload: every stage-0 rule, across pages (J319)", () => {
  const ids = (text: string) => /after: "(R\d+)"/.exec(text)?.[1];
  /** Follow the `after` cursor of each MEMPM MORE line, calling exactly what it names. */
  async function follow(token: string, args: Record<string, unknown>): Promise<string[]> {
    const pages: string[] = [];
    let call = args;
    for (let i = 0; i < 20; i++) {
      const r = await start(token, call);
      expect(r.isError, r.text).toBe(false);
      pages.push(r.text);
      const more = r.text.split("\n").find((l) => l.startsWith("MEMPM MORE:"));
      if (!more) return pages;
      expect(more).toContain('reload: true, trigger: "task"');
      call = { ...args, after: ids(more)! };
    }
    throw new Error("more than 20 pages");
  }

  it("a full baseline reload carries every rule, none cut, each page within the lean budget (before: MEMPM CUT, 22 rules)", async () => {
    const { operator, stage } = await world();
    const pages = await follow(operator.token, { reload: true, trigger: "task", text: "a new task" });
    expect(pages.length).toBeGreaterThan(1);
    for (const p of pages) expect(p.length).toBeLessThanOrEqual(5000);
    expect(tally(stage, pages)).toEqual(stage.map(() => 1));
    expect(pages.join("\n")).not.toContain("MEMPM CUT");
    expect(pages[0]).toMatch(/^RELOAD \(task\)/);
  });

  it("a baseline that fits one page is one page, as before", async () => {
    const { operator, stage } = await world();
    await clearStageZero(operator.token);
    expect((await sync(operator.token, "global", { ops: stage.slice(0, 5).map((t, i) => put(row(`R${8000 + n * 10 + i}`, t, { tags: ["stage:0"] }))) })).status).toBe(200);
    const r = await start(operator.token, { reload: true, trigger: "task" });
    expect(r.text).not.toContain("MEMPM MORE");
    expect(tally(stage.slice(0, 5), [r.text])).toEqual([1, 1, 1, 1, 1]);
  });

  it("refuses a cursor that is not a rule id, or one without a reload", async () => {
    const { operator } = await world();
    for (const o of [{ reload: true, after: "x1" }, { reload: true, after: "R1; drop" }, { after: "R1" }]) {
      const r = await start(operator.token, o);
      expect(r.isError, JSON.stringify(o)).toBe(true);
      expect(r.text).toMatch(/after continues an asked reload/);
    }
  });

  it("an agent device that follows the pages is owed nothing after the last, and its skill match survives them", async () => {
    const { operator } = await world();
    const made = await send("POST", "/admin/devices", { token: (await import("./helpers.js")).OWNER, body: { name: `bot-${++n}`, scopes: ["read", "write", "delete"], reach: "baseline" } });
    expect(made.status).toBe(201);
    const bot = made.body.token as string;
    const first = await start(bot, { reload: true, trigger: "task", text: "a new task" });
    expect(first.text).toContain("MEMPM MORE");
    expect((await tool(bot, "skill_match", { text: "write a memory about the gate" })).isError).toBe(false);
    let call: Record<string, unknown> = { reload: true, trigger: "task", after: ids(first.text)! };
    for (let i = 0; i < 6; i++) {
      const r = await start(bot, call);
      expect(r.isError, r.text).toBe(false);
      const next = ids(r.text.split("\n").find((l) => l.startsWith("MEMPM MORE:")) ?? "");
      if (!next) break;
      call = { ...call, after: next };
    }
    // the later pages opened no new session: the skill match still stands, so a write passes the gate
    const saved = await tool(bot, "save", { wiki: "global", type: "idea", summary: `An idea written after the last reload page, number ${++n}.` });
    expect(saved.isError, saved.text).toBe(false);
    // and the session holds all of stage 0: the next call carries no block
    const next = await tool(bot, "wikis", {});
    expect(next.raw.content.length).toBe(1);
    void operator;
  });
});
