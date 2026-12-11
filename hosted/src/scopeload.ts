// On-demand scoped load, the Worker's twin of shapa/scope.py (`load`): the records tagged for an action, service or folder,
// IN FULL and none cut, paged. The scope is named by the caller (the Worker sees no tool call), the text is the same the
// local hook prints (`hosted/test/scope-cases.json` is replayed through both renderers), and every device reads through its
// own view: a baseline device sees what its reach shows, so a hidden rule is never in a page. Read-only.

import { type Device, needScope, needWiki } from "./devices.js";
import { fail } from "./errors.js";
import { ACTIONS, ACTION_PREFIX, FOLDER_PREFIX, SERVICE_PREFIX, WORKFLOW_TAG } from "./records.js";
import type { Repo } from "./repo.js";
import { BASELINE_TAG } from "./tags.js";
import { FOLDER_RE, FOLDER_TAG_MAX, SERVICE_RE } from "./gates.js";

/** The local engine's `scope.PAGE_CHARS` and fixed texts (tests/test_parity.py holds them equal). */
export const SCOPE_PAGE_CHARS = 6000;
export const SCOPE_OPEN = "<shapa-scope>";
export const SCOPE_CLOSE = "</shapa-scope>";
export const SCOPE_HEAD = "SCOPE ";
export const SCOPE_MORE = "SCOPE MORE: ";
const MAX_RECORDS = 2000; // records of one wiki one scope may name: far above any real set, a bound on the read

export interface Scopes { actions: string[]; services: string[]; folders: string[] }
export interface ScopeRecord { id: string; wiki: string; rev: string; lines: string[] }
export interface ScopePart { key: string; id: string; text: string }
export interface ScopeLoad { scopes: string[]; count: number; parts: number; pages: number; page: number; ids: string[]; text: string }

const uniq = (xs: readonly string[]): string[] => [...new Set(xs)];
const cpLen = (s: string): number => Array.from(s).length;

/** Scopes with every value no tag can carry dropped (`scope.valid`). */
export function validScopes(s: Scopes): Scopes {
  return {
    actions: uniq(s.actions).filter((a) => ACTIONS.includes(a)),
    services: uniq(s.services).filter((v) => SERVICE_RE.test(v) && (SERVICE_PREFIX + v).length <= FOLDER_TAG_MAX),
    folders: uniq(s.folders).filter((f) => FOLDER_RE.test(f) && (FOLDER_PREFIX + f).length <= FOLDER_TAG_MAX && !f.split("/").some((p) => p === "." || p === "..")),
  };
}
export const scopeKeys = (s: Scopes): string[] => [...s.actions.map((a) => ACTION_PREFIX + a), ...s.services.map((v) => SERVICE_PREFIX + v), ...s.folders.map((f) => FOLDER_PREFIX + f)];
const flags = (s: Scopes): string => [...s.actions.map((a) => `--action ${a}`), ...s.services.map((v) => `--service ${v}`), ...s.folders.map((f) => `--folder ${f}`)].join(" ");

/** A record's text as parts of at most SCOPE_PAGE_CHARS characters: a long one is split by lines, each later part headed by its id. */
export function scopeParts(rec: ScopeRecord): ScopePart[] {
  const limit = SCOPE_PAGE_CHARS - 80;
  const chunks: string[][] = [[]];
  let size = 0;
  for (const line of rec.lines) {
    const cps = Array.from(line);
    const pieces: string[] = [];
    for (let i = 0; i < Math.max(cps.length, 1); i += limit) pieces.push(cps.slice(i, i + limit).join(""));
    for (const piece of pieces) {
      const n = cpLen(piece);
      if (chunks[chunks.length - 1]!.length && size + n + 1 > limit) { chunks.push([]); size = 0; }
      chunks[chunks.length - 1]!.push(piece);
      size += n + 1;
    }
  }
  return chunks.map((chunk, i) => ({
    key: `${rec.wiki}/${rec.id}@${rec.rev}#${i + 1}`, id: rec.id,
    text: (i === 0 ? chunk : [`[${rec.id} part ${i + 1}/${chunks.length}]`, ...chunk]).join("\n"),
  }));
}

/** Greedy pages of at most SCOPE_PAGE_CHARS characters, never splitting a part. */
export function scopePages(parts: ScopePart[]): ScopePart[][] {
  const pages: ScopePart[][] = [];
  let size = 0;
  for (const p of parts) {
    const n = cpLen(p.text) + 1;
    if (!pages.length || (size + n > SCOPE_PAGE_CHARS && pages[pages.length - 1]!.length)) { pages.push([]); size = 0; }
    pages[pages.length - 1]!.push(p);
    size += n;
  }
  return pages;
}

export function renderScope(s: Scopes, shown: ScopePart[], page: number, pages: number, records: number, afterParts: number): string {
  const head = `${SCOPE_HEAD}${scopeKeys(s).join(" ")}: ${records} record${records !== 1 ? "s" : ""}, page ${page} of ${pages}. The operator's rules, memories, skills and workflows tagged for what you are doing now, in full:`;
  const lines = [SCOPE_OPEN, head, ...shown.map((p) => p.text)];
  if (afterParts > 0) {
    const later = pages - page;
    lines.push(`${SCOPE_MORE}${afterParts} part${afterParts !== 1 ? "s" : ""} on ${later} more page${later !== 1 ? "s" : ""}; load the next: shapa scope load ${flags(s)} --page ${page + 1}`);
  }
  lines.push(SCOPE_CLOSE);
  return lines.join("\n");
}

/** `scope.load_records`: one page of records already read. */
export function loadRecords(recs: ScopeRecord[], s: Scopes, pageIn = 1): ScopeLoad {
  const parts = recs.flatMap(scopeParts);
  const pages = scopePages(parts);
  const total = Math.max(pages.length, 1);
  const page = Math.max(1, Math.min(Math.trunc(pageIn) || 1, total));
  const shown = pages[page - 1] ?? [];
  const after = pages.slice(page).reduce((n, pg) => n + pg.length, 0);
  const keys = scopeKeys(s);
  return {
    scopes: keys, count: recs.length, parts: parts.length, pages: total, page, ids: shown.map((p) => p.id),
    text: keys.length && recs.length ? renderScope(s, shown, page, total, recs.length, after) : "",
  };
}

const neutral = (t: string): string => t.replaceAll("<", "‹").replaceAll(">", "›");

function blockLines(label: string, kind: string, id: string, tags: readonly string[], head: string, body: string): string[] {
  const prefixes = [ACTION_PREFIX, SERVICE_PREFIX, FOLDER_PREFIX, "stage:"];
  const scoped = [...tags].sort().filter((t) => prefixes.some((p) => t.startsWith(p))).join(" ");
  const lines = [`[${id} ${kind} ${label}${scoped ? ` ${scoped}` : ""}] ${neutral(head.split(/\s+/).filter(Boolean).join(" "))}`];
  // the line boundaries of Python's str.splitlines, so both sides cut a body into the same lines
  if (body.trim()) for (const line of body.trim().split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/)) lines.push(`| ${neutral(line.trimEnd())}`);
  return lines;
}

const order = (id: string): [number, number] => [Math.max("RMD".indexOf(id[0]!), -1), Number(id.slice(1)) || 0];

/** Every record of the wiki tagged for any scope, through the device's view: a rule or memory, the active version of a skill or
 *  workflow; never a stage-0 record (the session start carries those). */
function recordsFor(repo: Repo, wiki: string, label: string, keys: string[]): ScopeRecord[] {
  const marks = keys.map(() => "?").join(",");
  const ids = repo.sql
    .exec(`SELECT DISTINCT id FROM record_tags WHERE wiki = ? AND tag IN (${marks}) AND kind IN ('R','M','E','C','S','D')${repo.vis("vis")} LIMIT ?`, wiki, ...keys, MAX_RECORDS)
    .toArray().map((r) => r["id"] as string);
  const out: ScopeRecord[] = [];
  for (const id of ids.sort((a, b) => order(a)[0] - order(b)[0] || order(a)[1] - order(b)[1])) {
    const s = repo.get(wiki, id);
    if (!s || s.deleted || s.tags.includes(BASELINE_TAG)) continue;
    let lines: string[];
    if (s.kind === "R" || s.kind === "M") {
      lines = blockLines(label, s.kind === "R" ? "rule" : "memory", id, s.tags, String(s.data["summary"] ?? ""), String(s.data["body"] ?? ""));
    } else if (s.kind === "D" && s.tags.includes("status:active") && (s.tags.includes("skill") || s.tags.includes(WORKFLOW_TAG))) {
      const prefix = s.tags.includes(WORKFLOW_TAG) ? "workflow:" : "skill:";
      const name = [...s.tags].sort().find((t) => t.startsWith(prefix))?.slice(prefix.length) ?? "";
      const ver = [...s.tags].sort().find((t) => t.startsWith("v:"))?.slice(2) ?? "";
      lines = blockLines(label, `${prefix.slice(0, -1)} ${name} v${ver}`.trim(), id, s.tags, String(s.data["title"] ?? ""), String(s.data["body"] ?? ""));
    } else continue;
    out.push({ id, wiki: label, rev: String(s.rev), lines });
  }
  return out;
}

/** The MCP `scope_load` and REST `GET /v1/wikis/{wiki}/scope`: the global wiki's records, then the named wiki's. */
export function loadScope(repo: Repo, d: Device, wiki: string, input: Scopes, page = 1): ScopeLoad {
  needScope(d, "read");
  needWiki(d, wiki);
  if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}`);
  const s = validScopes(input);
  const keys = scopeKeys(s);
  if (!keys.length) fail("invalid", `name at least one scope: action (one of ${ACTIONS.join(", ")}), service or folder`);
  const recs: ScopeRecord[] = [];
  if (wiki !== "global" && repo.wiki("global")) recs.push(...recordsFor(repo, "global", "global", keys));
  recs.push(...recordsFor(repo, wiki, wiki === "global" ? "global" : "repo", keys));
  return loadRecords(recs, s, page);
}
