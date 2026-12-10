// The deterministic verifier of an agent device's skill edit (operator decision M277, 2026-12-10): no model call,
// no network. skilledit.ts writes the new version, runs `verifyEdit` in the same request, and only a version
// that passes every check goes live; a failing one stays `pending`, with this verdict stored on it (the `verify`
// line of its frontmatter) and returned to the caller. The personal-data gate and the size cap are the two checks
// that REFUSE (nothing is stored, so a value or a megabyte never lands in a pending version); they are listed in
// the verdict by skilledit.ts. An LLM review of what these checks cannot judge is a later stage (a ledger job).

import { views } from "./pii.js";
import table from "./injection-patterns.json";
import { words } from "./skillmatch.js";

export interface Check { id: string; ok: boolean; note?: string }
export interface Verdict { ok: boolean; checks: Check[] }

interface Spec { id: string; re: string }
/** The phrases of an injected instruction, shared with learn.py (shapa/assets/injection-patterns.json, held equal by
 *  tests/test_parity.py). The `fragments` list (URLs, shell pieces) is learn's alone: a skill body may hold them. */
const PHRASES = (table as unknown as { phrases: Spec[] }).phrases.map((p) => ({ id: p.id, re: new RegExp(p.re, "iu") }));

/** More than this share of the previous body's lines dropped is a rewrite: review needed. */
export const REWRITE_SHARE = 0.5;

const COMMENT = /<!--[\s\S]*?-->/g;
const lines = (text: string): number => text.split(/\r?\n/).filter((l) => l.trim() !== "").length;

/** The id of the first injected-instruction phrase in `text`, or null. Each decoded layer (entities, %XX, escapes,
 *  base64 and hex text) is read as written and with every run of markup or punctuation folded to one space, so a
 *  phrase split across lines, words of a list item or an HTML comment still reads as the phrase. */
export function injectionIn(text: string): string | null {
  for (const v of views(text)) {
    const plain = v.replace(COMMENT, " ");
    for (const view of [v, plain.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ")]) {
      for (const p of PHRASES) if (p.re.test(view)) return p.id;
    }
  }
  return null;
}

export interface EditIn {
  name: string;
  /** The frontmatter name and description exactly as sent (undefined: absent). */
  given: { name?: string; description?: string };
  /** The one-line description the new version stores, and the text (frontmatter and body) it stores. */
  description: string;
  text: string;
  /** The new body after the frontmatter, and the previous active version's body and description. */
  body: string;
  oldBody: string;
  oldDescription: string;
}

export function verifyEdit(i: EditIn): Verdict {
  const checks: Check[] = [];
  const add = (id: string, ok: boolean, note?: string): void => { checks.push(note === undefined || ok ? { id, ok } : { id, ok, note }); };

  add("name", i.given.name === undefined || i.given.name === i.name, `name: the frontmatter name is not ${i.name}`);
  add("description", i.given.description === undefined ? i.description !== "" : i.given.description.trim() !== "", "description: blank");
  const hit = injectionIn(i.text);
  add("injection", hit === null, `injection: instruction-like phrase (${hit})`);
  const before = lines(i.oldBody);
  const after = lines(i.body);
  const dropped = Math.max(0, before - after);
  add("rewrite", before === 0 || dropped <= before * REWRITE_SHARE, `rewrite: review needed (${dropped} of ${before} lines dropped)`);
  // The description feeds skill_match: it must hold a word the skill already answers to (its name, its last description).
  const own = new Set([...words(i.name.replaceAll("-", " ")), ...words(i.oldDescription)]);
  const mine = words(i.description);
  add("match", mine.length > 0 && mine.some((w) => own.has(w)), mine.length === 0 ? "match: the description holds no matchable word" : "match: the description shares no word with the skill's name or its previous description");
  return { ok: checks.every((c) => c.ok), checks };
}
