// The correction tool (F44, J261): how an agent device that is NOT the operator's CLI files what the operator corrected, so the
// learning loop sees it. The local hook files a correction as an issue row the engine itself writes (source `correction`, the
// reserved tag `correction`, the operator's words in an `Operator:` line of the body: `shapa learn` reads those). A hosted agent may
// not write that tag or that source (reach.ts `baselineKeepsEngineTags`, a baseline device creates no issue at all), so this is the
// one door: the SERVER writes the row, from words the agent supplies, and nothing else the agent says reaches the row.
//
//   - the agent gives the operator's words (`text`) and optionally what it had just said (`before`); both are flattened to one line,
//     so a text with a line break cannot forge a second `Operator:` line, and pass the FULL personal-data gate;
//   - tags, source and the line that names the filing device are set here; the agent sets none of them;
//   - one filing of the same words is one row (identical text is stored once); a device files at most CORRECTIONS_PER_HOUR an hour,
//     counted from its own rows, on top of any profile quota;
//   - the row carries no `soft` tag: it is a stated correction. The learning loop still decides what becomes a principle.

import { type Device, needScope, randomHex } from "./devices.js";
import { ApiError } from "./errors.js";
import { piiGate } from "./piigate.js";
import { buildData, normTags, nowIso, oneLine, type Normalized } from "./records.js";
import type { Repo } from "./repo.js";
import { wikiFor } from "./ledger.js";

export const CORRECTION_TEXT_MAX = 600;
export const CORRECTION_BEFORE_MAX = 300;
export const CORRECTIONS_PER_HOUR = 20;
export const CORRECTION_TAG = "correction";
/** What the engine's own hook writes as the row's source: the session start and the learning loop read it. */
export const CORRECTION_SOURCE = "correction";

/** The first sentence of the words, as the local hook makes the row's summary (at most 160 characters, one line). */
/** One line: control and format characters become spaces, runs of whitespace one space. */
const flat = (text: string, max: number): string => oneLine(String(text).replace(/[\p{Cc}\p{Cf}]/gu, " "), max * 4).slice(0, max).trim();

const firstSentence = (text: string): string => oneLine(text.split(/(?<=[.!?])\s+/, 1)[0] ?? text, 160);

/** What the tool answers: the id of the row it filed or found (null when an identical row exists that this device may not read: it is
 *  told only that the words are filed, never which record holds them), and whether this call made it. */
export interface Filed {
  id: string | null;
  created: boolean;
  warnings?: string[];
}

export function fileCorrection(repo: Repo, d: Device, wiki: string, input: { text: string; before?: string | undefined }): Filed {
  needScope(d, "write");
  wikiFor(repo, d, wiki);
  // One line each: a line break in the agent's text must not start a second `Operator:` line of the body.
  const words = flat(input.text, CORRECTION_TEXT_MAX);
  if (!/[\p{L}\p{N}]/u.test(words)) throw new ApiError("invalid", "a correction is the operator's words: give the text that corrected you");
  const before = input.before === undefined ? "" : flat(input.before, CORRECTION_BEFORE_MAX);
  const summary = firstSentence(words);
  // Who filed it is the row's `device` (the last writer), not a line of the body: the same words from two devices are one row.
  const body = [`Operator: ${words}`, ...(before ? [`Agent before: ${before}`] : [])].join("\n");
  // Personal and sensitive data never enters a wiki through an app: refused with the category named, at the full level.
  const warnings = piiGate([summary, body], [CORRECTION_TAG]);
  const warn = (c: Filed): Filed => (warnings.length ? { ...c, warnings } : c);

  // The same words are one row: found through the raw store (a baseline device reads no repo issues, and would otherwise file a
  // duplicate every time), and named only when this device could read it.
  const same = repo.raw.identicalRow(wiki, "I", summary, body);
  if (same) return warn({ id: repo.get(wiki, same.id) ? same.id : null, created: false });

  const hourAgo = new Date(Date.now() - 3_600_000).toISOString().replace(/\.\d{3}Z$/, "Z");
  const filed = Number(repo.raw.sql.exec(`SELECT COUNT(*) AS n FROM records WHERE kind = 'I' AND deleted = 0 AND device = ? AND created >= ?`, d.name, hourAgo).one()["n"]);
  if (filed >= CORRECTIONS_PER_HOUR) {
    throw new ApiError("rate_limited", `this device has filed ${filed} corrections in the last hour (the limit is ${CORRECTIONS_PER_HOUR}): wait, or tell the operator to file the rest`, undefined, { "Retry-After": "600" });
  }
  const id = repo.allocId(wiki, "I");
  const built = buildData("I", id, { summary, body, alias: null, source: CORRECTION_SOURCE, session: "" });
  const ts = nowIso();
  const n: Normalized = { id, uid: randomHex(16), kind: "I", created: ts, updated: ts, deleted: false, alias: "", data: built.data, tags: normTags([CORRECTION_TAG]), links: [] };
  repo.save(wiki, n, d.name, null);
  return warn({ id, created: true });
}
