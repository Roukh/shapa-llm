import { describe, expect, it } from "vitest";
import { MEMPM_MAX, RELOAD_BUDGET, RELOAD_HEAD, RELOAD_LINE, RELOAD_SKILLS, SCOPE_NOTE, SKILL_GATE } from "../src/instructions.js";
import { OWNER, TS, freshKey, put, rec, row, send, setup, sync, uidOf, wiki } from "./helpers.js";
import { mempmIn, sessionText, tool } from "./mcp-helpers.js";

// Operator T155: the standing rules come back at every new task and after any compaction. A bot cannot be seen compacting,
// so `session_start` with `reload: true` is the cheap way back, and each call is logged with the revision of every rule it
// loaded (the owner's audit log, `shapa remote events`). The local engine's twin is tests/test_reload.py.
// The global wiki is shared by the tests of a file, so every test seeds rules of its own (a prefix and ids no other test uses).

const create = (token: string, w: string, body: unknown) => send("POST", rec(w), { token, body });
const ruleRow = (id: string, summary: string, tags: string[] = []) =>
  put(row(id, summary, { tags, data: { summary, body: "", alias: null, source: "", session: "" } }));
const events = async (device?: string) =>
  (await send("GET", `/admin/events?limit=500${device ? `&device=${device}` : ""}`, { token: OWNER })).body.events as { event: string; device: string; detail: string }[];
const reload = (token: string, o: Record<string, unknown> = {}) => sessionText(token, { reload: true, ...o } as never);

let seeds = 0;
/** One test's rules: stage 0, a principle, the repo's project rule, a staged one and a plain global one (the last two are never in a reload). */
async function seed(token: string, w: string) {
  await wiki(token, "global", "global");
  const n = ++seeds;
  const p = `RL${n}`;
  const id = (k: number) => `R${9000 + n * 10 + k}`;
  const text = { zero: `${p} stage zero: every file starts with the ref line`, principle: `${p} principle: biggest fire first`,
    project: `${p} project rule of ${w}`, staged: `${p} staged two`, plain: `${p} plain global rule`, repo: `${p} repo rule` };
  const ops = [
    ruleRow(id(1), text.zero, ["stage:0"]),
    ruleRow(id(2), text.principle, ["principle"]),
    ruleRow(id(3), text.project, [`project:${w}`]),
    ruleRow(id(4), text.staged, ["stage:2"]),
    ruleRow(id(5), text.plain),
  ];
  expect((await sync(token, "global", { ops })).status).toBe(200);
  await create(token, w, { type: "rule", summary: text.repo });
  await create(token, "global", { type: "memory", summary: `${p} a stage-0 memory`, tags: ["stage:0"] });
  return { p, id, text };
}

const mine = (text: string, p: string) => mempmIn(text).P.map((e) => e[2]).filter((t) => t.startsWith(p));

describe("session_start with reload", () => {
  it("returns the lean standing set and nothing else", async () => {
    const { token, w } = await setup();
    const s = await seed(token, w);
    const text = await reload(token, { wiki: w });
    expect(text).toContain(RELOAD_HEAD.replace("{trigger}", "task"));
    expect(mine(text, s.p)).toEqual([s.text.zero]);                  // stage 0 alone: the rest loads by scope
    expect(text).not.toContain(s.text.principle);
    expect(text).not.toContain(s.text.repo);
    expect(text).not.toContain(s.text.project);
    expect(text).not.toContain(s.text.staged);
    expect(text).not.toContain(s.text.plain);
    expect(text).not.toContain(`${s.p} a stage-0 memory`);
    expect(text).not.toContain("Fetch on demand");
    expect(mempmIn(text).M).toEqual([]);
    expect(text).toContain(SCOPE_NOTE);
    expect(text).toContain(SKILL_GATE);
    expect(text).toContain("WRITE BACK: call `save`");
    expect(text.length).toBeLessThanOrEqual(RELOAD_BUDGET);
  });

  it("carries the stage-0 rules alone, like the ordinary start, and both say how the rest loads", async () => {
    const { token, w } = await setup();
    const s = await seed(token, w);
    const full = await sessionText(token, { wiki: w });
    const lean = await reload(token, { wiki: w });
    expect(full).toContain(RELOAD_LINE);
    expect(lean).not.toContain(RELOAD_LINE);
    // the start and the reload both carry stage 0 alone (M68, J275, F45): the principles, the repo's rules and the project's own load by scope
    expect(mine(full, s.p)).toEqual([s.text.zero]);
    expect(full).not.toContain(s.text.plain);
    expect(mine(lean, s.p)).toEqual([s.text.zero]);
    expect(full).toContain(SCOPE_NOTE);
    expect(lean).toContain(SCOPE_NOTE);
  });

  it("names the skills the task text matches, and none when no word matches", async () => {
    const { token, w } = await setup();
    await seed(token, w);
    const skill = (id: string, name: string, description: string) => put({
      id, uid: uidOf(id, TS), kind: "D", created: TS, updated: TS, deleted: false,
      data: { title: `${name} v1`, body: `---\nname: ${name}\ndescription: ${description}\n---\nbody`, alias: null, mime: "text/markdown", source: "" },
      tags: ["skill", `skill:${name}`, "status:active", "v:1"], links: [],
    });
    expect((await sync(token, "global", { ops: [skill("D1", "api-contract", "Design an HTTP API endpoint route and its contract.")] })).status).toBe(200);
    expect(await reload(token, { wiki: w, text: "Add an HTTP API endpoint route for orders" })).toContain(RELOAD_SKILLS.replace("{names}", "api-contract"));
    expect(await reload(token, { wiki: w, text: "zzz qqq nothing matches this" })).not.toContain("SKILLS FOR THIS TASK");
    expect(await reload(token, { wiki: w })).not.toContain("SKILLS FOR THIS TASK");
  });

  it("logs each reload for the owner with the device, the trigger and every rule with its revision", async () => {
    const { token, id, w } = await setup();
    const s = await seed(token, w);
    await sessionText(token, { wiki: w });                           // an ordinary start is not a reload: no line
    expect((await events(id)).filter((e) => e.event === "reload")).toEqual([]);
    await reload(token, { wiki: w, trigger: "compact" });
    await reload(token, { wiki: w });
    const lines = (await events(id)).filter((e) => e.event === "reload");
    expect(lines).toHaveLength(2);
    const [second, first] = lines;                                   // newest first
    expect(first!.detail).toMatch(/ compact wiki \S+ \d+ rules: /);
    expect(second!.detail).toMatch(/ task wiki \S+ \d+ rules: /);
    expect(first!.detail).toMatch(new RegExp(`global/${s.id(1)}@\\d+`));
    for (const k of [2, 3, 4, 5]) expect(first!.detail).not.toContain(s.id(k));   // only stage 0 is loaded
    expect(first!.detail).not.toContain(`${w}/R1@`);
  });

  it("a rule edited between two reloads shows a different revision in the log", async () => {
    const { token, id, w } = await setup();
    const s = await seed(token, w);
    await reload(token, { wiki: w });
    const edited = `${s.text.zero}, always`;
    const next = row(s.id(1), edited, { tags: ["stage:0"], data: { summary: edited, body: "", alias: null, source: "", session: "" } });
    const cur = await send("GET", rec("global", `/${s.id(1)}`), { token });
    const r = await sync(token, "global", { ops: [put(next, cur.body.rev)] });
    expect(r.status).toBe(200);
    const text = await reload(token, { wiki: w });
    expect(mine(text, s.p), JSON.stringify(r.body.results)).toContain(edited);
    const [after, before] = (await events(id)).filter((e) => e.event === "reload").map((e) => new RegExp(`global/${s.id(1)}@(\\d+)`).exec(e.detail)![1]);
    expect(Number(after)).toBeGreaterThan(Number(before));
  });

  it("works for a baseline device, which reloads stage 0 only, and logs it", async () => {
    const { token, w } = await setup();
    const s = await seed(token, w);
    const made = await send("POST", "/admin/devices", { token: OWNER, body: { name: `agent-${freshKey()}`, scopes: ["read", "write"], reach: "baseline" } });
    expect(made.status).toBe(201);
    const text = await reload(made.body.token, { wiki: w });
    expect(mine(text, s.p)).toEqual([s.text.zero]);
    expect((await events(made.body.id)).filter((e) => e.event === "reload")).toHaveLength(1);
  });

  it("pages its stage-0 rules past the lean budget whole: a MORE line names the next call, nothing is cut", async () => {
    const { token, w } = await setup();
    await seed(token, w);
    // stage-0 rules fill the 6,000-character baseline, more than the 5,000-character reload leaves room for
    const ops = Array.from({ length: 40 }, (_, i) => ruleRow(`R${7000 + i}`, `Zero rule ${String(i).padStart(3, "0")}: ` + "name tests by behavior ".repeat(5), ["stage:0"]));
    for (let i = 0; i < ops.length; i += 20) expect((await sync(token, "global", { ops: ops.slice(i, i + 20) })).status).toBe(200);
    const text = await reload(token, { wiki: w, budget: 40_000 });
    expect(text.length).toBeLessThanOrEqual(RELOAD_BUDGET);
    expect(text).not.toContain("MEMPM CUT");
    expect(text).toMatch(/MEMPM MORE: \d+ more rules? \(P\) of the stage-0 rules; load the next: session_start \{reload: true, trigger: "task", wiki: "[^"]+", budget: 40000, after: "R\d+"\}/);
    const n = mempmIn(text).P.length;
    expect(n).toBeGreaterThan(0);
    expect(n).toBeLessThanOrEqual(MEMPM_MAX.P);
  });

  it("logs at most thirty reloads of one device a minute, and still answers every call", async () => {
    const { token, id, w } = await setup();
    await seed(token, w);
    for (let i = 0; i < 34; i++) expect(await reload(token, { wiki: w })).toContain("RELOAD (task)");
    expect((await events(id)).filter((e) => e.event === "reload")).toHaveLength(30);
  });

  it("refuses a bad trigger and a wiki the device may not use, and logs nothing for them", async () => {
    const { token, id, w } = await setup();
    await seed(token, w);
    const bad = await tool(token, "session_start", { reload: true, trigger: "whenever" }).catch((e) => ({ isError: true, text: String(e) }));
    expect(bad.isError || /trigger|invalid/i.test(bad.text)).toBe(true);
    const nowiki = await tool(token, "session_start", { reload: true, wiki: "no-such-wiki" });
    expect(nowiki.isError).toBe(true);
    expect((await events(id)).filter((e) => e.event === "reload")).toEqual([]);
  });
});
