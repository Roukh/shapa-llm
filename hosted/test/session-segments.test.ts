// The segment starts through `session_start` {role, service, wiki} (J319 part 4, F46 J312 and J313): the Worker's twin of shapa/segment.py. An
// orchestrator is given stage 0, the service list and the repo's main set; a subagent stage 0 and the full set of its service, paged and none
// cut. The record sets are replayed from hosted/test/segment-cases.json, which tests/test_segment_twin.py runs through the local engine.

import { describe, expect, it } from "vitest";
import { OWNER, TS, freshKey, mintAll, put, row, send, sync, uidOf, wiki } from "./helpers.js";
import { tool } from "./mcp-helpers.js";
import cases from "./segment-cases.json";

type Rec = { wiki: string; type: string; text: string; tags: string[]; description?: string; body?: string };
let n = 0;
const STAGE0 = "G-STAGE0 report what you verified";

const doc = (id: string, name: string, kind: "skill" | "workflow", body: string, description: string, tags: string[]) => ({
  id, uid: uidOf(id, TS), kind: "D", created: TS, updated: TS, deleted: false,
  data: { title: kind === "skill" ? `${name} v1` : name, body: kind === "skill" ? `---\nname: ${name}\ndescription: ${description}\n---\n${body}` : body, alias: null, mime: "text/markdown", source: "" },
  tags: [kind, `${kind}:${name}`, "v:1", "status:active", ...tags], links: [],
});

/** The cases' records written into a fresh repo wiki and the global wiki, in the order of the list (so their numbers grow with it). */
async function world() {
  const operator = await mintAll(`operator-${++n}`);
  await wiki(operator.token, "global", "global");
  const key = `seg${freshKey().replace(/[^a-z0-9]/g, "")}`;
  await wiki(operator.token, key);
  const base = 30000 + n * 1000;
  const count: Record<string, number> = {};
  const ops: Record<string, unknown[]> = { global: [], repo: [] };
  for (const r of cases.records as Rec[]) {
    const kind = r.type === "rule" ? "R" : r.type === "memory" ? "M" : "D";
    const id = `${kind}${base + (count[`${r.wiki}${kind}`] = (count[`${r.wiki}${kind}`] ?? 0) + 1)}`;
    const tags = r.tags.map((t) => t.replace("{KEY}", key));
    ops[r.wiki]!.push(put(kind === "D" ? doc(id, r.text, r.type as "skill" | "workflow", r.body ?? "", r.description ?? "", tags) : row(id, r.text, { tags })));
  }
  for (const [w, list] of [["global", ops["global"]!], [key, ops["repo"]!]] as const) {
    const r = await sync(operator.token, w, { ops: list });
    expect(r.status).toBe(200);
    expect(r.body.results.filter((x: { status: string }) => x.status !== "accepted"), w).toEqual([]);
  }
  return { operator, key };
}
let memo: ReturnType<typeof world> | undefined;
const shared = () => (memo ??= world());

const start = (token: string, o: Record<string, unknown>) => tool(token, "session_start", o);
/** Every word of the cases that names a record (`R-API-RULE`), and where each first stands in a start text: the order the records are listed in. */
const TOKEN = /\b[GR]-[A-Z0-9]+(?:-[A-Z0-9]+)*\b/g;
const ALL = [...new Set(JSON.stringify(cases.records).match(TOKEN) ?? [])].filter((t) => t !== "G-STAGE0");
const order = (text: string): string[] =>
  ALL.map((t) => [t, text.search(new RegExp(`\\b${t}\\b`))] as const).filter(([, i]) => i >= 0).sort((a, b) => a[1] - b[1]).map(([t]) => t);

describe("segment starts: the record sets of the local engine, replayed", () => {
  for (const c of cases.cases as { name: string; role: "orchestrator" | "subagent"; service: string; tokens: string[] }[]) {
    it(c.name, async () => {
      const { operator, key } = await shared();
      const r = await start(operator.token, { wiki: key, role: c.role, ...(c.service ? { service: c.service } : {}) });
      expect(r.isError, r.text).toBe(false);
      expect(order(r.text)).toEqual(c.tokens);
      expect(r.text).toContain(STAGE0); // the core: stage 0 whole
    });
  }
});

describe("segment starts: what each role is given", () => {
  it("a subagent gets a skill by name and description, never its body, and the service line of what it was given", async () => {
    const { operator, key } = await shared();
    const r = await start(operator.token, { wiki: key, role: "subagent", service: "api" });
    expect(r.text).toContain("R-API-SKILL how to call the gateway");
    expect(r.text).not.toContain("SECRET-SKILL-BODY");
    expect(r.text).toMatch(/SERVICE SET service api: 7 records, part 1 of 1/);
    expect(r.text).toContain("SEGMENT: you work in service api");
  });

  it("a service alone is a subagent start", async () => {
    const { operator, key } = await shared();
    const a = await start(operator.token, { wiki: key, service: "api" });
    const b = await start(operator.token, { wiki: key, role: "subagent", service: "api" });
    expect(a.text.replace(/\bpart="[^"]*"/g, "")).toBe(b.text.replace(/\bpart="[^"]*"/g, ""));
  });

  it("an orchestrator is told the services of the repo with the size of each set, and gets no service record", async () => {
    const { operator, key } = await shared();
    const r = await start(operator.token, { wiki: key, role: "orchestrator" });
    expect(r.text).toMatch(/SERVICES \[seg\S+\] \(from the records' service tags, 2\): api \(7 tagged records\); worker \(2 tagged records\)\./);
    expect(r.text).toContain("ORCHESTRATOR:");
    for (const other of ["R-API-RULE", "R-WORKER-RULE", "R-API-MEMORY"]) expect(r.text).not.toContain(other);
    expect(r.text).toMatch(/MAIN SET repo main set: 7 records/);
  });

  it("a subagent that names no service is told the services and how to load its own set", async () => {
    const { operator, key } = await shared();
    const r = await start(operator.token, { wiki: key, role: "subagent" });
    expect(r.text).toContain("SEGMENT: no service was named. Services of this repo: api, worker.");
    for (const other of ["R-API-RULE", "R-MAIN-RULE"]) expect(r.text).not.toContain(other);
  });

  it("a service no record is tagged for says so and carries only the core", async () => {
    const { operator, key } = await shared();
    const r = await start(operator.token, { wiki: key, role: "subagent", service: "nothing-here" });
    expect(r.isError).toBe(false);
    expect(r.text).toContain("none is tagged for it");
    expect(r.text).toContain(STAGE0);
    expect(r.text).not.toContain("<shapa-service");
  });

  it("refuses what cannot be a start: a bad service, an orchestrator with a service, no repo wiki, full, a page past the end", async () => {
    const { operator, key } = await shared();
    const bad = async (o: Record<string, unknown>, text: RegExp) => {
      const r = await start(operator.token, o);
      expect(r.isError, JSON.stringify(o)).toBe(true);
      expect(r.text, JSON.stringify(o)).toMatch(text);
    };
    await bad({ wiki: key, service: "Bad Name" }, /service must be a slug/);
    await bad({ wiki: key, role: "orchestrator", service: "api" }, /names no service/);
    await bad({ role: "subagent", service: "api" }, /name it with `wiki`/);
    await bad({ wiki: "global", role: "subagent", service: "api" }, /name it with `wiki`/);
    await bad({ wiki: key, role: "subagent", service: "api", full: true }, /full: true/);
    await bad({ wiki: key, role: "subagent", service: "api", page: 5 }, /this start has 1 page/);
    await bad({ wiki: key, page: 2 }, /page continues/);
    await bad({ wiki: key, role: "boss" }, /role/);
  });
});

describe("segment starts: no record is dropped past any count (J319)", () => {
  const COUNT = 2300; // past the 2,000 a read once stopped at, with no MORE line and no note
  const huge = (i: number) => `HUGE-${String(i).padStart(4, "0")} keep each change small and name its file.`;

  /** Every page of a segment start, following the MORE lines, with the number of times each HUGE rule was seen. */
  async function seen(token: string, args: Record<string, unknown>, more: string): Promise<number[]> {
    const counts = new Array<number>(COUNT).fill(0);
    for (let page = 1; page <= 80; page++) {
      const r = await start(token, { ...args, ...(page > 1 ? { page } : {}) });
      expect(r.isError, r.text).toBe(false);
      for (const m of r.text.matchAll(/\bHUGE-(\d{4})\b/g)) counts[Number(m[1])]!++;
      if (!r.text.split("\n").some((l) => l.startsWith(more))) return counts;
    }
    throw new Error("more than 80 pages");
  }
  async function fill(token: string, w: string, tags: string[]) {
    const base = ++n * 10000; // ids no earlier fill used: a put over a stored id is a conflict, not a new record
    for (let from = 0; from < COUNT; from += 100) {
      const ops = Array.from({ length: Math.min(100, COUNT - from) }, (_, k) => put(row(`R${200000 + base + from + k}`, huge(from + k), { tags })));
      expect((await sync(token, w, { ops })).status).toBe(200);
    }
  }

  it("a subagent set of 2,300 rules is delivered whole across its pages", async () => {
    const { operator, key } = await shared();
    const service = `huge${++n}`;
    await fill(operator.token, key, [`service:${service}`]);
    const counts = await seen(operator.token, { wiki: key, role: "subagent", service }, "SERVICE SET MORE:");
    expect(counts.filter((c) => c !== 1).length, "rules not delivered exactly once").toBe(0);
  }, 120_000);

  /** Every page of `scope_load`, following its `pages`, with the number of times each HUGE rule was seen. */
  async function scoped(token: string, args: Record<string, unknown>): Promise<number[]> {
    const counts = new Array<number>(COUNT).fill(0);
    let pages = 1;
    for (let page = 1; page <= pages; page++) {
      const r = await tool(token, "scope_load", { ...args, page });
      expect(r.isError, r.text).toBe(false);
      const out = JSON.parse(r.text) as { pages: number; text: string };
      pages = out.pages;
      expect(pages, "an absurd page count").toBeLessThan(200);
      for (const m of out.text.matchAll(/\bHUGE-(\d{4})\b/g)) counts[Number(m[1])]!++;
    }
    return counts;
  }

  it("scope_load of a service of 2,300 rules, the call a segment note names, pages to the last rule", async () => {
    const { operator, key } = await shared();
    const service = `huge${++n}`;
    await fill(operator.token, key, [`service:${service}`]);
    const counts = await scoped(operator.token, { wiki: key, service: [service] });
    expect(counts.filter((c) => c !== 1).length, "rules not delivered exactly once").toBe(0);
  }, 120_000);

  it("scope_load unscoped lists all 2,300 rules that carry no scope tag", async () => {
    const { operator } = await shared();
    const w = `huge${freshKey().replace(/[^a-z0-9]/g, "")}`;
    await wiki(operator.token, w);
    await fill(operator.token, w, []);
    const counts = await scoped(operator.token, { wiki: w, unscoped: true });
    expect(counts.filter((c) => c !== 1).length, "rules not delivered exactly once").toBe(0);
  }, 120_000);

  it("an orchestrator main set of 2,300 rules is delivered whole across its pages", async () => {
    const { operator } = await shared();
    const w = `huge${freshKey().replace(/[^a-z0-9]/g, "")}`;
    await wiki(operator.token, w);
    await fill(operator.token, w, []);
    const counts = await seen(operator.token, { wiki: w, role: "orchestrator" }, "MAIN SET MORE:");
    expect(counts.filter((c) => c !== 1).length, "rules not delivered exactly once").toBe(0);
  }, 120_000);
});

describe("segment starts: a set is never cut", () => {
  const BIG = 40;
  const text = (i: number) => `BIG-RULE-${String(i).padStart(2, "0")} ${"keep the stated scope and report every change with its file and line so it can be checked. ".repeat(5)}`;

  async function bigWorld() {
    const { operator, key } = await shared();
    const service = `big${++n}`;
    const base = 60000 + n * 100;
    expect((await sync(operator.token, key, { ops: Array.from({ length: BIG }, (_, i) => put(row(`R${base + i}`, text(i), { tags: [`service:${service}`] }))) })).status).toBe(200);
    return { operator, key, service };
  }

  it("pages a set that does not fit one page, every rule once, each MORE line naming the call for the next page", async () => {
    const { operator, key, service } = await bigWorld();
    const pages: string[] = [];
    for (let page = 1; page <= 12; page++) {
      const r = await start(operator.token, { wiki: key, role: "subagent", service, ...(page > 1 ? { page } : {}) });
      expect(r.isError, r.text).toBe(false);
      pages.push(r.text);
      const more = r.text.split("\n").find((l) => l.startsWith("SERVICE SET MORE:"));
      if (!more) break;
      expect(more).toContain(`session_start {role: "subagent", service: "${service}", wiki: "${key}", page: ${page + 1}}`);
    }
    expect(pages.length).toBeGreaterThan(1);
    expect(pages[0]!.length).toBeLessThanOrEqual(8000); // the start carries the core and stays under the cap a start keeps to
    for (const p of pages.slice(1)) expect(p.length).toBeLessThanOrEqual(7000);
    expect(pages.at(-1)).not.toContain("SERVICE SET MORE:");
    for (let i = 0; i < BIG; i++) expect(pages.reduce((c, p) => c + p.split(text(i).slice(0, 40)).length - 1, 0), `rule ${i}`).toBe(1);
    expect(pages.join("\n")).not.toMatch(/…and \d+ more/);
  });

  it("a later page carries no core and opens no new session", async () => {
    const { operator, key, service } = await bigWorld();
    const first = await start(operator.token, { wiki: key, role: "subagent", service });
    expect(first.text).toContain(STAGE0);
    const second = await start(operator.token, { wiki: key, role: "subagent", service, page: 2 });
    expect(second.text).not.toContain(STAGE0);
    expect(second.text).toContain("part 2 of");
  });

  it("a baseline device is shown no record it cannot read: its service set is empty", async () => {
    const { operator, key, service } = await bigWorld();
    const made = await send("POST", "/admin/devices", { token: OWNER, body: { name: `bot-${++n}`, scopes: ["read", "write"], reach: "baseline" } });
    expect(made.status).toBe(201);
    const r = await start(made.body.token as string, { wiki: key, role: "subagent", service });
    expect(r.isError, r.text).toBe(false);
    expect(r.text).not.toContain("BIG-RULE");
    expect(r.text).toContain("none is tagged for it");
    void operator;
  });
});
