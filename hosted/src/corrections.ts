// The correction tool (F44, J261): how an agent device that is NOT the operator's CLI files what the operator corrected, so the
// learning loop sees it. The local hook files a correction as an issue row the engine itself writes (source `correction`, the
// reserved tag `correction`, the operator's words in an `Operator:` line of the body: `shapa learn` reads those). A hosted agent may
// not write that tag or that source (reach.ts `baselineKeepsEngineTags`, a baseline device creates no issue at all), so this is the
// one door: the SERVER writes the row, from words the agent supplies, and nothing else the agent says reaches the row.
//
//   - the agent gives the operator's words (`text`) and optionally what it had just said (`before`); both are flattened to one line,
//     so a text with a line break cannot forge a second `Operator:` line, and pass the FULL personal-data gate;
//   - tags, source and the line that names the filing device are set here; the agent sets none of them;
//   - one filing of the same words is one row (identical text is stored once); there is no cap of its own (a count of rows is capped
//     only where a measured limit needs it): the write quota of the device profile is the only limit, a correction is one write;
//   - the row carries no `soft` tag: it is a stated correction. The learning loop still decides what becomes a principle.

import { type Device, needScope, randomHex } from "./devices.js";
import { ApiError } from "./errors.js";
import { AGENT_LABEL_MAX } from "./instructions.js";
import { piiGate } from "./piigate.js";
import { isAgent, isBaseline } from "./reach.js";
import { buildData, normTags, nowIso, oneLine, type Normalized } from "./records.js";
import type { Repo } from "./repo.js";
import { wikiFor } from "./ledger.js";

export const CORRECTION_TEXT_MAX = 600;
export const CORRECTION_BEFORE_MAX = 300;
export const CORRECTION_TAG = "correction";
/** What the engine's own hook writes as the row's source: the session start and the learning loop read it. */
export const CORRECTION_SOURCE = "correction";
/** The source of a correction an AGENT device relayed (the local engine's `learn.AGENT_RELAYED_PREFIX`, tests/test_parity.py): it is
 *  that device's claim about what the operator said, so `learn pending` and the metrics tell it from a row the hook wrote. */
export const CORRECTION_AGENT_PREFIX = "correction:agent:";
/** The body line that says so, in the row itself (the same words for every device, so identical words are still one row). */
export const CORRECTION_RELAYED_LINE = "Relayed by an agent, not typed by the operator: check it before acting on it.";

/** What the row says about who filed it: letters, digits and `._-` of the device name, so it can neither forge a source nor a line. */
const agentSource = (d: Device): string => CORRECTION_AGENT_PREFIX + (d.name.replace(/[^A-Za-z0-9._-]/g, "").slice(0, AGENT_LABEL_MAX) || "device");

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
  // A baseline device creates no issue at all, and its word about what the operator said is the least checked of any: it files none.
  if (isBaseline(d)) throw new ApiError("forbidden", "a baseline device may not file a correction: tell the operator what was corrected");
  wikiFor(repo, d, wiki);
  // One line each: a line break in the agent's text must not start a second `Operator:` line of the body.
  const words = flat(input.text, CORRECTION_TEXT_MAX);
  if (!/[\p{L}\p{N}]/u.test(words)) throw new ApiError("invalid", "a correction is the operator's words: give the text that corrected you");
  const before = input.before === undefined ? "" : flat(input.before, CORRECTION_BEFORE_MAX);
  const summary = firstSentence(words);
  // Who filed it is the row's `device` (the last writer), not a line of the body: the same words from two devices are one row.
  const agent = isAgent(d);
  const body = [...(agent ? [CORRECTION_RELAYED_LINE] : []), `Operator: ${words}`, ...(before ? [`Agent before: ${before}`] : [])].join("\n");
  // Personal and sensitive data never enters a wiki through an app: refused with the category named, at the full level.
  const warnings = piiGate([summary, body], [CORRECTION_TAG]);
  const warn = (c: Filed): Filed => (warnings.length ? { ...c, warnings } : c);

  // The same words are one row: found through the raw store (a baseline device reads no repo issues, and would otherwise file a
  // duplicate every time), and named only when this device could read it.
  const same = repo.raw.identicalRow(wiki, "I", summary, body);
  if (same) return warn({ id: repo.get(wiki, same.id) ? same.id : null, created: false });

  const id = repo.allocId(wiki, "I");
  const built = buildData("I", id, { summary, body, alias: null, source: agent ? agentSource(d) : CORRECTION_SOURCE, session: "" });
  const ts = nowIso();
  const n: Normalized = { id, uid: randomHex(16), kind: "I", created: ts, updated: ts, deleted: false, alias: "", data: built.data, tags: normTags([CORRECTION_TAG]), links: [] };
  repo.save(wiki, n, d.name, null);
  return warn({ id, created: true });
}
