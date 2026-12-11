// Devices: one row per credential holder (a minted token or one OAuth grant). Tokens are
// stored only as SHA-256 of their secret. The same table backs scope and wiki-allowlist checks
// and the failed-owner-key counter.

import { ApiError } from "./errors.js";
import { SCOPES, WIKI_KEY_RE, nowIso, type Scope } from "./records.js";
import { PLACES_MAX } from "./verify.js";
import { checkProfile, type Profile } from "./profiles.js";

/** What a device may read and write (hosted-reach.md, "Reach"): `full` is every device that passed the owner key and
 *  the second factor, an OAuth grant included; `baseline` is an explicit per-device setting (the consent page's box, or
 *  `reach: "baseline"` at mint) that reads stage 0 and writes notes, tasks, ideas and files. */
export const REACHES = ["full", "baseline"] as const;
export type Reach = (typeof REACHES)[number];

export interface Device {
  id: string;
  name: string;
  scopes: Scope[];
  wikis: string[] | null;
  source: "token" | "oauth";
  reach: Reach;
  created: string;
  last_seen: string;
  revoked: string | null;
  /** The last owner key + TOTP check for this device (empty: never). Server-side only: no request field sets it. */
  verified_at: string;
  client_id: string;
  /** A request came from a new place and withdrew the trust: refused until the owner verifies it again. verified_at is untouched. */
  lapsed: boolean;
  /** That new place (`country|asn`), which the owner's next verification must name to accept it. Empty when none waits. */
  pending_place: string;
  /** The owner's narrowing of this device (null: none, which is the default: every authenticated device has the reach its credential gives it). */
  profile: Profile | null;
}

/** What a stored profile that no longer reads back as a profile means: nothing at all is allowed (a damaged row never widens a device). */
const BROKEN_PROFILE: Profile = { name: "invalid", tools_allow: [], tools_deny: [], kinds: [], wikis: [], writes_per_hour: 0 };

function profileOf(raw: unknown): Profile | null {
  const text = String(raw ?? "");
  if (text === "") return null;
  try {
    const p = checkProfile(JSON.parse(text));
    return typeof p === "string" ? BROKEN_PROFILE : p;
  } catch {
    return BROKEN_PROFILE;
  }
}

export const FAIL_LIMIT = 5;
export const FAIL_WINDOW_MS = 15 * 60 * 1000;
const TOUCH_EVERY_MS = 60_000;

export function randomHex(bytes: number): string {
  const b = new Uint8Array(bytes);
  crypto.getRandomValues(b);
  return Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
}

/** Constant-time comparison of two strings (a length mismatch still walks the longer one). */
export function timingSafeEqualStr(a: string, b: string): boolean {
  const x = new TextEncoder().encode(a);
  const y = new TextEncoder().encode(b);
  let diff = x.length ^ y.length;
  const n = Math.max(x.length, y.length);
  for (let i = 0; i < n; i++) diff |= (x[i] ?? 0) ^ (y[i] ?? 0);
  return diff === 0;
}

export function validDeviceName(name: unknown): name is string {
  return typeof name === "string" && name.length >= 1 && name.length <= 64 && !/[\p{Cc}\p{Cf}\u2028\u2029]/u.test(name) && name.trim() === name;
}

export function validWikis(wikis: unknown): wikis is string[] | null {
  return wikis === null || (Array.isArray(wikis) && wikis.length <= 100 && wikis.every((w) => typeof w === "string" && WIKI_KEY_RE.test(w)));
}

/** write needs read, and delete needs both: a write-only device could still read through every
 *  response that echoes records. */
export function scopesCoherent(scopes: readonly string[]): boolean {
  return (!scopes.includes("write") || scopes.includes("read")) && (!scopes.includes("delete") || (scopes.includes("read") && scopes.includes("write")));
}

export function validScopes(scopes: unknown): scopes is Scope[] {
  return Array.isArray(scopes) && scopes.length >= 1 && scopes.every((s) => (SCOPES as readonly string[]).includes(s));
}

type Row = Record<string, SqlStorageValue>;

function fromRow(r: Row): Device {
  return {
    id: r["id"] as string,
    name: r["name"] as string,
    scopes: JSON.parse(r["scopes"] as string) as Scope[],
    wikis: r["wikis"] === null ? null : (JSON.parse(r["wikis"] as string) as string[]),
    source: r["source"] as "token" | "oauth",
    reach: r["reach"] === "baseline" ? "baseline" : "full",
    created: r["created"] as string,
    last_seen: r["last_seen"] as string,
    revoked: (r["revoked"] as string | null) ?? null,
    verified_at: r["verified_at"] as string,
    client_id: r["client_id"] as string,
    lapsed: Number(r["lapsed"]) === 1,
    pending_place: String(r["pending_place"] ?? ""),
    profile: profileOf(r["profile"]),
  };
}

export class Devices {
  constructor(private readonly sql: SqlStorage) {}

  /** A new device. It is created verified: a device only comes into being through the owner key and a second factor, at
   *  the consent page or at the admin mint. Its known places start empty and are learned from its first use (the place
   *  the owner consented from is not where a chat provider's servers call from). */
  create(d: { name: string; scopes: Scope[]; wikis: string[] | null; source: "token" | "oauth"; tokenHash: string; reach?: Reach; clientId?: string; profile?: Profile | null }): Device {
    const id = randomHex(8);
    const scopes = SCOPES.filter((s) => d.scopes.includes(s));
    const now = nowIso();
    this.sql.exec(
      `INSERT INTO devices (id, name, scopes, wikis, token_hash, source, reach, created, verified_at, client_id, places, profile) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
      id, d.name, JSON.stringify(scopes), d.wikis === null ? null : JSON.stringify([...new Set(d.wikis)]), d.tokenHash, d.source,
      d.reach ?? "full", now, now, d.clientId ?? "", "[]", d.profile ? JSON.stringify(d.profile) : "",
    );
    return this.get(id)!;
  }

  /** Set (or with null clear) the owner's narrowing of a device. False for an unknown id. */
  setProfile(id: string, profile: Profile | null): boolean {
    if (!this.get(id)) return false;
    this.sql.exec(`UPDATE devices SET profile = ? WHERE id = ?`, profile ? JSON.stringify(profile) : "", id);
    return true;
  }

  /** Stamp a device as verified now. The place that forced the check (`pending_place`) is accepted: the owner is saying it was them. */
  verified(id: string): void {
    const pending = String(this.sql.exec(`SELECT pending_place FROM devices WHERE id = ?`, id).toArray()[0]?.["pending_place"] ?? "");
    if (pending) this.learnPlace(id, pending);
    this.sql.exec(`UPDATE devices SET verified_at = ?, pending_place = '', lapsed = 0 WHERE id = ? AND revoked IS NULL`, nowIso(), id);
  }

  learnPlace(id: string, place: string): void {
    const known = this.places(id);
    if (!known.includes(place)) known.push(place);
    this.sql.exec(`UPDATE devices SET places = ? WHERE id = ?`, JSON.stringify(known.slice(-PLACES_MAX)), id);
  }

  /** Where this device is known from, `country|asn`. Empty means no place was ever recorded (nothing to compare with). */
  places(id: string): string[] {
    const r = this.sql.exec(`SELECT places FROM devices WHERE id = ?`, id).toArray()[0];
    try {
      const v: unknown = JSON.parse(String(r?.["places"] ?? "[]"));
      return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
    } catch {
      return [];
    }
  }

  /** Withdraw the trust (not the device): the next request must be verified again. Used when a request came from a new place.
   *  The time of the last check stays as it was: it is what the 90-day purge and the listing read. */
  lapse(id: string, place: string): void {
    this.sql.exec(`UPDATE devices SET lapsed = 1, pending_place = ? WHERE id = ?`, place, id);
  }

  /** Every live device, or the live ones of one OAuth client. */
  live(clientId?: string): Device[] {
    return this.list().filter((d) => !d.revoked && (clientId === undefined || d.client_id === clientId));
  }

  get(id: string): Device | null {
    const r = this.sql.exec(`SELECT * FROM devices WHERE id = ?`, id).toArray()[0];
    return r ? fromRow(r) : null;
  }

  list(): Device[] {
    return this.sql.exec(`SELECT * FROM devices ORDER BY created, id`).toArray().map(fromRow);
  }

  /** Mark revoked (idempotent). Returns false for an unknown id. */
  revoke(id: string): boolean {
    const d = this.get(id);
    if (!d) return false;
    if (!d.revoked) this.sql.exec(`UPDATE devices SET revoked = ?, token_hash = '' WHERE id = ?`, nowIso(), id);
    return true;
  }

  /** The live device for a request, or null when unknown or revoked. Refreshes `last_seen` at most once a minute. */
  active(id: string): Device | null {
    const d = this.get(id);
    if (!d || d.revoked) return null;
    const now = Date.now();
    if (!d.last_seen || now - Date.parse(d.last_seen) >= TOUCH_EVERY_MS) {
      const ts = nowIso();
      this.sql.exec(`UPDATE devices SET last_seen = ? WHERE id = ?`, ts, id);
      d.last_seen = ts;
    }
    return d;
  }

  /** Check a presented token secret (already hashed by the caller) against the stored hash. */
  verify(id: string, secretHash: string): Device | null {
    const r = this.sql.exec(`SELECT token_hash FROM devices WHERE id = ? AND source = 'token'`, id).toArray()[0];
    const stored = (r?.["token_hash"] as string | undefined) ?? "";
    // Always compare, even when the device is unknown, so timing does not reveal which ids exist.
    const same = timingSafeEqualStr(stored || "0".repeat(64), secretHash);
    if (!r || !stored || !same) return null;
    return this.active(id);
  }

  // --- failed owner-key attempts --------------------------------------------------------------

  /** Seconds to wait when this IP has used up its failures, else 0. */
  blockedFor(ip: string): number {
    const now = Date.now();
    this.sql.exec(`DELETE FROM attempts WHERE ts < ?`, now - FAIL_WINDOW_MS);
    const rows = this.sql.exec(`SELECT ts FROM attempts WHERE ip = ? ORDER BY ts`, ip).toArray();
    if (rows.length < FAIL_LIMIT) return 0;
    const oldest = rows[rows.length - FAIL_LIMIT]!["ts"] as number;
    return Math.max(1, Math.ceil((oldest + FAIL_WINDOW_MS - now) / 1000));
  }

  /** Count an attempt now and return its row, so a success can take that one back. */
  recordAttempt(key: string): number {
    return Number(this.sql.exec(`INSERT INTO attempts (ip, ts) VALUES (?, ?) RETURNING rowid AS n`, key, Date.now()).one()["n"]);
  }

  /** Take one counted attempt back (it was a success, or the server's fault). */
  forgetAttempt(row: number): void {
    this.sql.exec(`DELETE FROM attempts WHERE rowid = ?`, row);
  }

  /** How many attempts under this key are inside the window. */
  attemptsIn(key: string): number {
    this.sql.exec(`DELETE FROM attempts WHERE ts < ?`, Date.now() - FAIL_WINDOW_MS);
    return Number(this.sql.exec(`SELECT COUNT(*) AS n FROM attempts WHERE ip = ?`, key).one()["n"]);
  }
}

// --- checks the store applies to every operation ---------------------------------------------

export function needScope(d: Device, scope: Scope): void {
  if (!d.scopes.includes(scope)) throw new ApiError("forbidden", `this device lacks the ${scope} scope`);
}

export function wikiAllowed(d: Device, wiki: string): boolean {
  return d.wikis === null || d.wikis.includes(wiki);
}

export function needWiki(d: Device, wiki: string): void {
  if (!wikiAllowed(d, wiki)) throw new ApiError("forbidden", `this device may not use wiki ${wiki}`);
}
