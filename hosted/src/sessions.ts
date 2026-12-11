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

import { randomHex } from "./devices.js";

export const SESSION_IDLE_MS = 30 * 60_000;
export const SESSION_MAX_MS = 8 * 3_600_000;
/** A session's last-call time is refreshed at most this often, so a read costs no write on most calls. */
const TOUCH_EVERY_MS = 60_000;

export interface Session {
  id: string;
  started: number;
  /** When `skill_match` last succeeded in this session (0: never). */
  matched: number;
  last: number;
}

type Row = Record<string, SqlStorageValue>;

export class Sessions {
  constructor(private readonly sql: SqlStorage) {}

  /** The device's live session, or null (none, or idle past SESSION_IDLE_MS). */
  live(device: string, now: number): Session | null {
    const r: Row | undefined = this.sql.exec(`SELECT session, started, matched, last FROM device_sessions WHERE device = ?`, device).toArray()[0];
    if (!r) return null;
    const s: Session = { id: String(r["session"]), started: Number(r["started"]), matched: Number(r["matched"]), last: Number(r["last"]) };
    return now - s.last > SESSION_IDLE_MS ? null : s;
  }

  /** Whether `skill_match` ran in this session, recently enough. */
  satisfied(s: Session, now: number): boolean {
    return s.matched > 0 && s.matched >= s.started && now - s.matched <= SESSION_MAX_MS;
  }

  touch(device: string, s: Session, now: number): void {
    if (now - s.last >= TOUCH_EVERY_MS) this.sql.exec(`UPDATE device_sessions SET last = ? WHERE device = ?`, now, device);
  }

  /** A new session: the server's own id, not matched. Replaces any session the device had. */
  open(device: string, now: number): Session {
    const s: Session = { id: randomHex(4), started: now, matched: 0, last: now };
    this.sql.exec(
      `INSERT INTO device_sessions (device, session, started, matched, last) VALUES (?, ?, ?, 0, ?)
       ON CONFLICT (device) DO UPDATE SET session = excluded.session, started = excluded.started, matched = 0, last = excluded.last`,
      device, s.id, now, now,
    );
    return s;
  }

  /** `skill_match` succeeded: mark the live session matched (a device with none gets one: it may match before it starts). */
  matched(device: string, now: number): Session {
    const s = this.live(device, now) ?? this.open(device, now);
    this.sql.exec(`UPDATE device_sessions SET matched = ?, last = ? WHERE device = ?`, now, now, device);
    return { ...s, matched: now, last: now };
  }

  /** Drop the sessions that have been idle for longer than a day: a revoked or abandoned device leaves no row behind. */
  prune(now: number): number {
    return this.sql.exec(`DELETE FROM device_sessions WHERE last < ?`, now - 24 * 3_600_000).rowsWritten;
  }
}
