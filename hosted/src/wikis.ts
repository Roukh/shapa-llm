// Wiki registry: list and idempotent registration.

import { type Device, needScope, needWiki, wikiAllowed } from "./devices.js";
import { fail } from "./errors.js";
import { readNodes, type NodeInfo } from "./nodes.js";
import { NODE_ALIAS_PREFIX, nowIso } from "./records.js";
import { piiGate } from "./piigate.js";
import { denyBaseline } from "./reach.js";
import { Repo } from "./repo.js";

export interface WikiInfo {
  key: string;
  name: string;
  kind: "global" | "repo";
  origin: string;
  created: string;
  counts: Record<string, number>;
  /** Where the operator's hierarchy puts this repo: the groups above it and its type (from its node; absent without one). */
  path?: string[];
  type?: string;
}

function info(repo: Repo, key: string, nodes: NodeInfo[] = readNodes(repo.sql)): WikiInfo {
  const w = repo.wiki(key)!;
  const n = nodes.find((x) => x.key === key);
  return {
    key: w.key, name: w.name, kind: w.kind, origin: w.origin, created: w.created, counts: repo.wikiCounts(key),
    ...(n && n.path.length ? { path: n.path } : {}), ...(n && n.type ? { type: n.type } : {}),
  };
}

/** The keys of the wikis a device may use (every registered wiki when it has no list). */
export function readableWikis(repo: Repo, d: Device): string[] {
  return repo.wikis().filter((w) => wikiAllowed(d, w.key)).map((w) => w.key);
}

export function listWikis(repo: Repo, d: Device): WikiInfo[] {
  needScope(d, "read");
  const nodes = readNodes(repo.sql);
  return repo.wikis().filter((w) => wikiAllowed(d, w.key)).map((w) => info(repo, w.key, nodes));
}

export function putWiki(
  repo: Repo, d: Device, key: string, body: { name: string; kind: "global" | "repo"; origin: string },
): { wiki: WikiInfo; created: boolean } {
  needScope(d, "write");
  needWiki(d, key);
  piiGate([body.name, body.origin]); // a wiki's name is free text too
  if ((key === "global") !== (body.kind === "global")) fail("invalid", 'the wiki key "global" is the global wiki, and only it');
  const cur = repo.wiki(key);
  if (!cur) {
    denyBaseline(d, "this device uses the wikis that exist and registers no new one");
    repo.insertWiki({ key, name: body.name, kind: body.kind, origin: body.origin });
    return { wiki: info(repo, key), created: true };
  }
  if (cur.kind !== body.kind) fail("conflict", `wiki ${key} is a ${cur.kind} wiki`);
  // An empty origin is a value, not a wildcard: two repos that share a folder name must not share a wiki.
  if (cur.origin !== body.origin) {
    const was = cur.origin ? `belongs to ${cur.origin}` : "has no origin";
    fail("conflict", `wiki ${key} ${was}, not ${body.origin || "an empty origin"}; choose another key with --key`);
  }
  repo.updateWiki(key, body.name, cur.kind, cur.origin);
  return { wiki: info(repo, key), created: false };
}

/** What a wiki removal did: the key, how many live records went with it, and whether a repo node of the hierarchy was removed too. */
export interface WikiRemoved {
  removed: string;
  records: number;
  node: boolean;
}

/** The most wikis one batch removal names. */
export const MAX_WIKI_BATCH = 50;

/** One key's outcome in a batch removal: `removed`, `not_found`, `refused` (the global wiki, or a tree-named wiki without force) or
 *  `error` (the removal failed and was rolled back alone). `message` is set unless the wiki was removed. */
export interface WikiBatchResult {
  key: string;
  status: "removed" | "not_found" | "refused" | "error";
  records: number;
  node: boolean;
  message?: string;
}

/** Remove a wiki and everything it holds. The OWNER's act (the admin route has already checked the key and a one-time code), the
 *  one way a wiki goes: made for the stray wiki a clone once registered. The global wiki never goes. A wiki that a repo node of the
 *  hierarchy names goes only with `force`, and then its node document is tombstoned (a sync carries that to the operator).
 *  The records, their index rows, the tag counts, the id counters and the wiki row are dropped, not tombstoned, so a wiki that was
 *  never a repo leaves nothing behind. Runs in the caller's transaction: all of it or none. */
export function removeWiki(repo: Repo, key: string, force: boolean): WikiRemoved {
  if (key === "global") fail("conflict", "the global wiki is never removed");
  const sql = repo.sql;
  if (sql.exec(`SELECT 1 FROM wikis WHERE key = ?`, key).toArray().length === 0) fail("not_found", `no wiki ${key}`);
  const named = readNodes(sql).some((n) => n.key === key);
  if (named && !force) {
    fail("conflict", `wiki ${key} is named by a repo node of the hierarchy: removing it takes force=1, which removes that node document too`);
  }
  let node = false;
  if (named) {
    const id = repo.aliasHolder("global", `${NODE_ALIAS_PREFIX}${key}`);
    const cur = id ? repo.get("global", id) : null;
    if (cur && !cur.deleted) {
      repo.save("global", { id: cur.id, uid: cur.uid, kind: cur.kind, created: cur.created, updated: nowIso(), deleted: true, alias: "", data: {}, tags: [], links: [] }, "admin", cur);
      node = true;
    }
  }
  const records = Number(sql.exec(`SELECT COUNT(*) AS n FROM records WHERE wiki = ? AND deleted = 0`, key).one()["n"]);
  sql.exec(`DELETE FROM fts WHERE rowid IN (SELECT seq FROM records WHERE wiki = ?)`, key);
  for (const table of ["record_tags", "record_links", "tag_counts", "counters", "records"]) sql.exec(`DELETE FROM ${table} WHERE wiki = ?`, key);
  sql.exec(`DELETE FROM wikis WHERE key = ?`, key);
  return { removed: key, records, node };
}
