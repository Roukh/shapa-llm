// Whether two rules are about the same subject: the lexical half of the local engine's `learn._same_subject` (a share of
// their words, `CHURN_NEAR`; the engine adds a vector test, the Worker has no embedder on this path, so it refuses
// whatever the words do not tie). An agent that supersedes a rule deletes it, so it may delete only what it is about.
// tests/test_parity.py holds the word lists, the stemmer and the threshold equal, and hosted/test/subject-cases.json is
// run by both sides.

export const STOP_WORDS: readonly string[] = [
  "the", "and", "for", "that", "this", "with", "from", "have", "has", "had", "was", "were", "are", "not", "but", "you", "your", "its", "it's",
  "into", "than", "then", "them", "they", "their", "there", "here", "what", "when", "which", "will", "would", "should", "could", "can", "cant",
  "dont", "don't", "did", "does", "done", "about", "just", "please", "also", "any", "all", "one", "out", "use", "using", "used", "need", "needs",
  "want", "wants", "make", "made", "more", "most", "some", "such", "very", "only", "over", "under", "after", "before", "again", "still", "wrong",
  "said", "told", "yes", "nope", "nah", "no", "yet", "now", "how", "why", "who", "whom", "let", "lets", "get", "got", "been", "being", "too",
  "via", "per", "our", "rather", "instead", "opposed",
];
export const NEGATION_WORDS: readonly string[] = [
  "never", "not", "no", "dont", "don't", "doesn't", "didn't", "avoid", "without", "stop", "cannot", "can't", "won't", "shouldn't", "mustn't",
  "nothing", "nobody",
];
const STOP: ReadonlySet<string> = new Set(STOP_WORDS);
const NEGATION: ReadonlySet<string> = new Set(NEGATION_WORDS);
/** The share of words two statements must have in common (Dice) to be about one subject. */
export const SAME_SUBJECT = 0.2;

const WORD = /[\p{L}\p{N}]+/gu;
const ASCII = /^[\x00-\x7f]*$/;
const DIGITS = /^\p{Nd}+$/u;

function stem(w: string): string {
  if (ASCII.test(w) && w.length > 4) {
    for (const suf of ["ing", "ed", "es", "ly", "s"]) {
      if (w.endsWith(suf) && w.length - suf.length >= 3) return w.slice(0, -suf.length);
    }
  }
  return w;
}

export function tokens(text: string): Set<string> {
  const out = new Set<string>();
  for (const w of String(text ?? "").normalize("NFKC").toLowerCase().match(WORD) ?? []) {
    if (STOP.has(w) || NEGATION.has(w)) continue;
    if ([...w].length < (ASCII.test(w) ? 3 : 2) && !DIGITS.test(w)) continue;
    out.add(stem(w));
  }
  return out;
}

export function dice(a: ReadonlySet<string>, b: ReadonlySet<string>): number {
  if (!a.size || !b.size) return 0;
  let both = 0;
  for (const x of a) if (b.has(x)) both++;
  return (2 * both) / (a.size + b.size);
}

/** The wordings of a rule: its summary and the `Also:` lines of its body above the evidence. */
function wordings(summary: string, body: string): string[] {
  const out = [summary];
  for (const raw of String(body ?? "").split(/\r?\n/)) {
    if (raw.trim() === "Evidence:") break;
    const line = raw.trimEnd();
    if (line.startsWith("Also:")) out.push(line.replace(/^Also:\s*/, ""));
  }
  return out;
}

/** Word pairs that say opposite things (the engine's `learn.ANTONYMS`). */
export const ANTONYMS: readonly (readonly [string, string])[] = [
  ["always", "never"], ["add", "remove"], ["enable", "disable"], ["use", "avoid"], ["allow", "forbid"], ["allow", "block"],
  ["keep", "drop"], ["include", "exclude"], ["before", "after"], ["with", "without"], ["increase", "decrease"], ["open", "close"],
  ["show", "hide"], ["require", "skip"], ["commit", "revert"],
];

/** The text as the polarity tests read it (the engine's `learn._polarity_text`): NFKC, lower case, curly quotes straight, `n't` spelled `not`. */
const polarityText = (text: string): string => String(text ?? "").normalize("NFKC").toLowerCase().replace(/’/g, "'").replace(/n't\b/g, " not");
const polarityWords = (text: string): string[] => polarityText(text).match(WORD) ?? [];

function negated(text: string): boolean {
  const s = polarityText(text).replace(/\b(?:rather than|instead of|as opposed to)\b/g, " not ");
  return ((s.match(WORD) ?? []).filter((w) => NEGATION.has(w)).length % 2) === 1;
}

/** Whether two statements say the opposite: one negated and not the other, or an antonym pair split between them (the engine's `learn.opposite`). */
export function opposite(a: string, b: string): boolean {
  if (negated(a) !== negated(b)) return true;
  const wa = new Set(polarityWords(a));
  const wb = new Set(polarityWords(b));
  return ANTONYMS.some(([x, y]) => (wa.has(x) && wb.has(y) && !wb.has(x) && !wa.has(y)) || (wa.has(y) && wb.has(x) && !wb.has(y) && !wa.has(x)));
}

/** Whether `text` is about what the rule (`summary`, `body`) says, and does not say the opposite of it: an inverted rule is a
 *  conflict for the operator's CLI to settle, so an agent's supersede never passes it (the word match drops negation words; this
 *  test keeps them). */
export function sameSubject(text: string, summary: string, body = ""): boolean {
  const qt = tokens(text);
  return wordings(summary, body).some((w) => dice(qt, tokens(w)) >= SAME_SUBJECT && !opposite(text, w));
}
