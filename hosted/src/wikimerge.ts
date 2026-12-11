// Merging a hosted wiki into another (the owner's act: the admin route has checked the owner key and a one-time code). Made for the
// second wiki a clone, a worktree or a renamed checkout once registered for one repo: its records move into the repo's live wiki by
// uid, and only then is the copy removed (`removeWiki`, the one way a wiki goes).
//
// By record, never by label:
//   - a uid DST does not hold is COPIED, its uid kept (its id is relabelled when DST holds that id for another record);
//   - a uid DST holds with the same content is a DUPLICATE and is dropped;
//   - a uid DST holds with other content is a CONFLICT: DST's version stays and SRC's is stored in DST as a conflict document, so
//     nothing is lost;
//   - a uid DST holds as a tombstone was deleted there on purpose: it is not copied back (counted as `tombstoned`);
//   - a copy keeps the `device` of the record (its last writer), because the delete rights of the Authorship contract follow it;
//   - tombstones of SRC are not replayed into DST;
//   - a skill or workflow version SRC holds under a name DST already has keeps DST's active version: SRC's comes in as `previous`
//     (never active: activation is the operator's CLI), its `v:N` moved above every number DST holds when they collide.
// A note has no uid: its path is its identity, and it is classified the same way against the note at that path.
// "Same revision" is the same content (data, tags, links): the `rev` of a record is one counter for the whole store and says nothing
// across two wikis, and a timestamp alone is no edit.
// The caller's transaction holds all of it: any refusal or failure rolls the merge back whole.

import { fail } from "./errors.js";
import { readNodes } from "./nodes.js";
import { piiSyncGate } from "./piigate.js";
import { LIMITS, TYPE_NAMES, WORKFLOW_PREFIX, cmp, normTags, nowIso, sortKeys, type Data, type Kind, type Link, type Normalized } from "./records.js";
import type { Repo, Stored } from "./repo.js";
import { tagProblem } from "./gates.js";
import { headOf } from "./skills.js";
import { workflowHead } from "./workflows.js";

/** The most merges one request names. */
export const MAX_WIKI_MERGES = 20;
const PAGE = 200;
/** How many refused records a result lists by id (the total is always given). */
const REFUSED_LISTED = 20;
/** The tag every conflict document carries. */
export const CONFLICT_TAG = "merge-conflict";

export interface KindCounts {
  copied: number;
  duplicate: number;
  conflict: number;
  /** Records DST holds as a tombstone: deleted there on purpose, so not copied back. */
  tombstoned: number;
}

export interface MergeSummary {
  src: string;
  dst: string;
  /** Counts by record type (`memory`, `rule`, `job`, `note`, ...), then in all. */
  counts: Record<string, KindCounts>;
  totals: KindCounts;
  /** Copied records that got a new id because DST holds that id for another record. */
  relabelled: number;
  /** Records the personal-data or tag gates refuse (a merge with any is refused whole; a dry run lists them). */
  refused: { id: string; reason: string }[];
  refused_total: number;
  /** Skill and workflow versions that came in as `previous` because DST already holds an active version of that name. */
  demoted: number;
  /** The ids of the conflict documents stored in DST (empty on a dry run). */
  conflict_documents: string[];
}

type Verdict = { v: "copy" } | { v: "duplicate" | "tombstoned"; target: Stored } | { v: "conflict"; target: Stored };

const zero = (): KindCounts => ({ copied: 0, duplicate: 0, conflict: 0, tombstoned: 0 });

/** The content that makes two records the same revision: data (without the alias, which a merge may drop for a collision), tags, links. */
export function revisionKey(s: Pick<Stored, "data" | "tags" | "links">): string {
  const { alias: _alias, ...data } = s.data;
  return JSON.stringify([sortKeys(data), [...s.tags].sort(cmp), [...s.links].map((l) => JSON.stringify(l)).sort(cmp)]);
}

/** The id a reference in SRC has in DST when DST already holds that record (by uid), else the id as it is. A record merged before,
 *  and relabelled then, is thus the same reference again: merging twice must not read the rewritten links as an edit. */
function dstIdOf(repo: Repo, src: string, dst: string, cache: Map<string, string>, id: string): string {
  const hit = cache.get(id);
  if (hit !== undefined) return hit;
  const there = repo.raw.get(src, id);
  const held = there && there.uid ? repo.raw.byUid(dst, there.uid) : null;
  const out = held && !held.deleted ? held.id : id;
  cache.set(id, out);
  return out;
}

function classify(repo: Repo, src: string, dst: string, s: Stored, cache: Map<string, string>): Verdict {
  const there = s.kind === "N" ? repo.raw.get(dst, s.id) : repo.raw.byUid(dst, s.uid);
  if (!there || (s.kind === "N" && there.uid !== "")) return { v: "copy" };
  if (there.deleted) return { v: "tombstoned", target: there };
  if (there.kind === s.kind) {
    const ref = (id: string) => dstIdOf(repo, src, dst, cache, id);
    const parent = s.data["parent"];
    const as: Stored = { ...s, data: typeof parent === "string" ? { ...s.data, parent: ref(parent) } : s.data, links: s.links.map(([d, rel]) => [ref(d), rel] as Link) };
    if (revisionKey(there) === revisionKey(as)) return { v: "duplicate", target: there };
  }
  return { v: "conflict", target: there };
}

/** The texts of a record the personal-data gate reads (as a sync put's: every free-text field, the note path, the link targets). */
function gateTexts(s: Stored): unknown[] {
  const d = s.data;
  return [d["title"], d["summary"], d["body"], d["alias"], d["source"], d["session"], d["git_ref"], d["claimed_by"], d["mime"], s.kind === "N" ? s.id : null, ...s.links.map((l) => l[0])];
}

/** A short stable hash of text (two FNV-1a runs), for the uid of a conflict document: merging again never stores a second one. */
function fnv(text: string): string {
  let a = 0x811c9dc5;
  let b = 0x01000193 ^ 0xdeadbeef;
  for (let i = 0; i < text.length; i++) {
    a = Math.imul(a ^ text.charCodeAt(i), 0x01000193) >>> 0;
    b = Math.imul(b ^ text.charCodeAt(i), 0x85ebca6b) >>> 0;
  }
  return a.toString(16).padStart(8, "0") + b.toString(16).padStart(8, "0");
}

function conflictUid(src: string, s: Stored): string {
  return `mrg-${fnv(`${src}\n${s.id}\n${s.uid}\n${revisionKey(s)}`)}`;
}

/** SRC's version of a conflicting record, kept as a document of DST: what the wiki's own record held, whole. */
function conflictDocument(src: string, s: Stored): { title: string; body: string } {
  const title = `merge conflict: ${s.id} from ${src}`.slice(0, LIMITS.title);
  const body = JSON.stringify({ wiki: src, id: s.id, uid: s.uid, kind: s.kind, created: s.created, updated: s.updated, alias: s.alias, data: s.data, tags: s.tags, links: s.links }, null, 2);
  return { title, body };
}

const relabel = (map: Map<string, string>, id: string): string => map.get(id) ?? id;

/** The version tags of a skill or workflow document: its family (`skill`, `workflow`), name, number and status, or null. */
function versionHead(s: Pick<Stored, "kind" | "tags">): { family: string; name: string; version: number; status: string } | null {
  if (s.kind !== "D") return null;
  const k = headOf(s.tags);
  if (k) return { family: "skill", ...k };
  const w = workflowHead(s.tags);
  return w ? { family: "workflow", ...w } : null;
}

/** What a copied skill or workflow version becomes in DST. Every name DST holds is tracked as `{ top: the highest number, active }`;
 *  a copy whose number is taken gets the next one above all of them, and a copy that would be a second ACTIVE version comes in
 *  previous. A name DST does not hold is copied as it is (and then counts as held, so SRC's own versions of it stay consistent). */
class Versions {
  private readonly names = new Map<string, { taken: Set<number>; top: number; active: boolean }>();
  constructor(repo: Repo, dst: string) {
    for (const tag of ["skill", "workflow"]) {
      for (const r of repo.sql.exec(`SELECT id FROM record_tags WHERE wiki = ? AND tag = ?`, dst, tag)) {
        const s = repo.raw.get(dst, r["id"] as string);
        const h = s && !s.deleted ? versionHead(s) : null;
        if (h) this.note(h.family, h.name, h.version, h.status === "active");
      }
    }
  }
  private note(family: string, name: string, version: number, active: boolean): void {
    const e = this.names.get(`${family}:${name}`) ?? { taken: new Set<number>(), top: 0, active: false };
    e.taken.add(version);
    e.top = Math.max(e.top, version);
    e.active ||= active;
    this.names.set(`${family}:${name}`, e);
  }
  /** The change to a copied version's tags and alias, or null when it comes in as it is. */
  place(s: Stored): { tags: string[]; alias: string; demoted: boolean } | null {
    const h = versionHead(s);
    if (!h) return null;
    const held = this.names.get(`${h.family}:${h.name}`);
    if (!held) { this.note(h.family, h.name, h.version, h.status === "active"); return null; }
    const demoted = h.status === "active" && held.active;
    const moved = held.taken.has(h.version);
    if (!demoted && !moved) { this.note(h.family, h.name, h.version, h.status === "active"); return null; }
    const version = moved ? held.top + 1 : h.version;
    const status = demoted ? "previous" : h.status;
    this.note(h.family, h.name, version, status === "active");
    const prefix = h.family === "skill" ? "skill:" : WORKFLOW_PREFIX;
    const tags = normTags([...s.tags.filter((t) => !t.startsWith("v:") && !t.startsWith("status:")), `v:${version}`, `status:${status}`]);
    // The alias names a version number: it follows the number, so it never names a version the record is not.
    const alias = s.alias === `${prefix}${h.name}.v${h.version}` ? `${prefix}${h.name}.v${version}` : s.alias;
    return { tags, alias, demoted };
  }
}

/** Merge wiki `src` into wiki `dst` inside the caller's transaction. `dryRun` writes nothing at all. Throws an `ApiError` for a refusal
 *  (the global wiki, itself, an unknown wiki, a record the gates refuse, a wiki the removal would refuse): then nothing was written. */
export function mergeWiki(repo: Repo, src: string, dst: string, dryRun: boolean, force: boolean): MergeSummary {
  if (src === "global" || dst === "global") fail("conflict", "the global wiki is never merged or merged into: it is not a repo's wiki");
  if (src === dst) fail("invalid", "a wiki is not merged into itself");
  const srcRow = repo.raw.wiki(src);
  const dstRow = repo.raw.wiki(dst);
  if (!srcRow) fail("not_found", `no wiki ${src}`);
  if (!dstRow) fail("not_found", `no wiki ${dst}`);
  if (srcRow.kind !== "repo" || dstRow.kind !== "repo") fail("conflict", "only repo wikis are merged");
  // The removal that follows would refuse a wiki a repo node names (without force): say so before anything is copied.
  if (readNodes(repo.sql).some((n) => n.key === src) && !force) {
    fail("conflict", `wiki ${src} is named by a repo node of the hierarchy: its removal after the merge takes force=1, which removes that node document too`);
  }

  const counts: Record<string, KindCounts> = {};
  const totals = zero();
  const bump = (kind: Kind, field: keyof KindCounts): void => {
    (counts[TYPE_NAMES[kind]] ??= zero())[field] += 1;
    totals[field] += 1;
  };
  const refused: { id: string; reason: string }[] = [];
  let refusedTotal = 0;
  const refuse = (id: string, reason: string): void => {
    refusedTotal += 1;
    if (refused.length < REFUSED_LISTED) refused.push({ id, reason });
  };

  if (!dryRun) {
    // Every id SRC holds is taken before an id is made for a collision, so a new id is never one a later record is about to keep.
    for (const r of repo.sql.exec(`SELECT id FROM records WHERE wiki = ? AND deleted = 0`, src)) repo.noteId(dst, r["id"] as string);
  }

  const refs = new Map<string, string>();
  const versions = new Versions(repo, dst);
  const placed = new Map<string, { tags: string[]; alias: string }>();
  let demoted = 0;
  // Pass 1: classify every live record, run the gates on what would be written, and decide the new ids.
  const ids = new Map<string, string>();
  let relabelled = 0;
  for (let after = 0; ; ) {
    const page = repo.raw.liveAfter(src, after, PAGE);
    if (page.length === 0) break;
    after = page[page.length - 1]!.seq;
    for (const s of page) {
      const verdict = classify(repo, src, dst, s, refs);
      const place = verdict.v === "copy" ? versions.place(s) : null;
      if (place) {
        placed.set(s.id, place);
        if (place.demoted) demoted += 1;
      }
      if (verdict.v === "copy" || verdict.v === "conflict") {
        // What enters DST (the record itself, or its text inside a conflict document) is held to the gates of a sync put from the
        // operator's own device: the severe personal-data categories, every category for a stage tag, and the tag rules.
        const tags = place?.tags ?? s.tags;
        const bad = tagProblem({ kind: s.kind, tags, wikiKind: "repo" }) ?? piiSyncGate(gateTexts(s), tags, true);
        if (bad) { refuse(s.id, bad); continue; }
        if (verdict.v === "conflict" && new TextEncoder().encode(conflictDocument(src, s).body).length > LIMITS.recordBytes - 4096) {
          refuse(s.id, "its text is too large to keep as a conflict document");
          continue;
        }
      }
      bump(s.kind, verdict.v === "copy" ? "copied" : verdict.v);
      if (verdict.v === "copy") {
        // A note's path cannot change; a record's id changes only when DST holds the id (live or tombstone) for another uid.
        if (s.kind !== "N" && repo.raw.get(dst, s.id)) {
          relabelled += 1;
          ids.set(s.id, dryRun ? `~${s.id}` : repo.allocId(dst, s.kind));
        }
      } else if (verdict.target.id !== s.id) {
        ids.set(s.id, verdict.target.id);
      }
    }
  }

  const summary: MergeSummary = { src, dst, counts, totals, relabelled, refused, refused_total: refusedTotal, demoted, conflict_documents: [] };
  if (refusedTotal > 0 && !dryRun) {
    fail("invalid", `${refusedTotal} record(s) of ${src} would be refused (${refused.map((r) => `${r.id}: ${r.reason}`).join("; ").slice(0, 600)}): nothing was merged and ${src} is untouched`, { refused, refused_total: refusedTotal });
  }
  if (dryRun) return summary;

  // Pass 2: write. The first failure rolls the whole transaction back.
  for (let after = 0; ; ) {
    const page = repo.raw.liveAfter(src, after, PAGE);
    if (page.length === 0) break;
    after = page[page.length - 1]!.seq;
    for (const s of page) {
      const verdict = classify(repo, src, dst, s, refs);
      if (verdict.v === "copy") {
        const id = relabel(ids, s.id);
        const data: Data = { ...s.data };
        const parent = data["parent"];
        if (typeof parent === "string" && ids.has(parent)) data["parent"] = ids.get(parent);
        const links: Link[] = s.links.map(([d, rel]) => [relabel(ids, d), rel] as Link);
        // An alias another live record of DST holds is dropped, as a sync does: the record still moves.
        const place = placed.get(s.id);
        const wanted = place?.alias ?? s.alias;
        const holder = wanted ? repo.aliasHolder(dst, wanted) : null;
        const alias = holder && holder !== id ? "" : wanted;
        if (alias !== s.alias) data["alias"] = alias === "" ? null : alias;
        const n: Normalized = { id, uid: s.uid, kind: s.kind, created: s.created, updated: s.updated, deleted: false, alias, data, tags: [...(place?.tags ?? s.tags)], links };
        // The author stays the record's own: the Authorship contract decides who may delete or replace it by its last writer.
        repo.save(dst, n, s.device, null);
      } else if (verdict.v === "conflict") {
        const uid = conflictUid(src, s);
        if (repo.raw.byUid(dst, uid)) continue; // an earlier run of this merge already kept it
        const { title, body } = conflictDocument(src, s);
        const id = repo.allocId(dst, "D");
        const n: Normalized = {
          id, uid, kind: "D", created: nowIso(), updated: nowIso(), deleted: false, alias: "",
          data: { title, body, alias: null, mime: "application/json", source: `merge:${src}` }, tags: [CONFLICT_TAG], links: [],
        };
        repo.save(dst, n, "admin", null);
        summary.conflict_documents.push(id);
      }
    }
  }
  return summary;
}
