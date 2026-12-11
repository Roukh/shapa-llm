// The second factor: TOTP (RFC 6238, which is RFC 4226's HOTP over a time step). SHA-1, 6 digits, 30 s step,
// a 20-byte seed, the current step and one either side accepted, a step already used never accepted again.
// The seed is stored only AES-GCM encrypted under the Worker secret SHAPA_TOTP_KEY (RFC 6238 s5.1: the key at
// rest is protected), is returned once when enrolled and never appears in a response, a log or an event.
//
// Pure functions: the single-use rule (the last accepted step) and the failure limits live in store.ts, where one
// Durable Object serialises them.

import { timingSafeEqualStr } from "./devices.js";

export const TOTP_HEADER = "x-shapa-totp";
export const TOTP_KEY_MIN = 32;
export const TOTP_STEP_SECONDS = 30;
export const TOTP_DIGITS = 6;
export const TOTP_SEED_BYTES = 20;
/** A code is valid for the step it was made in and this many steps either side (clock drift). */
export const TOTP_DRIFT_STEPS = 1;
/** Wrong codes per 15 minutes across every address before the second factor locks (a counter that spans sessions). */
export const TOTP_SEED_FAIL_LIMIT = 5;
/** Each time that limit is reached the lock lasts longer: 15 minutes, 1 hour, 4 hours, then 24 hours for every one after. */
export const TOTP_LOCK_STEPS_MS = [15 * 60_000, 3_600_000, 4 * 3_600_000, 24 * 3_600_000];
/** The lock steps are forgotten (the next lock is the first) after this long without one. */
export const TOTP_STRIKE_DECAY_MS = 7 * 86_400_000;
/** The most failed or unanswered attempts per rolling 24 hours for the whole Worker, whatever the address and the lock steps:
 *  about 20 guesses a day at most, where the plain 5-per-15-minutes limit alone would allow about 480. */
export const TOTP_DAILY_FAIL_CAP = 20;

const B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
const enc = new TextEncoder();

export function base32(bytes: Uint8Array): string {
  let bits = 0;
  let value = 0;
  let out = "";
  for (const b of bytes) {
    value = (value << 8) | b;
    bits += 8;
    while (bits >= 5) {
      out += B32[(value >>> (bits - 5)) & 31];
      bits -= 5;
    }
  }
  if (bits > 0) out += B32[(value << (5 - bits)) & 31];
  return out;
}

export const hex = (b: Uint8Array): string => Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
export const unhex = (s: string): Uint8Array => Uint8Array.from(s.match(/../g) ?? [], (h) => parseInt(h, 16));

export const stepOf = (nowMs: number): number => Math.floor(nowMs / 1000 / TOTP_STEP_SECONDS);

/** The code of one step (RFC 4226 s5.3: HMAC-SHA-1 of the big-endian counter, dynamic truncation). */
export async function totpCode(seed: Uint8Array, step: number): Promise<string> {
  const counter = new Uint8Array(8);
  new DataView(counter.buffer).setBigUint64(0, BigInt(step));
  const key = await crypto.subtle.importKey("raw", seed, { name: "HMAC", hash: "SHA-1" }, false, ["sign"]);
  const mac = new Uint8Array(await crypto.subtle.sign("HMAC", key, counter));
  const off = mac[19]! & 0x0f;
  const bin = ((mac[off]! & 0x7f) << 24) | (mac[off + 1]! << 16) | (mac[off + 2]! << 8) | mac[off + 3]!;
  return String(bin % 10 ** TOTP_DIGITS).padStart(TOTP_DIGITS, "0");
}

/** What a person types, normalised: digits only (a space or dash between the halves is allowed), exactly six. */
export function cleanCode(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const s = raw.replace(/[\s-]/g, "");
  return /^\d{6}$/.test(s) ? s : null;
}

/** The step a code belongs to within the drift window, or null. All of the window's codes are compared, none
 *  returns early, so how many digits were right is not observable by timing. */
export async function matchStep(seed: Uint8Array, code: string, nowMs: number): Promise<number | null> {
  const now = stepOf(nowMs);
  let hit: number | null = null;
  for (let s = now - TOTP_DRIFT_STEPS; s <= now + TOTP_DRIFT_STEPS; s++) {
    if (timingSafeEqualStr(await totpCode(seed, s), code) && hit === null) hit = s;
  }
  return hit;
}

export function otpauthUri(secretB32: string, account: string, issuer = "shapa"): string {
  const label = encodeURIComponent(`${issuer}:${account}`);
  return `otpauth://totp/${label}?secret=${secretB32}&issuer=${encodeURIComponent(issuer)}&algorithm=SHA1&digits=${TOTP_DIGITS}&period=${TOTP_STEP_SECONDS}`;
}

export const totpKeyConfigured = (env: { SHAPA_TOTP_KEY?: string }): boolean => typeof env.SHAPA_TOTP_KEY === "string" && env.SHAPA_TOTP_KEY.length >= TOTP_KEY_MIN;

async function aesKey(secret: string): Promise<CryptoKey> {
  const raw = await crypto.subtle.digest("SHA-256", enc.encode(`shapa-totp-seed-v1\n${secret}`));
  return crypto.subtle.importKey("raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]);
}

/** A fresh 20-byte seed. */
export const newSeed = (): Uint8Array => crypto.getRandomValues(new Uint8Array(TOTP_SEED_BYTES));

/** `nonce:ciphertext`, hex. */
export async function sealSeed(secret: string, seed: Uint8Array): Promise<string> {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv, additionalData: enc.encode("totp") }, await aesKey(secret), seed));
  return `${hex(iv)}:${hex(ct)}`;
}

/** The seed, or null when the stored text is not a seal made under this secret (a changed key, a damaged row). */
export async function openSeed(secret: string, sealed: string): Promise<Uint8Array | null> {
  const m = /^([0-9a-f]{24}):([0-9a-f]+)$/.exec(sealed);
  if (!m) return null;
  try {
    const pt = await crypto.subtle.decrypt({ name: "AES-GCM", iv: unhex(m[1]!), additionalData: enc.encode("totp") }, await aesKey(secret), unhex(m[2]!));
    return new Uint8Array(pt);
  } catch {
    return null;
  }
}
