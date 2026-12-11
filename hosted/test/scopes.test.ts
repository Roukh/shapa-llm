import { describe, expect, it } from "vitest";
import { OWNER, freshKey, mintAll, put, rec, row, send, setup, sync, wiki } from "./helpers.js";
import { tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";

const create = (token: string, w: string, body: Record<string, unknown>) => send("POST", rec(w), { token, body });
const skillDoc = (id: string, tags: string[]) => ({
  ...row(id, "demo"), kind: "D",
  data: { title: "demo v1", body: "---\nname: demo\ndescription: demo thing\n---\nbody", alias: null, mime: "text/markdown", source: "" },
  tags: ["skill", "skill:demo", "v:1", "status:active", ...tags],
});
const workflowDoc = (id: string, tags: string[]) => ({
  ...row(id, "Release"), kind: "D",
  data: { title: "Release", body: "- [ ] tag\n- [ ] push", alias: null, mime: "text/markdown", source: "" },
  tags: ["workflow", "workflow:release", "v:1", "status:active", ...tags],
});

let n = 0;

/** Three agent devices: an OAuth grant limited to baseline reach, a baseline token, and a full OAuth grant. */
async function agents(): Promise<{ name: string; token: string }[]> {
  const oauth = await oauthLogin({ scopes: ["read", "write", "delete"], name: `chat-${freshKey()}`, reach: "baseline" });
  const minted = await send("POST", "/admin/devices", { token: OWNER, body: { name: `agent-${freshKey()}`, scopes: ["read", "write", "delete"], reach: "baseline" } });
  expect(minted.status).toBe(201);
  const full = await oauthLogin({ scopes: ["read", "write", "delete"], name: `chat-full-${freshKey()}` });
  return [{ name: "baseline oauth", token: oauth.access }, { name: "baseline token", token: minted.body.token }, { name: "full oauth", token: full.access }];
}

describe("scopes: tag validation", () => {
  it("accepts several actions, services and folders on a rule and a memory, beside a stage", async () => {
    const { token, w } = await setup();
    for (const name of ["build", "review", "test", "deploy", "commit", "research", "write", "plan"]) {
      const r = await create(token, w, { type: "rule", summary: `Use plain words ${name}`, tags: [`action:${name}`, "service:api", "folder:hosted/src", "project:shapa", "stage:2"] });
      expect(r.status, name).toBe(201);
      expect(r.body.tags).toEqual(expect.arrayContaining([`action:${name}`, "service:api", "folder:hosted/src", "project:shapa", "stage:2"]));
    }
    const wide = await create(token, w, { type: "memory", summary: "Wide memory", tags: ["action:build", "action:test", "service:api", "service:web", "folder:a", "folder:b"] });
    expect(wide.status).toBe(201);
    expect((await create(token, w, { type: "rule", summary: "Too wide", tags: Array.from({ length: 9 }, (_, i) => `folder:d${i}`) })).status).toBe(400);
  });

  it("refuses an action outside the list, a bad service, a lookalike and the old segment vocabulary as engine tag only by its shape", async () => {
    const { token, w } = await setup();
    const bad: string[][] = [["action:cooking"], ["action:"], ["action:Build"], ["action:writing"], ["service:"], ["service:API"], ["service:a b"], ["service:a/b"], ["service:-x"],
      ["Action:build"], ["action​:build"], ["ａction:build"], ["Service:api"], ["Folder:src"], ["folder​:src"], ["Workflow"], ["workflow:release"]];
    for (const tags of bad) {
      const r = await create(token, w, { type: "rule", summary: `bad ${JSON.stringify(tags).length}`, tags });
      expect(r.status, JSON.stringify(tags)).toBe(400);
    }
    expect((await create(token, w, { type: "rule", summary: "topic", tags: ["segment:writing"] })).status).toBe(201);
  });

  it("refuses an absolute, traversing or malformed folder", async () => {
    const { token, w } = await setup();
    for (const f of ["", "/etc", "../x", "a/../b", "./a", "a//b", "a/", "a\\b", "a b", "C:/x", "~/x", "a/./b", "..", ".", "é", "a".repeat(80), "a%2e%2e/b"]) {
      const r = await create(token, w, { type: "rule", summary: "folder test", tags: [`folder:${f}`] });
      expect(r.status, JSON.stringify(f)).toBe(400);
    }
    for (const f of ["src", "src/app", "Docs/API-v2", "a.b/c_d"]) expect((await create(token, w, { type: "rule", summary: `folder ok ${f}`, tags: [`folder:${f}`] })).status, f).toBe(201);
  });

  it("takes a scope on the four content kinds only", async () => {
    const { token, w } = await setup();
    for (const type of ["issue", "human_task", "feature", "document", "decision"]) {
      const r = await create(token, w, { type, summary: "x", title: "x", tags: ["action:build"] });
      // a decision is a memory: it takes the tag; a task names the action it is (a job too), and takes nothing else
      expect(r.status, type).toBe(type === "decision" || type === "human_task" ? 201 : 400);
      if (type === "human_task") expect((await create(token, w, { type, title: "y", tags: ["folder:src"] })).status).toBe(400);
    }
    expect((await create(token, w, { type: "note", path: "arch/x.md", body: "text", tags: ["folder:src"] })).status).toBe(400);
  });

  it("validates a scope through PATCH, MCP save and update, and a sync put", async () => {
    const { token, w } = await setup();
    const r = await create(token, w, { type: "rule", summary: "to retag", tags: [] });
    expect((await send("PATCH", rec(w, `/${r.body.id}`), { token, body: { tags: ["action:build", "action:test"] } })).status).toBe(200);
    expect((await send("PATCH", rec(w, `/${r.body.id}`), { token, body: { tags: ["action:nope"] } })).status).toBe(400);
    expect((await tool(token, "save", { wiki: w, type: "rule", summary: "mcp bad action", tags: ["action:nope"] })).isError).toBe(true);
    expect((await tool(token, "save", { wiki: w, type: "rule", summary: "mcp good action", tags: ["action:deploy", "service:api"] })).isError).toBe(false);
    expect((await tool(token, "update", { wiki: w, id: r.body.id, tags: ["folder:../x"] })).isError).toBe(true);
    const out = await sync(token, w, { ops: [put(row("R9001", "bad", { tags: ["action:cooking"] })), put(row("I9001", "bad", { tags: ["action:build"] })), put(row("R9002", "fine", { tags: ["action:build", "service:api", "folder:src"] }))] });
    expect(out.body.results.map((x: { status: string }) => x.status)).toEqual(["rejected", "rejected", "accepted"]);
  });

  it("takes scopes and a stage on a skill version and a workflow document by the operator's sync, and no scope on a plain document", async () => {
    const { token, w } = await setup();
    const out = await sync(token, w, { ops: [put(skillDoc("D1", ["action:deploy", "stage:2"])), put(workflowDoc("D2", ["action:build", "service:api", "stage:3", "folder:hosted"])),
      put({ ...row("D3", "plain"), kind: "D", data: { title: "plain", body: "x", alias: null, mime: "text/markdown", source: "" }, tags: ["action:build"] })] });
    expect(out.body.results.map((x: { status: string }) => x.status)).toEqual(["accepted", "accepted", "rejected"]);
  });
});

describe("scopes: what an agent device may set", () => {
  it("sets scopes on a rule it writes, and edits them", async () => {
    const { w } = await setup();
    await wiki((await mintAll("seed")).token, w);
    for (const c of await agents()) {
      const r = await create(c.token, w, { type: "rule", summary: `Agent rule ${c.name} number ${++n}`, tags: ["action:review", "service:api", "folder:src"] });
      expect(r.status, `${c.name}: ${r.text}`).toBe(201);
      // a baseline device cannot read back what is not stage 0; a full agent edits its own rule
      if (c.name.startsWith("full")) expect((await send("PATCH", rec(w, `/${r.body.id}`), { token: c.token, body: { tags: ["action:test", "folder:src"] } })).status, `${c.name} patch`).toBe(200);
    }
  });

  it("never writes a workflow, its tags, or a scope on a skill version or workflow document", async () => {
    const { token, w } = await setup();
    for (const c of await agents()) {
      for (const tags of [["workflow"], ["workflow:release"], ["workflow", "workflow:x", "action:build"], ["skill", "skill:x", "action:build"]]) {
        for (const type of ["document", "rule", "idea"]) {
          const r = await create(c.token, w, { type, summary: `s ${c.name}`, title: `t ${c.name}`, tags });
          expect(r.status, `${c.name} ${type} ${tags.join(",")}`).toBeGreaterThanOrEqual(400);
        }
      }
    }
    // the operator's sync is the only way a workflow reaches the store; an agent cannot edit or delete it
    await sync(token, w, { ops: [put(workflowDoc("D9", ["action:build"]))] });
    for (const c of await agents()) {
      expect((await send("PATCH", rec(w, "/D9"), { token: c.token, body: { tags: ["action:test"] } })).status, `${c.name} patch`).toBeGreaterThanOrEqual(400);
      expect((await send("PATCH", rec(w, "/D9"), { token: c.token, body: { body: "- [ ] owned" } })).status, `${c.name} body`).toBeGreaterThanOrEqual(400);
    }
  });

  it("cannot retag a rule onto a workflow:NAME, and a ninth scope of one family is refused", async () => {
    const { token, w } = await setup();
    const mine = await create(token, w, { type: "rule", summary: `operator rule number ${++n}`, tags: ["action:build"] });
    for (const c of (await agents()).filter((a) => a.name.startsWith("full"))) {
      expect((await send("PATCH", rec(w, `/${mine.body.id}`), { token: c.token, body: { tags: ["action:build", "workflow:release"] } })).status, `${c.name} workflow tag`).toBeGreaterThanOrEqual(400);
      expect((await send("PATCH", rec(w, `/${mine.body.id}`), { token: c.token, body: { tags: Array.from({ length: 9 }, (_, i) => `folder:d${i}`) } })).status, `${c.name} nine`).toBe(400);
    }
  });
});
