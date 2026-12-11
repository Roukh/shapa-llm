import { describe, expect, it } from "vitest";
import { OWNER, freshKey, get, mint, mintAll, put, rec, row, send, setup, sync, wiki } from "./helpers.js";
import { tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";

const BODY = "- [ ] run the tests\n- [ ] tag the release\n- [ ] push";
const wf = (id: string, name: string, version: number, status: string, body = BODY, tags: string[] = []) => ({
  ...row(id, name), kind: "D",
  data: { title: name, body, alias: `workflow:${name}.v${version}`, mime: "text/markdown", source: "" },
  tags: ["workflow", `workflow:${name}`, `v:${version}`, `status:${status}`, ...tags],
});
const base = (w: string, name = "") => `/v1/wikis/${w}/workflows${name ? `/${name}` : ""}`;
let seq = 0;
const nextId = (): string => `D${700000 + ++seq}`;
const nm = (): string => `wf-${freshKey().toLowerCase().replace(/[^a-z0-9]/g, "")}`;

async function agents(): Promise<{ name: string; token: string }[]> {
  const grant = await oauthLogin({ scopes: ["read", "write", "delete"], name: `chat-${freshKey()}`, reach: "baseline" });
  const minted = await send("POST", "/admin/devices", { token: OWNER, body: { name: `agent-${freshKey()}`, scopes: ["read", "write", "delete"], reach: "baseline" } });
  const full = await oauthLogin({ scopes: ["read", "write", "delete"], name: `chat-full-${freshKey()}` });
  return [{ name: "baseline oauth", token: grant.access }, { name: "baseline token", token: minted.body.token }, { name: "full oauth", token: full.access }];
}

describe("workflows: read and list", () => {
  it("lists and reads the active version, and a pending one by number, over REST and MCP", async () => {
    const { token, w } = await setup();
    const name = nm();
    const out = await sync(token, w, { ops: [put(wf(nextId(), name, 1, "previous")), put(wf(nextId(), name, 2, "active", `${BODY}\n- [ ] announce`)), put(wf(nextId(), name, 3, "pending", `${BODY}\n- [ ] draft`))] });
    expect(out.body.results.map((r: { status: string }) => r.status)).toEqual(["accepted", "accepted", "accepted"]);
    const list = await get(base(w), token);
    expect(list.body.workflows).toEqual([{ name, active: 2, pending: [3], versions: 3, steps: 4, scopes: { action: [], service: [], folder: [], type: [] }, roles: [], agents: [] }]);
    expect((await get(base(w, name), token)).body).toMatchObject({ name, version: 2, status: "active", body: `${BODY}\n- [ ] announce` });
    expect((await get(`${base(w, name)}?version=3`, token)).body.status).toBe("pending");
    expect((await get(`${base(w, name)}?version=1`, token)).body.body).toBe(BODY);
    expect((await get(base(w, "nope-nothing"), token)).status).toBe(404);
    expect((await get(base(w, "Bad_Name"), token)).status).toBe(400);
    const viaMcp = JSON.parse((await tool(token, "workflows", { wiki: w })).text);
    expect(viaMcp[0]).toMatchObject({ name, active: 2 });
    expect(JSON.parse((await tool(token, "workflow", { wiki: w, name })).text).version).toBe(2);
    expect((await tool(token, "workflow", { wiki: w, name: "nope-nothing" })).isError).toBe(true);
  });

  it("shows a baseline device the active version only, and a stage-0 one at stage 0", async () => {
    const { token, w } = await setup();
    const name = nm();
    await sync(token, w, { ops: [put(wf(nextId(), name, 1, "active")), put(wf(nextId(), name, 2, "pending", `${BODY}\n- [ ] draft`))] });
    for (const c of (await agents()).filter((a) => a.name.startsWith("baseline"))) {
      const list = (await get(base(w), c.token)).body.workflows;
      expect(list, c.name).toEqual([expect.objectContaining({ name, active: 1, pending: [], versions: 1 })]);
      expect((await get(`${base(w, name)}?version=2`, c.token)).status, `${c.name} pending`).toBe(404);
      expect((await get(base(w, name), c.token)).body.version, c.name).toBe(1);
    }
    const full = (await agents()).find((a) => a.name.startsWith("full"))!;
    expect((await get(base(w), full.token)).body.workflows[0].pending, "a full agent sees the pending version").toEqual([2]);
  });
});

describe("workflows: create", () => {
  it("creates a NEW workflow as a pending version 1 from a full device token, and says conflict on the same name", async () => {
    const { token, w } = await setup();
    const name = nm();
    const r = await send("POST", base(w), { token, body: { name, body: BODY } });
    expect(r.status, r.text).toBe(201);
    expect(r.body).toMatchObject({ name, version: 1, status: "pending" });
    expect((await get(base(w, name), token)).status, "pending is never served as active").toBe(404);
    expect((await get(`${base(w, name)}?version=1`, token)).body.body).toBe(BODY);
    expect((await send("POST", base(w), { token, body: { name, body: BODY } })).status).toBe(409);
    expect(JSON.parse((await tool(token, "workflow_create", { wiki: w, name: nm(), body: BODY })).text).status).toBe("pending");
    expect((await tool(token, "workflow_create", { wiki: w, name, body: BODY })).isError).toBe(true);
  });

  it("refuses a bad name, a body with no checklist step, an oversized body and personal data", async () => {
    const { token, w } = await setup();
    for (const bad of [{ name: "Bad Name", body: BODY }, { name: "", body: BODY }, { name: nm(), body: "no steps here" }, { name: nm(), body: "- plain bullet" }, { name: nm(), body: `- [ ] x\n${"y".repeat(50_001)}` },
      { name: nm(), body: "- [ ] mail me at someone@example.com" }]) {
      expect((await send("POST", base(w), { token, body: bad })).status, JSON.stringify(bad).slice(0, 60)).toBeGreaterThanOrEqual(400);
    }
  });

  it("is not available to an agent device, over REST or MCP, and writes nothing", async () => {
    const { w } = await setup();
    await wiki((await mintAll("seed")).token, w);
    for (const c of await agents()) {
      const name = nm();
      expect((await send("POST", base(w), { token: c.token, body: { name, body: BODY } })).status, c.name).toBe(403);
      expect((await tool(c.token, "workflow_create", { wiki: w, name, body: BODY })).isError, c.name).toBe(true);
    }
    const reader = await mint("reader", ["read"]);
    expect((await send("POST", base(w), { token: reader.token, body: { name: nm(), body: BODY } })).status).toBe(403);
  });
});

describe("workflows: the engine's record", () => {
  it("is never edited or deleted through the API or MCP, by anyone", async () => {
    const { token, w } = await setup();
    const id = nextId();
    await sync(token, w, { ops: [put(wf(id, nm(), 1, "active"))] });
    expect((await send("PATCH", rec(w, `/${id}`), { token, body: { body: "- [ ] changed" } })).status).toBe(400);
    expect((await send("PATCH", rec(w, `/${id}`), { token, body: { tags: ["action:build"] } })).status).toBe(400);
    for (const c of await agents()) {
      expect((await send("PATCH", rec(w, `/${id}`), { token: c.token, body: { body: "- [ ] changed" } })).status, `${c.name} patch`).toBeGreaterThanOrEqual(400);
      expect((await send("DELETE", `${rec(w, `/${id}`)}?survivor=${id}`, { token: c.token })).status, `${c.name} delete`).toBeGreaterThanOrEqual(400);
    }
    expect((await get(rec(w, `/${id}`), token)).body.data.body).toBe(BODY);
  });

  it("is put into use only by the operator's device token: a write-only sync stores an active version as pending", async () => {
    const { token, w } = await setup();
    const writer = await mint("writer", ["read", "write"]);
    const name = nm();
    const out = await sync(writer.token, w, { ops: [put(wf(nextId(), name, 1, "active"))] });
    expect(out.body.results[0].status).toBe("accepted");
    expect((await get(base(w, name), token)).status, "stored pending, not served").toBe(404);
    expect((await get(`${base(w, name)}?version=1`, token)).body.status).toBe("pending");
    const ok = nm();
    await sync(token, w, { ops: [put(wf(nextId(), ok, 1, "active"))] });
    expect((await get(base(w, ok), token)).body.status).toBe("active");
  });

  it("refuses a sync put whose workflow tags are malformed or beside a plain document", async () => {
    const { token, w } = await setup();
    const bad = [
      { ...wf(nextId(), nm(), 1, "active"), tags: ["workflow", "v:1", "status:active"] },
      { ...wf(nextId(), nm(), 1, "active"), tags: ["workflow", "workflow:ok", "v:x", "status:active"] },
      { ...wf(nextId(), nm(), 1, "active"), tags: ["workflow", "workflow:ok", "v:1", "status:live"] },
      { ...wf(nextId(), nm(), 1, "active"), tags: ["workflow", "workflow:a", "workflow:b", "v:1", "status:active"] },
      { ...wf(nextId(), nm(), 1, "active"), tags: ["workflow:ok", "v:1", "status:active"] },
    ];
    const out = await sync(token, w, { ops: bad.map((b) => put(b)) });
    expect(out.body.results.map((r: { status: string }) => r.status)).toEqual(bad.map(() => "rejected"));
  });
});
