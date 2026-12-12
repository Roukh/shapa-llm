// Merging a hosted wiki into another (the owner's act: the admin route has checked the owner key and a one-time code). Made for the
// second wiki a clone, a worktree or a renamed checkout once registered for one repo: its records move into the repo's live wiki by
// uid, and only then is the copy removed (`removeWiki`, the one way a wiki goes).
//
// By record, never by label:
//   - a uid DST does not hold is COPIED, its uid kept (its id is relabelled when DST holds that id for another record);
//   - a uid DST holds with the same content is a DUPLICATE and is dropped;
//   - a uid DST holds with other content is a CONFLICT, and the NEWEST version wins (by `updated`): when SRC's is newer it REPLACES DST's
//     record in place (DST's id and uid kept, SRC's data, tags and links, after the gates a copy passes); when DST's is newer or equal
//     it stays. The losing version is never a live record: it is written into DST as a TOMBSTONE row (`history`), the same shape a
//     delete leaves (`data.was` holds the whole version: data, tags, alias, links), under a fresh id of kind D and a uid of its own
//     (`mrg-` plus a hash of the version, so merging again, or the same text from another copy, writes none), with `data.merged`
//     saying whose it was. Never replaced, whatever the stamps: a record of another kind under the uid, a skill or workflow version, the
//     focus and a repo node (a reserved document tag on either side), a SRC version stamped in the future (no write through the API
//     can store one: the stamp is forged, so it cannot win by being newest), and every NOTE: a note's stamp is its file's mtime (the
//     CLI sends it), which is no edit time, so a stale clone checked out later would look newer and put an older text over the live
//     one. DST's note stays and SRC's differing note goes to the history;
//   - a uid DST holds as a tombstone was deleted there on purpose: it is not copied back (counted as `tombstoned`). When SRC's version
//     is NEWER than that tombstone it is an edit made after the delete, and the copy is removed after the merge, so its text is kept
//     as a history row (`lost: "src"`, outcome `tombstoned`, counted in `edited_after_delete`); the record stays deleted;
//   - a copy keeps the `device` of the record (its last writer), because the delete rights of the Authorship contract follow it;
//   - tombstones of SRC are not replayed into DST;
//   - a skill or workflow version SRC holds under a name DST already has keeps DST's active version: SRC's comes in as `previous`
//     (never active: activation is the operator's CLI), its `v:N` moved above every number DST holds when they collide.
// A note has no uid: its path is its identity, and it is classified the same way against the note at that path.
// "Same revision" is the same content (data, tags, links): the `rev` of a record is one counter for the whole store and says nothing
// across two wikis, and a timestamp alone is no edit. Several merges into one DST run in the order sent, each against the wiki as the
// merges before it left it.
// The caller's transaction holds all of it: any refusal or failure rolls the merge back whole.

import { fail } from "./errors.js";
import { readNodes } from "./nodes.js";
import { piiSyncGate } from "./piigate.js";
import { LIMITS, RESERVED_DOC_TAGS, TYPE_NAMES, WORKFLOW_PREFIX, cmp, isFutureStamp, normTags, nowIso, sortKeys, type Data, type Kind, type Link, type Normalized } from "./records.js";
import type { Repo, Stored } from "./repo.js";
import { tagProblem } from "./gates.js";
import { headOf } from "./skills.js";
import { workflowHead } from "./workflows.js";

/** The most merges one request names. */
export const MAX_WIKI_MERGES = 20;
const PAGE = 200;
/** How many refused records a result lists by id (the total is always given). */
const REFUSED_LISTED = 20;
/** The room a history row keeps for the version it holds: one record's worth less the row's own fields. */
const HISTORY_MAX_BYTES = LIMITS.recordBytes - 4096;

/** What one merge request may carry, summed over its sources: a Durable Object invocation has 30 s of CPU and no more is measured to fit with
 *  room to spare. Measured (workerd, 12 sources of 1,000 records of about 1.8 KB each, 21.6 MB, into one wiki that grew to 5,000):
 *  the whole request, gates and removal included, took 9.8 s (a dry run 6.3 s); the personal-data gate costs about 1 ms a KB and a
 *  write about 1 ms, so these caps keep the worst case near 12 s. A larger request is refused before the one-time code is used. */
export const MAX_MERGE_RECORDS = 15_000;
export const MAX_MERGE_BYTES = 24 * 1024 * 1024;

export interface KindCounts {
  copied: number;
  duplicate: number;
  /** A conflict SRC's version won: it is newer, so it took DST's record's place (the old version is in the history). */
  replaced: number;
  /** A conflict DST's version won (newer or equal, or a record that is never replaced): it stays (SRC's version is in the history). */
  kept: number;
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
  /** Of the kept records, how many were kept because SRC stamped them in the future (a stamp no API write can store). */
  future_dated: number;
  /** Records DST holds as a tombstone whose SRC version is newer than the delete (an edit after it): not revived, kept as a history row. */
  edited_after_delete: number;
  /** The ids of the tombstone rows written into DST for the losing versions (empty on a dry run). */
  history: string[];
}

type Verdict = { v: "copy" } | { v: "duplicate" | "tombstoned" | "replaced" | "kept"; target: Stored; future?: boolean; edited?: boolean };
type Outcome = "replaced" | "kept" | "tombstoned";

const zero = (): KindCounts => ({ copied: 0, duplicate: 0, replaced: 0, kept: 0, tombstoned: 0 });

/** A document that is the focus, a skill version, a repo node or a workflow: the engine's own, never replaced by a merge. */
const reserved = (r: Pick<Stored, "kind" | "tags">): boolean => r.kind === "D" && r.tags.some((t) => RESERVED_DOC_TAGS.includes(t));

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
  // A deleted record stays deleted, but a SRC version stamped after the delete is an edit nobody else holds: it is kept as history.
  if (there.deleted) return { v: "tombstoned", target: there, edited: s.updated > there.updated };
  if (there.kind === s.kind) {
    const ref = (id: string) => dstIdOf(repo, src, dst, cache, id);
    const parent = s.data["parent"];
    const as: Stored = { ...s, data: typeof parent === "string" ? { ...s.data, parent: ref(parent) } : s.data, links: s.links.map(([d, rel]) => [ref(d), rel] as Link) };
    if (revisionKey(there) === revisionKey(as)) return { v: "duplicate", target: there };
  }
  // The newest wins. A stamp in the future is forged (the API clamps every write), so it never counts as newer; equal stays.
  const future = isFutureStamp(s.updated);
  // A note is never replaced: its stamp is a file's mtime, not an edit time (see the header).
  const locked = there.kind !== s.kind || s.kind === "N" || reserved(s) || reserved(there);
  if (!locked && !future && s.updated > there.updated) return { v: "replaced", target: there };
  return { v: "kept", target: there, future };
}

/** The texts of a record the personal-data gate reads (as a sync put's: every free-text field, the note path, the link targets). */
function gateTexts(s: Stored): unknown[] {
  const d = s.data;
  return [d["title"], d["summary"], d["body"], d["alias"], d["source"], d["session"], d["git_ref"], d["claimed_by"], d["mime"], s.kind === "N" ? s.id : null, ...s.links.map((l) => l[0])];
}

/** A short stable hash of text (two FNV-1a runs), for the uid of a history row: the same version is kept once. */
function fnv(text: string): string {
  let a = 0x811c9dc5;
  let b = 0x01000193 ^ 0xdeadbeef;
  for (let i = 0; i < text.length; i++) {
    a = Math.imul(a ^ text.charCodeAt(i), 0x01000193) >>> 0;
    b = Math.imul(b ^ text.charCodeAt(i), 0x85ebca6b) >>> 0;
  }
  return a.toString(16).padStart(8, "0") + b.toString(16).padStart(8, "0");
}

/** The key of one losing version: the record's identity and the content, never the wiki it came from. A history row's uid is `mrg-` and
 *  this key; a record of a copy that took that uid first (anyone may choose a uid) only moves the row to the next free one. */
export const historyKey = (lost: Stored): string => fnv(`${lost.kind}\n${lost.uid || lost.id}\n${lost.alias}\n${revisionKey(lost)}`);
const historyUid = (key: string, salt = 0): string => `mrg-${salt === 0 ? key : fnv(`${key}#${salt}`)}`;
const isHistory = (r: Stored): boolean => r.deleted && r.kind === "D" && typeof r.data["merged"] === "object" && r.data["merged"] !== null;

/** The data of a history row: the shape a delete's tombstone has (`was`, `survivor`), plus `merged` (whose version it was). `src` is the
 *  wiki merged in, `lost` the side that lost: `dst` (SRC's was newer and replaced it) or `src` (DST's stayed). */
function historyData(src: string, lost: "dst" | "src", outcome: Outcome, l: Stored, survivor: Stored): Data {
  const key = historyKey(l);
  return {
    survivor: survivor.id, ...(survivor.uid ? { survivor_uid: survivor.uid } : {}),
    was: { data: l.data, tags: l.tags, alias: l.alias, links: l.links },
    merged: { src, id: l.id, uid: l.uid, kind: l.kind, created: l.created, updated: l.updated, outcome, lost, key },
  };
}

const tooLarge = (d: Data): boolean => new TextEncoder().encode(JSON.stringify(d)).length > HISTORY_MAX_BYTES;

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

/** The refusal for a request whose source wikis are too large for one invocation (null when it fits). Reads two numbers per source. */
export function mergeLoadProblem(repo: Repo, srcs: string[]): string | null {
  let records = 0;
  let bytes = 0;
  for (const src of new Set(srcs)) {
    const r = repo.sql.exec(`SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(data)), 0) AS b FROM records WHERE wiki = ? AND deleted = 0`, src).one();
    records += r["n"] as number;
    bytes += r["b"] as number;
  }
  if (records <= MAX_MERGE_RECORDS && bytes <= MAX_MERGE_BYTES) return null;
  const mb = (n: number): string => (n / (1024 * 1024)).toFixed(1);
  return `the source wikis hold ${records} records (${mb(bytes)} MB): too large for one request (at most ${MAX_MERGE_RECORDS} records and ${mb(MAX_MERGE_BYTES)} MB, which one Durable Object invocation merges within its CPU limit): merge fewer wikis per request (each request takes its own one-time code)`;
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
  let futureDated = 0;
  let edited = 0;
  // Pass 1: classify every live record once, run the gates on what would be written, and decide the new ids.
  const ids = new Map<string, string>();
  const verdicts = new Map<string, Verdict["v"]>();
  let relabelled = 0;
  for (let after = 0; ; ) {
    const page = repo.raw.liveAfter(src, after, PAGE);
    if (page.length === 0) break;
    after = page[page.length - 1]!.seq;
    for (const s of page) {
      const verdict = classify(repo, src, dst, s, refs);
      verdicts.set(s.id, verdict.v);
      const place = verdict.v === "copy" ? versions.place(s) : null;
      if (place) {
        placed.set(s.id, place);
        if (place.demoted) demoted += 1;
      }
      const salvage = verdict.v === "tombstoned" && verdict.edited === true;
      if (verdict.v === "copy" || verdict.v === "replaced" || verdict.v === "kept" || salvage) {
        // A losing version is kept whole in a tombstone row: one too large for a row is refused, never cut.
        if (verdict.v !== "copy" && verdict.v !== "duplicate") {
          const loser = verdict.v === "replaced" ? verdict.target : s;
          if (tooLarge(historyData(src, verdict.v === "replaced" ? "dst" : "src", verdict.v, loser, verdict.target))) {
            refuse(s.id, "its text is too large to keep as a history row");
            continue;
          }
        }
        // What enters DST (the record itself, its replacement, or SRC's losing text inside a history row) is held to the gates of a sync
        // put from the operator's own device: the severe personal-data categories, every category for a stage tag, and the tag rules.
        const tags = place?.tags ?? s.tags;
        const bad = tagProblem({ kind: s.kind, tags, wikiKind: "repo" }) ?? piiSyncGate(gateTexts(s), tags, true);
        if (bad) { refuse(s.id, bad); continue; }
      }
      bump(s.kind, verdict.v === "copy" ? "copied" : verdict.v);
      if (salvage) edited += 1;
      if (verdict.v === "kept" && verdict.future) futureDated += 1;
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

  const summary: MergeSummary = { src, dst, counts, totals, relabelled, refused, refused_total: refusedTotal, demoted, future_dated: futureDated, edited_after_delete: edited, history: [] };
  if (refusedTotal > 0 && !dryRun) {
    fail("invalid", `${refusedTotal} record(s) of ${src} would be refused (${refused.map((r) => `${r.id}: ${r.reason}`).join("; ").slice(0, 600)}): nothing was merged and ${src} is untouched`, { refused, refused_total: refusedTotal });
  }
  if (dryRun) return summary;

  /** Write one losing version into DST as a tombstone row (once: the same version has the same uid). */
  const keep = (lost: "dst" | "src", outcome: Outcome, loser: Stored, survivor: Stored): void => {
    const key = historyKey(loser);
    let uid = historyUid(key);
    for (let salt = 1; ; salt++) {
      const held = repo.raw.byUid(dst, uid);
      if (!held) break;
      if (isHistory(held) && (held.data["merged"] as Record<string, unknown>)["key"] === key) return; // this version is already kept
      uid = historyUid(key, salt); // the uid is taken by another record: the next free one
    }
    const stamp = nowIso();
    const n: Normalized = { id: repo.allocId(dst, "D"), uid, kind: "D", created: stamp, updated: stamp, deleted: true, alias: "", data: historyData(src, lost, outcome, loser, survivor), tags: [], links: [] };
    repo.save(dst, n, "admin", null);
    summary.history.push(n.id);
  };
  /** What SRC's version becomes in DST: ids followed, an alias another live record holds dropped (as a sync does: the record still moves). */
  const landing = (s: Stored, id: string, place: { tags: string[]; alias: string } | undefined): { data: Data; alias: string; links: Link[] } => {
    const data: Data = { ...s.data };
    const parent = data["parent"];
    if (typeof parent === "string" && ids.has(parent)) data["parent"] = ids.get(parent);
    const links: Link[] = s.links.map(([d, rel]) => [relabel(ids, d), rel] as Link);
    const wanted = place?.alias ?? s.alias;
    const holder = wanted ? repo.aliasHolder(dst, wanted) : null;
    const alias = holder && holder !== id ? "" : wanted;
    if (alias !== s.alias) data["alias"] = alias === "" ? null : alias;
    return { data, alias, links };
  };

  // Pass 2: write. The first failure rolls the whole transaction back.
  for (let after = 0; ; ) {
    const page = repo.raw.liveAfter(src, after, PAGE);
    if (page.length === 0) break;
    after = page[page.length - 1]!.seq;
    for (const s of page) {
      const v = verdicts.get(s.id);
      if (v === "copy") {
        const id = relabel(ids, s.id);
        const place = placed.get(s.id);
        const { data, alias, links } = landing(s, id, place);
        const n: Normalized = { id, uid: s.uid, kind: s.kind, created: s.created, updated: s.updated, deleted: false, alias, data, tags: [...(place?.tags ?? s.tags)], links };
        // A history row this merge wrote under the uid the copy has: the row moves to the next free uid (a uid is one record's).
        const clash = s.uid ? repo.raw.byUid(dst, s.uid) : null;
        if (clash && isHistory(clash)) {
          let salt = 1;
          while (repo.raw.byUid(dst, historyUid(String((clash.data["merged"] as Record<string, unknown>)["key"]), salt))) salt += 1;
          repo.sql.exec(`UPDATE records SET uid = ? WHERE seq = ?`, historyUid(String((clash.data["merged"] as Record<string, unknown>)["key"]), salt), clash.seq);
        }
        // The author stays the record's own: the Authorship contract decides who may delete or replace it by its last writer.
        repo.save(dst, n, s.device, null);
      } else if (v === "tombstoned") {
        const target = s.kind === "N" ? repo.raw.get(dst, s.id) : repo.raw.byUid(dst, s.uid);
        if (target && target.deleted && target.updated < s.updated) keep("src", "tombstoned", s, target);
      } else if (v === "replaced" || v === "kept") {
        const target = s.kind === "N" ? repo.raw.get(dst, s.id) : repo.raw.byUid(dst, s.uid);
        if (!target || target.deleted) throw new Error(`the record ${s.id} no longer has a counterpart in ${dst}`);
        if (v === "kept") { keep("src", "kept", s, target); continue; }
        // SRC's version is newer: DST's old one goes into the history, then SRC's takes its place under DST's own id and uid.
        keep("dst", "replaced", target, target);
        const { data, alias, links } = landing(s, target.id, undefined);
        const n: Normalized = { id: target.id, uid: target.uid, kind: target.kind, created: target.created, updated: s.updated, deleted: false, alias, data, tags: [...s.tags], links };
        repo.save(dst, n, s.device, target);
      }
    }
  }
  return summary;
}
