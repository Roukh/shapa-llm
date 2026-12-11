// Device profiles (F44, J258): the owner NARROWS a device with a named profile (tool allow and deny, writable kinds, a wiki
// allowlist). A device has none by default, and only the owner key plus a one-time code sets or lifts one.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { PRESETS, TOOL_NAMES, WRITE_TOOLS, checkProfile, fromSpec, narrowWikis, toolAllowed } from "../src/profiles.js";
import cases from "./profile-cases.json";
import { OWNER, env, freshKey, get, mint, mintAll, rec, send, wiki } from "./helpers.js";
import { rpc, tool } from "./mcp-helpers.js";

const stub = () => env.STORE.getByName("main");
const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(stub(), (_i, state) => fn(state.storage.sql));

const narrow = (id: string, profile: unknown, token = OWNER, noTotp = false) => send("PUT", `/admin/devices/${id}/profile`, { token, body: { profile }, noTotp });
const listed = async (id: string) => ((await send("GET", "/admin/devices", { token: OWNER })).body.devices as { id: string; profile: unknown }[]).find((d) => d.id === id)!;
const toolNames = async (token: string) => ((await rpc(token, "tools/list")).json.result.tools as { name: string }[]).map((t) => t.name).sort();

/** A device that reads, writes and deletes, with a repo wiki it can use. */
async function device(name = "narrowed", wikis: string[] | null = null) {
  const d = wikis === null ? await mintAll(name) : await mint(name, ["read", "write", "delete"], wikis);
  const w = wikis === null ? freshKey() : (wikis[0] ?? freshKey());
  await wiki((await mintAll(`${name}-setup`)).token, w);
  return { ...d, w };
}

describe("device profiles: none by default, owner-only to set", () => {
  it("a device has no profile and every tool its reach and scopes give it", async () => {
    const d = await device();
    expect((await listed(d.id)).profile).toBeNull();
    expect((await toolNames(d.token)).length).toBeGreaterThanOrEqual(27);
    expect((await send("POST", rec(d.w), { token: d.token, body: { type: "rule", summary: "Run the tests first." } })).status).toBe(201);
  });

  it("sets and lifts a profile only with the owner key AND a one-time code; a device never narrows or widens itself", async () => {
    const d = await device();
    expect((await narrow(d.id, { name: "reader" }, "wrong-key-0123456789abcdef0123456789abcdef")).status).toBe(401);
    expect((await narrow(d.id, { name: "reader" }, OWNER, true)).status).toBe(401); // no code
    expect((await narrow(d.id, { name: "reader" }, d.token)).status).toBe(401); // a device token is no owner key
    expect((await listed(d.id)).profile).toBeNull();
    const ok = await narrow(d.id, { name: "reader" });
    expect(ok.status).toBe(200);
    expect(ok.body.device.profile.name).toBe("reader");
    expect((await narrow(d.id, null, d.token)).status).toBe(401);
    expect((await listed(d.id)).profile).not.toBeNull();
    expect((await narrow(d.id, null)).status).toBe(200);
    expect((await listed(d.id)).profile).toBeNull();
  });

  it("is written to the audit log, and an unknown, revoked or malformed request is refused", async () => {
    const d = await device();
    await narrow(d.id, { name: "scribe" });
    const log = (await send("GET", `/admin/events?limit=50&device=${d.id}`, { token: OWNER })).body.events as { event: string; detail: string }[];
    expect(log.find((e) => e.event === "profile")?.detail).toMatch(/profile scribe/);
    expect((await narrow("0123456789abcdef", { name: "reader" })).status).toBe(404);
    expect((await narrow("not-an-id", { name: "reader" })).status).toBe(400);
    await send("DELETE", `/admin/devices/${d.id}`, { token: OWNER });
    expect((await narrow(d.id, { name: "reader" })).status).toBe(409);
  });

  it("mints a device with a profile in one step", async () => {
    const r = await send("POST", "/admin/devices", { token: OWNER, body: { name: "minted-reader", scopes: ["read", "write"], profile: { name: "reader" } } });
    expect(r.status).toBe(201);
    expect((await listed(r.body.id)).profile).toMatchObject({ name: "reader", kinds: [], writes_per_hour: 0 });
    const bad = await send("POST", "/admin/devices", { token: OWNER, body: { name: "x", scopes: ["read"], profile: { name: "nope" } } });
    expect(bad.status).toBe(400);
  });
});

describe("device profiles: what a profile checks", () => {
  it("refuses an unknown profile, tool, kind, field, a bad name, a double entry and a cap past the limit", async () => {
    const d = await device();
    for (const profile of [
      { name: "nope" }, { name: "reader", tools_deny: ["bogus"] }, { name: "reader", tools_allow: ["save", "save"] }, { name: "reader", kinds: ["secret"] },
      { name: "reader", wikis: ["Bad Key"] }, { name: "reader", writes_per_hour: 999_999 }, { name: "reader", writes_per_hour: -1 }, { name: "reader", writes_per_hour: 1.5 },
      { name: "Reader" }, { name: "reader", extra: 1 }, { name: "reader", tools_deny: "save" },
    ]) {
      expect((await narrow(d.id, profile)).status, JSON.stringify(profile)).toBe(400);
    }
    expect((await listed(d.id)).profile).toBeNull();
  });

  it("holds the built-in profiles to the tool and kind lists, and every write tool is a tool", () => {
    for (const w of WRITE_TOOLS) expect(TOOL_NAMES, w).toContain(w);
    for (const [name, p] of Object.entries(PRESETS)) {
      const r = checkProfile({ ...p, name });
      expect(typeof r, name).toBe("object");
    }
    // The reader profile allows no write tool at all.
    const reader = fromSpec({ name: "reader" });
    if (typeof reader === "string") throw new Error(reader);
    for (const w of WRITE_TOOLS) expect(toolAllowed(reader, w), w).toBe(false);
    expect(toolAllowed(reader, "search")).toBe(true);
    expect(toolAllowed(null, "delete")).toBe(true);
    // A denied tool wins over an allowed one.
    const both = checkProfile({ name: "x", tools_allow: ["save"], tools_deny: ["save"] });
    if (typeof both === "string") throw new Error(both);
    expect(toolAllowed(both, "save")).toBe(false);
  });

  it("agrees with the Python reader on every shared case (tests/test_profiles.py replays the same file)", () => {
    for (const c of cases as { spec: Record<string, unknown>; ok: boolean }[]) {
      expect(typeof fromSpec(c.spec) === "object", JSON.stringify(c.spec)).toBe(c.ok);
    }
  });

  it("intersects the wiki lists and never widens a device", () => {
    const p = (wikis: string[] | null) => checkProfile({ name: "x", wikis }) as never;
    expect(narrowWikis(null, null)).toBeNull();
    expect(narrowWikis(null, p(null))).toBeNull();
    expect(narrowWikis(null, p(["a"]))).toEqual(["a"]);
    expect(narrowWikis(["a", "b"], p(["b", "c"]))).toEqual(["b"]);
    expect(narrowWikis(["a"], p(["b"]))).toEqual([]);
    expect(narrowWikis(["a"], p(null))).toEqual(["a"]);
  });
});

describe("device profiles: the tool list and the call", () => {
  it("offers a reader only its read tools, and refuses a write by name and over REST", async () => {
    const d = await device();
    await narrow(d.id, { name: "reader" });
    const names = await toolNames(d.token);
    expect(names).toContain("search");
    expect(names).toContain("skill_match");
    for (const w of WRITE_TOOLS) expect(names, w).not.toContain(w);
    // Called by its name anyway: the tool does not exist for this device.
    const save = await rpc(d.token, "tools/call", { name: "save", arguments: { wiki: d.w, type: "memory", summary: "x y z" } });
    expect(save.json.error ?? save.json.result.isError).toBeTruthy();
    // And REST, which the tool list does not guard, is judged under the nearest tool's name.
    const r = await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: "plain memory text" } });
    expect(r.status).toBe(403);
    expect(r.body.error.message).toMatch(/profile "reader" does not allow the tool "save"/);
    expect((await get(rec(d.w), d.token)).status).toBe(200);
    expect((await narrow(d.id, null)).status).toBe(200);
    expect((await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: "plain memory text" } })).status).toBe(201);
  });

  it("a renamed or re-cased tool is no way round a deny: the name is exact, and the store judges the call itself", async () => {
    const d = await device();
    await narrow(d.id, { name: "builder" }); // denies delete
    const made = await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: "to be deleted later" } });
    const id = made.body.id as string;
    for (const name of ["delete", "Delete", "DELETE", "delete ", "delete​", "ledger_set", "update"]) {
      const r = await rpc(d.token, "tools/call", { name, arguments: { wiki: d.w, id, survivor: "M1" } });
      const text = JSON.stringify(r.json);
      expect(text, name).not.toMatch(/Deleted/);
    }
    expect((await send("DELETE", `${rec(d.w)}/${id}`, { token: d.token })).status).toBe(403); // REST delete is the tool "delete"
    expect((await get(`${rec(d.w)}/${id}`, d.token)).body.deleted).toBeFalsy();
  });

  it("a profile with a tool allow list offers and permits exactly those tools", async () => {
    const d = await device();
    await narrow(d.id, { name: "reader", tools_allow: ["search", "get", "wikis"] });
    expect(await toolNames(d.token)).toEqual(["get", "search", "wikis"]);
    expect((await tool(d.token, "search", { query: "anything" })).isError).toBe(false);
    expect((await get("/v1/wikis", d.token)).status).toBe(200);
    expect((await get(`/v1/wikis/${d.w}/focus`, d.token)).status).toBe(403);
  });
});

describe("device profiles: kinds and wikis", () => {
  it("writes only the kinds a profile names, on every path: create, edit, delete, a retag into a kind", async () => {
    const d = await device();
    const rule = await send("POST", rec(d.w), { token: d.token, body: { type: "rule", summary: "Always run the full suite." } });
    expect(rule.status).toBe(201);
    const ruleId = rule.body.id as string;
    await narrow(d.id, { name: "scribe", tools_deny: [], tools_allow: null, kinds: ["memory", "note"] });
    const memory = await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: "The operator prefers short answers." } });
    expect(memory.status).toBe(201);
    const refused = await send("POST", rec(d.w), { token: d.token, body: { type: "rule", summary: "Never write a second rule." } });
    expect(refused.status).toBe(403);
    expect(refused.body.error.message).toMatch(/profile "scribe" does not write rule records/);
    const edit = await send("PATCH", `${rec(d.w)}/${ruleId}`, { token: d.token, body: { summary: "Always run the whole suite, twice." } });
    expect(edit.status).toBe(403);
    const del = await send("DELETE", `${rec(d.w)}/${ruleId}`, { token: d.token });
    expect(del.status).toBe(403);
    // A feature or job is a kind the profile does not name either.
    expect((await send("POST", rec(d.w), { token: d.token, body: { type: "feature", title: "A new capability" } })).status).toBe(403);
    // A memory may be edited as a memory, not retagged into an idea, which is a kind this profile does not name.
    const idea = await send("PATCH", `${rec(d.w)}/${memory.body.id}`, { token: d.token, body: { tags: ["idea"] } });
    expect(idea.status).toBe(403);
    expect((await get(`${rec(d.w)}/${ruleId}`, d.token)).body.data.summary).toBe("Always run the full suite.");
  });

  it("limits the wikis to the profile's list inside the device's own, in every answer", async () => {
    const d = await device();
    const other = freshKey();
    await wiki(d.token, other);
    await narrow(d.id, { name: "reader", wikis: [d.w] });
    const wikis = ((await get("/v1/wikis", d.token)).body.wikis as { key: string }[]).map((w) => w.key);
    expect(wikis).toContain(d.w);
    expect(wikis).not.toContain(other);
    expect((await get(rec(other), d.token)).status).toBe(403);
    expect((await get(rec(d.w), d.token)).status).toBe(200);
    // Inside the device's own list: a device limited to one wiki is not widened by a profile that names another.
    const one = await device("one-wiki", ["only-this-one"]);
    await narrow(one.id, { name: "reader", wikis: ["some-other"] });
    expect(((await get("/v1/wikis", one.token)).body.wikis as unknown[]).length).toBe(0);
  });

  it("holds the profile through the MCP tools too (kinds on save, wikis on search)", async () => {
    const d = await device();
    await narrow(d.id, { name: "scribe" });
    const ok = await tool(d.token, "save", { wiki: d.w, type: "memory", summary: "Remember the short answer rule." });
    expect(ok.isError).toBe(false);
    const rule = await tool(d.token, "save", { wiki: d.w, type: "rule", summary: "Never ship on a Friday." });
    expect(rule.isError).toBe(true);
    expect(rule.text).toMatch(/profile "scribe" does not write rule records/);
    const task = await tool(d.token, "ledger_add", { wiki: d.w, kind: "feature", title: "Too much" });
    expect(task.isError).toBe(true); // ledger_add is not a tool the scribe profile allows
  });
});

describe("device profiles: a damaged row never widens a device", () => {
  it("reads a stored profile that is not valid as a profile that allows nothing", async () => {
    const d = await device();
    await sql((s) => s.exec(`UPDATE devices SET profile = ? WHERE id = ?`, "{not json", d.id));
    const r = await send("POST", rec(d.w), { token: d.token, body: { type: "memory", summary: "should be refused" } });
    expect(r.status).toBe(403);
    expect((await get(rec(d.w), d.token)).status).toBe(403);
    await sql((s) => s.exec(`UPDATE devices SET profile = ? WHERE id = ?`, JSON.stringify({ name: "x", tools_allow: ["not-a-tool"] }), d.id));
    expect((await get(rec(d.w), d.token)).status).toBe(403);
  });
});
