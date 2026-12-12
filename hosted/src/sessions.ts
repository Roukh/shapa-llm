// The skill gate's memory (F44, J262): one row per agent device, in the Durable Object, saying whether `skill_match` has run in the
// device's current session. A session is the device's own, held HERE and keyed by the authenticated device id:
//
//   - the server makes the session (a random id at `session_start`, or at the first `skill_match`), and no request field, header,
//     tool argument or token property names one, so there is nothing for another device to replay or to guess: presenting someone
//     else's session id changes nothing, because no id is read from a request at all;
//   - `session_start` begins a new session (matched = never), so each new task or compaction needs its own `skill_match`;
//   - `skill_match` marks the current session matched, only when it succeeded;
//   - a session ends after SESSION_IDLE_MS without a call, and a match is good for SESSION_MAX_MS at most, so a long-lived credential
//     cannot match once and write for days.
//
// The same row is the bot's freshness (J319): `stage0` is the digest of the stage-0 rules last handed to THIS session ('' = never), so
// a call whose session holds an older digest (stage 0 changed, a new session, one past the idle limit) is owed the rules again; and
// `scopes` are the `scope_load` calls the session made, which a re-delivery names so the bot redoes them. Like the match, both belong
// to the authenticated device alone: nothing a request says reads or writes them.

import { randomHex } from "./devices.js";

export const SESSION_IDLE_MS = 30 * 60_000;
/** The idle limit this Worker runs with: SESSION_IDLE_MS, or less when `SHAPA_SESSION_IDLE_SECONDS` names a whole number of seconds from 1 up to
 *  the default. It only ever tightens (a shorter gap ends a session, and re-delivers stage 0, sooner); a longer or unreadable value is the default.
 *  It exists so a test against a real Worker can cross the gap in seconds. */
export function idleLimitMs(env: { SHAPA_SESSION_IDLE_SECONDS?: unknown }): number {
  const raw = env.SHAPA_SESSION_IDLE_SECONDS;
  const n = typeof raw === "string" && /^[0-9]{1,5}$/.test(raw.trim()) ? Number(raw.trim()) : typeof raw === "number" ? raw : NaN;
  return Number.isInteger(n) && n >= 1 && n * 1000 < SESSION_IDLE_MS ? n * 1000 : SESSION_IDLE_MS;
}
export const SESSION_MAX_MS = 8 * 3_600_000;

export interface Session {
  id: string;
  started: number;
  /** When `skill_match` last succeeded in this session (0: never). */
  matched: number;
  last: number;
  /** The stage-0 digest last delivered to this session ('' = none). */
  stage0: string;
  /** The `scope_load` calls of this session, each as the JSON of its arguments (newest last, at most MAX_SCOPES). */
  scopes: string[];
  /** The stage-0 rules (`wiki/id@rev`) already carried by deliveries that were cut, while `stage0` is not yet the current digest. */
  carried: string[];
}

/** What a delivery changed in a session's row: the values before (`was`) and after (`now`), so it can be taken back if the block it marked
 *  never reached the bot (J344). The session id is the server's own, so a mark can only ever act on the row it was made for. */
export interface DeliveryMark { session: string; was: { stage0: string; carried: string[] }; now: { stage0: string; carried: string[] } }

/** Distinct scope_load calls kept per session: bounded, so a bot that walks a whole tree cannot grow the row without limit. */
export const MAX_SCOPES = 8;
/** Stage-0 refs kept as carried: past the session start's own list maximum (instructions.ts `MEMPM_MAX.P`), so the row stays small. */
const MAX_CARRIED = 130;

type Row = Record<string, SqlStorageValue>;

export class Sessions {
  constructor(private readonly sql: SqlStorage, private readonly idleMs: number = SESSION_IDLE_MS) {}

  /** The device's live session, or null (none, or idle past the limit). */
  live(device: string, now: number): Session | null {
    const r: Row | undefined = this.sql.exec(`SELECT session, started, matched, last, stage0, scopes, carried FROM device_sessions WHERE device = ?`, device).toArray()[0];
    if (!r) return null;
    const s: Session = {
      id: String(r["session"]), started: Number(r["started"]), matched: Number(r["matched"]), last: Number(r["last"]), stage0: String(r["stage0"]),
      scopes: JSON.parse(String(r["scopes"])) as string[], carried: JSON.parse(String(r["carried"])) as string[],
    };
    return now - s.last > this.idleMs ? null : s;
  }

  /** Whether `skill_match` ran in this session, recently enough. */
  satisfied(s: Session, now: number): boolean {
    return s.matched > 0 && s.matched >= s.started && now - s.matched <= SESSION_MAX_MS;
  }

  /** Every call moves the last-call time. The idle limit is also the owner's floor for re-delivering stage 0 (J342: a session left alone that
   *  long is handed the rules again, once), and a mark that lags by up to a minute would fire it that much early; the call log already writes a
   *  row for every call, so one more small update costs nothing that matters. */
  touch(device: string, s: Session, now: number): void {
    if (now > s.last) this.sql.exec(`UPDATE device_sessions SET last = ? WHERE device = ?`, now, device);
  }

  /** A new session: the server's own id, not matched, owed the stage-0 rules. Replaces any session the device had. The scopes of a session
   *  that is still live carry over (a compaction loses the bot's context, not its work; a new task clears them, `forgetScopes`); those of
   *  one gone idle do not. */
  open(device: string, now: number): Session {
    const s: Session = { id: randomHex(4), started: now, matched: 0, last: now, stage0: "", scopes: [], carried: [] };
    this.sql.exec(
      `INSERT INTO device_sessions (device, session, started, matched, last) VALUES (?, ?, ?, 0, ?)
       ON CONFLICT (device) DO UPDATE SET session = excluded.session, started = excluded.started, matched = 0, last = excluded.last, stage0 = '', carried = '[]',
         scopes = CASE WHEN excluded.last - device_sessions.last > ? THEN '[]' ELSE device_sessions.scopes END`,
      device, s.id, now, now, this.idleMs,
    );
    return s;
  }

  /** `skill_match` succeeded: mark the live session matched (a device with none gets one: it may match before it starts). */
  matched(device: string, now: number): Session {
    const s = this.live(device, now) ?? this.open(device, now);
    this.sql.exec(`UPDATE device_sessions SET matched = ?, last = ? WHERE device = ?`, now, now, device);
    return { ...s, matched: now, last: now };
  }

  /** All the stage-0 rules were handed to this session: remember which, so the next call owes nothing until they change. */
  delivered(device: string, digest: string): void {
    this.sql.exec(`UPDATE device_sessions SET stage0 = ?, carried = '[]' WHERE device = ?`, digest, device);
  }

  /** A delivery that left stage-0 rules out: the session is NOT current. Remember the rules it carried (`wiki/id@rev`, the newest MAX_CARRIED),
   *  so the next call offers only the rest. */
  carriedSome(device: string, refs: string[]): void {
    this.sql.exec(`UPDATE device_sessions SET carried = ? WHERE device = ?`, JSON.stringify(refs.slice(-MAX_CARRIED)), device);
  }

  /** The row's freshness state: what `mark` compares and `undo` restores. */
  private state(device: string): { stage0: string; carried: string[] } | null {
    const r: Row | undefined = this.sql.exec(`SELECT stage0, carried FROM device_sessions WHERE device = ?`, device).toArray()[0];
    return r ? { stage0: String(r["stage0"]), carried: JSON.parse(String(r["carried"])) as string[] } : null;
  }

  /** The change a delivery just made to the row (`was` is the state before it), to hand back to `undo` if the block is dropped. */
  mark(device: string, session: string, was: { stage0: string; carried: string[] }): DeliveryMark | null {
    const now = this.state(device);
    return now ? { session, was, now } : null;
  }

  /** Take a delivery back: restore the state before it, only if the row is still this session's and still exactly as the delivery left it
   *  (a later delivery, a new session or a newer change is never undone). */
  undo(device: string, m: DeliveryMark): void {
    this.sql.exec(
      `UPDATE device_sessions SET stage0 = ?, carried = ? WHERE device = ? AND session = ? AND stage0 = ? AND carried = ?`,
      m.was.stage0, JSON.stringify(m.was.carried), device, m.session, m.now.stage0, JSON.stringify(m.now.carried),
    );
  }

  /** A `scope_load` call of this session (its arguments as JSON), kept once each, the newest MAX_SCOPES. A session starts one when it has none. */
  noteScope(device: string, now: number, entry: string): void {
    const s = this.live(device, now) ?? this.open(device, now);
    const kept = [...s.scopes.filter((e) => e !== entry), entry].slice(-MAX_SCOPES);
    this.sql.exec(`UPDATE device_sessions SET scopes = ? WHERE device = ?`, JSON.stringify(kept), device);
  }

  /** A new task starts afresh: the scopes of the last one are not the bot's to redo. */
  forgetScopes(device: string): void {
    this.sql.exec(`UPDATE device_sessions SET scopes = '[]' WHERE device = ?`, device);
  }

  /** Drop the sessions that have been idle for longer than a day: a revoked or abandoned device leaves no row behind. */
  prune(now: number): number {
    return this.sql.exec(`DELETE FROM device_sessions WHERE last < ?`, now - 24 * 3_600_000).rowsWritten;
  }
}
