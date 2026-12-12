// The one Durable Object (name "main"): the single writer for every wiki, record, device and
// failed-attempt counter. REST routes and MCP tools both call these methods, so each
// operation has one implementation. Every method re-resolves the calling device from its
// credential, so a revoked device is refused on its next request, and returns `Out<T>` because
// Durable Object RPC does not carry custom error classes.
//
// Every operation runs through `act`: it hands the work the caller's VIEW of the store (the
// unfiltered root only for the owner's admin methods), so what a baseline device may read is
// decided in one place and a new operation cannot forget it.

import { DurableObject } from "cloudflare:workers";
import { type AuditEvent, Events } from "./audit.js";
import { type CallOutcome, type CallRow, Calls } from "./calls.js";
import { type DeliveryMark, Sessions, idleLimitMs } from "./sessions.js";
import { type Device, Devices, type Reach, needWiki, scopesCoherent, validDeviceName, validScopes, validWikis, wikiAllowed } from "./devices.js";
import { ApiError, type ErrorCode, fail, run, type Out } from "./errors.js";
import type { ReqMeta } from "./meta.js";
import { TOTP_DAILY_FAIL_CAP, TOTP_LOCK_STEPS_MS, TOTP_SEED_FAIL_LIMIT, TOTP_STRIKE_DECAY_MS, base32, cleanCode, matchStep, newSeed, openSeed, sealSeed, totpKeyConfigured } from "./totp.js";
import { DAY_MS, LAPSED_MESSAGE, PLACE_MESSAGE, PURGE_AFTER_DAYS, REFRESH_MAX_AGE_S, reverifyDays } from "./verify.js";
import * as focus from "./focus.js";
import { FRESH_BUDGET, composeInstructions, stageZeroDigest, type Composed, type ReloadTrigger } from "./instructions.js";
import { type SegmentRole, composeSegment } from "./segment.js";
import * as skills from "./skills.js";
import * as workflows from "./workflows.js";
import * as scopeload from "./scopeload.js";
import type { SkillMatch } from "./skillmatch.js";
import * as ledger from "./ledger.js";
import { type Filed, fileCorrection } from "./corrections.js";
import * as projectApi from "./projectapi.js";
import * as tagApi from "./tagapi.js";
import * as tasks from "./tasks.js";
import { denyBaseline, isAgent } from "./reach.js";
import { type Profile, TOOL_NAMES, fromSpec, isWriteTool, narrowWikis, profileKinds, toolAllowed } from "./profiles.js";
import { type CreateIn, type Kind, type PatchIn, type RecordWire, type Scope, type SyncResponseOut, nowIso } from "./records.js";
import { Repo } from "./repo.js";
import { migrate } from "./schema.js";
import { search, getAcross } from "./search.js";
import { serialBundle } from "./serial.js";
import { sync } from "./sync.js";
import { listWikis, putWiki, removeWiki, type WikiBatchResult, type WikiInfo, type WikiRemoved } from "./wikis.js";
import { mergeLoadProblem, mergeWiki, type MergeSummary } from "./wikimerge.js";

/** What the Worker knows about a caller: a device id, the hashed token secret for device tokens, and where the request
 *  came from (the audit log, and the new-place check). */
export interface Cred {
  device: string;
  secretHash?: string;
  meta?: ReqMeta;
  /** The MCP tool this call is (set only by mcp.ts, which is trusted code, never read from a request). A REST route has none and
   *  is judged under the nearest tool's name (the `op` each store method passes to `act`). */
  tool?: string;
}

export const STORE_NAME = "main";
const NO_META: ReqMeta = { ip: "unknown", country: "", asn: "", ua: "" };
/** The key the second factor's failure run is counted under, across every address (an address is never this). */
const SEED_KEY = "totp:seed";
const placeOf = (m: ReqMeta): string => (m.country || m.asn ? `${m.country}|${m.asn}` : "");
/** What an operation tells `act` beyond its answer: a `session_start`'s composed text, so `act` can account for what it carried (J319). */
interface ActNote {
  /** What a `session_start` composed, when it is a delivery of stage 0 (a start, or a later page of an asked reload). */
  composed?: Composed;
  /** A later page of a start that is already open: it is no new session. */
  continued?: boolean;
  /** The rule number an asked reload page continues after (`after: "R12"` is 12): where that page starts in stage 0. */
  after?: number;
}

/** What the first transaction of a code check counted, so the check can take it back. */
interface Counted {
  sealed: string;
  ipRow: number;
  seedRow: number;
  /** The lock this attempt set when it was the one to reach the limit (0: none), and what the lock fields were before. */
  mine: number;
  prev: { strikes: number; strikeTs: number; lockedUntil: number };
}

type Gate = { ok: true; d: Device } | { ok: false; code: ErrorCode; message: string; headers?: Record<string, string> };
/** What `admit` decides: the device as the call may use it (with the session the skill gate holds for it), or the refusal and how the call log words it. */
type Admit = { ok: true; d: Device; session: string; gated: boolean } | { ok: false; code: ErrorCode; message: string; outcome: CallOutcome; headers?: Record<string, string>; session?: string };

/** The one write tool the skill gate never holds back: a correction is the operator's words and must always reach the learning loop. */
const GATE_EXEMPT_TOOL = "correction";
export const SKILL_GATE_REFUSAL =
  "skill gate: writes wait until `skill_match` has run in this session. Call `skill_match` with the task you are about to do, read the skills it returns, then retry. A new `session_start` begins a new session and needs its own `skill_match`.";

/** A device as listed to the owner: the row plus when its verification runs out. */
export type DeviceListing = Device & { verify_expires: string | null };

/** One pair's outcome in a merge: `dry_run` (counts only, nothing written), `merged` (committed; `removed` is set when the copy was
 *  removed, else `message` says why not), `not_found`, `refused` (the global wiki, a wiki a repo node names without force, a record a
 *  gate refuses) or `error` (rolled back). */
export interface WikiMergeResult extends Partial<Omit<MergeSummary, "src" | "dst">> {
  src: string;
  into: string;
  dry_run: boolean;
  status: "dry_run" | "merged" | "not_found" | "refused" | "error";
  removed?: { records: number; node: boolean };
  message?: string;
}

const RELOAD_LOG_PER_MINUTE = 30;
/** The window of a profile's `writes_per_hour`: a sliding hour. */
const WRITE_WINDOW_MS = 3_600_000;

export class ShapaStore extends DurableObject<Env> {
  /** The unfiltered store. Operations never read it directly: they take the view of the device they serve (`act`). */
  private readonly root: Repo;
  private readonly devices: Devices;
  private readonly events: Events;
  private readonly calls: Calls;
  private readonly sessions: Sessions;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    this.root = new Repo(ctx.storage.sql);
    this.devices = new Devices(ctx.storage.sql);
    this.events = new Events(ctx.storage.sql);
    this.calls = new Calls(ctx.storage.sql);
    this.sessions = new Sessions(ctx.storage.sql, idleLimitMs(env as { SHAPA_SESSION_IDLE_SECONDS?: unknown }));
    ctx.blockConcurrencyWhile(async () => {
      migrate(ctx.storage.sql);
      if ((await ctx.storage.getAlarm()) === null) await ctx.storage.setAlarm(Date.now() + DAY_MS);
    });
  }

  /** One atomic unit: an ApiError anywhere inside rolls the whole request back. */
  private tx<T>(fn: () => T): Out<T> {
    return run(() => this.ctx.storage.transactionSync(fn));
  }

  private get reverifyMs(): number {
    return reverifyDays(this.env as { SHAPA_REVERIFY_DAYS?: unknown }) * DAY_MS;
  }

  /** The credential's device, if it is live, verified recently and not from a place it was never seen at. The checks'
   *  own writes (a lapse, a revocation, a log line) must survive a refusal, so this returns the refusal as data: it is
   *  never thrown from inside a transaction that would roll them back. */
  private gate(cred: Cred): Gate {
    const d = cred.secretHash !== undefined ? this.devices.verify(cred.device, cred.secretHash) : this.devices.active(cred.device);
    if (!d) return { ok: false, code: "unauthorized", message: "unknown or revoked credential" };
    const meta = cred.meta ?? NO_META;
    const now = Date.now();
    const verified = Date.parse(d.verified_at);
    const trustedSince = Number.isFinite(verified) ? verified : Date.parse(d.created);
    if (now - trustedSince > PURGE_AFTER_DAYS * DAY_MS) {
      this.devices.revoke(d.id);
      this.events.add("purge", d.id, meta, `unverified for ${PURGE_AFTER_DAYS} days`);
      return { ok: false, code: "unauthorized", message: "unknown or revoked credential" };
    }
    if (!Number.isFinite(verified) || now - verified > this.reverifyMs) {
      if (!this.events.recent(d.id, "lapse", 3_600_000)) this.events.add("lapse", d.id, meta, Number.isFinite(verified) ? `verified ${d.verified_at}` : "never verified");
      return { ok: false, code: "unauthorized", message: LAPSED_MESSAGE };
    }
    const place = placeOf(meta);
    if (d.lapsed) {
      // The place that withdrew the trust stays the one waiting for approval: a later request from elsewhere cannot swap it
      // under the owner who is looking at it. It is logged (once an hour).
      if (place && place !== d.pending_place && !this.events.recent(d.id, "lapse", 3_600_000)) this.events.add("lapse", d.id, meta, `another place ${place} while ${d.pending_place || "a check"} waits`);
      return { ok: false, code: "unauthorized", message: PLACE_MESSAGE };
    }
    if (place && (this.env as { SHAPA_PLACE_CHECK?: string }).SHAPA_PLACE_CHECK !== "0") {
      const known = this.devices.places(d.id);
      if (known.length === 0) this.devices.learnPlace(d.id, place); // the first place a credential is used from is where it is known from
      else if (!known.includes(place)) {
        this.devices.lapse(d.id, place);
        this.events.add("anomaly", d.id, meta, `new place ${place}; known ${known.join(" ")}`);
        return { ok: false, code: "unauthorized", message: PLACE_MESSAGE };
      }
    }
    return { ok: true, d };
  }

  /** The device's profile, for the MCP server to list only the tools it offers (null: none). A pure read: the call itself is judged again by `act`. */
  toolPolicy(cred: Cred): Out<Profile | null> {
    const a = this.authenticate(cred);
    return a.ok ? { ok: true, value: a.value.profile } : a;
  }

  private authenticate(cred: Cred): Out<Device> {
    const g = this.ctx.storage.transactionSync(() => this.gate(cred));
    return g.ok ? { ok: true, value: g.d } : { ok: false, code: g.code, message: g.message };
  }

  /** The device as this call may use it, or the refusal. The device's profile (the owner's narrowing, never a default) is
   *  applied here, once, for every operation: a tool it may not call is refused, its wiki list is cut to the profile's, and the
   *  kinds it may write are held by the view (`Repo.restrict`). The refusal is data: it must not roll back its own log line. */
  private admit(d: Device, tool: string, cost: number): Admit {
    const p = d.profile;
    if (!toolAllowed(p, tool)) {
      return { ok: false, code: "forbidden", outcome: "denied", message: `this device's profile ${JSON.stringify(p!.name)} does not allow the tool ${JSON.stringify(tool)}` };
    }
    // The skill gate (J262): an agent device's writes wait for `skill_match` in its current session. Checked before the quota, so a
    // refused write spends none of it.
    const gated = this.gateOn(d);
    let session = "";
    if (gated) {
      const now = Date.now();
      const s = this.sessions.live(d.id, now);
      if (s) {
        session = s.id;
        this.sessions.touch(d.id, s, now);
      }
      if (isWriteTool(tool) && tool !== GATE_EXEMPT_TOOL && !(s && this.sessions.satisfied(s, now))) {
        return { ok: false, code: "forbidden", outcome: "gate", session, message: SKILL_GATE_REFUSAL };
      }
    }
    if (p !== null && p.writes_per_hour !== null && isWriteTool(tool)) {
      const wait = this.takeWrite(d.id, p.writes_per_hour, cost);
      if (wait > 0) {
        return {
          ok: false, code: "rate_limited", outcome: "quota", headers: { "Retry-After": String(wait) },
          message: p.writes_per_hour === 0
            ? `this device's profile ${JSON.stringify(p.name)} allows no writes`
            : `this device's profile ${JSON.stringify(p.name)} allows ${p.writes_per_hour} writes an hour and they are used: try again in ${wait} seconds`,
        };
      }
    }
    return { ok: true, session, gated, d: p === null ? d : { ...d, wikis: narrowWikis(d.wikis, p) } };
  }

  /** Whether the skill gate holds this device: an agent device (an OAuth grant, or a baseline one), unless the Worker is run with
   *  `SHAPA_SKILL_GATE=0`. The operator's own device token is never gated. */
  private gateOn(d: Device): boolean {
    return isAgent(d) && (this.env as { SHAPA_SKILL_GATE?: string }).SHAPA_SKILL_GATE !== "0";
  }

  /** Count one write attempt of this device against its hourly cap, in the transaction that admits it (so a burst of parallel
   *  calls is counted one by one: the Durable Object runs this synchronously). Returns 0 when the attempt is counted, else the
   *  seconds until the oldest write of the hour falls out of it. An attempt counts when it is made, whether the write then
   *  succeeds or is refused for another reason, so a flood of failing writes spends the quota too. A refused attempt writes no row.
   *  `cost` is how many writes the call is: a sync of N ops is N, taken whole or not at all (one call must not carry a thousand
   *  records for the price of one). */
  private takeWrite(device: string, cap: number, cost: number): number {
    const sql = this.ctx.storage.sql;
    const now = Date.now();
    sql.exec(`DELETE FROM write_log WHERE device = ? AND ts <= ?`, device, now - WRITE_WINDOW_MS);
    if (cap === 0) return WRITE_WINDOW_MS / 1000;
    const rows = sql.exec(`SELECT ts FROM write_log WHERE device = ? ORDER BY ts LIMIT 1`, device).toArray();
    const used = Number(sql.exec(`SELECT COALESCE(SUM(n), 0) AS n FROM write_log WHERE device = ?`, device).one()["n"]);
    if (used + cost > cap) return Math.max(1, Math.ceil((Number(rows[0]?.["ts"] ?? now) + WRITE_WINDOW_MS - now) / 1000));
    sql.exec(`INSERT INTO write_log (device, ts, n) VALUES (?, ?, ?)`, device, now, cost);
    return 0;
  }

  /** One operation as one device, in one transaction, through that device's view of the store. `op` is the tool this store
   *  method is when no MCP tool named it: what a profile's tool lists are matched against. */
  private act<T>(cred: Cred, op: string, about: string, fn: (repo: Repo, d: Device, note: ActNote) => T, cost = 1): Out<T> {
    const tool = cred.tool !== undefined && TOOL_NAMES.includes(cred.tool) ? cred.tool : op;
    const meta = cred.meta ?? NO_META;
    const g = this.ctx.storage.transactionSync((): Admit | Extract<Gate, { ok: false }> => {
      const a = this.gate(cred);
      if (!a.ok) return a;
      const r = this.admit(a.d, tool, cost);
      if (!r.ok) this.calls.add({ device: a.d.id, tool, wiki: about, outcome: r.outcome, code: r.code, detail: r.message, ...(r.session ? { session: r.session } : {}) }, meta);
      return r;
    });
    if (!g.ok) return { ok: false, code: g.code, message: g.message, ...(g.headers ? { headers: g.headers } : {}) };
    const d = g.d;
    const repo = this.root.view(d.reach).restrict(profileKinds(d.profile), d.profile?.name ?? "");
    const note: ActNote = {};
    const out = this.tx(() => fn(repo, d, note));
    // The call is logged once it has ended, apart from its own transaction: a refusal rolls that back, and the log line must stay.
    // The same step moves the skill gate: a session_start begins a new session, a skill_match that succeeded marks the session matched.
    // And the bot's freshness (J319): a session_start hands over the stage-0 rules itself, so the session is marked delivered; any other
    // MCP call from a session owed the rules (changed, new or idle) carries them, once.
    let fresh: { text: string; undo: DeliveryMark } | undefined;
    this.ctx.storage.transactionSync(() => {
      let session = g.session;
      if (g.gated && out.ok) {
        const now = Date.now();
        if (tool === "session_start" && note.continued) {
          // A later page of a start that is already open: the session, its skill match and its scopes stay. A page of an asked reload carries
          // more of stage 0, which moves the session's cursor on when it continues what the session holds; a page of a full or segment start
          // carries no stage 0.
          const live = this.sessions.live(d.id, now);
          const s = live ?? this.sessions.open(d.id, now);
          session = s.id;
          if (note.composed) this.settle(d.id, stageZeroDigest(repo), note.composed, note.after ?? 0);
        } else if (tool === "session_start") {
          session = this.sessions.open(d.id, now).id;
          // The start is the delivery, but only the part of it that was not cut: a cut start leaves the rest owed from its cursor.
          if (note.composed) this.settle(d.id, stageZeroDigest(repo), note.composed, 0);
        } else {
          if (tool === "skill_match") session = this.sessions.matched(d.id, now).id;
          // Only an MCP call can carry the block (a REST reply has nowhere to put it), so only one may spend it.
          if (cred.tool !== undefined && TOOL_NAMES.includes(cred.tool)) fresh = this.owedStageZero(repo, d, now, meta);
        }
      }
      this.calls.add({ device: d.id, tool, wiki: about, outcome: out.ok ? "ok" : "error", ...(out.ok ? {} : { code: out.code, detail: out.message }), ...(session ? { session } : {}) }, meta);
    });
    return out.ok && fresh !== undefined ? { ...out, fresh } : out;
  }

  /** The reload text when this device's session holds an older stage-0 digest than the store's (stage 0 changed, no rules handed over yet, the
   *  session went idle and is a new one, or the last delivery was cut), through the view `act` made; else undefined. The session is marked
   *  delivered only when nothing was left out: a cut delivery stays owed and the next call carries the rest, never a rule it already carried.
   *  One indexed read per call. A re-delivery inside a live session touches neither its skill match nor its scopes: the block names the
   *  scope_load calls to redo. */
  private owedStageZero(repo: Repo, d: Device, now: number, meta: ReqMeta): { text: string; undo: DeliveryMark } | undefined {
    // A device that cannot read is owed nothing it could be shown: compose would refuse it on every call, so do not try.
    if (!d.scopes.includes("read")) return undefined;
    const digest = stageZeroDigest(repo);
    const live = this.sessions.live(d.id, now);
    const s = live ?? this.sessions.open(d.id, now);
    if (s.stage0 === digest) return undefined;
    // A hand-over in progress under this very digest continues after its cursor; any other owed call (a new session, stage 0 changed) starts at the first rule.
    const resuming = live !== null && s.drain === digest && s.cursor > 0;
    const why = !live ? "start" : resuming ? "rest" : "rules";
    const past = resuming ? s.cursor : 0;
    const r = run(() => composeInstructions(repo, d, { budget: FRESH_BUDGET, reload: why, gate: true, scopes: s.scopes, past }));
    if (!r.ok) return undefined; // a device that cannot read is owed nothing it could be shown
    this.settle(d.id, digest, r.value, past);
    this.logReload(d, meta, why, "", r.value);
    // The delivery is marked now, so a batch of calls carries it once, and handed back with the way to take it back: the MCP layer calls
    // `undoDelivery` when the block does not go out with a successful result, so a tool that fails after its store call spends nothing (J344).
    const undo = this.sessions.mark(d.id, s.id, { stage0: s.stage0, cursor: s.cursor, drain: s.drain });
    return undo ? { text: r.value.text, undo } : undefined;
  }

  /** Take back a delivery whose block never went out (the tool errored after its store call): the session is owed it again. It acts only on
   *  the authenticated device's own row, and only while that row is still as the delivery left it. */
  undoDelivery(cred: Cred, mark: DeliveryMark): Out<true> {
    const a = this.authenticate(cred);
    if (!a.ok) return a;
    this.sessions.undo(a.value.id, mark);
    return { ok: true, value: true };
  }

  /** Account for a delivery that started after rule number `from`: all of stage 0 is held (mark the digest), or part of it is and the cursor
   *  says where the next delivery starts. A delivery that does not start where the session's hand-over stands (an asked page past a gap) moves
   *  nothing, so no rule is ever marked held that was not carried. */
  private settle(device: string, digest: string, out: Composed, from: number): void {
    if (out.cut === 0 && from === 0) this.sessions.delivered(device, digest);
    else if (out.cut === 0) this.sessions.finish(device, digest, from);
    else this.sessions.drained(device, digest, out.cursor, from);
  }

  /** One reload event for the owner (`shapa remote events`): which device, why, and every rule it carried with its revision. A device that
   *  reloads in a loop logs the first RELOAD_LOG_PER_MINUTE lines of each minute, so it cannot fill the log. */
  private logReload(d: Device, meta: ReqMeta, why: string, wiki: string, out: Composed): void {
    if (this.events.countRecent(d.id, "reload", 60_000) >= RELOAD_LOG_PER_MINUTE) return;
    this.events.add("reload", d.id, meta, `${d.name} ${why} wiki ${wiki || "-"} ${out.loaded.length} rules: ${out.loaded.join(" ")}`);
  }

  // --- identity and devices -----------------------------------------------------------------

  whoami(cred: Cred): Out<Device> {
    return this.authenticate(cred);
  }

  /** The OAuth token endpoint's check (`tokenExchangeCallback`): the grant's device is still live and verified. */
  checkGrant(device: string, meta: ReqMeta): Out<true> {
    const a = this.authenticate({ device, meta });
    return a.ok ? { ok: true, value: true } : a;
  }

  /** A new device, through the admin API (a token) or the consent page (an OAuth grant): the caller has already passed the
   *  owner key and a one-time code. */
  createDevice(a: { name: string; scopes: Scope[]; wikis: string[] | null; source: "token" | "oauth"; tokenHash: string; reach?: Reach; clientId?: string; profile?: unknown }, meta: ReqMeta = NO_META): Out<Device> {
    return this.tx(() => {
      const profile = a.profile === undefined || a.profile === null ? null : fromSpec(a.profile);
      if (typeof profile === "string") fail("invalid", profile);
      if (!validDeviceName(a.name)) fail("invalid", "name must be 1-64 characters, no control characters, no surrounding spaces");
      if (!validScopes(a.scopes)) fail("invalid", "scopes must be a non-empty list of read, write, delete");
      if (!scopesCoherent(a.scopes)) fail("invalid", "write needs read, and delete needs read and write");
      if (!validWikis(a.wikis)) fail("invalid", "wikis must be null or a list of wiki keys");
      if (a.reach !== undefined && a.reach !== "full" && a.reach !== "baseline") fail("invalid", "reach must be full or baseline");
      const d = this.devices.create({ ...a, profile });
      this.events.add(a.source === "oauth" ? "grant" : "mint", d.id, meta, `${d.name} reach ${d.reach} scopes ${d.scopes.join(",")}${profile ? ` profile ${profile.name}` : ""}${a.clientId ? ` client ${a.clientId.slice(0, 40)}` : ""}`);
      return d;
    });
  }

  /** The owner narrows a device (a built-in profile, with fields of its own laid over it) or, with null, lifts the narrowing
   *  (owner key and a one-time code were checked by the route). Takes effect on the device's next call: every call re-reads the row. */
  setProfile(id: string, spec: unknown, meta: ReqMeta = NO_META): Out<DeviceListing> {
    return this.tx(() => {
      const d = this.devices.get(id);
      if (!d) fail("not_found", `no device ${id}`);
      if (d.revoked) fail("conflict", `device ${id} is revoked`);
      const p = spec === null ? null : fromSpec(spec);
      if (typeof p === "string") fail("invalid", p);
      this.devices.setProfile(id, p);
      this.events.add("profile", id, meta, `${d.name}: ${p === null ? "profile cleared" : `profile ${p.name} (${p.tools_allow === null ? "all tools" : `${p.tools_allow.length} tools`}, deny ${p.tools_deny.length}, kinds ${p.kinds === null ? "all" : p.kinds.length}, wikis ${p.wikis === null ? "all" : p.wikis.length}, writes/h ${p.writes_per_hour ?? "unlimited"})`}`);
      return this.listing(this.devices.get(id)!);
    });
  }

  listDevices(): Out<DeviceListing[]> {
    return this.tx(() => this.devices.list().map((d) => this.listing(d)));
  }

  private listing(d: Device): DeviceListing {
    const at = Date.parse(d.verified_at);
    return { ...d, verify_expires: Number.isFinite(at) && !d.revoked && !d.lapsed ? new Date(at + this.reverifyMs).toISOString().replace(/\.\d{3}Z$/, "Z") : null };
  }

  /** Revoke one device (idempotent). The refusal of its tokens is immediate: every request re-reads this row. */
  revokeDevice(id: string, meta: ReqMeta = NO_META): Out<DeviceListing> {
    return this.tx(() => {
      const before = this.devices.get(id);
      if (!before) fail("not_found", `no device ${id}`);
      this.devices.revoke(id);
      if (!before.revoked) this.events.add("revoke", id, meta, before.name);
      return this.listing(this.devices.get(id)!);
    });
  }

  /** Remove a hosted wiki (the owner's act: the route has checked the owner key and a one-time code): see `removeWiki`. Logged as a
   *  `delete` event naming the key and the count, never what the records held. */
  removeWiki(key: string, force: boolean, meta: ReqMeta = NO_META): Out<WikiRemoved> {
    return this.tx(() => {
      const r = removeWiki(this.root, key, force);
      this.events.add("delete", "", meta, `wiki ${key} removed (${r.records} records${r.node ? ", and its node document" : ""})`);
      return r;
    });
  }

  /** Remove several wikis after ONE owner check: each key is its own transaction and its own `delete` event, exactly as `removeWiki`, so
   *  one key failing (the global wiki, a tree-named wiki, an unknown key, a failure rolled back) never touches the others. */
  removeWikis(keys: string[], force: boolean, meta: ReqMeta = NO_META): Out<WikiBatchResult[]> {
    const results: WikiBatchResult[] = [];
    for (const key of keys) {
      let r: Out<WikiRemoved>;
      try {
        r = this.removeWiki(key, force, meta);
      } catch {
        results.push({ key, status: "error", records: 0, node: false, message: "the removal failed and was rolled back" });
        continue;
      }
      if (r.ok) results.push({ key, status: "removed", records: r.value.records, node: r.value.node });
      else results.push({ key, status: r.code === "not_found" ? "not_found" : r.code === "conflict" ? "refused" : "error", records: 0, node: false, message: r.message });
    }
    return { ok: true, value: results };
  }

  /** Whether the sources of a merge request fit one invocation (`mergeLoadProblem`): asked before the one-time code is used. */
  mergeLoad(srcs: string[]): Out<true> {
    const bad = mergeLoadProblem(this.root, srcs);
    return bad ? { ok: false, code: "invalid", message: bad } : { ok: true, value: true };
  }

  /** Merge hosted wikis into their repos' live wikis after ONE owner check (see `wikimerge.ts`): each pair is its own transaction, so a
   *  refusal or a failure in one rolls that pair back whole and never touches the others. A real merge that commits is logged as a
   *  `merge` event (counts only, never what the records held) and only then is the copy removed, through `removeWiki`. A dry run
   *  writes nothing, not even an event. */
  mergeWikis(pairs: { src: string; into: string }[], dryRun: boolean, force: boolean, meta: ReqMeta = NO_META): Out<WikiMergeResult[]> {
    const results: WikiMergeResult[] = [];
    for (const { src, into } of pairs) {
      const base = { src, into, dry_run: dryRun };
      let m: Out<MergeSummary>;
      try {
        m = this.tx(() => {
          const r = mergeWiki(this.root, src, into, dryRun, force);
          if (!dryRun) {
            const t = r.totals;
            this.events.add("merge", "", meta, `wiki ${src} merged into ${into}: ${t.copied} copied, ${t.duplicate} duplicate, ${t.replaced} replaced, ${t.kept} kept, ${t.tombstoned} deleted there, ${r.relabelled} relabelled`);
          }
          return r;
        });
      } catch {
        results.push({ ...base, status: "error", message: "the merge failed and was rolled back: nothing was merged" });
        continue;
      }
      if (!m.ok) {
        const refused = Array.isArray(m.extra?.["refused"]) ? (m.extra["refused"] as { id: string; reason: string }[]) : undefined;
        results.push({
          ...base, status: m.code === "not_found" ? "not_found" : "refused", message: m.message,
          ...(refused ? { refused, refused_total: Number(m.extra?.["refused_total"] ?? refused.length) } : {}),
        });
        continue;
      }
      const { src: _src, dst: _dst, ...summary } = m.value;
      if (dryRun) {
        results.push({ ...base, status: "dry_run", ...summary });
        continue;
      }
      // The merge is committed. The copy goes through the one removal path; if that fails the merge stays, and so does the copy.
      let why = "";
      let removed: { records: number; node: boolean } | undefined;
      try {
        const r = this.removeWiki(src, force, meta);
        if (r.ok) removed = { records: r.value.records, node: r.value.node };
        else why = r.message;
      } catch {
        why = "the removal failed and was rolled back";
      }
      results.push({ ...base, status: "merged", ...summary, ...(removed ? { removed } : { message: `merged, but ${src} was not removed: ${why}` }) });
    }
    return { ok: true, value: results };
  }

  /** Revoke every live device (the owner's panic button). Returns the ids, so the Worker can drop their OAuth grants too. */
  revokeAll(meta: ReqMeta = NO_META): Out<string[]> {
    return this.tx(() => {
      const ids = this.devices.live().map((d) => d.id);
      for (const id of ids) {
        this.devices.revoke(id);
        this.events.add("revoke", id, meta, "revoke all");
      }
      return ids;
    });
  }

  /** Deleting an OAuth client revokes every device it was granted: tokens it already issued would otherwise live out their hour. */
  deleteClientDevices(clientId: string, meta: ReqMeta = NO_META): Out<string[]> {
    return this.tx(() => {
      const ids = this.devices.live(clientId).map((d) => d.id);
      for (const id of ids) {
        this.devices.revoke(id);
        this.events.add("delete", id, meta, `client ${clientId.slice(0, 40)} deleted`);
      }
      if (ids.length === 0) this.events.add("delete", "", meta, `client ${clientId.slice(0, 40)} deleted (no live grants)`);
      return ids;
    });
  }

  /** The owner proved themselves again for this device (owner key + a one-time code, already checked): it is trusted for
   *  another interval. A place that forced the check is accepted only when the owner names it (`place`, as the device list
   *  shows it): another place may have turned up since the owner looked, and it must not ride along. */
  reverifyDevice(id: string, meta: ReqMeta = NO_META, place = ""): Out<DeviceListing> {
    return this.tx(() => {
      const d = this.devices.get(id);
      if (!d) fail("not_found", `no device ${id}`);
      if (d.revoked) fail("conflict", `device ${id} is revoked: sign in or mint again`);
      if (d.pending_place !== "" && place !== d.pending_place) {
        fail("conflict", place === ""
          ? `device ${id} waits for a new place to be approved: list the devices, check the place, and name it`
          : "the place waiting for approval is not the one you confirmed: list the devices and check it again");
      }
      this.devices.verified(id);
      this.events.add("verify", id, meta, d.pending_place ? `${d.name}; accepted place ${d.pending_place}` : d.name);
      return this.listing(this.devices.get(id)!);
    });
  }

  // --- redirect hosts the owner approved (the consent page) ----------------------------------

  hostApproved(host: string): Out<boolean> {
    return this.tx(() => this.ctx.storage.sql.exec(`SELECT 1 FROM approved_hosts WHERE host = ?`, host).toArray().length > 0);
  }

  /** Remember a redirect host the owner confirmed (at most 100 are kept; the oldest is forgotten). */
  approveHost(host: string, meta: ReqMeta = NO_META): Out<true> {
    return this.tx(() => {
      const sql = this.ctx.storage.sql;
      const fresh = sql.exec(`INSERT OR IGNORE INTO approved_hosts (host, ts) VALUES (?, ?)`, host, nowIso()).rowsWritten > 0;
      if (fresh) {
        sql.exec(`DELETE FROM approved_hosts WHERE host NOT IN (SELECT host FROM approved_hosts ORDER BY ts DESC, host LIMIT 100)`);
        this.events.add("host", "", meta, `redirect host ${host.slice(0, 100)} approved`);
      }
      return true as const;
    });
  }

  listEvents(q: { device?: string; limit: number }): Out<AuditEvent[]> {
    return this.tx(() => {
      this.events.prune();
      return this.events.list(q);
    });
  }

  /** The per-call log (what each device called, with what outcome), newest first: the owner's, apart from the security events. */
  listCalls(q: { device?: string; outcome?: string; limit: number }): Out<CallRow[]> {
    return this.tx(() => {
      this.calls.prune();
      this.sessions.prune(Date.now());
      return this.calls.list(q);
    });
  }

  // --- refresh-token replay -----------------------------------------------------------------

  /** Whether the provider accepted this refresh token (by hash) before. */
  refreshUsed(hash: string): Out<string | null> {
    return this.tx(() => {
      const r = this.ctx.storage.sql.exec(`SELECT device FROM refresh_seen WHERE hash = ?`, hash).toArray()[0];
      return r ? (r["device"] as string) : null;
    });
  }

  /** Note an accepted refresh token. False when it was already noted (two requests raced with one token). */
  refreshNote(hash: string, device: string): Out<boolean> {
    return this.tx(() => this.ctx.storage.sql.exec(`INSERT OR IGNORE INTO refresh_seen (hash, device, ts) VALUES (?, ?, ?)`, hash, device, Date.now()).rowsWritten > 0);
  }

  /** A refresh token presented twice is stolen or replayed: the grant dies. */
  replayDetected(device: string, meta: ReqMeta): Out<true> {
    return this.tx(() => {
      const d = this.devices.get(device);
      if (d && !d.revoked) {
        this.devices.revoke(device);
        this.events.add("replay", device, meta, `refresh token used twice; ${d.name} revoked`);
      }
      return true;
    });
  }

  /** Daily: drop old audit rows and refresh hashes, and revoke what has gone 90 days without a verification. */
  override async alarm(): Promise<void> {
    this.ctx.storage.transactionSync(() => {
      this.events.prune();
      this.calls.prune();
      this.sessions.prune(Date.now());
      this.ctx.storage.sql.exec(`DELETE FROM refresh_seen WHERE ts < ?`, Date.now() - (REFRESH_MAX_AGE_S + 86_400) * 1000);
      this.ctx.storage.sql.exec(`DELETE FROM write_log WHERE ts <= ?`, Date.now() - WRITE_WINDOW_MS);
      for (const d of this.devices.live()) {
        const at = Date.parse(d.verified_at);
        if (Date.now() - (Number.isFinite(at) ? at : Date.parse(d.created)) > PURGE_AFTER_DAYS * DAY_MS) {
          this.devices.revoke(d.id);
          this.events.add("purge", d.id, NO_META, `unverified for ${PURGE_AFTER_DAYS} days`);
        }
      }
    });
    await this.ctx.storage.setAlarm(Date.now() + DAY_MS);
  }

  // --- the second factor --------------------------------------------------------------------

  /** `enrolled` means a seed this Worker can open: one sealed under a since-rotated key grants nothing and needs no code
   *  to replace, so the CLI must not ask for one. */
  async totpStatus(): Promise<Out<{ enrolled: boolean; pending: boolean; key_configured: boolean }>> {
    const key = (this.env as { SHAPA_TOTP_KEY?: string }).SHAPA_TOTP_KEY;
    const keyed = totpKeyConfigured(this.env as { SHAPA_TOTP_KEY?: string }) && key !== undefined;
    const r = this.ctx.storage.sql.exec(`SELECT seed, pending FROM totp WHERE id = 1`).toArray()[0];
    const seed = String(r?.["seed"] ?? "");
    const enrolled = seed !== "" && (key === undefined || !keyed || (await openSeed(key, seed)) !== null);
    return this.tx(() => ({ enrolled, pending: Boolean(r?.["pending"]), key_configured: keyed }));
  }

  /** Check a one-time code against the active seed or the pending one. The attempt is COUNTED in the first transaction,
   *  before the first await (the HMAC), and taken back only when the code turns out right: counted afterwards, a burst of
   *  parallel requests would all read the counters before any of them recorded a failure, and all pass. Three limits apply:
   *  per address (5 per 15 minutes), a lock for the seed across every address that grows each time it is reached (15
   *  minutes, 1 hour, 4 hours, then 24 hours), and a daily cap of failures for the whole Worker. A step that was ever accepted
   *  is never accepted again (the compare-and-set is in one synchronous block, so two requests with one code cannot both
   *  pass). The refusal is the same whether the code was wrong, old or used. */
  private async checkCode(which: "seed" | "pending", rawCode: unknown, meta: ReqMeta): Promise<Out<number>> {
    const key = (this.env as { SHAPA_TOTP_KEY?: string }).SHAPA_TOTP_KEY;
    if (!totpKeyConfigured(this.env as { SHAPA_TOTP_KEY?: string }) || key === undefined) {
      return { ok: false, code: "unavailable", message: "the second factor is not configured on this server (set the secret SHAPA_TOTP_KEY, 32 or more characters)" };
    }
    const pre = this.tx((): Counted => {
      const sql = this.ctx.storage.sql;
      const now = Date.now();
      const r = sql.exec(`SELECT ${which} AS sealed, strikes, strike_ts, locked_until, day_start, day_fails FROM totp WHERE id = 1`).toArray()[0];
      const lockedUntil = Number(r?.["locked_until"] ?? 0);
      const dayStart = Number(r?.["day_start"] ?? 0);
      const dayLive = now - dayStart < DAY_MS;
      const dayFails = dayLive ? Number(r?.["day_fails"] ?? 0) : 0;
      const wait = Math.max(
        this.devices.blockedFor(meta.ip),
        Math.ceil((lockedUntil - now) / 1000),
        dayFails >= TOTP_DAILY_FAIL_CAP ? Math.ceil((dayStart + DAY_MS - now) / 1000) : 0,
      );
      if (wait > 0) throw new ApiError("rate_limited", "too many failed attempts; try again later", undefined, { "Retry-After": String(wait) });
      const sealed = String(r?.["sealed"] ?? "");
      if (!sealed) return { sealed, ipRow: 0, seedRow: 0, mine: 0, prev: { strikes: 0, strikeTs: 0, lockedUntil: 0 } };
      const ipRow = this.devices.recordAttempt(meta.ip);
      const seedRow = this.devices.recordAttempt(SEED_KEY);
      const prev = { strikes: Number(r?.["strikes"] ?? 0), strikeTs: Number(r?.["strike_ts"] ?? 0), lockedUntil };
      let { strikes, strikeTs } = prev;
      let mine = 0;
      if (this.devices.attemptsIn(SEED_KEY) >= TOTP_SEED_FAIL_LIMIT) {
        if (now - strikeTs > TOTP_STRIKE_DECAY_MS) strikes = 0;
        mine = now + TOTP_LOCK_STEPS_MS[Math.min(strikes, TOTP_LOCK_STEPS_MS.length - 1)]!;
        strikes += 1;
        strikeTs = now;
        sql.exec(`DELETE FROM attempts WHERE ip = ?`, SEED_KEY);
      }
      sql.exec(
        `UPDATE totp SET strikes = ?, strike_ts = ?, locked_until = ?, day_start = ?, day_fails = ? WHERE id = 1`,
        strikes, strikeTs, mine || lockedUntil, dayLive ? dayStart : now, dayFails + 1,
      );
      return { sealed, ipRow, seedRow, mine, prev };
    });
    if (!pre.ok) return pre;
    const counted = pre.value;
    if (!counted.sealed) {
      return { ok: false, code: "unavailable", message: which === "seed" ? "no second factor is enrolled: run `shapa remote totp enroll`" : "no enrolment is waiting for a code: run `shapa remote totp enroll`" };
    }
    const seed = await openSeed(key, counted.sealed);
    if (!seed) {
      this.ctx.storage.transactionSync(() => this.undo(counted));
      return { ok: false, code: "unavailable", message: "the stored second factor cannot be read with this SHAPA_TOTP_KEY: restore the key, or reset the enrolment with wrangler" };
    }
    const code = cleanCode(rawCode);
    const step = code === null ? null : await matchStep(seed, code, Date.now());
    const post = this.ctx.storage.transactionSync((): { ok: true; step: number } | { ok: false } => {
      const last = Number(this.ctx.storage.sql.exec(`SELECT last_step FROM totp WHERE id = 1`).one()["last_step"]);
      if (step !== null && step > last) {
        this.ctx.storage.sql.exec(`UPDATE totp SET last_step = ? WHERE id = 1`, step);
        this.undo(counted);
        // A success ends the run of failures before it (not the attempts still in flight behind it) and the lock steps.
        this.ctx.storage.sql.exec(`DELETE FROM attempts WHERE ip = ? AND rowid <= ?`, SEED_KEY, counted.seedRow);
        this.ctx.storage.sql.exec(`UPDATE totp SET strikes = 0 WHERE id = 1 AND locked_until <= ?`, Date.now());
        return { ok: true, step };
      }
      this.events.add("verify_failed", "", meta, which === "seed" ? "wrong or used one-time code" : "wrong code at enrolment");
      return { ok: false };
    });
    if (post.ok) return { ok: true, value: post.step };
    return { ok: false, code: "unauthorized", message: "wrong or already used code" };
  }

  /** Take an attempt back: it was right, or the server could not judge it. A lock that this very attempt set is lifted too,
   *  so the owner's fifth try, if it is the right one, never locks the owner out. */
  private undo(c: Counted): void {
    const sql = this.ctx.storage.sql;
    this.devices.forgetAttempt(c.ipRow);
    this.devices.forgetAttempt(c.seedRow);
    sql.exec(`UPDATE totp SET day_fails = MAX(day_fails - 1, 0) WHERE id = 1`);
    if (c.mine) sql.exec(`UPDATE totp SET strikes = ?, strike_ts = ?, locked_until = ? WHERE id = 1 AND locked_until = ?`, c.prev.strikes, c.prev.strikeTs, c.prev.lockedUntil, c.mine);
  }

  /** The owner's one-time code, as a step-up for an action (mint, reverify, revoke-all, a new enrolment). */
  async totpCheck(code: unknown, meta: ReqMeta): Promise<Out<true>> {
    const r = await this.checkCode("seed", code, meta);
    return r.ok ? { ok: true, value: true } : r;
  }

  /** Start (or restart) enrolment: a new seed waits as `pending` and is returned once, to be shown as a QR code or URI. It
   *  becomes the active seed only when its first code is confirmed, so a failed scan never locks the owner out. Replacing an
   *  active seed needs a current code. */
  async totpEnroll(meta: ReqMeta, code: unknown): Promise<Out<{ secret: string }>> {
    const key = (this.env as { SHAPA_TOTP_KEY?: string }).SHAPA_TOTP_KEY;
    if (!totpKeyConfigured(this.env as { SHAPA_TOTP_KEY?: string }) || key === undefined) {
      return { ok: false, code: "unavailable", message: "the second factor is not configured on this server (set the secret SHAPA_TOTP_KEY, 32 or more characters)" };
    }
    // An enrolled seed that this Worker can read is replaced only by someone holding a current code. With none (the first
    // enrolment, a seed sealed under a key since rotated, or a pending seed left waiting) the owner key, which the route has
    // already checked, is the only factor there is: no code exists yet to ask for.
    const row = this.ctx.storage.sql.exec(`SELECT seed, pending FROM totp WHERE id = 1`).toArray()[0];
    const held = String(row?.["seed"] ?? "");
    const waiting = String(row?.["pending"] ?? "");
    if (held !== "" && (await openSeed(key, held)) !== null) {
      const chk = await this.checkCode("seed", code, meta);
      if (!chk.ok) return chk;
    }
    const seed = newSeed();
    const sealed = await sealSeed(key, seed);
    return this.tx(() => {
      // The checks above straddled awaits: what they judged must still be what is stored.
      const now = this.ctx.storage.sql.exec(`SELECT seed, pending FROM totp WHERE id = 1`).toArray()[0];
      if (String(now?.["seed"] ?? "") !== held || String(now?.["pending"] ?? "") !== waiting) fail("conflict", "the enrolment changed while this one was starting: try again");
      this.ctx.storage.sql.exec(
        `INSERT INTO totp (id, seed, pending, last_step, updated) VALUES (1, '', ?, 0, ?) ON CONFLICT (id) DO UPDATE SET pending = excluded.pending, updated = excluded.updated`,
        sealed, nowIso(),
      );
      this.events.add("totp", "", meta, "enrolment started");
      return { secret: base32(seed) };
    });
  }

  /** Finish enrolment with the first code from the owner's authenticator app. */
  async totpConfirm(code: unknown, meta: ReqMeta): Promise<Out<true>> {
    const r = await this.checkCode("pending", code, meta);
    if (!r.ok) return r;
    return this.tx(() => {
      this.ctx.storage.sql.exec(`UPDATE totp SET seed = pending, pending = '', updated = ? WHERE id = 1 AND pending != ''`, nowIso());
      this.events.add("totp", "", meta, "enrolled");
      return true as const;
    });
  }

  // --- the owner key's throttle ---------------------------------------------------------------

  /** Owner-key throttle: seconds to wait, or 0. */
  ownerBlocked(ip: string): Out<number> {
    return this.tx(() => this.devices.blockedFor(ip));
  }

  ownerFailed(ip: string): Out<number> {
    return this.tx(() => {
      this.devices.recordAttempt(ip);
      return this.devices.blockedFor(ip);
    });
  }

  // --- wikis ----------------------------------------------------------------------------------

  wikis(cred: Cred): Out<WikiInfo[]> {
    return this.act(cred, "wikis", "", (repo, d) => listWikis(repo, d));
  }

  putWiki(cred: Cred, key: string, body: { name: string; kind: "global" | "repo"; origin: string }): Out<{ wiki: WikiInfo; created: boolean }> {
    return this.act(cred, "wiki_put", key, (repo, d) => putWiki(repo, d, key, body));
  }

  // --- read -----------------------------------------------------------------------------------

  instructions(
    cred: Cred, opts: { wiki?: string; budget: number; full?: boolean; stage?: number; reload?: ReloadTrigger; text?: string; page?: number; after?: string; role?: SegmentRole; service?: string },
  ): Out<{ text: string }> {
    return this.act(cred, "session_start", opts.wiki ?? "", (repo, d, note) => {
      // A reload names the scope_load calls the session made: after a compaction (the bot lost its context, not its work) those it must redo,
      // for a new task none. Any start but a compaction begins the next task's scopes afresh, and a later page of a start is no new start.
      const gated = this.gateOn(d);
      const segment = opts.role !== undefined || opts.service !== undefined;
      const continued = (opts.page ?? 1) > 1 || opts.after !== undefined;
      if (segment && opts.full) fail("invalid", "full: true is the start of the whole wiki; a role or service start has its own set");
      if (gated && opts.reload !== "compact" && !continued) this.sessions.forgetScopes(d.id);
      const scopes = gated && opts.reload && !segment ? (this.sessions.live(d.id, Date.now())?.scopes ?? []) : undefined;
      const out = segment
        ? composeSegment(repo, d, { ...(opts.wiki ? { wiki: opts.wiki } : {}), ...(opts.role ? { role: opts.role } : {}), ...(opts.service ? { service: opts.service } : {}), budget: opts.budget, page: opts.page ?? 1, gate: gated })
        : composeInstructions(repo, d, { ...opts, gate: gated, ...(scopes ? { scopes } : {}) });
      note.continued = continued;
      if (opts.after !== undefined) note.after = Number(opts.after.slice(1));
      // Only a start and a later page of an asked reload account for stage 0: the later pages of the others carry none.
      if (!continued || opts.after !== undefined) note.composed = out;
      if (opts.reload || (segment && !continued)) this.logReload(d, cred.meta ?? NO_META, opts.reload ?? "start", opts.wiki ?? "", out);
      return { text: out.text };
    });
  }

  // --- focus and skills -----------------------------------------------------------------------

  /** The northstar, the fires with their tree, and the candidates for the next free slot. */
  focus(cred: Cred, wiki: string): Out<focus.FocusView> {
    return this.act(cred, "focus", wiki, (repo, d) => focus.getFocus(repo, d, wiki));
  }

  setFocus(cred: Cred, wiki: string, body: Parameters<typeof focus.setFocus>[3]): Out<focus.FocusView> {
    return this.act(cred, "focus_set", wiki, (repo, d) => {
      denyBaseline(d, "this device does not set the focus");
      return focus.setFocus(repo, d, wiki, body);
    });
  }

  promoteFocus(cred: Cred, wiki: string, body: Parameters<typeof focus.promote>[3]): Out<focus.FocusView> {
    return this.act(cred, "focus_set", wiki, (repo, d) => {
      denyBaseline(d, "this device does not set the focus");
      return focus.promote(repo, d, wiki, body);
    });
  }

  skills(cred: Cred, wiki: string): Out<skills.SkillSummary[]> {
    return this.act(cred, "skills", wiki, (repo, d) => skills.listSkills(repo, d, wiki));
  }

  /** The skills of a wiki as one page of a size-bounded listing (the MCP `skills` tool). */
  skillsPage(cred: Cred, wiki: string, page: number): Out<skills.SkillPage> {
    return this.act(cred, "skills", wiki, (repo, d) => skills.listPage(skills.listSkills(repo, d, wiki), page));
  }

  skill(cred: Cred, wiki: string, name: string, version?: number): Out<skills.SkillVersion> {
    return this.act(cred, "skill", wiki, (repo, d) => skills.getSkill(repo, d, wiki, name, version));
  }

  /** The records tagged for an action, service or folder, in full, one page at a time. Every device, through its own view. */
  scopeLoad(cred: Cred, wiki: string | undefined, scopes: scopeload.Scopes, page = 1): Out<scopeload.ScopeLoad> {
    return this.act(cred, "scope_load", wiki ?? "", (repo, d) => {
      const out = scopeload.loadScope(repo, d, wiki, scopes, page);
      // The session remembers the call, so a re-delivery after a compaction can name it (sessions.ts).
      if (this.gateOn(d)) this.sessions.noteScope(d.id, Date.now(), scopeload.scopeCall(wiki, scopes));
      return out;
    });
  }

  workflows(cred: Cred, wiki: string, filter: workflows.WorkflowFilter = {}): Out<workflows.WorkflowSummary[]> {
    return this.act(cred, "workflows", wiki, (repo, d) => workflows.listWorkflows(repo, d, wiki, filter));
  }

  workflow(cred: Cred, wiki: string, name: string, version?: number): Out<workflows.WorkflowVersion> {
    return this.act(cred, "workflow", wiki, (repo, d) => workflows.getWorkflow(repo, d, wiki, name, version));
  }

  /** A NEW workflow as a pending version 1; never an agent device, never active (the operator activates it). */
  createWorkflow(cred: Cred, wiki: string, body: { name: unknown; body: unknown }): Out<workflows.WorkflowVersion> {
    return this.act(cred, "workflow_create", wiki, (repo, d) => workflows.createWorkflow(repo, d, wiki, body));
  }

  /** At most six active skills that fit a task text (BM25 over name and description). Every device. */
  skillMatch(cred: Cred, text: string, wiki?: string): Out<SkillMatch[]> {
    return this.act(cred, "skill_match", wiki ?? "", (repo, d) => skills.matchTask(repo, d, text, wiki));
  }

  /** The bundle of one serial (S plus digits): its agent task, repo, rules, skills, and the northstar and fires for the
   *  session only. Read-only: the focus record is never touched. Every device; a baseline one reads what its view shows. */
  serial(cred: Cred, serial: string): Out<{ text: string; resolved: boolean }> {
    return this.act(cred, "serial", "", (repo, d) => serialBundle(repo, d, serial));
  }

  search(cred: Cred, q: { query: string; k: number; wiki?: string; types?: string[]; tags?: string[] }): Out<ReturnType<typeof search>> {
    return this.act(cred, "search", q.wiki ?? "", (repo, d) => search(repo, d, q));
  }

  get(cred: Cred, ref: string, wiki?: string): Out<ReturnType<typeof getAcross>> {
    return this.act(cred, "get", wiki ?? "", (repo, d) => getAcross(repo, d, ref, wiki));
  }

  list(cred: Cred, wiki: string, f: { kind?: Kind; status?: string; tag?: string; after: number; limit: number }): Out<{ records: RecordWire[]; next: number | null }> {
    return this.act(cred, "list", wiki, (repo, d) => ledger.listRecords(repo, d, wiki, f));
  }

  record(cred: Cred, wiki: string, ref: string): Out<RecordWire> {
    return this.act(cred, "record", wiki, (repo, d) => ledger.getRecord(repo, d, wiki, ref));
  }

  /** Live features with their jobs and tasks, for one wiki or every wiki the device may use. */
  ledger(cred: Cred, wiki?: string): Out<{ wiki: string; features: ledger.LedgerNode[] }[]> {
    return this.act(cred, "ledger_list", wiki ?? "", (repo, d) => {
      if (!d.scopes.includes("read")) fail("forbidden", "this device lacks the read scope");
      if (wiki !== undefined) {
        needWiki(d, wiki);
        if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}`);
      }
      return repo
        .wikis()
        .filter((w) => w.kind === "repo" && wikiAllowed(d, w.key) && (wiki === undefined || w.key === wiki))
        .map((w) => ({ wiki: w.key, features: ledger.ledgerTree(repo, w.key) }));
    });
  }

  // --- tags, relations, tasks, projects ---------------------------------------------------------

  tags(cred: Cred, q: { wiki?: string; system?: boolean; prefix?: string; limit?: number }): Out<ReturnType<typeof tagApi.getTags>> {
    return this.act(cred, "tags", q.wiki ?? "", (repo, d) => tagApi.getTags(repo, d, q));
  }

  related(cred: Cred, wiki: string, ref: string, limit?: number): Out<ReturnType<typeof tagApi.related>> {
    return this.act(cred, "related", wiki, (repo, d) => tagApi.related(repo, d, wiki, ref, limit));
  }

  tasks(cred: Cred, q: tasks.TaskQueryIn): Out<ReturnType<typeof tasks.listTasks>> {
    return this.act(cred, "tasks", q.wiki ?? "", (repo, d) => tasks.listTasks(repo, d, q));
  }

  projects(cred: Cred, wiki: string): Out<ReturnType<typeof projectApi.listProjects>> {
    return this.act(cred, "projects", wiki, (repo, d) => projectApi.listProjects(repo, d, wiki));
  }

  project(cred: Cred, key: string, wiki: string): Out<projectApi.ProjectOut> {
    return this.act(cred, "project", wiki, (repo, d) => projectApi.showProject(repo, d, key, wiki));
  }

  projectNew(cred: Cred, key: string, wiki: string, title?: string): Out<ReturnType<typeof projectApi.newProject>> {
    return this.act(cred, "project_new", wiki, (repo, d) => projectApi.newProject(repo, d, key, wiki, title));
  }

  projectAdd(cred: Cred, key: string, wiki: string, section: string, text: string): Out<ReturnType<typeof projectApi.addItem>> {
    return this.act(cred, "project_add", wiki, (repo, d) => projectApi.addItem(repo, d, key, wiki, section, text));
  }

  // --- write ----------------------------------------------------------------------------------

  create(cred: Cred, wiki: string, body: CreateIn): Out<ledger.Created> {
    return this.act(cred, "save", wiki, (repo, d) => {
      // A create that also edits or deletes is judged as those tools too: `merge` appends to an existing document (an update) and
      // `supersedes` retires older rules (a delete), so a profile that denies `update` or `delete` is not got round through `save`.
      if (body.merge === true && !toolAllowed(d.profile, "update")) throw new ApiError("forbidden", `this device's profile ${JSON.stringify(d.profile?.name ?? "")} does not allow the tool "update", which a merge into an existing document is`);
      if (body.supersedes?.length && !toolAllowed(d.profile, "delete")) throw new ApiError("forbidden", `this device's profile ${JSON.stringify(d.profile?.name ?? "")} does not allow the tool "delete", which replacing a rule is`);
      return ledger.createRecord(repo, d, wiki, body);
    });
  }

  patch(cred: Cred, wiki: string, ref: string, patch: PatchIn): Out<ledger.Patched> {
    return this.act(cred, "update", wiki, (repo, d) => ledger.patchRecord(repo, d, wiki, ref, patch));
  }

  /** The MCP `correction` tool: an agent device files what the operator corrected as an issue row the server writes (corrections.ts). */
  correction(cred: Cred, wiki: string, input: { text: string; before?: string }): Out<Filed> {
    return this.act(cred, "correction", wiki, (repo, d) => fileCorrection(repo, d, wiki, input));
  }

  claim(cred: Cred, wiki: string, ref: string): Out<RecordWire> {
    return this.act(cred, "ledger_set", wiki, (repo, d) => ledger.claim(repo, d, wiki, ref));
  }

  release(cred: Cred, wiki: string, ref: string): Out<RecordWire> {
    return this.act(cred, "ledger_set", wiki, (repo, d) => ledger.release(repo, d, wiki, ref));
  }

  close(cred: Cred, wiki: string, ref: string, reason: string, gitRef?: string): Out<{ record: RecordWire; closed: string[] }> {
    return this.act(cred, "ledger_set", wiki, (repo, d) => ledger.close(repo, d, wiki, ref, reason, gitRef));
  }

  remove(cred: Cred, wiki: string, ref: string, survivor?: string): Out<RecordWire> {
    return this.act(cred, "delete", wiki, (repo, d) => ledger.deleteRecord(repo, d, wiki, ref, survivor));
  }

  /** The MCP `delete` tool: no delete scope needed. An agent (baseline) device names a survivor and may delete what it can
   *  read; a full device deletes only a record it wrote. */
  removeOwn(cred: Cred, wiki: string, ref: string, survivor?: string): Out<RecordWire> {
    return this.act(cred, "delete", wiki, (repo, d) => ledger.deleteOwn(repo, d, wiki, ref, survivor));
  }

  sync(cred: Cred, wiki: string, req: Parameters<typeof sync>[3]): Out<SyncResponseOut> {
    return this.act(cred, "sync", wiki, (repo, d) => sync(repo, d, wiki, req), Math.max(1, Array.isArray(req.ops) ? req.ops.length : 1));
  }
}
