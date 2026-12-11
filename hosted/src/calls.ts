// The per-call audit log: one row for every call a device makes through the store (a read, a write, a refusal), with the tool, the
// wiki it named, how it ended and where it came from. Nothing secret goes in (no token, no body, no record text): the tool and wiki
// names, the outcome, and the first words of a refusal. It is a table of its own, bounded three ways, so a device that calls in a
// loop cannot push a security event out of `device_events` (audit.ts) or another device's calls out of this one:
//   - at most CALLS_PER_DEVICE rows a device (its own oldest go first, checked as it writes);
//   - at most CALLS_MAX_ROWS rows in all, and CALLS_KEEP_DAYS days;
//   - every text field is cut to its own width before it is stored.
// Read by the owner only (`GET /admin/calls`, `shapa remote events --calls`).

import type { ReqMeta } from "./meta.js";
import { nowIso } from "./records.js";
import { DAY_MS } from "./verify.js";

export const CALLS_PER_DEVICE = 2000;
export const CALLS_MAX_ROWS = 20_000;
export const CALLS_KEEP_DAYS = 30;
const DETAIL_MAX = 160;
const ABOUT_MAX = 64;
const TOOL_MAX = 32;
const CODE_MAX = 24;
/** How often a device's own rows are trimmed to the per-device cap: every Nth row it writes. */
const TRIM_EVERY = 25;

export type CallOutcome = "ok" | "denied" | "quota" | "gate" | "error";

export interface CallRow {
  id: number;
  ts: string;
  device: string;
  tool: string;
  wiki: string;
  outcome: CallOutcome;
  code: string;
  detail: string;
  ip: string;
  country: string;
  session: string;
}

type Row = Record<string, SqlStorageValue>;

/** One line of text, cut to a width: control characters (a forged line in the owner's terminal) become spaces. */
export const oneLine = (s: unknown, max: number): string => String(s ?? "").replace(/[\p{Cc}\p{Cf}\u2028\u2029]/gu, " ").slice(0, max);

export class Calls {
  constructor(private readonly sql: SqlStorage) {}

  add(c: { device: string; tool: string; wiki: string; outcome: CallOutcome; code?: string; detail?: string; session?: string }, meta: ReqMeta): void {
    const id = Number(
      this.sql.exec(
        `INSERT INTO call_log (ts, device, tool, wiki, outcome, code, detail, ip, country, session) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id`,
        nowIso(), oneLine(c.device, 16), oneLine(c.tool, TOOL_MAX), oneLine(c.wiki, ABOUT_MAX), c.outcome, oneLine(c.code ?? "", CODE_MAX),
        oneLine(c.detail ?? "", DETAIL_MAX), oneLine(meta.ip, 64), oneLine(meta.country, 4), oneLine(c.session ?? "", 12),
      ).one()["id"],
    );
    if (id % TRIM_EVERY === 0) this.trim(oneLine(c.device, 16));
  }

  /** Keep a device's newest CALLS_PER_DEVICE rows. */
  trim(device: string): number {
    return this.sql.exec(
      `DELETE FROM call_log WHERE device = ? AND id <= (SELECT id FROM call_log WHERE device = ? ORDER BY id DESC LIMIT 1 OFFSET ?)`,
      device, device, CALLS_PER_DEVICE,
    ).rowsWritten;
  }

  list(q: { device?: string; outcome?: string; limit: number }): CallRow[] {
    const where: string[] = [];
    const args: (string | number)[] = [];
    if (q.device) { where.push("device = ?"); args.push(q.device); }
    if (q.outcome) { where.push("outcome = ?"); args.push(q.outcome); }
    const rows = this.sql.exec(`SELECT * FROM call_log ${where.length ? `WHERE ${where.join(" AND ")}` : ""} ORDER BY id DESC LIMIT ?`, ...args, q.limit).toArray();
    return rows.map((r: Row) => ({
      id: r["id"] as number, ts: r["ts"] as string, device: r["device"] as string, tool: r["tool"] as string, wiki: r["wiki"] as string,
      outcome: r["outcome"] as CallOutcome, code: r["code"] as string, detail: r["detail"] as string, ip: r["ip"] as string,
      country: r["country"] as string, session: r["session"] as string,
    }));
  }

  /** Drop what is past its age or the overall row cap. */
  prune(): number {
    const cut = new Date(Date.now() - CALLS_KEEP_DAYS * DAY_MS).toISOString().replace(/\.\d{3}Z$/, "Z");
    const old = this.sql.exec(`DELETE FROM call_log WHERE ts < ?`, cut).rowsWritten;
    const over = this.sql.exec(`DELETE FROM call_log WHERE id <= (SELECT id FROM call_log ORDER BY id DESC LIMIT 1 OFFSET ?)`, CALLS_MAX_ROWS).rowsWritten;
    return old + over;
  }
}
