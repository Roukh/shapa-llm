// The audit log: one row per security event (a grant, a verification, a failed code, a revocation, a deletion, a
// lapse, a new place, a replayed refresh token), with the address, country, network and user agent the request came
// from. Kept 90 days and at most EVENT_MAX_ROWS. Read by the owner only (`GET /admin/events`, `shapa remote events`).
// Nothing secret goes in: no token, no owner key, no code, no seed.

import type { ReqMeta } from "./meta.js";
import { nowIso } from "./records.js";
import { DAY_MS, EVENT_KEEP_DAYS, EVENT_MAX_ROWS } from "./verify.js";

export const EVENT_KINDS = [
  "grant", "mint", "verify", "verify_failed", "revoke", "delete", "lapse", "anomaly", "replay", "purge", "totp", "host", "reload", "profile", "merge",
] as const;
/** A line's detail is cut at 300 characters; a reload names every rule it loaded (`wiki/id@rev`), so its line may run longer. */
const DETAIL_MAX = 300;
const RELOAD_DETAIL_MAX = 1500;
const RELOAD_EVENT_MAX_ROWS = 3000;
export type EventKind = (typeof EVENT_KINDS)[number];

export interface AuditEvent {
  id: number;
  ts: string;
  device: string;
  event: EventKind;
  ip: string;
  country: string;
  asn: string;
  ua: string;
  detail: string;
}

type Row = Record<string, SqlStorageValue>;

export class Events {
  constructor(private readonly sql: SqlStorage) {}

  add(event: EventKind, device: string, meta: ReqMeta, detail = ""): void {
    this.sql.exec(
      `INSERT INTO device_events (ts, device, event, ip, country, asn, ua, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
      nowIso(), device, event, meta.ip, meta.country, meta.asn, meta.ua, detail.slice(0, event === "reload" ? RELOAD_DETAIL_MAX : DETAIL_MAX),
    );
  }

  /** Whether this device already has an event of this kind newer than `ms` ago (so a request storm logs one line). */
  recent(device: string, event: EventKind, ms: number): boolean {
    const since = new Date(Date.now() - ms).toISOString().replace(/\.\d{3}Z$/, "Z");
    return this.sql.exec(`SELECT 1 FROM device_events WHERE device = ? AND event = ? AND ts >= ? LIMIT 1`, device, event, since).toArray().length > 0;
  }

  /** How many events of this kind this device has newer than `ms` ago (a reload log line is throttled by it). */
  countRecent(device: string, event: EventKind, ms: number): number {
    const since = new Date(Date.now() - ms).toISOString().replace(/\.\d{3}Z$/, "Z");
    return Number(this.sql.exec(`SELECT COUNT(*) AS n FROM device_events WHERE device = ? AND event = ? AND ts >= ?`, device, event, since).one()["n"]);
  }

  list(q: { device?: string; limit: number }): AuditEvent[] {
    const rows = q.device
      ? this.sql.exec(`SELECT * FROM device_events WHERE device = ? ORDER BY id DESC LIMIT ?`, q.device, q.limit)
      : this.sql.exec(`SELECT * FROM device_events ORDER BY id DESC LIMIT ?`, q.limit);
    return rows.toArray().map((r: Row) => ({
      id: r["id"] as number, ts: r["ts"] as string, device: r["device"] as string, event: r["event"] as EventKind,
      ip: r["ip"] as string, country: r["country"] as string, asn: r["asn"] as string, ua: r["ua"] as string, detail: r["detail"] as string,
    }));
  }

  /** Drop what is past its age or its row cap. */
  prune(): number {
    const cut = new Date(Date.now() - EVENT_KEEP_DAYS * DAY_MS).toISOString().replace(/\.\d{3}Z$/, "Z");
    const old = this.sql.exec(`DELETE FROM device_events WHERE ts < ?`, cut).rowsWritten;
    // Reloads come at every task: they keep their own, smaller share so they never push a security event out.
    const reloads = this.sql.exec(`DELETE FROM device_events WHERE event = 'reload' AND id <= (SELECT id FROM device_events WHERE event = 'reload' ORDER BY id DESC LIMIT 1 OFFSET ?)`, RELOAD_EVENT_MAX_ROWS).rowsWritten;
    const over = this.sql.exec(`DELETE FROM device_events WHERE id <= (SELECT id FROM device_events ORDER BY id DESC LIMIT 1 OFFSET ?)`, EVENT_MAX_ROWS).rowsWritten;
    return old + reloads + over;
  }
}
