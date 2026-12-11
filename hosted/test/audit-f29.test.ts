// The F29 security audit's findings (M1 to M4, L5 to L7), each with the test that fails without its fix.

import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it } from "vitest";
import { escapeHtml } from "../src/consent.js";
import { stepOf, totpCode } from "../src/totp.js";
import { OWNER, call, codeAt, enrolTotp, env, freshKey, freshTotp, get, mintAll, send } from "./helpers.js";
import { RESOURCE, REDIRECT, authorizeUrl, oauthLogin, openConsent, pkce, registerClient, submitConsent } from "./oauth-helpers.js";

const stub = () => env.STORE.getByName("main");
const sql = <T>(fn: (s: SqlStorage) => T) => runInDurableObject(stub(), (_i, state) => fn(state.storage.sql));
const DAY = 86_400_000;
const isoAgo = (ms: number) => new Date(Date.now() - ms).toISOString().replace(/\.\d{3}Z$/, "Z");
const ageDevice = (id: string, ms: number) => sql((s) => s.exec(`UPDATE devices SET verified_at = ? WHERE id = ?`, isoAgo(ms), id));
const clearAttempts = () => sql((s) => {
  s.exec(`DELETE FROM attempts`);
  s.exec(`UPDATE totp SET strikes = 0, strike_ts = 0, locked_until = 0, day_start = 0, day_fails = 0`);
});
let ipN = 100;
const ip = () => `203.0.113.${(++ipN % 250) + 1}`;
const events = async (device?: string) =>
  (await send("GET", `/admin/events?limit=500${device ? `&device=${device}` : ""}`, { token: OWNER })).body.events as { event: string; device: string; detail: string }[];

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

const wrongFrom = (address: string) =>
  send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": "000000", "cf-connecting-ip": address }, body: { name: "burst", scopes: ["read"] } });
const retryAfter = (r: { headers: Headers }) => Number(r.headers.get("retry-after"));
const totpRow = async () => (await sql((s) => s.exec(`SELECT * FROM totp`).toArray()))[0]!;
const fromPlace = (token: string, country: string, asn: number) =>
  call("/v1/whoami", { headers: { authorization: `Bearer ${token}`, "cf-connecting-ip": ip() }, cf: { country, asn } } as RequestInit);
const deviceRow = async (id: string) => (await sql((s) => s.exec(`SELECT * FROM devices WHERE id = ?`, id).toArray()))[0]!;
const postToken = (fields: Record<string, string>) =>
  call("/token", { method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" }, body: new URLSearchParams(fields).toString() });
const refreshFields = (clientId: string, refresh: string) => ({ grant_type: "refresh_token", refresh_token: refresh, client_id: clientId, resource: RESOURCE });

describe("M1: /token reads no more than its cap, so a padded refresh cannot skip replay detection", () => {
  it("answers 400 invalid_request to a body over the cap, touches no token, and still catches the unpadded replay", async () => {
    const g = await oauthLogin({ name: `audit-m1-${freshKey()}` });
    const r1 = await postToken(refreshFields(g.clientId, g.refresh));
    expect(r1.status).toBe(200);
    const t1 = (await r1.json()) as { access_token: string; refresh_token: string };

    // the first token again, padded past 8,192 bytes: the library read the whole form and accepted the previous token once
    // more (its one-generation grace) while the replay check, which looked only at short bodies, had been skipped
    const padded = await postToken({ ...refreshFields(g.clientId, g.refresh), pad: "a".repeat(9000) });
    expect(padded.status).toBe(400);
    expect(((await padded.json()) as { error: string }).error).toBe("invalid_request");
    // the live token, padded, is refused too and is not spent by it
    expect((await postToken({ ...refreshFields(g.clientId, t1.refresh_token), pad: "a".repeat(9000) })).status).toBe(400);
    expect((await get("/v1/whoami", t1.access_token)).status).toBe(200);

    // a body with no length header (a stream) is counted as it is read
    const text = `${new URLSearchParams(refreshFields(g.clientId, t1.refresh_token))}&pad=${"b".repeat(9000)}`;
    const stream = new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode(text)); c.close(); } });
    const streamed = await call("/token", { method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" }, body: stream, duplex: "half" } as RequestInit);
    expect(streamed.status).toBe(400);

    // exactly at the cap is still the library's to answer: the live token refreshes
    const base = new URLSearchParams(refreshFields(g.clientId, t1.refresh_token)).toString();
    const atCap = await call("/token", { method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" }, body: `${base}&pad=${"c".repeat(8192 - base.length - 5)}` });
    expect(atCap.status).toBe(200);

    // the unpadded replay of the first token still ends the grant
    const replay = await postToken(refreshFields(g.clientId, g.refresh));
    expect(replay.status).toBe(400);
    expect(((await replay.json()) as { error: string }).error).toBe("invalid_grant");
    expect((await get("/v1/whoami", t1.access_token)).status).toBe(401);
  });

  it("applies the cap to every token request, an authorization-code exchange included", async () => {
    const res = await postToken({ grant_type: "authorization_code", code: "x".repeat(9000), client_id: "c", redirect_uri: REDIRECT });
    expect(res.status).toBe(400);
    expect(((await res.json()) as { error: string }).error).toBe("invalid_request");
  });
});

describe("M2: the consent page names the app and where access goes, and a new redirect host is confirmed by typing it", () => {
  async function open(name: string, redirect: string) {
    const clientId = await registerClient(name, redirect);
    const { challenge } = await pkce();
    return openConsent(authorizeUrl(clientId, challenge, "read write", redirect));
  }
  const hostApproved = async (host: string) => (await sql((s) => s.exec(`SELECT 1 FROM approved_hosts WHERE host = ?`, host).toArray())).length > 0;

  it("shows the client name and the redirect host in large type, escaped", async () => {
    const page = await open(`Acme <b>Bank</b> "x"`, "https://show-host.example/cb");
    expect(page.status).toBe(200);
    expect(page.html).toContain(`<p class="big">${escapeHtml(`Acme <b>Bank</b> "x"`)}</p>`);
    expect(page.html).toContain(`<p class="big">show-host.example</p>`);
    expect(page.html).not.toContain("<b>Bank</b>");
    expect(page.html).toContain('name="confirm_host"');
  });

  it("refuses an approval without the host typed, or with another one, and spends no code and creates no device", async () => {
    await clearAttempts();
    await enrolTotp();
    const before = (await send("GET", "/admin/devices", { token: OWNER })).body.devices.length;
    for (const typed of ["", "   ", "other.example", "phish-host.example.evil.example"]) {
      const page = await open("Phish", "https://phish-host.example/cb");
      const res = await submitConsent(page, { confirm_host: typed });
      expect(res.status, `[${typed}]`).toBe(400);
      expect(res.headers.get("location")).toBeNull();
      expect(await res.text()).toContain("to confirm that access should be sent there");
    }
    expect((await send("GET", "/admin/devices", { token: OWNER })).body.devices.length).toBe(before);
    expect(await hostApproved("phish-host.example")).toBe(false);
    expect(Number((await totpRow())["last_step"])).toBe(0); // the helper rewinds the step before each try: none of them used a code

    // typed as shown (any case, spaces around) it goes through, and the host is remembered
    const ok = await submitConsent(await open("Phish", "https://phish-host.example/cb"), { confirm_host: " Phish-Host.Example " });
    expect(ok.status).toBe(302);
    expect(Number((await totpRow())["last_step"])).toBeGreaterThan(0); // only the approved attempt used a code
    expect(await hostApproved("phish-host.example")).toBe(true);
    expect((await events()).some((e) => e.event === "host" && e.detail.includes("phish-host.example"))).toBe(true);
  });

  it("does not ask again for a host approved before, but asks for another and for a loopback one every time", async () => {
    await clearAttempts();
    expect((await submitConsent(await open("First", "https://repeat-host.example/cb"), {})).status).toBe(302);
    const again = await open("Second app", "https://repeat-host.example/other");
    expect(again.html).not.toContain('name="confirm_host"');
    expect(again.html).toContain("You approved");
    expect((await submitConsent(again, { confirm_host: "" })).status).toBe(302);
    // another host is not covered
    const other = await open("Second app", "https://new-host.example/cb");
    expect(other.html).toContain('name="confirm_host"');
    expect((await submitConsent(other, { confirm_host: "" })).status).toBe(400);

    const loop = "http://127.0.0.1:8123/cb";
    expect((await submitConsent(await open("Local", loop), {})).status).toBe(302);
    expect(await hostApproved("127.0.0.1")).toBe(false);
    const loopAgain = await open("Local", loop);
    expect(loopAgain.html).toContain('name="confirm_host"');
    expect((await submitConsent(loopAgain, { confirm_host: "" })).status).toBe(400);
    await clearAttempts();
  });
});

describe("M3: a first enrolment needs the owner key alone; an enrolled seed is replaced only with a current code", () => {
  it("enrols with the owner key alone and no variable set, and the status answer carries no window field", async () => {
    await sql((s) => s.exec(`DELETE FROM totp`));
    const r = await send("POST", "/admin/totp/enroll", { token: OWNER });
    expect(r.status).toBe(200);
    const status = await send("GET", "/admin/totp", { token: OWNER });
    expect(Object.keys(status.body).sort()).toEqual(["enrolled", "key_configured", "pending"]); // still no seed
    expect((await send("GET", "/admin/totp", {})).status).toBe(401);
    expect((await send("POST", "/admin/totp/enroll", {})).status).toBe(401); // the owner key is still needed
  });

  it("restarts a pending seed with the owner key alone, and confirming finishes with the last seed shown", async () => {
    await sql((s) => s.exec(`DELETE FROM totp`));
    expect((await send("POST", "/admin/totp/enroll", { token: OWNER })).status).toBe(200);
    const sealed1 = (await totpRow())["pending"];
    const second = await send("POST", "/admin/totp/enroll", { token: OWNER });
    expect(second.status).toBe(200);
    expect((await totpRow())["pending"]).not.toBe(sealed1);
    await clearAttempts();
    const seed = b32decode(second.body.secret);
    expect((await send("POST", "/admin/totp/confirm", { token: OWNER, body: { code: await totpCode(seed, stepOf(Date.now())) } })).status).toBe(200);
    await enrolTotp();
    await sql((s) => s.exec(`UPDATE totp SET last_step = 0`));
    await clearAttempts();
  });

  it("does not let the owner key alone replace a readable active seed", async () => {
    await enrolTotp();
    const before = await totpRow();
    expect((await send("POST", "/admin/totp/enroll", { token: OWNER })).status).toBe(401);
    expect((await send("POST", "/admin/totp/enroll", { token: OWNER, headers: { "x-shapa-totp": "000000" } })).status).toBe(401);
    expect((await totpRow())["pending"]).toBe("");
    expect((await totpRow())["seed"]).toBe(before["seed"]);
    await clearAttempts();
  });

  it("replaces a readable active seed when a current code comes with it", async () => {
    await enrolTotp();
    await sql((s) => s.exec(`UPDATE totp SET last_step = 0`));
    await clearAttempts();
    const r = await send("POST", "/admin/totp/enroll", { token: OWNER, headers: { "x-shapa-totp": await codeAt() } });
    expect(r.status).toBe(200);
    expect((await totpRow())["pending"]).not.toBe("");
    await enrolTotp(); // back to the RFC seed for the other tests
    await sql((s) => s.exec(`UPDATE totp SET last_step = 0`));
    await clearAttempts();
  });

  it("leaves one live pending seed after two racing first enrolments: a loser is refused or replaced, never both kept", async () => {
    await sql((s) => s.exec(`DELETE FROM totp`));
    const both = await Promise.all([send("POST", "/admin/totp/enroll", { token: OWNER }), send("POST", "/admin/totp/enroll", { token: OWNER })]);
    expect(both.map((r) => r.status).every((s) => s === 200 || s === 409)).toBe(true);
    const shown = both.filter((r) => r.status === 200).map((r) => r.body.secret as string);
    expect(shown.length).toBeGreaterThan(0);
    expect(await sql((s) => s.exec(`SELECT seed FROM totp`).toArray())).toEqual([{ seed: "" }]);
    // only one of the seeds shown can finish the enrolment; the other was overwritten before its holder confirmed
    await clearAttempts();
    const outcomes: number[] = [];
    for (const secret of shown) {
      outcomes.push((await send("POST", "/admin/totp/confirm", { token: OWNER, body: { code: await totpCode(b32decode(secret), stepOf(Date.now())) } })).status);
      await clearAttempts();
    }
    expect(outcomes.filter((s) => s === 200)).toHaveLength(1);
    await enrolTotp();
    await sql((s) => s.exec(`UPDATE totp SET last_step = 0`));
    await clearAttempts();
  });
});

describe("M4: an attempt is counted before the code is checked, so a parallel burst gets at most the limit", () => {
  it("lets 5 of 12 parallel wrong codes from different addresses be judged, and refuses the rest", async () => {
    await clearAttempts();
    await freshTotp();
    const burst = await Promise.all(Array.from({ length: 12 }, () => wrongFrom(ip())));
    expect(burst.filter((r) => r.status === 401)).toHaveLength(5);
    expect(burst.filter((r) => r.status === 429)).toHaveLength(7);
    expect(Number((await totpRow())["day_fails"])).toBe(5);
    await clearAttempts();
  });

  it("does the same from one address", async () => {
    await clearAttempts();
    await freshTotp();
    const mine = ip();
    const burst = await Promise.all(Array.from({ length: 12 }, () => wrongFrom(mine)));
    expect(burst.filter((r) => r.status === 401)).toHaveLength(5);
    expect(burst.filter((r) => r.status === 429)).toHaveLength(7);
    await clearAttempts();
  });

  it("takes a right code's attempt back: the fifth try being right locks nobody out", async () => {
    await clearAttempts();
    await freshTotp();
    const mine = ip();
    for (let i = 0; i < 4; i++) expect((await wrongFrom(mine)).status).toBe(401);
    const right = await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await codeAt(), "cf-connecting-ip": mine }, body: { name: "fifth", scopes: ["read"] } });
    expect(right.status).toBe(201);
    const row1 = await totpRow();
    expect([row1["strikes"], row1["locked_until"], row1["day_fails"]]).toEqual([0, 0, 4]);
    await clearAttempts();
  });
});

describe("L5: the lock grows each time it is reached, and a daily cap bounds the whole Worker", () => {
  const batch = async (n = 5) => { for (let i = 0; i < n; i++) expect((await wrongFrom(ip())).status).toBe(401); };
  const expire = () => sql((s) => s.exec(`UPDATE totp SET locked_until = 1`));

  it("locks 15 minutes, then 1 hour, then 4 hours, then 24 hours", async () => {
    await clearAttempts();
    await freshTotp();
    const waits: number[] = [];
    for (let i = 0; i < 3; i++) {
      await batch();
      const locked = await wrongFrom(ip());
      expect(locked.status).toBe(429);
      waits.push(retryAfter(locked));
      await expire();
    }
    expect(waits[0]).toBeGreaterThan(800); expect(waits[0]).toBeLessThanOrEqual(900);
    expect(waits[1]).toBeGreaterThan(3500); expect(waits[1]).toBeLessThanOrEqual(3600);
    expect(waits[2]).toBeGreaterThan(14300); expect(waits[2]).toBeLessThanOrEqual(14400);
    await sql((s) => s.exec(`UPDATE totp SET day_fails = 0, day_start = 0`)); // the daily cap is its own test
    await batch();
    const day = retryAfter(await wrongFrom(ip()));
    expect(day).toBeGreaterThan(86_000);
    expect(day).toBeLessThanOrEqual(86_400);
    // and a right code does not open a lock
    expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await codeAt(), "cf-connecting-ip": ip() }, body: { name: "locked", scopes: ["read"] } })).status).toBe(429);
    await clearAttempts();
  });

  it("forgets the steps after a week without a lock", async () => {
    await clearAttempts();
    await freshTotp();
    await sql((s) => s.exec(`UPDATE totp SET strikes = 3, strike_ts = ?`, Date.now() - 8 * DAY));
    await batch();
    expect(retryAfter(await wrongFrom(ip()))).toBeLessThanOrEqual(900);
    await clearAttempts();
  });

  it("stops at 20 wrong codes a day however the locks are got round, and a new day starts again", async () => {
    await clearAttempts();
    await freshTotp();
    for (let i = 0; i < 4; i++) {
      await batch();
      await sql((s) => s.exec(`UPDATE totp SET locked_until = 0, strikes = 0`)); // a lock that ran out, so only the daily cap is left
    }
    expect(Number((await totpRow())["day_fails"])).toBe(20);
    const capped = await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await codeAt(), "cf-connecting-ip": ip() }, body: { name: "capped", scopes: ["read"] } });
    expect(capped.status).toBe(429);
    expect(retryAfter(capped)).toBeGreaterThan(80_000);
    await sql((s) => s.exec(`UPDATE totp SET day_start = ?`, Date.now() - 25 * 3_600_000));
    expect((await send("POST", "/admin/devices", { token: OWNER, noTotp: true, headers: { "x-shapa-totp": await codeAt(), "cf-connecting-ip": ip() }, body: { name: "next-day", scopes: ["read"] } })).status).toBe(201);
    await clearAttempts();
  });
});

describe("L6: a new-place lapse keeps verified_at, so an old device is not purged by it", () => {
  it("refuses the device until it is verified, and neither a request nor the daily alarm revokes it", async () => {
    const d = await mintAll("audit-l6");
    await sql((s) => s.exec(`UPDATE devices SET created = ? WHERE id = ?`, isoAgo(100 * DAY), d.id));
    expect((await fromPlace(d.token, "DE", 64500)).status).toBe(200);
    const verifiedBefore = (await deviceRow(d.id))["verified_at"];
    expect(verifiedBefore).toMatch(/^\d{4}-/);

    expect((await fromPlace(d.token, "BR", 64500)).status).toBe(401);
    const after = await deviceRow(d.id);
    expect(after["verified_at"]).toBe(verifiedBefore);
    expect(after["lapsed"]).toBe(1);
    expect(after["pending_place"]).toBe("BR|64500");
    // the next request is refused for the place, not purged for being old
    const next = await fromPlace(d.token, "DE", 64500);
    expect(next.status).toBe(401);
    expect(((await next.json()) as { error: { message: string } }).error.message).toMatch(/new place/);
    await runInDurableObject(stub(), async (instance) => { await (instance as { alarm(): Promise<void> }).alarm(); });
    expect((await deviceRow(d.id))["revoked"]).toBeNull();
    expect((await events(d.id)).some((e) => e.event === "purge")).toBe(false);

    const listed = (await send("GET", "/admin/devices", { token: OWNER })).body.devices.find((x: { id: string }) => x.id === d.id);
    expect(listed).toMatchObject({ lapsed: true, pending_place: "BR|64500", verify_expires: null, verified_at: verifiedBefore });

    expect((await send("POST", `/admin/devices/${d.id}/reverify`, { token: OWNER, body: { place: "BR|64500" } })).status).toBe(200);
    const done = await deviceRow(d.id);
    expect([done["lapsed"], done["pending_place"]]).toEqual([0, ""]);
    expect((await fromPlace(d.token, "BR", 64500)).status).toBe(200);
  });
});

describe("L7: a re-verification accepts only the place the owner was shown", () => {
  it("is refused without the place or with another one, and a later place does not take the waiting one's seat", async () => {
    const d = await mintAll("audit-l7");
    expect((await fromPlace(d.token, "DE", 64500)).status).toBe(200);
    expect((await fromPlace(d.token, "BR", 64500)).status).toBe(401);
    const reverify = (body?: unknown) => send("POST", `/admin/devices/${d.id}/reverify`, { token: OWNER, ...(body === undefined ? {} : { body }) });

    const none = await reverify();
    expect(none.status).toBe(409);
    expect(none.body.error.message).toMatch(/new place/);
    expect((await reverify({ place: "DE|64500" })).status).toBe(409);
    expect((await reverify({ place: "x y" })).status).toBe(400);
    expect((await reverify({ place: "BR|64500", extra: 1 })).status).toBe(400);

    // the owner was shown BR; a request from CN meanwhile does not take its place, and is logged
    expect((await fromPlace(d.token, "CN", 1234)).status).toBe(401);
    expect((await deviceRow(d.id))["pending_place"]).toBe("BR|64500");
    expect((await events(d.id)).some((e) => e.event === "lapse" && e.detail.includes("CN|1234"))).toBe(true);

    // naming the place that waits accepts it, and only it
    expect((await reverify({ place: "BR|64500" })).status).toBe(200);
    expect((await fromPlace(d.token, "BR", 64500)).status).toBe(200);
    expect((await fromPlace(d.token, "DE", 64500)).status).toBe(200);
    expect((await fromPlace(d.token, "CN", 1234)).status).toBe(401);
    expect((await events(d.id)).find((e) => e.event === "verify")!.detail).toContain("accepted place BR|64500");
  });

  it("is refused when the place that waits is no longer the one the owner confirmed", async () => {
    const d = await mintAll("audit-l7-stale");
    expect((await fromPlace(d.token, "DE", 64500)).status).toBe(200);
    expect((await fromPlace(d.token, "BR", 64500)).status).toBe(401);
    const reverify = (place: string) => send("POST", `/admin/devices/${d.id}/reverify`, { token: OWNER, body: { place } });
    // the owner is shown BR; before they confirm, another session verifies it and the credential then turns up at CN
    expect((await reverify("BR|64500")).status).toBe(200);
    expect((await fromPlace(d.token, "CN", 1234)).status).toBe(401);
    expect((await deviceRow(d.id))["pending_place"]).toBe("CN|1234");
    const stale = await reverify("BR|64500");
    expect(stale.status).toBe(409);
    expect(stale.body.error.message).toMatch(/not the one you confirmed/);
    expect((await fromPlace(d.token, "CN", 1234)).status).toBe(401);
    expect((await reverify("CN|1234")).status).toBe(200);
    expect((await fromPlace(d.token, "CN", 1234)).status).toBe(200);
  });

  it("needs no place for a device whose check merely ran out", async () => {
    const d = await mintAll("audit-l7-interval");
    await ageDevice(d.id, 20 * DAY);
    expect((await get("/v1/whoami", d.token)).status).toBe(401);
    expect((await send("POST", `/admin/devices/${d.id}/reverify`, { token: OWNER })).status).toBe(200);
    expect((await get("/v1/whoami", d.token)).status).toBe(200);
  });
});
