// Skills as stored, versioned records, mirroring shapa/skills.py. A skill version is a document
// tagged `skill`, `skill:NAME`, `v:N` and `status:active|pending|previous`; the body is a SKILL.md
// (frontmatter with the name and a one-line description, then the text). The Worker reads them,
// and files a *pending* new version when a memory, rule or issue saved through REST or MCP names
// a skill; a lesson never activates one. The one REST/MCP edit of a skill is an AGENT device's (skilledit.ts):
// a new active version beside the one it replaces, which the operator rolls back with `shapa skill activate`
// (which reaches the store through sync).
//
// Skill FILES are the source of truth (the operator's library, and a repo's `.shapa/skills/`): the
// local `shapa skill mirror` writes them as these versions, and they reach this store as ordinary
// record syncs. Every active version is readable by every device, a baseline one included (tags.ts
// `baseVisible`); a pending or previous version is read only by a full device. `matchTask` is the
// `skill_match` MCP tool.

import { type Device, needScope, needWiki, randomHex, wikiAllowed } from "./devices.js";
import { fail } from "./errors.js";
import { DOC_BODY_MAX, SKILL_TAG, buildData, normTags, nowIso, oneLine, type Normalized } from "./records.js";
import { Repo, type Stored } from "./repo.js";
import { MATCH_MAX, matchSkills, type Candidate, type SkillMatch } from "./skillmatch.js";

export const NAME_RE = /^[a-z0-9][a-z0-9-]{0,63}$/;
export const DESCRIPTION_MAX = 1024;
const LESSON_BODY_MAX = 1500;
export const MAX_LESSONS = 3;       // skills (or workflows) one row may file a lesson for
export const MAX_PENDING = 5;       // pending versions of one skill; lessons past it are not filed
const FRONT_RE = /^---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/;
const STATUSES = ["active", "pending", "previous"] as const;
export type SkillStatus = (typeof STATUSES)[number];

export interface SkillVersion {
  name: string;
  version: number;
  status: SkillStatus;
  description: string;
  body: string;
  id: string;
  created: string;
}

export function splitSkill(text: string): { fields: Record<string, string>; body: string } {
  const m = FRONT_RE.exec(text);
  if (!m) return { fields: {}, body: text.trim() };
  const fields: Record<string, string> = {};
  for (const line of m[1]!.split(/\r?\n/)) {
    const i = line.indexOf(":");
    if (i > 0 && /^[A-Za-z_][\w-]*$/.test(line.slice(0, i).trim())) fields[line.slice(0, i).trim()] = line.slice(i + 1).trim();
  }
  return { fields, body: text.slice(m[0].length).trim() };
}

export const compose = (name: string, description: string, body: string): string => `---\nname: ${name}\ndescription: ${description}\n---\n${body}`;

/** A skill version's name, number and status from its tags alone (no body is read), or null. */
export function headOf(tags: readonly string[]): { name: string; version: number; status: SkillStatus } | null {
  if (!tags.includes(SKILL_TAG)) return null;
  const tag = (prefix: string) => [...tags].sort().find((t) => t.startsWith(prefix))?.slice(prefix.length) ?? "";
  const name = tag("skill:");
  const version = tag("v:");
  const status = tag("status:") || "pending";
  if (!NAME_RE.test(name) || !/^\d{1,6}$/.test(version) || !(STATUSES as readonly string[]).includes(status)) return null;
  return { name, version: Number(version), status: status as SkillStatus };
}

export function toVersion(s: Stored): SkillVersion | null {
  if (s.deleted || s.kind !== "D") return null;
  const h = headOf(s.tags);
  if (!h) return null;
  const { name, version, status } = h;
  const { fields, body } = splitSkill(String(s.data["body"] ?? ""));
  return { name, version, status, description: oneLine(fields["description"] ?? "", DESCRIPTION_MAX), body, id: s.id, created: s.created };
}

export function versionsOf(repo: Repo, wiki: string, name?: string): SkillVersion[] {
  const out: SkillVersion[] = [];
  for (const s of repo.live(wiki, ["D"])) {
    const v = toVersion(s);
    if (v && (name === undefined || v.name === name)) out.push(v);
  }
  return out.sort((a, b) => a.version - b.version || (a.created < b.created ? -1 : 1));
}

/** The version served by name: the active one (the highest if a race left two), never a pending one. */
function served(vs: SkillVersion[]): SkillVersion | undefined {
  const active = vs.filter((v) => v.status === "active");
  return active[active.length - 1];
}

export interface SkillSummary { name: string; description: string; active: number | null; pending: number[]; versions: number }

export function summaries(repo: Repo, wiki: string): SkillSummary[] {
  const by = new Map<string, SkillVersion[]>();
  for (const v of versionsOf(repo, wiki)) by.set(v.name, [...(by.get(v.name) ?? []), v]);
  return [...by.entries()].sort(([a], [b]) => (a < b ? -1 : 1)).map(([name, vs]) => {
    const active = vs.filter((v) => v.status === "active");
    return {
      name, description: (served(vs) ?? vs[vs.length - 1])?.description ?? "", active: active.length ? active[active.length - 1]!.version : null,
      pending: vs.filter((v) => v.status === "pending").map((v) => v.version), versions: vs.length,
    };
  });
}

/** Characters of skill summaries one MCP listing page carries (`LIST_PAGE_CHARS` in skills.py). A library of hundreds of skills
 *  is over 100,000 characters, which an agent client refuses whole: a page stays under that and the answer names the next. */
export const LIST_PAGE_CHARS = 30_000;

export interface SkillPage { skills: SkillSummary[]; total: number; page: number; pages: number; next?: string }

/** `items` in pages of at most `chars` serialized characters, whole entries only (one larger than a page stands alone); an
 *  empty list is one empty page. The twin of `paginate` in skills.py. */
export function paginate<T>(items: readonly T[], chars: number = LIST_PAGE_CHARS): T[][] {
  const pages: T[][] = [[]];
  let used = 0;
  for (const it of items) {
    const size = JSON.stringify(it).length + 2;
    if (pages[pages.length - 1]!.length && used + size > chars) {
      pages.push([]);
      used = 0;
    }
    pages[pages.length - 1]!.push(it);
    used += size;
  }
  return pages;
}

/** One page of a listing, 1-based; `next` names the call while more follows. A page outside 1..pages is a 400 naming the count. */
export function listPage(items: readonly SkillSummary[], page: number = 1): SkillPage {
  const pages = paginate(items);
  if (!Number.isInteger(page) || page < 1 || page > pages.length) fail("invalid", `page must be a whole number from 1 to ${pages.length} (${items.length} skills in all)`);
  const out: SkillPage = { skills: pages[page - 1]!, total: items.length, page, pages: pages.length };
  if (page < pages.length) out.next = `${pages.slice(page).reduce((n, p) => n + p.length, 0)} more skills: call skills with page ${page + 1} (of ${pages.length})`;
  return out;
}

export function listSkills(repo: Repo, d: Device, wiki: string): SkillSummary[] {
  needScope(d, "read");
  needWiki(d, wiki);
  if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}`);
  return summaries(repo, wiki);
}

export function getSkill(repo: Repo, d: Device, wiki: string, name: string, version?: number): SkillVersion {
  needScope(d, "read");
  needWiki(d, wiki);
  if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}`);
  const vs = versionsOf(repo, wiki, name);
  const v = version === undefined ? served(vs) : vs.find((x) => x.version === version);
  if (!v) fail("not_found", `no ${version === undefined ? "active " : ""}skill ${name}${version === undefined ? " (a pending version is read with ?version=N)" : ` version ${version}`} in ${wiki}`);
  return v;
}

// --- matching a task to skills ----------------------------------------------------------------

const MATCH_HEAD = 4096;       // characters of a skill body read to find its description
const MATCH_POOL = 2000;       // active skills of one wiki looked at

/** The active skills of a wiki as match candidates, through the device's view (a baseline device sees every
 *  active skill, never a pending or previous version). Read from the tag index and a body prefix: a skill body
 *  may be 1 MB, and a whole library is matched at once. The highest active version of each name. */
export function activeCandidates(repo: Repo, wiki: string): Candidate[] {
  const ids = repo.sql
    .exec(`SELECT id FROM record_tags WHERE wiki = ? AND tag = 'status:active' AND kind = 'S'${repo.vis("vis")} ORDER BY seq LIMIT ?`, wiki, MATCH_POOL)
    .toArray();
  const best = new Map<string, { version: number; description: string }>();
  for (const r of ids) {
    const b = repo.brief(wiki, r["id"] as string, MATCH_HEAD);
    const h = b ? headOf(b.tags) : null;
    if (!b || !h || h.status !== "active") continue;
    if ((best.get(h.name)?.version ?? 0) >= h.version) continue;
    best.set(h.name, { version: h.version, description: oneLine(splitSkill(b.head).fields["description"] ?? "", DESCRIPTION_MAX) });
  }
  return [...best.entries()].map(([name, v]) => ({ name, description: v.description, wiki }));
}

/** The skills that best fit a task (at most MATCH_MAX): the global wiki's active skills, plus a repo wiki's when
 *  `wiki` names one (a repo skill never shadows a global one of the same name: the global one wins). Every device may call it, a baseline one
 *  included: it reads what `skills` lists. A wiki the device may not use is refused when named, skipped when it
 *  is `global`. */
export function matchTask(repo: Repo, d: Device, text: string, wiki?: string): SkillMatch[] {
  needScope(d, "read");
  const order = wiki !== undefined && wiki !== "global" ? ["global", wiki] : ["global"];
  const pool = new Map<string, Candidate>();
  for (const w of order) {
    if (!wikiAllowed(d, w)) { if (w === wiki) needWiki(d, w); continue; }
    if (!repo.wiki(w)) { if (w === wiki) fail("not_found", `no wiki ${w}`); continue; }
    for (const c of activeCandidates(repo, w)) if (!pool.has(c.name)) pool.set(c.name, c);
  }
  return matchSkills([...pool.values()], text, MATCH_MAX);
}

// --- activation -------------------------------------------------------------------------------

/** Putting a skill version into use is the operator's: a sync put that carries `status:active`, or
 *  touches a stored active version, needs a device token that holds the delete scope (the operator's
 *  own machine: read, write, delete). OAuth tokens never do. Any other writer's new active version is
 *  stored as pending, and its edit of a stored active version is rejected. Returns null when the put is
 *  not about an active version or the device may, else the put to store instead or the refusal. */
export function activationGate(d: Device, n: Normalized, target: Stored | null): { put?: Normalized; error?: string } | null {
  if (n.kind !== "D" || n.deleted) return null;
  const version = (tags: readonly string[]) => tags.includes(SKILL_TAG) || tags.includes("workflow");
  const stored = target !== null && !target.deleted && version(target.tags) && target.tags.includes("status:active");
  const carries = version(n.tags) && n.tags.includes("status:active");
  if (!stored && !carries) return null;
  if (d.source === "token" && d.scopes.includes("delete")) return null;
  if (stored) return { error: "an active skill or workflow version changes only from a device token with the delete scope (the operator's machine); this device may add pending versions" };
  return { put: { ...n, tags: normTags([...n.tags.filter((t) => !t.startsWith("status:")), "status:pending"]) } };
}

// --- lessons from rows ------------------------------------------------------------------------

function quote(text: string, limit: number): string {
  return text.trim().slice(0, limit).split(/\r?\n/).filter((l) => l.trim()).map((l) => `> ${l}`).join("\n");
}

/** What a kind of versioned document (a skill, a workflow) adds to `fileLessons`: how to read its heads and write its new version. */
export interface LessonKind {
  /** `skill:` or `workflow:`: the tag that names it. */
  prefix: string;
  nameRe: RegExp;
  head(tags: readonly string[]): { name: string; version: number; status: string } | null;
  maxPending: number;
  /** The new pending version built on `stored` plus the `lesson` section, or null when it would be too big or cannot be read. */
  build(name: string, number: number, last: { tags: string[] }, stored: Stored, lesson: string): { title: string; body: string; tags: string[] } | null;
}

/** File a pending version for each skill or workflow the row names with a tag of its kind (once per row): the latest version plus the
 *  lesson, every line quoted so it can open no heading, frontmatter or checklist step. The REST and MCP writes carry no links. Never
 *  activates. `lessonFromRow` here and `workflowLessonFromRow` (workflows.ts) are the two callers; `skills.lesson_from_row` and
 *  `workflow.lesson_from_row` are the local twins. */
export function fileLessons(repo: Repo, wiki: string, row: Stored, device: string, k: LessonKind): number {
  if (row.kind !== "M" && row.kind !== "R" && row.kind !== "I") return 0;
  const names: string[] = [];
  for (const t of row.tags) {
    const n = t.startsWith(k.prefix) ? t.slice(k.prefix.length) : "";
    if (n && k.nameRe.test(n) && !names.includes(n)) names.push(n);
  }
  let filed = 0;
  // Read tags only (a version's body may be 1 MB): the latest head, the pending count, and a lesson
  // marker looked up in SQL; one body is loaded, the one the new version copies.
  const heads = repo.docsLight(wiki).flatMap((d) => { const h = k.head(d.tags); return h ? [{ ...h, id: d.id, tags: d.tags }] : []; });
  for (const name of names.slice(0, MAX_LESSONS)) {
    const vs = heads.filter((h) => h.name === name).sort((a, b) => a.version - b.version);
    const last = vs[vs.length - 1];
    if (!last) continue;
    if (repo.lessonFiled(wiki, `${k.prefix}${name}`, row.id)) continue;
    if (vs.filter((h) => h.status === "pending").length >= k.maxPending) continue; // the review queue is full
    const stored = repo.get(wiki, last.id);
    if (!stored) continue;
    const kind = row.kind === "M" ? "memory" : row.kind === "R" ? "rule" : "issue";
    let lesson = `\n\n## Lesson [${row.id}] (${kind}, pending review)\n\n${quote(String(row.data["summary"] ?? ""), 200)}`;
    const text = String(row.data["body"] ?? "");
    if (text.trim()) lesson += `\n>\n${quote(text, LESSON_BODY_MAX)}`;
    const number = last.version + 1;
    const made = k.build(name, number, last, stored, lesson);
    if (!made) continue;
    const id = repo.allocId(wiki, "D");
    const alias = `${k.prefix}${name}.v${number}`;
    const built = buildData("D", id, { title: made.title, body: made.body, alias: repo.aliasHolder(wiki, alias) ? "" : alias, mime: "text/markdown", source: `lesson:${row.id}` });
    const ts = nowIso();
    const n: Normalized = { id, uid: randomHex(16), kind: "D", created: ts, updated: ts, deleted: false, alias: built.alias, data: built.data, tags: normTags(made.tags), links: [] };
    repo.save(wiki, n, device, null);
    filed += 1;
  }
  return filed;
}

const SKILL_LESSONS: LessonKind = {
  prefix: "skill:",
  nameRe: NAME_RE,
  head: headOf,
  maxPending: MAX_PENDING,
  build(name, number, _last, stored, lesson) {
    const base = toVersion(stored);
    if (!base) return null;
    const text = compose(name, base.description, base.body + lesson);
    if (new TextEncoder().encode(text).length > DOC_BODY_MAX) return null;
    return { title: `${name} v${number}`, body: text, tags: [SKILL_TAG, `skill:${name}`, `v:${number}`, "status:pending"] };
  },
};

/** File a pending version for each skill the row names (once per row). */
export function lessonFromRow(repo: Repo, wiki: string, row: Stored, device: string): number {
  return fileLessons(repo, wiki, row, device, SKILL_LESSONS);
}
