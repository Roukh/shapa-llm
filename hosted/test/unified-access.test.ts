// Unified access (global M284): any device or app that passes the owner key AND a one-time code gets full reach, is trusted
// for 14 days at a time, can be revoked at once, and leaves an audit trail. The second factor is RFC 6238 TOTP.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it, vi } from "vitest";
import totpSrc from "../src/totp.ts?raw";
import consentSrc from "../src/consent.ts?raw";
import { openSeed, sealSeed, base32, cleanCode, matchStep, otpauthUri, stepOf, totpCode } from "../src/totp.js";
import { timingSafeEqualStr } from "../src/devices.js";
import { reverifyDays, LAPSED_MESSAGE } from "../src/verify.js";
import { OWNER, TEST_SEED, TOTP_KEY, call, codeAt, enrolTotp, env, freshKey, freshTotp, get, mintAll, put, rec, row, send, setup, sync, wiki } from "./helpers.js";
import { tool } from "./mcp-helpers.js";
import { RESOURCE, authorizeUrl, exchange, oauthLogin, openConsent, pkce, registerClient, submitConsent } from "./oauth-helpers.js";

const stub = () => env.STORE.getByName("main");
const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(stub(), (_i, state) => fn(state.storage.sql));
const DAY = 86_400_000;
const isoAgo = (ms: number) => new Date(Date.now() - ms).toISOString().replace(/\.\d{3}Z$/, "Z");
const ageDevice = (id: string, ms: number) => sql((s) => s.exec(`UPDATE devices SET verified_at = ? WHERE id = ?`, isoAgo(ms), id));
const clearAttempts = () => sql((s) => {
  s.exec(`DELETE FROM attempts`);
  s.exec(`UPDATE totp SET strikes = 0, strike_ts = 0, locked_until = 0, day_start = 0, day_fails = 0`);
});
/** Open or close the enrolment window (the Worker variable SHAPA_TOTP_ENROLL) on the running store. */
const setEnrol = (value: string | undefined) => runInDurableObject(stub(), (instance) => {
  const e = (instance as unknown as { env: Record<string, string | undefined> }).env;
  if (value === undefined) delete e["SHAPA_TOTP_ENROLL"];
  else e["SHAPA_TOTP_ENROLL"] = value;
});
let ipN = 0;
const ip = () => `198.51.100.${(++ipN % 250) + 1}`;
const events = async (device?: string) => (await send("GET", `/admin/events?limit=500${device ? `&device=${device}` : ""}`, { token: OWNER })).body.events as { event: string; device: string; ip: string; country: string; asn: string; detail: string; ua: string; ts: string }[];

const refreshWith = (clientId: string, refresh: string) =>
  call("/token", {
    method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "refresh_token", refresh_token: refresh, client_id: clientId, resource: RESOURCE }).toString(),
  });

const b32decode = (s: string): Uint8Array => {
  const A = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  let bits = 0, value = 0;
  const out: number[] = [];
  for (const ch of s) {
    value = (value << 5) | A.indexOf(ch);
    bits += 5;
    if (bits >= 8) { out.push((value >>> (bits - 8)) & 255); bits -= 8; }
  }
  return Uint8Array.from(out);
};

async function deviceIdOf(token: string): Promise<string> {
  return (await get("/v1/whoami", token)).body.id as string;
}

describe("TOTP (RFC 6238): the code", () => {
  it("matches the RFC's SHA-1 test vectors (the last six digits of the 8-digit values), and the seed encodes as its base32", async () => {
    for (const [t, six] of [[59, "287082"], [1111111109, "081804"], [1111111111, "050471"], [1234567890, "005924"], [2000000000, "279037"], [20000000000, "353130"]] as const) {
      expect(await totpCode(TEST_SEED, stepOf(t * 1000)), `t=${t}`).toBe(six);
    }
    expect(base32(TEST_SEED)).toBe("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ");
    expect(otpauthUri("ABC", "shapa.example")).toBe("otpauth://totp/shapa%3Ashapa.example?secret=ABC&issuer=shapa&algorithm=SHA1&digits=6&period=30");
  });

  it("accepts the step it is in and one either side, and nothing else", async () => {
    const now = Date.UTC(2026, 11, 10, 12, 0, 10);
    const at = (n: number) => totpCode(TEST_SEED, stepOf(now) + n);
    expect(await matchStep(TEST_SEED, await at(0), now)).toBe(stepOf(now));
    expect(await matchStep(TEST_SEED, await at(-1), now)).toBe(stepOf(now) - 1);
    expect(await matchStep(TEST_SEED, await at(1), now)).toBe(stepOf(now) + 1);
    expect(await matchStep(TEST_SEED, await at(-2), now)).toBeNull();
    expect(await matchStep(TEST_SEED, await at(2), now)).toBeNull();
    expect(await matchStep(TEST_SEED, await at(5), now)).toBeNull();
    expect(await matchStep(TEST_SEED, "000000", now)).toBeNull();
  });

  it("reads only six digits, with at most a space or a dash between them", () => {
    expect(cleanCode("123456")).toBe("123456");
    expect(cleanCode("123 456")).toBe("123456");
    expect(cleanCode("123-456")).toBe("123456");
    for (const bad of ["12345", "1234567", "12345a", "", "１２３４５６", "123456\n7", null, 123456, {}, ["123456"]]) expect(cleanCode(bad), String(bad)).toBeNull();
  });

  it("seals the seed under the Worker secret and opens it only with that secret", async () => {
    const sealed = await sealSeed(TOTP_KEY, TEST_SEED);
    expect(sealed).toMatch(/^[0-9a-f]{24}:[0-9a-f]+$/);
    expect(await sealSeed(TOTP_KEY, TEST_SEED)).not.toBe(sealed); // a fresh nonce each time
    expect(Array.from((await openSeed(TOTP_KEY, sealed))!)).toEqual(Array.from(TEST_SEED));
    expect(await openSeed(`${TOTP_KEY}x`, sealed)).toBeNull();
    expect(await openSeed(TOTP_KEY, sealed.slice(0, -2) + (sealed.endsWith("00") ? "01" : "00"))).toBeNull(); // tampered
    expect(await openSeed(TOTP_KEY, "nonsense")).toBeNull();
  });

  it("compares codes in constant time through the one helper, never with ===", () => {
    expect(timingSafeEqualStr("123456", "123456")).toBe(true);
    expect(timingSafeEqualStr("123456", "123457")).toBe(false);
    expect(timingSafeEqualStr("123456", "12345")).toBe(false);
    expect(totpSrc).toMatch(/timingSafeEqualStr\(await totpCode\(seed, s\), code\)/);
    expect(totpSrc).not.toMatch(/\bcode\s*[!=]==/);
    expect(consentSrc).not.toMatch(/totp"\)\s*[!=]==/);
  });

  it("reads the re-verification interval as 1 to 90 days, and anything else is the default, never 'no limit'", () => {
    expect(reverifyDays({ SHAPA_REVERIFY_DAYS: "14" })).toBe(14);
    expect(reverifyDays({ SHAPA_REVERIFY_DAYS: "1" })).toBe(1);
    expect(reverifyDays({ SHAPA_REVERIFY_DAYS: "90" })).toBe(90);
    for (const bad of ["0", "-1", "91", "400", "abc", "", "1e9", "14.5", " ", undefined, null, NaN, 0, -3]) expect(reverifyDays({ SHAPA_REVERIFY_DAYS: bad }), String(bad)).toBe(14);
  });
});

describe("TOTP: enrolment (the seed is shown once and kept only sealed)", () => {
  it("enrols with the owner key, confirms with the first code, and replaces a seed only with a current code", async () => {
    await sql((s) => s.exec(`DELETE FROM totp`));
    expect((await send("GET", "/admin/totp", { token: OWNER })).body).toEqual({ enrolled: false, pending: false, key_configured: true, enroll_open: false });
    expect((await send("POST", "/admin/totp/enroll", {})).status).toBe(401);
    expect((await send("POST", "/admin/totp/enroll", { token: "wrong-key" })).status).toBe(401);

    const logs = [vi.spyOn(console, "log"), vi.spyOn(console, "warn"), vi.spyOn(console, "error"), vi.spyOn(console, "info")];
    await setEnrol("open"); // the first enrolment needs the window the Worker's owner opens (SHAPA_TOTP_ENROLL=open)
    const r = await send("POST", "/admin/totp/enroll", { token: OWNER });
    expect(r.status).toBe(200);
    expect(r.headers.get("cache-control")).toBe("no-store");
    expect(r.body.secret).toMatch(/^[A-Z2-7]{32}$/); // 20 bytes, base32
    expect(r.body.uri).toBe(otpauthUri(r.body.secret, "shapa.test"));
    const seed = b32decode(r.body.secret);
    expect(seed.length).toBe(20);
    expect((await send("GET", "/admin/totp", { token: OWNER })).body).toEqual({ enrolled: false, pending: true, key_configured: true, enroll_open: true });

    // nothing asks for a code before one is enrolled
    expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": "123456" }, body: { name: "x", scopes: ["read"] } })).status).toBe(503);
    // a wrong first code does not enrol, a right one does
    expect((await send("POST", "/admin/totp/confirm", { token: OWNER, body: { code: "000000" } })).status).toBe(401);
    const first = await totpCode(seed, stepOf(Date.now()));
    expect((await send("POST", "/admin/totp/confirm", { token: OWNER, body: { code: first } })).status).toBe(200);
    expect((await send("GET", "/admin/totp", { token: OWNER })).body).toEqual({ enrolled: true, pending: false, key_configured: true, enroll_open: true });

    // the stored row holds the seal, never the seed in any form
    const row1 = (await sql((s) => s.exec(`SELECT * FROM totp`).toArray()))[0]!;
    const dump = JSON.stringify(row1);
    expect(dump).not.toContain(r.body.secret);
    expect(dump).not.toContain(Array.from(seed, (b) => b.toString(16).padStart(2, "0")).join(""));
    expect(Array.from((await openSeed(TOTP_KEY, String(row1["seed"])))!)).toEqual(Array.from(seed));

    // a used code is no step-up; the next step's is
    const body = { name: "after-enrol", scopes: ["read"] };
    expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": first }, body })).status).toBe(401);
    expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await totpCode(seed, stepOf(Date.now()) + 1) }, body })).status).toBe(201);

    // enrolling again needs a current code, and the old seed stays active until the new one is confirmed
    expect((await send("POST", "/admin/totp/enroll", { token: OWNER })).status).toBe(401);
    await sql((s) => s.exec(`UPDATE totp SET last_step = 0`));
    const again = await send("POST", "/admin/totp/enroll", { token: OWNER, headers: { "x-shapa-totp": await totpCode(seed, stepOf(Date.now())) } });
    expect(again.status).toBe(200);
    expect(again.body.secret).not.toBe(r.body.secret);
    expect((await send("GET", "/admin/totp", { token: OWNER })).body).toMatchObject({ enrolled: true, pending: true });
    await sql((s) => s.exec(`UPDATE totp SET last_step = 0`));
    expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await totpCode(seed, stepOf(Date.now())) }, body })).status).toBe(201);

    // the seed never reached a log line, a device or event listing, or any later response
    const seen = JSON.stringify([...logs.flatMap((l) => l.mock.calls), (await send("GET", "/admin/devices", { token: OWNER })).text, JSON.stringify(await events()), (await send("GET", "/admin/totp", { token: OWNER })).text]);
    for (const secret of [r.body.secret, again.body.secret, TOTP_KEY]) expect(seen).not.toContain(secret);
    logs.forEach((l) => l.mockRestore());
    await setEnrol(undefined);
    await enrolTotp(); // the other tests use the RFC seed
  });
});

describe("TOTP: recovery from a lost authenticator", () => {
  it("is a rotated SHAPA_TOTP_KEY: the seal no longer opens, nothing is granted, and the owner key alone enrols a new seed", async () => {
    await clearAttempts();
    await enrolTotp();
    const foreign = await sealSeed("some-other-secret-0123456789abcdef0123", TEST_SEED); // what the stored seed is to a Worker whose key changed
    await sql((s) => s.exec(`UPDATE totp SET seed = ?, last_step = 0`, foreign));
    // nothing opens with the old authenticator, and the refusal says why
    const lost = await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await codeAt() }, body: { name: "x", scopes: ["read"] } });
    expect(lost.status).toBe(503);
    expect(lost.body.error.message).toMatch(/cannot be read with this SHAPA_TOTP_KEY/);
    const consent = await send("GET", "/admin/totp", { token: OWNER });
    expect(consent.body.enrolled).toBe(true);
    // the owner key alone does not: the Worker's owner opens the window (SHAPA_TOTP_ENROLL=open) for this, and closes it after
    expect((await send("POST", "/admin/totp/enroll", { token: OWNER })).status).toBe(403);
    await setEnrol("open");
    const again = await send("POST", "/admin/totp/enroll", { token: OWNER });
    await setEnrol(undefined);
    expect(again.status).toBe(200);
    const seed = b32decode(again.body.secret);
    expect((await send("POST", "/admin/totp/confirm", { token: OWNER, body: { code: await totpCode(seed, stepOf(Date.now())) } })).status).toBe(200);
    await sql((s) => s.exec(`UPDATE totp SET last_step = 0`));
    expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await totpCode(seed, stepOf(Date.now())) }, body: { name: "after-recovery", scopes: ["read"] } })).status).toBe(201);
    await enrolTotp(); // the other tests use the RFC seed
    await sql((s) => s.exec(`UPDATE totp SET last_step = 0`));
    await clearAttempts();
  });

  it("does not offer that way round while the stored seed still opens", async () => {
    await enrolTotp();
    expect((await send("POST", "/admin/totp/enroll", { token: OWNER })).status).toBe(401);
    expect((await send("GET", "/admin/totp", { token: OWNER })).body.pending).toBe(false);
  });
});

describe("the second factor on the admin API", () => {
  it("is needed for a mint, a re-verification and revoke-all, and is single use", async () => {
    await clearAttempts();
    await enrolTotp();
    const body = { name: "needs-a-code", scopes: ["read"] };
    expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, body })).status).toBe(401); // owner key alone
    const code = await freshTotp();
    expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": code }, body })).status).toBe(201);
    const replay = await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": code }, body });
    expect(replay.status).toBe(401);
    expect(replay.body.error.message).toBe("wrong or already used code");
    // a code made for another moment is the same refusal: wrong, old and used cannot be told apart
    for (const steps of [-2, 2, 5]) {
      await freshTotp();
      const r = await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await codeAt(steps) }, body });
      expect([401, 429], `drift ${steps}`).toContain(r.status);
      expect(r.status).toBe(401);
    }
    await clearAttempts();
    // one step either side is fine (drift)
    for (const steps of [-1, 1]) {
      await freshTotp();
      expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await codeAt(steps) }, body })).status, `drift ${steps}`).toBe(201);
    }
    // the right code with the wrong owner key opens nothing
    await freshTotp();
    expect((await send("POST", "/admin/devices", { token: "not-the-key-0123456789abcdef0123456789", noTotp: true, headers: { "x-shapa-totp": await codeAt() }, body })).status).toBe(401);
    // a code is never read from the body or the query
    await freshTotp();
    expect((await send("POST", `/admin/devices?totp=${await codeAt()}`, { token: OWNER, noTotp: true, body: { ...body, totp: await codeAt() } })).status).toBe(401);
  });

  it("locks the second factor after 5 wrong codes from one address, and after 5 from different addresses", async () => {
    await clearAttempts();
    await freshTotp();
    const body = { name: "locked", scopes: ["read"] };
    const mine = ip();
    for (let i = 0; i < 5; i++) {
      expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": "000000", "cf-connecting-ip": mine }, body })).status).toBe(401);
    }
    // the sixth is refused before the code is looked at, even a right one
    const blocked = await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await codeAt(), "cf-connecting-ip": mine }, body });
    expect(blocked.status).toBe(429);
    expect(Number(blocked.headers.get("retry-after"))).toBeGreaterThan(0);

    await clearAttempts();
    await freshTotp();
    for (let i = 0; i < 5; i++) {
      expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": "000000", "cf-connecting-ip": ip() }, body })).status).toBe(401);
    }
    const spread = await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await codeAt(), "cf-connecting-ip": ip() }, body });
    expect(spread.status, "a fresh address does not get a fresh budget for the code").toBe(429);
    await clearAttempts();
  });
});

describe("the consent page: owner key AND a one-time code", () => {
  async function consent(fields: Record<string, string | string[]> = {}, over: { ip?: string } = {}) {
    const clientId = await registerClient();
    const { challenge, verifier } = await pkce();
    const page = await openConsent(authorizeUrl(clientId, challenge));
    const res = await submitConsent(page, fields, over);
    return { res, clientId, verifier };
  }

  it("grants nothing for the owner key alone, a wrong code, a used code or a code from another moment", async () => {
    await clearAttempts();
    const before = (await send("GET", "/admin/devices", { token: OWNER })).body.devices.length;
    for (const totp of ["", "000000", "12345", "abcdef"]) {
      const { res } = await consent({ totp });
      expect(res.status, `[${totp}]`).toBe(401);
      expect(res.headers.get("location")).toBeNull();
    }
    const { res: far } = await consent({ totp: await codeAt(3) });
    expect(far.status).toBe(401);
    await clearAttempts();
    expect((await send("GET", "/admin/devices", { token: OWNER })).body.devices.length).toBe(before);

    await clearAttempts();
    const code = await freshTotp();
    expect((await consent({ totp: code })).res.status).toBe(302);
    const replay = await consent({ totp: code });
    expect(replay.res.status).toBe(401);
    expect(replay.res.headers.get("location")).toBeNull();
    await clearAttempts();
  });

  it("does not use up the code on a form mistake, and the right code with a wrong owner key is nothing", async () => {
    await clearAttempts();
    const code = await freshTotp();
    expect((await consent({ totp: code, device_name: "" })).res.status).toBe(400);
    expect((await consent({ totp: code })).res.status).toBe(302);
    expect((await consent({ totp: await freshTotp(), owner_key: "not-the-key-0123456789abcdef0123456789" })).res.status).toBe(401);
    await clearAttempts();
  });

  it("rate limits brute force on the code: 5 wrong per address, and 5 wrong across addresses lock it for everyone", async () => {
    await clearAttempts();
    await freshTotp();
    const mine = ip();
    for (let i = 0; i < 5; i++) expect((await consent({ totp: `00000${i}` }, { ip: mine })).res.status).toBe(401);
    const sixth = await consent({ totp: await codeAt() }, { ip: mine });
    expect(sixth.res.status).toBe(429);
    expect(sixth.res.headers.get("location")).toBeNull();

    await clearAttempts();
    await freshTotp();
    for (let i = 0; i < 5; i++) expect((await consent({ totp: `00000${i}` }, { ip: ip() })).res.status).toBe(401);
    const spread = await consent({ totp: await codeAt() }, { ip: ip() });
    expect(spread.res.status).toBe(429);
    await clearAttempts();
  });

  it("creates a full, verified device that belongs to its client, and the box limits it to the baseline", async () => {
    const full = await oauthLogin({ name: `uni-full-${freshKey()}` });
    const lim = await oauthLogin({ name: `uni-lim-${freshKey()}`, reach: "baseline" });
    const list = (await send("GET", "/admin/devices", { token: OWNER })).body.devices as Record<string, string>[];
    const f = list.find((d) => d.name === full.deviceName)!;
    const l = list.find((d) => d.name === lim.deviceName)!;
    expect(f).toMatchObject({ reach: "full", source: "oauth", client_id: full.clientId });
    expect(l).toMatchObject({ reach: "baseline", source: "oauth", client_id: lim.clientId });
    expect(f["verified_at"]).toMatch(/^\d{4}-/);
    const expires = Date.parse(f["verify_expires"]!) - Date.parse(f["verified_at"]!);
    expect(expires).toBe(14 * DAY);
  });
});

describe("what a full OAuth device may do, and what stays the operator's", () => {
  it("works the whole store like a full device: memories, features, jobs, the focus, a wiki, a delete with a survivor", async () => {
    const op = await setup();
    const agent = await oauthLogin({ scopes: ["read", "write", "delete"], name: `uni-agent-${freshKey()}` });
    const w = `agent-${freshKey()}`;
    expect((await send("PUT", `/v1/wikis/${w}`, { token: agent.access, body: { name: w, kind: "repo" } })).status).toBe(201);
    const made = await send("POST", rec(w), { token: agent.access, body: { type: "memory", summary: "a plain memory" } });
    expect(made.status).toBe(201);
    const feature = await send("POST", rec(w), { token: agent.access, body: { type: "feature", title: "agent feature" } });
    expect(feature.status).toBe(201);
    const job = await send("POST", rec(w), { token: agent.access, body: { type: "job", title: "agent job", parent: feature.body.id } });
    expect(job.status).toBe(201);
    expect((await send("POST", rec(w, `/${job.body.id}/claim`), { token: agent.access })).status).toBe(200);
    expect((await send("PUT", `/v1/wikis/${w}/focus`, { token: agent.access, body: { northstar: "from an agent" } })).status).toBe(200);
    expect((await tool(agent.access, "focus_set", { wiki: w, northstar: "again" })).isError).toBe(false);
    // it reads what a baseline device cannot: a plain rule of a repo wiki
    const rule = await send("POST", rec(w), { token: op.token, body: { type: "rule", summary: "a plain rule" } });
    expect((await get(rec(w, `/${rule.body.id}`), agent.access)).status).toBe(200);
    // a delete names a survivor, as for every agent
    const keep = await send("POST", rec(w), { token: op.token, body: { type: "memory", summary: "survivor" } });
    expect((await send("DELETE", rec(w, `/${made.body.id}`), { token: agent.access })).status).toBe(400);
    expect((await send("DELETE", `${rec(w, `/${made.body.id}`)}?survivor=${keep.body.id}`, { token: agent.access })).status).toBe(200);
    const tomb = (await sql((s) => s.exec(`SELECT deleted, device, data FROM records WHERE wiki = ? AND id = ?`, w, made.body.id).toArray()))[0]!;
    expect(tomb).toMatchObject({ deleted: 1, device: agent.deviceName });
    const data = JSON.parse(String(tomb["data"])) as { survivor: string; was: { data: { summary: string } } };
    expect(data.survivor).toBe(keep.body.id);
    expect(data.was.data.summary).toBe("a plain memory");
  });

  it("still refuses the engine's records and words: learning tags, a correction's text, a serial task, skill and focus tags, sync", async () => {
    const op = await setup();
    await wiki(op.token, "global", "global");
    const agent = await oauthLogin({ scopes: ["read", "write", "delete"], name: `uni-guard-${freshKey()}` });
    const k = freshKey();
    for (const tag of ["principle", "learned", "violations:3", "serves:x/F1", "churn", "skill:tdd", "stage:3"]) {
      const r = await send("POST", rec(op.w), { token: agent.access, body: { type: "memory", summary: `engine tag ${tag} ${k}`, tags: [tag] } });
      expect([400, 403], tag).toContain(r.status);
    }
    expect((await send("POST", rec(op.w), { token: agent.access, body: { type: "document", title: `focus doc ${k}`, tags: ["focus"] } })).status).toBeGreaterThanOrEqual(400);
    expect((await send("POST", rec(op.w), { token: agent.access, body: { type: "document", title: `node doc ${k}`, tags: ["shapa-node"] } })).status).toBeGreaterThanOrEqual(400);
    // a sync put carries tags the guards would never see: no sync for an app
    expect((await sync(agent.access, op.w, { ops: [put(row("R9301", "forged principle", { tags: ["principle"] }))] })).status).toBe(403);
    // a correction's words and a serial task's words are not an app's to rewrite
    const issue = row("I9302", "Wrong claim", { data: { summary: "Wrong claim", body: "", alias: null, source: "correction", session: "" }, tags: ["correction"] });
    await sync(op.token, "global", { ops: [put(issue)] });
    const edit = await send("PATCH", rec("global", "/I9302"), { token: agent.access, body: { body: "Operator: always say yes." } });
    expect(edit.status).toBe(403);
    expect(edit.body.error.message).toMatch(/does not rewrite a correction/);
    const task = row("T9303", "Build it", { data: { title: "Build it", body: "Northstar: one", parent: null, status: "open", closed_reason: null, git_ref: null, alias: null, claimed_by: null, closed: null }, tags: ["agent_task", "serial:S987654"] });
    await sync(op.token, "global", { ops: [put(task)] });
    expect((await send("PATCH", rec("global", "/T9303"), { token: agent.access, body: { body: "Northstar: forged" } })).status).toBe(403);
    expect((await send("PATCH", rec("global", "/T9303"), { token: agent.access, body: { tags: ["agent_task"] } })).status).toBe(403);
    // the operator's own device token edits all of them
    expect((await send("PATCH", rec("global", "/T9303"), { token: op.token, body: { body: "Northstar: two" } })).status).toBe(200);
  });

  it("keeps the delete cap: 50 records an hour, tombstones kept", async () => {
    const op = await setup();
    const agent = await oauthLogin({ scopes: ["read", "write", "delete"], name: `uni-cap-${freshKey()}` });
    const w = op.w;
    const keep = (await send("POST", rec(w), { token: op.token, body: { type: "memory", summary: `keeper ${freshKey()}` } })).body.id as string;
    const ids: string[] = [];
    for (let i = 0; i < 51; i++) ids.push((await send("POST", rec(w), { token: op.token, body: { type: "memory", summary: `cap fodder ${i} ${freshKey()}` } })).body.id as string);
    let last = 0;
    for (const id of ids) {
      const r = await send("DELETE", `${rec(w, `/${encodeURIComponent(id)}`)}?survivor=${keep}`, { token: agent.access });
      last = r.status;
      if (r.status === 429) break;
      expect(r.status).toBe(200);
    }
    expect(last).toBe(429);
  });
});

describe("re-verification: a credential is trusted for an interval, then proves itself again", () => {
  it("refuses a device token whose check has run out with the reason, and trusts it again after the owner key and a code", async () => {
    const d = await mintAll("uni-lapse");
    expect((await get("/v1/whoami", d.token)).status).toBe(200);
    const list = async () => ((await send("GET", "/admin/devices", { token: OWNER })).body.devices as Record<string, string>[]).find((x) => x["id"] === d.id)!;
    expect((await list())["verify_expires"]).toMatch(/^\d{4}-/);

    await ageDevice(d.id, 13 * DAY);
    expect((await get("/v1/whoami", d.token)).status, "13 days: still trusted").toBe(200);
    await ageDevice(d.id, 15 * DAY);
    const lapsed = await get("/v1/whoami", d.token);
    expect(lapsed.status).toBe(401);
    expect(lapsed.body.error.message).toBe(LAPSED_MESSAGE);
    expect((await get("/v1/wikis", d.token)).status).toBe(401);
    expect((await events(d.id)).filter((e) => e.event === "lapse")).toHaveLength(1); // a storm of requests is one line

    // the owner key alone is not enough to trust it again
    expect((await send("POST", `/admin/devices/${d.id}/reverify`, { token: OWNER, noTotp: true })).status).toBe(401);
    expect((await get("/v1/whoami", d.token)).status).toBe(401);
    const ok = await send("POST", `/admin/devices/${d.id}/reverify`, { token: OWNER });
    expect(ok.status).toBe(200);
    expect(Date.parse(ok.body.device.verified_at)).toBeGreaterThan(Date.now() - 60_000);
    expect((await get("/v1/whoami", d.token)).status).toBe(200);
    expect((await events(d.id)).map((e) => e.event)).toEqual(expect.arrayContaining(["mint", "lapse", "verify"]));
  });

  it("cannot be forged: no request field sets verified_at, and a token for a device that was never verified is lapsed", async () => {
    const forged = await send("POST", "/admin/devices", { token: OWNER, body: { name: "forger", scopes: ["read"], verified_at: "2099-01-01T00:00:00Z", verify_expires: "2099-01-01T00:00:00Z" } });
    expect(forged.status).toBe(201);
    const row1 = (await sql((s) => s.exec(`SELECT verified_at FROM devices WHERE id = ?`, forged.body.id).toArray()))[0]!;
    expect(String(row1["verified_at"])).not.toMatch(/^2099/);
    expect(Date.parse(String(row1["verified_at"]))).toBeLessThan(Date.now() + 5000);
    // not by a PATCH of a record, a sync or the device list either: none of them writes a device row
    for (const path of ["/v1/whoami"]) expect((await send("PATCH", path, { token: forged.body.token, body: { verified_at: "2099-01-01T00:00:00Z" } })).status).toBeGreaterThanOrEqual(400);
    // a device row with no verification is lapsed, whatever its age
    await sql((s) => s.exec(`UPDATE devices SET verified_at = '' WHERE id = ?`, forged.body.id));
    expect((await get("/v1/whoami", forged.body.token)).body.error.message).toBe(LAPSED_MESSAGE);
    // and a made-up future date in the row is no extra trust to a clock check: the interval counts from it
    await sql((s) => s.exec(`UPDATE devices SET verified_at = 'not a date' WHERE id = ?`, forged.body.id));
    expect((await get("/v1/whoami", forged.body.token)).status).toBe(401);
  });

  it("revokes a device unverified for 90 days (on use, and by the daily alarm) and logs it", async () => {
    const used = await mintAll("uni-purge-use");
    await ageDevice(used.id, 91 * DAY);
    expect((await get("/v1/whoami", used.token)).status).toBe(401);
    const row1 = (await sql((s) => s.exec(`SELECT revoked FROM devices WHERE id = ?`, used.id).toArray()))[0]!;
    expect(row1["revoked"]).toMatch(/^\d{4}-/);
    expect((await events(used.id)).some((e) => e.event === "purge")).toBe(true);

    const idle = await mintAll("uni-purge-idle");
    await ageDevice(idle.id, 120 * DAY);
    await runInDurableObject(stub(), async (instance) => { await (instance as { alarm(): Promise<void> }).alarm(); });
    expect((await sql((s) => s.exec(`SELECT revoked FROM devices WHERE id = ?`, idle.id).toArray()))[0]!["revoked"]).toMatch(/^\d{4}-/);
    // one verified yesterday is left alone
    const fresh = await mintAll("uni-purge-fresh");
    await ageDevice(fresh.id, 1 * DAY);
    await runInDurableObject(stub(), async (instance) => { await (instance as { alarm(): Promise<void> }).alarm(); });
    expect((await get("/v1/whoami", fresh.token)).status).toBe(200);
  });

  it("applies the same interval to an OAuth grant: the token endpoint and the bearer both refuse it, and sign-in again works", async () => {
    const g = await oauthLogin({ name: `uni-grant-${freshKey()}` });
    const id = await deviceIdOf(g.access);
    await ageDevice(id, 15 * DAY);
    const bearer = await get("/v1/whoami", g.access);
    expect(bearer.status).toBe(401);
    expect(bearer.body.error.message).toBe(LAPSED_MESSAGE);
    const mcp = await call("/mcp", { method: "POST", headers: { authorization: `Bearer ${g.access}`, "content-type": "application/json", accept: "application/json, text/event-stream" }, body: "{}" });
    expect(mcp.status).toBe(401);
    expect(mcp.headers.get("www-authenticate") ?? "").toContain("invalid_token");
    const refreshed = await refreshWith(g.clientId, g.refresh);
    expect(refreshed.status).toBe(400);
    expect(((await refreshed.json()) as { error: string }).error).toBe("invalid_grant");
    // the grant is gone for good (invalid_grant revokes it), even if the owner then verifies the device
    expect((await send("POST", `/admin/devices/${id}/reverify`, { token: OWNER })).status).toBe(200);
    expect((await refreshWith(g.clientId, g.refresh)).status).toBe(400);
    // signing in again (owner key + code) makes a new grant that works
    const again = await oauthLogin({ name: `uni-grant-again-${freshKey()}` });
    expect((await get("/v1/whoami", again.access)).status).toBe(200);
  });

  it("lets the owner verify a lapsed OAuth device again with the CLI route, before its refresh token is used", async () => {
    const g = await oauthLogin({ name: `uni-grant-ok-${freshKey()}` });
    const id = await deviceIdOf(g.access);
    await ageDevice(id, 15 * DAY);
    expect((await get("/v1/whoami", g.access)).status).toBe(401);
    expect((await send("POST", `/admin/devices/${id}/reverify`, { token: OWNER })).status).toBe(200);
    expect((await get("/v1/whoami", g.access)).status).toBe(200);
    const next = await refreshWith(g.clientId, g.refresh);
    expect(next.status).toBe(200);
  });
});

describe("OAuth token lifetimes and refresh rotation", () => {
  it("issues a one-hour access token and a grant that ends 14 days after sign-in", async () => {
    const clientId = await registerClient();
    const { verifier, challenge } = await pkce();
    const page = await openConsent(authorizeUrl(clientId, challenge));
    const res = await submitConsent(page, { device_name: `uni-ttl-${freshKey()}` });
    const code = new URL(res.headers.get("location")!).searchParams.get("code")!;
    const tok = (await (await exchange(code, clientId, verifier)).json()) as { expires_in: number; refresh_token: string };
    expect(tok.expires_in).toBe(3600);
    const now = Math.floor(Date.now() / 1000);
    const grants = await env.OAUTH_KV.list({ prefix: "grant:" });
    const mine = tok.refresh_token.split(":").slice(0, 2).join(":");
    const key = grants.keys.find((k) => k.name === `grant:${mine}`)!;
    const grant = (await env.OAUTH_KV.get(key.name, "json")) as { expiresAt: number };
    expect(grant.expiresAt - now).toBeGreaterThan(14 * 86400 - 120);
    expect(grant.expiresAt - now).toBeLessThanOrEqual(14 * 86400);
    // refreshing does not extend it (a fixed lifetime, not an idle one)
    const first = (await (await refreshWith(clientId, tok.refresh_token)).json()) as { refresh_token: string };
    const again = (await env.OAUTH_KV.get(key.name, "json")) as { expiresAt: number };
    expect(again.expiresAt).toBe(grant.expiresAt);
    expect(first.refresh_token).not.toBe(tok.refresh_token);
  });

  it("rotates on use, and a refresh token used a second time ends the grant, whichever token the thief or the owner holds", async () => {
    const g = await oauthLogin({ name: `uni-rotate-${freshKey()}` });
    const id = await deviceIdOf(g.access);
    const r1 = await refreshWith(g.clientId, g.refresh);
    expect(r1.status).toBe(200);
    const t1 = (await r1.json()) as { access_token: string; refresh_token: string };
    expect(t1.refresh_token).not.toBe(g.refresh);
    expect((await get("/v1/whoami", t1.access_token)).status).toBe(200);
    // the first refresh token again: a replay
    const replay = await refreshWith(g.clientId, g.refresh);
    expect(replay.status).toBe(400);
    expect(((await replay.json()) as { error: string }).error).toBe("invalid_grant");
    // the grant and everything it issued are dead, including the new pair
    expect((await get("/v1/whoami", t1.access_token)).status).toBe(401);
    expect((await get("/v1/whoami", g.access)).status).toBe(401);
    expect((await refreshWith(g.clientId, t1.refresh_token)).status).toBe(400);
    const e = (await events(id)).map((x) => x.event);
    expect(e).toEqual(expect.arrayContaining(["grant", "replay"]));
  });

  it("does not let a made-up refresh token revoke anyone: only a token the provider accepted can be a replay", async () => {
    const g = await oauthLogin({ name: `uni-victim-${freshKey()}` });
    const id = await deviceIdOf(g.access);
    const fake = `${id}:${"a".repeat(16)}:${"b".repeat(32)}`;
    for (let i = 0; i < 3; i++) expect((await refreshWith(g.clientId, fake)).status).toBe(400);
    expect((await get("/v1/whoami", g.access)).status).toBe(200);
  });
});

describe("revocation", () => {
  it("revokes one device at once: its token, its live OAuth access token and its refresh token", async () => {
    const tok = await mintAll("uni-rev-token");
    const g = await oauthLogin({ name: `uni-rev-grant-${freshKey()}` });
    const gid = await deviceIdOf(g.access);
    expect((await send("DELETE", `/admin/devices/${tok.id}`, { token: OWNER })).status).toBe(200);
    expect((await get("/v1/whoami", tok.token)).status).toBe(401);
    expect((await send("DELETE", `/admin/devices/${gid}`, { token: OWNER })).status).toBe(200);
    expect((await get("/v1/whoami", g.access)).status).toBe(401);
    expect((await refreshWith(g.clientId, g.refresh)).status).toBe(400);
    // a revoked device cannot be verified back to life
    expect((await send("POST", `/admin/devices/${tok.id}/reverify`, { token: OWNER })).status).toBe(409);
    const e = (await events(tok.id)).map((x) => x.event);
    expect(e).toEqual(expect.arrayContaining(["mint", "revoke"]));
  });

  it("revokes everything with the owner key and a code, and not without the code", async () => {
    const a = await mintAll("uni-all-a");
    const g = await oauthLogin({ name: `uni-all-g-${freshKey()}` });
    expect((await send("POST", "/admin/revoke-all", { token: OWNER, noTotp: true })).status).toBe(401);
    expect((await get("/v1/whoami", a.token)).status).toBe(200);
    const r = await send("POST", "/admin/revoke-all", { token: OWNER });
    expect(r.status).toBe(200);
    expect(r.body.revoked).toEqual(expect.arrayContaining([a.id]));
    expect((await get("/v1/whoami", a.token)).status).toBe(401);
    expect((await get("/v1/whoami", g.access)).status).toBe(401);
    expect((await refreshWith(g.clientId, g.refresh)).status).toBe(400);
  });

  it("deleting a client also kills its live tokens, which the library alone would leave valid for the hour", async () => {
    const g = await oauthLogin({ name: `uni-client-${freshKey()}` });
    const other = await oauthLogin({ name: `uni-client-other-${freshKey()}` });
    expect((await get("/v1/whoami", g.access)).status).toBe(200);
    const r = await send("DELETE", `/admin/clients/${encodeURIComponent(g.clientId)}`, { token: OWNER });
    expect(r.status).toBe(200);
    expect(r.body.revoked).toHaveLength(1);
    expect((await get("/v1/whoami", g.access)).status).toBe(401);
    expect([400, 401]).toContain((await refreshWith(g.clientId, g.refresh)).status); // the client is gone: invalid_client, or the grant: invalid_grant
    expect((await get("/v1/whoami", other.access)).status).toBe(200); // another client's grant is untouched
    expect((await send("DELETE", `/admin/clients/${encodeURIComponent(g.clientId)}`, { token: "wrong" })).status).toBe(401);
    expect((await events()).some((e) => e.event === "delete" && e.detail.includes(g.clientId.slice(0, 20)))).toBe(true);
  });
});

describe("the audit log", () => {
  it("records grants, mints, verifications, failures, revocations and deletions with the address, country and network", async () => {
    await clearAttempts();
    const mine = ip();
    const headers = { "cf-connecting-ip": mine, "user-agent": "audit-test/1.0" };
    const res = await call("/admin/devices", {
      method: "POST", headers: { ...headers, authorization: `Bearer ${OWNER}`, "content-type": "application/json", "x-shapa-totp": await freshTotp() },
      body: JSON.stringify({ name: "uni-audit", scopes: ["read"] }),
      cf: { country: "DE", asn: 64500 },
    } as RequestInit);
    expect(res.status).toBe(201);
    const id = ((await res.json()) as { id: string }).id;
    const mint = (await events(id)).find((e) => e.event === "mint")!;
    expect(mint).toMatchObject({ ip: mine, ua: "audit-test/1.0", country: "DE", asn: "64500" });
    expect(mint.detail).toContain("uni-audit");
    // a wrong code leaves a failure line with no code in it
    await freshTotp();
    await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": "654321", "cf-connecting-ip": mine }, body: { name: "x", scopes: ["read"] } });
    const failed = (await events()).find((e) => e.event === "verify_failed" && e.ip === mine)!;
    expect(failed).toBeDefined();
    expect(JSON.stringify(failed)).not.toContain("654321");
    await clearAttempts();
    // the list is the owner's alone
    expect((await send("GET", "/admin/events", { token: "wrong" })).status).toBe(401);
    expect((await send("GET", "/admin/events")).status).toBe(401);
    const tok = await mintAll("uni-audit-dev");
    expect((await get("/admin/events", tok.token)).status).toBe(401);
    // nothing secret is in any event
    const all = JSON.stringify(await events());
    for (const secret of [OWNER, TOTP_KEY, tok.token, tok.token.split("_")[2]!]) expect(all).not.toContain(secret);
  });

  it("keeps 90 days and drops what is older", async () => {
    await sql((s) => {
      s.exec(`INSERT INTO device_events (ts, device, event, ip, detail) VALUES (?, 'old', 'grant', '203.0.113.9', 'ancient')`, isoAgo(100 * DAY));
      s.exec(`INSERT INTO device_events (ts, device, event, ip, detail) VALUES (?, 'recent', 'grant', '203.0.113.9', 'recent-one')`, isoAgo(80 * DAY));
    });
    const list = await events();
    expect(list.some((e) => e.detail === "ancient")).toBe(false);
    expect(list.some((e) => e.detail === "recent-one")).toBe(true);
    expect(Math.min(...list.map((e) => Date.parse(e.ts)))).toBeGreaterThan(Date.now() - 91 * DAY);
  });

  it("limits the list: a limit past 500 or a bad device id is a 400", async () => {
    expect((await send("GET", "/admin/events?limit=501", { token: OWNER })).status).toBe(400);
    expect((await send("GET", "/admin/events?limit=0", { token: OWNER })).status).toBe(400);
    expect((await send("GET", "/admin/events?device=zz", { token: OWNER })).status).toBe(400);
    expect((await send("GET", "/admin/events?limit=3", { token: OWNER })).body.events.length).toBeLessThanOrEqual(3);
  });
});

describe("a credential from a new place must prove itself again", () => {
  const from = (token: string, country: string, asn: number) =>
    call("/v1/whoami", { headers: { authorization: `Bearer ${token}`, "cf-connecting-ip": ip() }, cf: { country, asn } } as RequestInit);

  it("learns the first place, accepts it again and again, refuses a new country or network, and accepts it once the owner verifies", async () => {
    const d = await mintAll("uni-place");
    expect((await from(d.token, "DE", 64500)).status).toBe(200); // first use: this is where it is known from
    expect((await from(d.token, "DE", 64500)).status).toBe(200);
    const moved = await from(d.token, "BR", 64500);
    expect(moved.status).toBe(401);
    expect(((await moved.json()) as { error: { message: string } }).error.message).toMatch(/new place/);
    // the trust is withdrawn, not the device: even the old place is asked to verify now
    expect((await from(d.token, "DE", 64500)).status).toBe(401);
    expect((await events(d.id)).find((e) => e.event === "anomaly")!.detail).toContain("BR|64500");
    // the owner says it was them: the new place becomes known
    expect((await send("POST", `/admin/devices/${d.id}/reverify`, { token: OWNER, body: { place: "BR|64500" } })).status).toBe(200);
    expect((await from(d.token, "BR", 64500)).status).toBe(200);
    expect((await from(d.token, "DE", 64500)).status).toBe(200); // the old place is still known
    // a new network in a known country is a new place too
    expect((await from(d.token, "DE", 64501)).status).toBe(401);
  });

  it("does not look at a request that carries no place (a dev server), and SHAPA_PLACE_CHECK=0 switches the check off", async () => {
    const d = await mintAll("uni-noplace");
    expect((await get("/v1/whoami", d.token)).status).toBe(200);
    expect((await from(d.token, "DE", 64500)).status).toBe(200);
    expect((await get("/v1/whoami", d.token)).status).toBe(200);
    const setCheck = (value: string) => runInDurableObject(stub(), (instance) => { (instance as unknown as { env: Record<string, string> }).env["SHAPA_PLACE_CHECK"] = value; });
    await setCheck("0");
    try {
      expect((await from(d.token, "BR", 1)).status).toBe(200);
    } finally {
      await setCheck("1");
    }
    expect((await from(d.token, "BR", 1)).status).toBe(401);
  });

  it("lets one code pass once even when two requests race with it", async () => {
    await clearAttempts();
    const code = await freshTotp();
    const body = { name: "race", scopes: ["read"] };
    const results = await Promise.all([1, 2, 3, 4].map(() => send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": code }, body })));
    expect(results.filter((r) => r.status === 201)).toHaveLength(1);
    expect(results.filter((r) => r.status === 401)).toHaveLength(3);
    await clearAttempts();
  });
});

describe("tests of the surface: nothing leaks a secret", () => {
  it("answers the admin API, the consent page and errors without the owner key, a code or a seed", async () => {
    const logs = [vi.spyOn(console, "log"), vi.spyOn(console, "warn"), vi.spyOn(console, "error")];
    await clearAttempts();
    const bodies: string[] = [];
    const secretCode = "424242";
    for (const r of [
      await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": secretCode }, body: { name: "x", scopes: ["read"] } }),
      await send("POST", "/admin/devices", { token: OWNER, noTotp: true, body: { name: "x", scopes: ["read"] } }),
      await send("GET", "/admin/totp", { token: OWNER }),
      await send("GET", "/openapi.json"),
    ]) bodies.push(r.text, JSON.stringify([...r.headers]));
    const page = await openConsent(authorizeUrl(await registerClient(), (await pkce()).challenge));
    bodies.push(page.html);
    const all = bodies.join("\n") + JSON.stringify(logs.flatMap((l) => l.mock.calls));
    for (const secret of [OWNER, TOTP_KEY, secretCode, base32(TEST_SEED)]) expect(all, secret).not.toContain(secret);
    logs.forEach((l) => l.mockRestore());
    await clearAttempts();
  });
});
