// Workflows segmented by role and scope, updated from feedback (J316): the Worker's twin of tests/test_workflow_segments.py.
import { describe, expect, it } from "vitest";
import { OWNER, freshKey, get, put, rec, row, send, setup, sync } from "./helpers.js";
import { tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";
import { workflowApplies } from "../src/workflows.js";
import cases from "./workflow-segment-cases.json";

const BODY = "- [ ] run the tests\n- [ ] tag the release\n- [ ] push";
const wf = (id: string, name: string, version: number, status: string, tags: string[] = [], body = BODY) => ({
  ...row(id, name), kind: "D",
  data: { title: name, body, alias: `workflow:${name}.v${version}`, mime: "text/markdown", source: "" },
  tags: ["workflow", `workflow:${name}`, `v:${version}`, `status:${status}`, ...tags],
});
let seq = 0;
const nextId = (): string => `D${800000 + ++seq}`;
const nm = (): string => `wf-${freshKey().toLowerCase().replace(/[^a-z0-9]/g, "")}`;
const base = (w: string) => `/v1/wikis/${w}/workflows`;
const create = (token: string, w: string, body: Record<string, unknown>) => send("POST", rec(w), { token, body });

describe("workflow segments: who a workflow is for", () => {
  for (const c of cases.cases as { name: string; tags: string[]; role?: string; agent?: string; actions?: string[]; services?: string[]; folders?: string[]; applies: boolean }[]) {
    it(c.name, () => {
      expect(workflowApplies(c.tags, { role: c.role, agent: c.agent, actions: c.actions ?? [], services: c.services ?? [], folders: c.folders ?? [] })).toBe(c.applies);
    });
  }
});

describe("workflow segments: tags", () => {
  it("accepts role and agent tags on a workflow document and returns them", async () => {
    const { token, w } = await setup();
    const name = nm();
    const out = await sync(token, w, { ops: [put(wf(nextId(), name, 1, "active", ["role:subagent", "agent:builder", "service:hosted", "folder:hosted/src"]))] });
    expect(out.body.results[0].status).toBe("accepted");
    const list = (await get(base(w), token)).body.workflows;
    expect(list).toEqual([{ name, active: 1, pending: [], versions: 1, steps: 3, scopes: { action: [], service: ["hosted"], folder: ["hosted/src"], type: [] }, roles: ["subagent"], agents: ["builder"] }]);
    expect((await get(`${base(w)}/${name}`, token)).body).toMatchObject({ roles: ["subagent"], agents: ["builder"] });
  });

  it("refuses an unknown role, a bad agent name, a look-alike, and the tags on anything but a workflow", async () => {
    const { token, w } = await setup();
    const bad: string[][] = [["role:"], ["role:boss"], ["role:Orchestrator"], ["agent:"], ["agent:Builder"], ["agent:a b"], ["Role:subagent"], ["role​:subagent"], ["ａgent:builder"], ["agent:" + "a".repeat(65)]];
    for (const tags of bad) {
      const r = await sync(token, w, { ops: [put(wf(nextId(), nm(), 1, "active", tags))] });
      expect(r.body.results[0].status, JSON.stringify(tags)).not.toBe("accepted");
    }
    for (const tags of [["role:subagent"], ["agent:builder"]]) {
      expect((await create(token, w, { type: "rule", summary: `bad ${tags[0]}`, tags })).status, `rule ${tags[0]}`).toBe(400);
      expect((await create(token, w, { type: "memory", summary: `bad ${tags[0]}`, tags })).status, `memory ${tags[0]}`).toBe(400);
      expect((await create(token, w, { type: "document", title: "Notes", body: "x", tags })).status, `document ${tags[0]}`).toBe(400);
    }
  });

  it("takes workflow:NAME on a rule, a memory and an issue (the workflow it is feedback for), not on a document", async () => {
    const { token, w } = await setup();
    for (const type of ["rule", "memory", "issue"]) {
      const r = await create(token, w, { type, summary: `Names a workflow ${type}`, tags: ["workflow:release"] });
      expect(r.status, type).toBe(201);
      expect(r.body.tags).toContain("workflow:release");
    }
    expect((await create(token, w, { type: "document", title: "Notes", body: "x", tags: ["workflow:release"] })).status).toBe(400);
    expect((await create(token, w, { type: "rule", summary: "two names", tags: ["workflow:release", "workflow:other"] })).status).toBe(400);
    expect((await create(token, w, { type: "rule", summary: "bad name", tags: ["workflow:Bad Name"] })).status).toBe(400);
  });

  it("never lets an agent device write them", async () => {
    const { token, w } = await setup();
    const agent = await oauthLogin({ scopes: ["read", "write"], name: `chat-${freshKey()}`, reach: "baseline" });
    for (const tags of [["workflow:release"], ["role:subagent"]]) {
      const r = await create(agent.access, w, { type: "rule", summary: `agent ${tags[0]}`, tags });
      expect([400, 403], tags[0]).toContain(r.status);
    }
    expect(token).toBeTruthy();
  });
});

describe("workflow segments: list filters", () => {
  it("filters by role, agent and segment over REST and MCP, like `shapa workflow list`", async () => {
    const { token, w } = await setup();
    const names = { build: nm(), plan: nm(), any: nm(), hosted: nm() };
    await sync(token, w, {
      ops: [
        put(wf(nextId(), names.build, 1, "active", ["role:subagent", "agent:builder"])),
        put(wf(nextId(), names.plan, 1, "active", ["role:orchestrator"])),
        put(wf(nextId(), names.any, 1, "active")),
        put(wf(nextId(), names.hosted, 1, "active", ["service:hosted", "folder:hosted/src"])),
      ],
    });
    const listed = async (q: string) => ((await get(`${base(w)}${q}`, token)).body.workflows as { name: string }[]).map((x) => x.name).sort();
    const all = [names.build, names.plan, names.any, names.hosted].sort();
    expect(await listed("")).toEqual(all);
    expect(await listed("?role=orchestrator")).toEqual([names.plan, names.any, names.hosted].sort());
    expect(await listed("?role=subagent&agent=builder")).toEqual([names.build, names.any, names.hosted].sort());
    expect(await listed("?role=subagent&agent=tester")).toEqual([names.any, names.hosted].sort());
    expect(await listed("?segment=repo")).toEqual([names.build, names.plan, names.any].sort());
    expect(await listed("?segment=service:hosted")).toEqual([names.hosted]);
    expect(await listed("?segment=folder:hosted/src")).toEqual([names.hosted]);
    expect((await get(`${base(w)}?role=boss`, token)).status).toBe(400);
    const viaMcp = JSON.parse((await tool(token, "workflows", { wiki: w, role: "orchestrator", segment: "repo" })).text) as { name: string }[];
    expect(viaMcp.map((x) => x.name).sort()).toEqual([names.plan, names.any].sort());
  });
});

describe("workflow segments: the scoped load", () => {
  const url = (w: string, q: string) => `/v1/wikis/${w}/scope?${q}`;

  it("loads a workflow bound to a role or an agent only for it", async () => {
    const { token, w } = await setup();
    const [plan, build, shared, mine] = [nm(), nm(), nm(), nm()];
    await sync(token, w, {
      ops: [
        put(wf(nextId(), plan, 1, "active", ["role:orchestrator", "action:plan"])),
        put(wf(nextId(), build, 1, "active", ["role:subagent", "action:plan"])),
        put(wf(nextId(), shared, 1, "active", ["action:plan"])),
        put(wf(nextId(), mine, 1, "active", ["agent:builder", "action:plan"])),
      ],
    });
    const text = async (q: string) => (await get(url(w, `action=plan${q}`), token)).body.text as string;
    const has = (t: string, n: string) => t.includes(`workflow ${n} v1`);
    let t = await text("&role=orchestrator");
    expect([plan, build, shared, mine].map((n) => has(t, n))).toEqual([true, false, true, false]);
    t = await text("&role=subagent");
    expect([plan, build, shared, mine].map((n) => has(t, n))).toEqual([false, true, true, false]);
    t = await text("&role=subagent&agent=builder");
    expect([plan, build, shared, mine].map((n) => has(t, n))).toEqual([false, true, true, true]);
    t = await text("");
    expect([plan, build, shared, mine].map((n) => has(t, n))).toEqual([false, false, true, false]);
    t = await text("&agent=Builder%21");                                   // an agent name that is no slug is dropped
    expect(has(t, mine)).toBe(false);
    const viaMcp = (await tool(token, "scope_load", { wiki: w, action: ["plan"], role: "orchestrator" })).text;
    expect(JSON.parse(viaMcp).text).toContain(`workflow ${plan} v1`);
    expect((await get(url(w, "action=plan&role=boss"), token)).status).toBe(400);
  });

  it("never delivers another service's workflow", async () => {
    const { token, w } = await setup();
    const [pay, api, anywhere] = [nm(), nm(), nm()];
    await sync(token, w, {
      ops: [
        put(wf(nextId(), pay, 1, "active", ["action:build", "service:payments"])),
        put(wf(nextId(), api, 1, "active", ["action:build", "service:api"])),
        put(wf(nextId(), anywhere, 1, "active", ["action:build"])),
      ],
    });
    const text = async (q: string) => (await get(url(w, q), token)).body.text as string;
    const has = (t: string, n: string) => t.includes(`workflow ${n} v1`);
    let t = await text("action=build&service=api");
    expect([pay, api, anywhere].map((n) => has(t, n))).toEqual([false, true, true]);
    t = await text("action=build&service=payments");
    expect([pay, api, anywhere].map((n) => has(t, n))).toEqual([true, false, true]);
    t = await text("action=build");                                          // a service's workflow waits for its service
    expect([pay, api, anywhere].map((n) => has(t, n))).toEqual([false, false, true]);
  });

  it("repeats the role and agent in the call that loads the next page", async () => {
    const { token, w } = await setup();
    const big = "- [ ] step\n" + "x".repeat(5000);
    await sync(token, w, { ops: [put(wf(nextId(), nm(), 1, "active", ["role:subagent", "action:plan"], big)), put(wf(nextId(), nm(), 1, "active", ["role:subagent", "action:plan"], big))] });
    const out = (await get(url(w, "action=plan&role=subagent&agent=builder"), token)).body;
    expect(out.pages).toBeGreaterThan(1);
    expect(out.text).toContain("shapa scope load --action plan --role subagent --agent builder --page 2");
  });
});

describe("workflow segments: feedback files a pending version", () => {
  const issue = (token: string, w: string, summary: string, body: string, tags: string[]) => create(token, w, { type: "issue", summary, body, tags });

  it("files the workflow's latest version plus the quoted lesson as the next pending version, keeping its segment", async () => {
    const { token, w } = await setup();
    const name = nm();
    await sync(token, w, { ops: [put(wf(nextId(), name, 1, "active", ["role:subagent", "service:api"]))] });
    const r = await issue(token, w, "You skipped the tag", "Operator: tag the release before pushing.", ["correction", `workflow:${name}`]);
    expect(r.status).toBe(201);
    const v2 = await get(`${base(w)}/${name}?version=2`, token);
    expect(v2.status).toBe(200);
    expect(v2.body).toMatchObject({ status: "pending", roles: ["subagent"], scopes: { service: ["api"] } });
    expect(v2.body.body).toContain(BODY);
    expect(v2.body.body).toContain(`## Lesson [${r.body.id}]`);
    expect(v2.body.body).toContain("> You skipped the tag");
    expect(v2.body.body).toContain("> Operator: tag the release before pushing.");
    expect((await get(`${base(w)}/${name}`, token)).body.version).toBe(1);   // the active one never moved
  });

  it("covers a rule and a memory, files nothing twice, and ignores an unknown workflow", async () => {
    const { token, w } = await setup();
    const name = nm();
    await sync(token, w, { ops: [put(wf(nextId(), name, 1, "active"))] });
    const r = await create(token, w, { type: "rule", summary: "Announce after the push", tags: [`workflow:${name}`] });
    await create(token, w, { type: "memory", summary: "Operator likes short checklists", tags: [`workflow:${name}`] });
    await create(token, w, { type: "memory", summary: "Nothing here", tags: ["workflow:no-such-thing"] });
    await send("PATCH", rec(w, `/${r.body.id}`), { token, body: { tags: [`workflow:${name}`, "again"] } });
    const list = (await get(base(w), token)).body.workflows[0];
    expect(list).toMatchObject({ name, active: 1, pending: [2, 3], versions: 3 });
    expect((await get(base(w) + "/no-such-thing", token)).status).toBe(404);
  });

  it("stops filing when the review queue is full and cuts a huge lesson", async () => {
    const { token, w } = await setup();
    const name = nm();
    await sync(token, w, { ops: [put(wf(nextId(), name, 1, "active"))] });
    for (let i = 0; i < 7; i++) await create(token, w, { type: "memory", summary: `Lesson number ${i} for it`, tags: [`workflow:${name}`] });
    expect((await get(base(w), token)).body.workflows[0].pending).toHaveLength(5);
    const huge = nm();
    await sync(token, w, { ops: [put(wf(nextId(), huge, 1, "active"))] });
    await issue(token, w, "huge", "x".repeat(50_000), [`workflow:${huge}`]);
    const v2 = (await get(`${base(w)}/${huge}?version=2`, token)).body.body as string;
    expect(v2.length).toBeLessThan(BODY.length + 2200);
  });

  it("is never filed from an agent device's write, and the owner key is the only way to activate (none here)", async () => {
    const { token, w } = await setup();
    const name = nm();
    await sync(token, w, { ops: [put(wf(nextId(), name, 1, "active"))] });
    const agent = await oauthLogin({ scopes: ["read", "write"], name: `chat-${freshKey()}`, reach: "baseline" });
    await create(agent.access, w, { type: "memory", summary: "An agent lesson for it", tags: [`workflow:${name}`] });
    expect((await get(base(w), token)).body.workflows[0].pending).toEqual([]);
    expect(OWNER).toBeTruthy();
  });
});

describe("workflow segments: a workflow written for a role or an agent alone", () => {
  it("is brought by that role or agent, and a service-bound one waits for its service", async () => {
    const { token, w } = await setup();
    const [sub, mine, withService] = [nm(), nm(), nm()];
    await sync(token, w, {
      ops: [
        put(wf(nextId(), sub, 1, "active", ["role:subagent"])),
        put(wf(nextId(), mine, 1, "active", ["agent:builder"])),
        put(wf(nextId(), withService, 1, "active", ["role:subagent", "service:hosted"])),
      ],
    });
    const load = async (q: string) => get(`/v1/wikis/${w}/scope?${q}`, token);
    const has = (t: string, n: string) => t.includes(`workflow ${n} v1`);
    let r = await load("role=subagent");
    expect(r.status).toBe(200);
    expect([sub, mine, withService].map((n) => has(r.body.text, n))).toEqual([true, false, false]);
    expect(r.body.text).toContain("SCOPE role:subagent:");
    expect(has((await load("role=orchestrator")).body.text ?? "", sub)).toBe(false);
    r = await load("role=subagent&agent=builder");
    expect([sub, mine, withService].map((n) => has(r.body.text, n))).toEqual([true, true, false]);
    r = await load("role=subagent&service=hosted");
    expect([sub, mine, withService].map((n) => has(r.body.text, n))).toEqual([true, false, true]);
    r = await load("agent=builder");
    expect([sub, mine, withService].map((n) => has(r.body.text ?? "", n))).toEqual([false, true, false]);   // an agent alone does not satisfy a role-bound workflow
    const unscoped = (await get(`/v1/wikis/${w}/scope?unscoped=true`, token)).body.text ?? "";
    expect([sub, mine].map((n) => has(unscoped, n))).toEqual([false, false]);
    expect((await get(`/v1/wikis/${w}/scope`, token)).status).toBe(400);
  });
});
