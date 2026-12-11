import { describe, expect, it } from "vitest";
import { SCOPE_PAGE_CHARS, loadRecords, validScopes } from "../src/scopeload.js";
import { OWNER, freshKey, get, put, rec, row, send, setup, sync, wiki } from "./helpers.js";
import { rpc, tool } from "./mcp-helpers.js";
import { oauthLogin } from "./oauth-helpers.js";
import cases from "./scope-cases.json";

const create = (token: string, w: string, body: Record<string, unknown>) => send("POST", rec(w), { token, body });
const doc = (id: string, name: string, kind: "skill" | "workflow", status: string, body: string, tags: string[] = []) => ({
  ...row(id, name), kind: "D",
  data: { title: kind === "workflow" ? name : `${name} v1`, body: kind === "skill" ? `---\nname: ${name}\ndescription: ${name} description\n---\n${body}` : body, alias: null, mime: "text/markdown", source: "" },
  tags: [kind, `${kind}:${name}`, "v:1", `status:${status}`, ...tags],
});
let seq = 0;
const did = (): string => `D${910000 + ++seq}`;
const url = (w: string, q: string) => `/v1/wikis/${w}/scope?${q}`;

// The same cases as tests/test_scope_load.py replays through the local engine's `scope.load_records`: one text on both sides.
describe("scope load: the renderer is the local engine's, byte for byte", () => {
  it.each(cases.cases.map((c) => [c.name, c] as const))("%s", (_name, c) => {
    const got = loadRecords(c.records, validScopes(c.scopes), c.page);
    expect(got).toEqual(c.expect);
    for (const pg of Array.from({ length: got.pages }, (_, i) => i + 1)) {
      expect(Array.from(loadRecords(c.records, validScopes(c.scopes), pg).text).length, `page ${pg}`).toBeLessThanOrEqual(8000);
    }
  });

  it("holds the page size and drops values no tag can carry", () => {
    expect(SCOPE_PAGE_CHARS).toBe(6000);
    expect(validScopes({ actions: ["build", "cooking", "build"], services: ["API", "ok-svc"], folders: ["a/../b", "good/dir", "/abs", "a b"] }))
      .toEqual({ actions: ["build"], services: ["ok-svc"], folders: ["good/dir"] });
    expect(validScopes({ actions: [], services: [], folders: [], types: ["language", "Bad", "code", "language"] }).types).toEqual(["language", "code"]);
  });
});

describe("scope load: REST and MCP", () => {
  it("loads the records tagged for a scope, in full, from the global wiki and the named one, and never stage 0", async () => {
    const { token, w } = await setup();
    await wiki(token, "global", "global");
    const k = freshKey();
    const mine = await create(token, w, { type: "rule", summary: `Run the build first ${k}`, body: "Why: it is cheap.", tags: ["action:build", "folder:hosted"] });
    const memory = await create(token, w, { type: "memory", summary: `The api retries ${k}`, tags: ["service:api"] });
    await create(token, w, { type: "rule", summary: `Unscoped rule ${k}` });
    await create(token, w, { type: "rule", summary: `Test rule ${k}`, tags: ["action:test"] });
    await sync(token, "global", { ops: [put(row(`R${920000 + ++seq}`, `Global build rule ${k}`, { tags: ["action:build"] })), put(row(`R${920000 + ++seq}`, `Baseline build rule ${k}`, { tags: ["action:build", "stage:0"] }))] });
    await sync(token, w, { ops: [put(doc(did(), `deploy-flow-${k.toLowerCase().replace(/[^a-z0-9]/g, "")}`, "workflow", "active", "- [ ] ship it", ["action:build"])),
      put(doc(did(), `pending-flow-${k.toLowerCase().replace(/[^a-z0-9]/g, "")}`, "workflow", "pending", "- [ ] hidden", ["action:build"]))] });
    const r = await get(url(w, "action=build&folder=hosted&service=api"), token);
    expect(r.status, r.text).toBe(200);
    expect(r.body.count).toBe(4);
    expect(r.body.pages).toBe(1);
    expect(r.text).toContain(`Run the build first ${k}`);
    expect(r.body.text).toContain("| Why: it is cheap.");
    expect(r.body.text).toContain(`The api retries ${k}`);
    expect(r.body.text).toContain(`Global build rule ${k}`);
    expect(r.body.text).toContain("| - [ ] ship it");
    for (const out of [`Unscoped rule ${k}`, `Test rule ${k}`, `Baseline build rule ${k}`, "hidden"]) expect(r.body.text, out).not.toContain(out);
    expect(r.body.text.indexOf("global")).toBeLessThan(r.body.text.indexOf(" repo "));
    expect([mine.status, memory.status]).toEqual([201, 201]);
    const viaMcp = JSON.parse((await tool(token, "scope_load", { wiki: w, action: ["build"], folder: ["hosted"], service: ["api"] })).text);
    expect(viaMcp.count).toBe(4);
  });

  it("loads the records of a type over REST and MCP, keeps a type tag a slug and drops one that is not", async () => {
    const { token, w } = await setup();
    await wiki(token, "global", "global");
    const k = freshKey();
    const lang = await create(token, w, { type: "rule", summary: `Use plain words ${k}`, tags: ["type:language"] });
    const code = await create(token, w, { type: "rule", summary: `Name helpers by what they do ${k}`, tags: ["type:code"] });
    const both = await create(token, w, { type: "memory", summary: `Short names in prose and code ${k}`, tags: ["type:language", "type:code"] });
    const bad = await create(token, w, { type: "rule", summary: `Bad type ${k}`, tags: ["type:Bad Name"] });
    expect([lang.status, code.status, both.status]).toEqual([201, 201, 201]);
    expect(bad.status).toBe(400);
    const r = await get(url(w, "type=language"), token);
    expect(r.status, r.text).toBe(200);
    expect(r.body.count).toBe(2);
    expect(r.body.scopes).toEqual(["type:language"]);
    expect(r.body.text).toContain(`Use plain words ${k}`);
    expect(r.body.text).toContain(`Short names in prose and code ${k}`);
    expect(r.body.text).not.toContain(`Name helpers by what they do ${k}`);
    expect(r.body.text).toContain("type:language");
    const viaMcp = JSON.parse((await tool(token, "scope_load", { wiki: w, type: ["code", "language"] })).text);
    expect(viaMcp.count).toBe(3);
    expect(viaMcp.scopes).toEqual(["type:code", "type:language"]);
    const dropped = await get(url(w, "type=Bad%20Name"), token);
    expect(dropped.status).toBe(400);
  });

  it("pages a big scope without cutting any record, and names the next page", async () => {
    const { token, w } = await setup();
    const k = freshKey();
    const ids: string[] = [];
    for (let i = 0; i < 30; i++) ids.push((await create(token, w, { type: "rule", summary: `Plan rule ${i} ${k}`, body: `${"x".repeat(400)} ${i}`, tags: ["action:plan"] })).body.id);
    const first = (await get(url(w, "action=plan"), token)).body;
    expect(first.count).toBe(30);
    expect(first.pages).toBeGreaterThan(1);
    expect(first.text).toContain("SCOPE MORE: ");
    expect(first.text).toContain("shapa scope load --action plan --page 2");
    const seen: string[] = [];
    for (let p = 1; p <= first.pages; p++) {
      const pg = (await get(url(w, `action=plan&page=${p}`), token)).body;
      expect(Array.from(pg.text as string).length).toBeLessThanOrEqual(8000);
      seen.push(...pg.ids);
      expect(pg.text.includes("SCOPE MORE: ")).toBe(p < first.pages);
    }
    expect(seen.sort()).toEqual([...ids].sort());
    expect((await get(url(w, "action=plan&page=999"), token)).body.page).toBe(first.pages);
  });

  it("refuses no scope and a bad page, and ignores values no tag can carry", async () => {
    const { token, w } = await setup();
    expect((await get(url(w, ""), token)).status).toBe(400);
    expect((await get(url(w, "action=cooking&folder=../../etc"), token)).status).toBe(400);
    expect((await get(url(w, "action=build&page=0"), token)).status).toBe(400);
    expect((await get(url(w, "action=build&page=x"), token)).status).toBe(400);
    expect((await get(url("nope-no-wiki", "action=build"), token)).status).toBe(404);
    expect((await tool(token, "scope_load", { wiki: w })).isError).toBe(true);
    const none = await get(url(w, "action=deploy"), token);
    expect(none.status).toBe(200);
    expect(none.body).toMatchObject({ count: 0, text: "" });
  });

  it("is a read-only tool, and answers 401 without a token", async () => {
    const { token, w } = await setup();
    expect((await get(url(w, "action=build"))).status).toBe(401);
    const listed = (await rpc(token, "tools/list")).json.result.tools as { name: string; annotations?: { readOnlyHint?: boolean } }[];
    expect(listed.find((t) => t.name === "scope_load")?.annotations?.readOnlyHint).toBe(true);
  });

  it("shows a baseline device what its reach shows and nothing hidden", async () => {
    const { token, w } = await setup();
    const k = freshKey();
    await create(token, w, { type: "rule", summary: `HIDDEN-SCOPED ${k}`, tags: ["action:build"] });
    await create(token, w, { type: "idea", summary: `Visible idea ${k}`, tags: ["action:build"] });
    await sync(token, w, { ops: [put(doc(did(), `shown-${k.toLowerCase().replace(/[^a-z0-9]/g, "")}`, "workflow", "active", "- [ ] visible step", ["action:build"])),
      put(doc(did(), `later-${k.toLowerCase().replace(/[^a-z0-9]/g, "")}`, "workflow", "pending", "- [ ] HIDDEN-PENDING", ["action:build"]))] });
    const grant = await oauthLogin({ scopes: ["read", "write", "delete"], name: `chat-${freshKey()}`, reach: "baseline" });
    const minted = await send("POST", "/admin/devices", { token: OWNER, body: { name: `agent-${freshKey()}`, scopes: ["read", "write", "delete"], reach: "baseline" } });
    for (const t of [grant.access, minted.body.token as string]) {
      const r = await get(url(w, "action=build"), t);
      expect(r.status).toBe(200);
      expect(r.text).not.toContain("HIDDEN");
      expect(r.body.text).toContain("visible step");
      expect(r.body.text).toContain(`Visible idea ${k}`);
    }
  });
});
