// The wire model: zod schemas are the single source of every request, response and stored
// shape. REST validates with them, the OpenAPI document is generated from them, the MCP tools
// reuse their fields, and the store normalizes every incoming record through `normalizeRecord`.

import { z } from "@hono/zod-openapi";
import { redact } from "./redact.js";

// --- limits (the contract's numbers, enforced everywhere) -----------------------------

export const LIMITS = {
  recordBytes: 1_000_000, // one record <= 1 MB JSON
  opsPerSync: 200,
  changesPage: 500,
  changesBytes: 8 * 1024 * 1024, // a sync response holds about this much record JSON (one record may pass it)
  wantIds: 500,
  syncBodyBytes: 8 * 1024 * 1024, // a sync request; clients batch by size as well as op count
  jsonBodyBytes: 1_100_000, // any other JSON body: one record plus envelope
  summary: 160,
  title: 200,
  tag: 80,
  tags: 100,
  links: 200,
  searchK: 50,
  listLimit: 200,
  instructionsBudget: { min: 2000, default: 14_000, max: 40_000 },
} as const;

export const KINDS = ["F", "J", "T", "M", "R", "I", "D", "N"] as const;
export type Kind = (typeof KINDS)[number];
export const LEDGER_KINDS = ["F", "J", "T"] as const;
export const ROW_KINDS = ["M", "R", "I"] as const;
export const COUNTER_KINDS = ["F", "J", "T", "M", "R", "I", "D"] as const;

export const TYPE_NAMES = {
  F: "feature",
  J: "job",
  T: "task",
  M: "memory",
  R: "rule",
  I: "issue",
  D: "document",
  N: "note",
} as const satisfies Record<Kind, string>;

export const LINK_RELS = ["about", "supersedes", "conflicts", "related"] as const;
export const STATUSES = ["open", "claimed", "closed"] as const;
export const CLOSE_REASONS = ["merge", "commit", "agent", "expired", "parent", "operator"] as const;
export const SCOPES = ["read", "write", "delete"] as const;
export type Scope = (typeof SCOPES)[number];

/** A job's parent is a feature, a task's is a job; both may stand alone. */
export const PARENT_KIND: Partial<Record<Kind, Kind>> = { J: "F", T: "J" };

export const ID_RE = /^([FJTMRID])([1-9][0-9]{0,8})$/;
/** Highest number an id may carry (nine digits), so every allocated id stays valid on the wire. */
export const MAX_COUNTER = 999_999_999;
export const WIKI_KEY_RE = /^[a-z0-9][a-z0-9._-]{0,63}$/;
export const NOTE_ID_RE = /^(arch\/|research\/)?[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.md$/;
const ALIAS_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$/;
const LINK_DST_RE = /^[A-Za-z0-9][A-Za-z0-9._/:-]{0,119}$/;
/** The identity of a record: random, set where it is created, never changed. Notes use "" (their path). */
export const UID_RE = /^[A-Za-z0-9_-]{16,64}$/;
const TS_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/;
const MIME_RE = /^[A-Za-z0-9][\w.+-]{0,60}\/[A-Za-z0-9][\w.+-]{0,60}$/;
/** File names that a coding harness loads as instructions, or that shapa ships itself: never synced,
 *  in any folder and in any case (for case-folding disks). */
const RESERVED_NOTE_NAMES = new Set(["agents.md", "claude.md", "gemini.md", "placement.md"]);

export function isNoteId(id: string): boolean {
  if (!NOTE_ID_RE.test(id)) return false;
  return !RESERVED_NOTE_NAMES.has(id.slice(id.lastIndexOf("/") + 1).toLowerCase());
}

export function isTimestamp(value: string): boolean {
  return TS_RE.test(value) && !Number.isNaN(Date.parse(value));
}

const FUTURE_SLACK_MS = 5 * 60 * 1000;

/** A timestamp more than 5 minutes ahead of the server clock becomes the server time: a device with
 *  a fast clock still syncs, but cannot win last-write-wins forever. */
export function clampFuture(ts: string): string {
  return isFutureStamp(ts) ? nowIso() : ts;
}

/** A stamp past the clock plus the slack: no write through the API can store one, so a stored one was forged or pre-dates the clamp. */
export function isFutureStamp(ts: string): boolean {
  return Date.parse(ts) > Date.now() + FUTURE_SLACK_MS;
}

export function nowIso(): string {
  return new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
}

/** Kind letter of a ledger or row id (`M12`), `D` for documents; undefined otherwise. */
export function kindOfId(id: string): Kind | undefined {
  const m = ID_RE.exec(id);
  return m ? (m[1] as Kind) : undefined;
}

// --- text helpers ------------------------------------------------------------------------

/** Code point order, like Python's `sorted()` on str. */
export function cmp(a: string, b: string): number {
  const x = Array.from(a);
  const y = Array.from(b);
  const n = Math.min(x.length, y.length);
  for (let i = 0; i < n; i++) {
    const d = x[i]!.codePointAt(0)! - y[i]!.codePointAt(0)!;
    if (d !== 0) return d;
  }
  return x.length - y.length;
}

export function oneLine(text: unknown, limit: number): string {
  const s = String(text ?? "").split(/\s+/).filter(Boolean).join(" ");
  const chars = Array.from(s);
  return chars.length <= limit ? s : chars.slice(0, limit - 1).join("").trimEnd() + "…";
}

export function cleanTag(tag: unknown): string {
  return Array.from(String(tag ?? "").split(/\s+/).filter(Boolean).join(" "))
    .slice(0, LIMITS.tag)
    .join("");
}

export function normTags(tags: unknown): string[] {
  const set = new Set<string>();
  if (Array.isArray(tags)) for (const t of tags) { const c = cleanTag(t); if (c) set.add(c); }
  return [...set].sort(cmp).slice(0, LIMITS.tags);
}

export type Link = [string, string];

export function normLinks(links: unknown): Link[] {
  const seen = new Set<string>();
  const out: Link[] = [];
  if (!Array.isArray(links)) return out;
  for (const l of links) {
    if (!Array.isArray(l) || l.length !== 2) continue;
    const [dst, rel] = l as [unknown, unknown];
    if (typeof dst !== "string" || typeof rel !== "string") continue;
    if (!LINK_DST_RE.test(dst) || !(LINK_RELS as readonly string[]).includes(rel)) continue;
    const key = `${dst}\u0000${rel}`;
    if (!seen.has(key)) { seen.add(key); out.push([dst, rel]); }
  }
  return out.sort((a, b) => cmp(a[0], b[0]) || cmp(a[1], b[1])).slice(0, LIMITS.links);
}

/** An alias is a short slug that is not itself an id; anything else is dropped. */
export function cleanAlias(alias: unknown): string {
  if (typeof alias !== "string") return "";
  const a = alias.trim();
  return ALIAS_RE.test(a) && !ID_RE.test(a) && !isNoteIdShaped(a) ? a : "";
}
const isNoteIdShaped = (a: string) => NOTE_ID_RE.test(a);

// --- per-kind data -------------------------------------------------------------------------

const ts = z.string().regex(TS_RE);

export const LedgerData = z.object({
  title: z.string(),
  body: z.string().default(""),
  parent: z.string().nullable().default(null),
  status: z.enum(STATUSES).default("open"),
  closed_reason: z.enum(CLOSE_REASONS).nullable().default(null),
  git_ref: z.string().max(200).nullable().default(null),
  alias: z.string().nullable().default(null),
  claimed_by: z.string().max(64).nullable().default(null),
  closed: ts.nullable().default(null),
}).openapi("LedgerData");

export const RowData = z.object({
  summary: z.string().describe("One line, up to 160 characters."),
  body: z.string().default(""),
  alias: z.string().nullable().default(null),
  source: z.string().max(200).default(""),
  session: z.string().max(200).default(""),
}).openapi("RowData");

export const DocData = z.object({
  title: z.string().describe("One line, up to 200 characters."),
  body: z.string().default(""),
  alias: z.string().nullable().default(null),
  mime: z.string().default("text/markdown"),
  source: z.string().max(200).default(""),
}).openapi("DocData");

export const NoteData = z.object({
  body: z.string().describe("The whole file."),
  alias: z.string().nullable().optional().describe("Server-derived: frontmatter id, else the stem."),
  summary: z.string().optional().describe("Server-derived from frontmatter or the first line."),
}).openapi("NoteData");

export type Data = Record<string, unknown>;

/** Top-level scalar keys of a note's `---` frontmatter block (enough for `id` and `summary`). */
export function frontmatter(body: string): Record<string, string> {
  const m = /^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/.exec(body);
  const out: Record<string, string> = {};
  if (!m) return out;
  for (const line of m[1]!.split(/\r?\n/)) {
    const kv = /^([A-Za-z_][\w-]*):\s*(.*)$/.exec(line);
    if (!kv) continue;
    let v = kv[2]!.trim();
    if (/^(["']).*\1$/.test(v) && v.length >= 2) v = v.slice(1, -1);
    out[kv[1]!] = v;
  }
  return out;
}

function noteDerived(id: string, body: string): { alias: string; summary: string } {
  const fm = frontmatter(body);
  const stem = (id.split("/").pop() ?? id).replace(/\.md$/, "");
  const alias = cleanAlias(fm["id"]) || cleanAlias(stem);
  const stripped = body.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, "");
  const firstLine = stripped.split(/\r?\n/).map((l) => l.replace(/^#+\s*/, "").trim()).find(Boolean) ?? "";
  const summary = oneLine(redact(fm["summary"] || firstLine || stem), LIMITS.summary);
  return { alias, summary };
}

export class Invalid extends Error {}

function zparse<T extends z.ZodType>(schema: T, raw: unknown, what: string): z.infer<T> {
  const r = schema.safeParse(raw);
  if (!r.success) {
    const issue = r.error.issues[0];
    throw new Invalid(`${what}: ${issue?.path.join(".") || "value"} ${issue?.message ?? "is invalid"}`);
  }
  return r.data;
}

/** A normalized, redacted record body ready to store. `alias` is the requested alias; the
 * store drops it when another live record already holds it. */
export interface Normalized {
  id: string;
  uid: string;
  kind: Kind;
  created: string;
  updated: string;
  deleted: boolean;
  alias: string;
  data: Data;
  tags: string[];
  links: Link[];
}

function normalizeData(kind: Kind, id: string, raw: unknown): { data: Data; alias: string } {
  const obj = typeof raw === "object" && raw !== null && !Array.isArray(raw) ? raw : {};
  if (kind === "N") {
    const { body } = zparse(NoteData.pick({ body: true }), obj, "data");
    const text = redact(body);
    const d = noteDerived(id, text);
    return { data: { body: text, alias: d.alias || null, summary: d.summary }, alias: d.alias };
  }
  if (kind === "F" || kind === "J" || kind === "T") {
    const d = zparse(LedgerData, obj, "data");
    const title = oneLine(redact(d.title), LIMITS.title);
    if (!title) throw new Invalid("data: title is required");
    if (d.parent !== null) {
      const want = PARENT_KIND[kind];
      if (!want || kindOfId(d.parent) !== want) {
        throw new Invalid(`data: parent of a ${TYPE_NAMES[kind]} must be a ${want ? TYPE_NAMES[want] : "nothing"} id`);
      }
    }
    const alias = cleanAlias(d.alias);
    return {
      alias,
      data: {
        title,
        body: redact(d.body),
        parent: d.parent,
        status: d.status,
        closed_reason: d.closed_reason,
        git_ref: d.git_ref,
        alias: alias || null,
        claimed_by: d.claimed_by,
        closed: d.closed,
      },
    };
  }
  if (kind === "D") {
    const d = zparse(DocData, obj, "data");
    const title = oneLine(redact(d.title), LIMITS.title);
    if (!title) throw new Invalid("data: title is required");
    const alias = cleanAlias(d.alias);
    const mime = MIME_RE.test(d.mime) ? d.mime : "text/markdown";
    return { alias, data: { title, body: redact(d.body), alias: alias || null, mime, source: redact(d.source) } };
  }
  const d = zparse(RowData, obj, "data");
  const summary = oneLine(redact(d.summary), LIMITS.summary);
  if (!summary) throw new Invalid("data: summary is required");
  const alias = cleanAlias(d.alias);
  return {
    alias,
    data: { summary, body: redact(d.body.trim()), alias: alias || null, source: redact(d.source), session: redact(d.session) },
  };
}

/** The record as a client sends it in a sync `put`; `rev` and `device` are accepted and ignored. */
export const RecordIn = z.object({
  id: z.string().min(1).max(120),
  uid: z.string().max(64),
  kind: z.enum(KINDS),
  created: z.string().max(40),
  updated: z.string().max(40),
  rev: z.unknown().optional(),
  deleted: z.boolean().default(false),
  device: z.unknown().optional(),
  data: z.record(z.string(), z.unknown()).default({}),
  tags: z.array(z.unknown()).default([]),
  links: z.array(z.unknown()).default([]),
});

/** Validate and normalize an incoming record. Throws `Invalid` with a short reason. */
export function normalizeRecord(raw: unknown): Normalized {
  let size: number;
  try {
    size = new TextEncoder().encode(JSON.stringify(raw ?? null)).length;
  } catch {
    throw new Invalid("record is not plain JSON (too deeply nested?)");
  }
  if (size > LIMITS.recordBytes) throw new Invalid("record is larger than 1 MB");
  const r = zparse(RecordIn, raw, "record");
  const kind = r.kind;
  if (kind === "N") {
    if (!isNoteId(r.id)) throw new Invalid("record: note id must be a relative .md path under arch/ or research/ or the root");
    if (r.created !== "") throw new Invalid("record: a note has no created time");
    if (r.uid !== "") throw new Invalid("record: a note has no uid (its path is its identity)");
  } else {
    if (!UID_RE.test(r.uid)) throw new Invalid("record: uid must be 16-64 characters of A-Z a-z 0-9 _ -");
    if (kindOfId(r.id) !== kind) throw new Invalid(`record: id ${r.id} does not belong to kind ${kind}`);
    if (!isTimestamp(r.created)) throw new Invalid("record: created must be YYYY-MM-DDTHH:MM:SSZ");
  }
  if (!isTimestamp(r.updated)) throw new Invalid("record: updated must be YYYY-MM-DDTHH:MM:SSZ");
  if (r.deleted) {
    return { id: r.id, uid: r.uid, kind, created: r.created, updated: r.updated, deleted: true, alias: "", data: {}, tags: [], links: [] };
  }
  const { data, alias } = normalizeData(kind, r.id, r.data);
  return {
    id: r.id, uid: r.uid, kind, created: r.created, updated: r.updated, deleted: false, alias, data,
    tags: normTags(r.tags), links: normLinks(r.links),
  };
}

/** Normalize the data of a record the server itself builds (REST and MCP writes). */
export function buildData(kind: Kind, id: string, raw: Data): { data: Data; alias: string } {
  try {
    return normalizeData(kind, id, raw);
  } catch (e) {
    if (e instanceof Invalid) throw e;
    throw new Invalid("invalid data");
  }
}

/** Stable text for comparing two records' client-controlled content. */
export function contentKey(n: Pick<Normalized, "data" | "tags" | "links" | "updated" | "deleted">): string {
  return JSON.stringify([n.deleted, n.updated, sortKeys(n.data), n.tags, n.links]);
}

export function sortKeys(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(sortKeys);
  if (v && typeof v === "object") {
    return Object.fromEntries(Object.entries(v as Data).sort(([a], [b]) => cmp(a, b)).map(([k, x]) => [k, sortKeys(x)]));
  }
  return v;
}

// --- wire types ----------------------------------------------------------------------------

export const RecordOut = z.object({
  id: z.string(),
  uid: z.string(),
  kind: z.enum(KINDS),
  created: z.string(),
  updated: z.string(),
  rev: z.number().int(),
  deleted: z.boolean(),
  device: z.string(),
  data: z.union([LedgerData, RowData, DocData, NoteData, z.object({})]),
  tags: z.array(z.string()),
  links: z.array(z.tuple([z.string(), z.enum(LINK_RELS)])),
}).openapi("Record");
export type RecordWire = z.infer<typeof RecordOut>;

export const RecordWithWiki = RecordOut.extend({ wiki: z.string() }).openapi("RecordWithWiki");

export const ErrorBody = z.object({
  error: z.object({ code: z.string(), message: z.string() }),
}).openapi("Error");

export const WikiKey = z.string().regex(WIKI_KEY_RE);
export const WikiOut = z.object({
  key: z.string(), name: z.string(), kind: z.enum(["global", "repo"]), origin: z.string(),
  created: z.string(), counts: z.record(z.string(), z.number().int()),
  path: z.array(z.string()).optional().describe("The groups above this repo in the operator's hierarchy, outermost first (from its node; absent without one)."),
  type: z.string().optional().describe("The repo type the hierarchy gives it (absent when none)."),
}).openapi("Wiki");
export const WikiPut = z.object({
  name: z.string().min(1).max(120),
  kind: z.enum(["global", "repo"]),
  origin: z.string().max(300).regex(/^[A-Za-z0-9._:/-]*$/, "origin is host/owner/repo, no credentials").default(""),
}).openapi("WikiPut");

// Sync ---------------------------------------------------------------------------------------

const BaseRev = z.number().int().min(0).nullable();
export const PutOp = z.object({ op: z.literal("put"), base_rev: BaseRev, record: z.unknown() }).openapi("PutOp");
export const DelOp = z.object({
  op: z.literal("del"), id: z.string().min(1).max(120), uid: z.string().max(64),
  deleted_at: z.string().max(40), base_rev: BaseRev,
}).openapi("DelOp");
export const SyncOp = z.discriminatedUnion("op", [PutOp, DelOp]);
export type SyncOpIn = z.infer<typeof SyncOp>;

export const SyncRequest = z.object({
  cursor: z.number().int().min(0).default(0),
  ops: z.array(SyncOp).max(LIMITS.opsPerSync).default([]),
  want: z.array(z.string().min(1).max(120)).max(LIMITS.wantIds).default([]),
  counters: z.record(z.string(), z.number().int().min(0).max(MAX_COUNTER)).default({}),
}).openapi("SyncRequest");

export const SYNC_STATUSES = ["accepted", "renamed", "noop", "rejected"] as const;
export const SyncResult = z.object({
  id: z.string(), status: z.enum(SYNC_STATUSES), rev: z.number().int(),
  new_id: z.string().optional(), error: z.string().optional().describe("Why a record was rejected, when it was invalid."),
  note: z.string().optional().describe("What the server changed in an accepted record (a stage:0 tag from a device that may not set it is stored as stage-proposed:0)."),
}).openapi("SyncResult");
export const SyncResponse = z.object({
  cursor: z.number().int(), results: z.array(SyncResult), changes: z.array(RecordOut),
  counters: z.record(z.string(), z.number().int()), more: z.boolean(),
}).openapi("SyncResponse");
export type SyncResultOut = z.infer<typeof SyncResult>;
export type SyncResponseOut = z.infer<typeof SyncResponse>;

// REST record writes --------------------------------------------------------------------------

export const CREATE_TYPES = ["feature", "job", "task", "human_task", "agent_task", "memory", "idea", "decision", "rule", "issue", "document", "note"] as const;
export type CreateType = (typeof CREATE_TYPES)[number];

export const CreateBody = z.object({
  type: z.enum(CREATE_TYPES),
  summary: z.string().max(5000).optional(),
  title: z.string().max(5000).optional(),
  body: z.string().max(LIMITS.recordBytes).optional(),
  tags: z.array(z.string().max(500)).max(500).optional(),
  alias: z.string().max(200).optional(),
  parent: z.string().max(120).optional(),
  path: z.string().max(200).optional().describe("Note path, for type note."),
  mime: z.string().max(100).optional(),
  project: z.string().max(80).optional().describe("The project key. A document is the project's file (default: the wiki's own project; a project keeps one document); a task, idea, decision, rule or memory is tagged project:KEY and linked to the file."),
  merge: z.boolean().optional().describe("Document only: append to the project's existing document as a section instead of refusing (409)."),
  supersedes: z.array(z.string().max(120)).max(20).optional().describe("Rule only: the rules of this wiki (R<n>) this one replaces, at most 5, each about the same subject. Never a stage-0 rule. The old rule is tombstoned (its text is kept in this rule's evidence and in the tombstone)."),
}).openapi("CreateRecord");

const patchFields = {
  summary: z.string().max(5000).optional(),
  title: z.string().max(5000).optional(),
  body: z.string().max(LIMITS.recordBytes).optional(),
  tags: z.array(z.string().max(500)).max(500).optional(),
  alias: z.string().max(200).nullable().optional(),
  parent: z.string().max(120).nullable().optional(),
  git_ref: z.string().max(200).nullable().optional(),
  mime: z.string().max(100).optional(),
  base_rev: z.number().int().min(0).optional(),
};
export const PatchBody = z.object(patchFields).openapi("PatchRecord");
export type PatchIn = z.infer<typeof PatchBody>;
/** The top-level fields an edit may carry (REST PATCH body; MCP `update` beside `wiki` and `id`), for the refusals that name them. */
export const PATCH_FIELDS: readonly string[] = Object.keys(patchFields);
export const PATCH_FIELD_NAMES = PATCH_FIELDS.join(", ");
/** What a client may echo back from a record it read: the server owns each of them, so an edit ignores it (`verify` is machine-local and never stored). */
const SERVER_OWNED_FIELDS: readonly string[] = ["id", "uid", "kind", "created", "updated", "rev", "device", "deleted", "verify"];

/** The keys of a PATCH body that are no edit field and no server-owned echo: a field nested under `data`, a misspelling. The schema
 *  drops unknown keys, so without this an edit with its fields one level too deep would change nothing and still answer 200. */
export function strayPatchFields(raw: unknown): string[] {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return [];
  return Object.keys(raw).filter((k) => !PATCH_FIELDS.includes(k) && !SERVER_OWNED_FIELDS.includes(k));
}
export type CreateIn = z.infer<typeof CreateBody>;

export const CloseBody = z.object({
  reason: z.enum(["agent", "operator"]),
  git_ref: z.string().max(200).optional(),
}).openapi("CloseRecord");

// Focus and skills -------------------------------------------------------------------------------
// Neither is a record kind: both are documents told apart by tags (hosted.md, "Focus and skills").

export const MAX_FIRES = 3;
export const FOCUS_ALIAS = "focus";
export const FOCUS_TAG = "focus";
export const SKILL_TAG = "skill";

/** The `source` of what an agent (baseline) device writes where the writer matters: a rule (so the session start labels it
 *  agent-written) and a skill version. The SERVER sets it from the authenticated device, never the caller (a create or edit
 *  carries no `source` field), so it is not forgeable. The local engine's `db.AGENT_SOURCE_PREFIX` is the same string
 *  (tests/test_parity.py). */
export const AGENT_SOURCE_PREFIX = "agent:";
/** A repo node (the local engine's `node.py`): hidden from a baseline device, written only by the operator's sync.
 *  Not plain `node`: a wiki's own Node.js topic must not collide. */
export const NODE_TAG = "shapa-node";
export const NODE_ALIAS_PREFIX = "node:";
/** A workflow (`workflow.ts`): a document tagged `workflow` and `workflow:NAME` holding a checklist; reserved like a skill. */
export const WORKFLOW_TAG = "workflow";
export const WORKFLOW_PREFIX = "workflow:";
export const RESERVED_DOC_TAGS: readonly string[] = [FOCUS_TAG, SKILL_TAG, NODE_TAG, WORKFLOW_TAG];
/** Scopes (F45): where a rule, memory, skill version or workflow applies, as tags a record may carry several of: `action:NAME`
 *  (what an agent is doing, NAME one of ACTIONS), `service:NAME` (a service folder of a repo) and `folder:PATH` (repo-relative).
 *  The local engine's `db.ACTIONS` and prefixes are the same (tests/test_parity.py). */
export const ACTION_PREFIX = "action:";
export const ACTIONS: readonly string[] = ["build", "review", "test", "deploy", "commit", "research", "write", "plan"];
export const SERVICE_PREFIX = "service:";
export const FOLDER_PREFIX = "folder:";
/** `type:NAME` (what a record is about: language, code, git ...): the name is a slug here; which names exist is the operator's list
 *  in the local global config (`record_types`), enforced where a type is chosen, so a record from a longer list stays valid. */
export const TYPE_PREFIX = "type:";
/** Who a workflow is for (the local `db.ROLE_PREFIX`, `db.ROLES`, `db.AGENT_PREFIX`): `role:orchestrator` or `role:subagent` and `agent:NAME`, on a workflow document only. */
export const ROLE_PREFIX = "role:";
export const ROLES: readonly string[] = ["orchestrator", "subagent"];
export const AGENT_PREFIX = "agent:";
/** Tags of one scope family on one record (the local `db.MAX_SCOPE_TAGS`). */
export const MAX_SCOPE_TAGS = 8;

/** Whether an alias names a node document, however it is spelled (case, width, padding). */
export const isNodeAlias = (alias: unknown): boolean =>
  typeof alias === "string" && alias.normalize("NFKC").trim().toLowerCase().startsWith(NODE_ALIAS_PREFIX);
export const PROJECT_PREFIX = "project:";
export const RANK_PREFIX = "rank:";
export const REPO_PREFIX = "repo:";
/** `serial:S<n>` on a global agent task: the short code a builder types to start a session on it (`shapa serial`).
 *  Allocated by the operator's CLI and arrives only by the operator's sync (`guardSerial`). */
export const SERIAL_PREFIX = "serial:";
export const NORTHSTAR_MAX = 600;
export const FIRE_TEXT_MAX = 200;
export const DOC_BODY_MAX = 1_000_000;
const PROJECT_RE = /^[a-z0-9][a-z0-9._/-]{0,79}$/;

/** The project key of a document's tags: `project:KEY`, "" (the wiki's own project) without
 *  one, null for a focus record or a skill version (not project documents, never gated). */
export function projectOf(tags: readonly string[]): string | null {
  if (tags.some((t) => RESERVED_DOC_TAGS.includes(t))) return null;
  const t = [...tags].sort(cmp).find((x) => x.startsWith(PROJECT_PREFIX));
  return t === undefined ? "" : t.slice(PROJECT_PREFIX.length);
}

export function cleanProject(project: unknown): string {
  const key = String(project ?? "").trim().toLowerCase();
  if (key && !PROJECT_RE.test(key)) throw new Invalid(`invalid project ${JSON.stringify(String(project))}: lowercase letters, digits and . _ / - only`);
  return key;
}

export const FireIn = z.object({
  feature: z.string().max(120).optional(),
  text: z.string().max(5000).optional(),
}).openapi("FireIn");

export const FocusPut = z.object({
  northstar: z.string().max(5000).optional(),
  fires: z.array(FireIn.nullable()).max(MAX_FIRES, "there are three fires").optional()
    .describe("Replaces the fires: up to three, in rank order; null leaves a slot free."),
}).openapi("FocusPut");

export const FocusPromote = z.object({
  feature: z.string().max(120).optional(),
  slot: z.number().int().min(1).max(MAX_FIRES).optional(),
}).openapi("FocusPromote");

export const FireOut = z.object({
  slot: z.number().int(), feature: z.string(), text: z.string(), title: z.string(), status: z.string(),
  jobs: z.array(z.object({
    id: z.string(), title: z.string(), status: z.string(),
    tasks: z.array(z.object({ id: z.string(), title: z.string(), status: z.string() })),
  })),
  files: z.array(z.string()), boxes: z.array(z.string()),
}).openapi("Fire");
export const FocusOut = z.object({
  wiki: z.string(), northstar: z.string(), fires: z.array(FireOut.nullable()),
  candidates: z.array(z.object({ id: z.string(), title: z.string(), rank: z.number().int().nullable() })),
}).openapi("Focus");

export const SkillSummary = z.object({
  name: z.string(), description: z.string(), active: z.number().int().nullable(),
  pending: z.array(z.number().int()), versions: z.number().int(),
}).openapi("SkillSummary");
export const SkillVersionOut = z.object({
  name: z.string(), version: z.number().int(), status: z.enum(["active", "pending", "previous"]),
  description: z.string(), id: z.string(), body: z.string(),
}).openapi("SkillVersion");

const WorkflowScopes = z.object({ action: z.array(z.string()), service: z.array(z.string()), folder: z.array(z.string()), type: z.array(z.string()) });
export const WorkflowSummary = z.object({
  name: z.string(), active: z.number().int().nullable(), pending: z.array(z.number().int()), versions: z.number().int(),
  steps: z.number().int(), scopes: WorkflowScopes, roles: z.array(z.string()), agents: z.array(z.string()),
}).openapi("WorkflowSummary");
export const WorkflowVersionOut = z.object({
  name: z.string(), version: z.number().int(), status: z.enum(["active", "pending", "previous"]), id: z.string(), body: z.string(), scopes: WorkflowScopes,
  roles: z.array(z.string()), agents: z.array(z.string()),
}).openapi("WorkflowVersion");
export const WorkflowCreate = z.object({
  name: z.string().min(1).max(64), body: z.string().min(1).max(200_000),
}).openapi("WorkflowCreate");

export const ScopeLoadOut = z.object({
  scopes: z.array(z.string()), count: z.number().int(), parts: z.number().int(), pages: z.number().int(), page: z.number().int(),
  ids: z.array(z.string()), text: z.string(),
}).openapi("ScopeLoad");

export const SearchHit = z.object({
  wiki: z.string(), id: z.string(), type: z.string(), summary: z.string(), updated: z.string(),
}).openapi("SearchHit");
export const SearchOut = z.object({ results: z.array(SearchHit), mode: z.literal("bm25") }).openapi("SearchResults");

// Tags, relations, tasks and projects ---------------------------------------------------------------

export const TagRowOut = z.object({
  tag: z.string(), total: z.number().int(),
  counts: z.record(z.string(), z.number().int()).describe("Live records carrying the tag, by type: rule, memory, issue, skill, document, task, job, feature, note."),
}).openapi("TagRow");
export const TagsOut = z.object({ tags: z.array(TagRowOut) }).openapi("Tags");

export const RelatedHitOut = z.object({
  id: z.string(), type: z.string(), summary: z.string(), updated: z.string(),
  via: z.enum(["link", "tags"]).describe("link: linked to the record (either direction); tags: shares its tags."),
  shared: z.number().int().describe("Non-system tags shared with the record."),
}).openapi("RelatedHit");
export const RelatedOut = z.object({ id: z.string(), wiki: z.string(), related: z.array(RelatedHitOut) }).openapi("Related");

export const TaskOut = z.object({
  wiki: z.string(), id: z.string(), title: z.string(), project: z.string(), owner: z.enum(["human", "agent", ""]),
  status: z.string(), created: z.string(), rank: z.number().int().nullable(),
}).openapi("Task");
export const TasksOut = z.object({ tasks: z.array(TaskOut), total: z.number().int().describe("How many match, past the 100 returned.") }).openapi("Tasks");

export const ProjectSections = z.record(z.string(), z.array(z.string())).describe("issues, questions, implementations, problem, solution, diff, advantages, villains, loop_market, loop_product: the numbered items of each.");
export const ProjectCardOut = z.object({
  key: z.string(), wiki: z.string(), title: z.string(),
  document: z.object({ id: z.string(), sections: ProjectSections }).nullable(),
}).openapi("ProjectCard");
const Brief = z.object({ id: z.string(), summary: z.string() });
export const ProjectOut = ProjectCardOut.extend({
  tasks: z.array(z.object({ id: z.string(), title: z.string(), status: z.string(), owner: z.enum(["human", "agent", ""]) })),
  ideas: z.array(Brief), decisions: z.array(Brief),
  rules: z.array(Brief.extend({ stage: z.number().int().nullable() })),
  skills: z.array(z.object({ id: z.string(), name: z.string(), description: z.string(), stage: z.number().int().nullable() })),
  memories: z.array(Brief),
  features: z.array(z.object({ id: z.string(), title: z.string() })),
  more: z.record(z.string(), z.number().int()).describe("How many more of each list exist past its 50."),
}).openapi("Project");
export const ProjectsOut = z.object({
  projects: z.array(z.object({ key: z.string(), title: z.string(), open_tasks: z.number().int() })), total: z.number().int(),
}).openapi("Projects");
export const ProjectNewBody = z.object({
  title: z.string().max(5000).optional(), wiki: z.string().regex(WIKI_KEY_RE).optional().describe("Default: global."),
}).openapi("ProjectNew");
export const ProjectItemBody = z.object({
  section: z.string().max(40), text: z.string().max(5000).describe("One line, at most 500 characters; masked."), wiki: z.string().regex(WIKI_KEY_RE).optional(),
}).openapi("ProjectItem");
export const ProjectItemOut = z.object({ project: ProjectCardOut, section: z.string(), n: z.number().int(), added: z.boolean() }).openapi("ProjectItemResult");

export const DeviceOut = z.object({
  id: z.string(), name: z.string(), scopes: z.array(z.enum(SCOPES)), wikis: z.array(z.string()).nullable(), reach: z.enum(["full", "baseline"]),
  source: z.enum(["token", "oauth"]), created: z.string(), last_seen: z.string(), revoked: z.string().nullable(),
  verified_at: z.string().describe("When the owner last proved themselves for this device (empty: never, or withdrawn)."),
  verify_expires: z.string().nullable().describe("When that check runs out and the device must be verified again."),
  client_id: z.string().describe("The OAuth client a grant came from (empty for a token)."),
  lapsed: z.boolean().describe("A request from a new place withdrew the trust: refused until the owner verifies the device again."),
  pending_place: z.string().describe("That new place as `country|network` (empty when none waits): the next verification must name it to accept it."),
  profile: z.object({
    name: z.string(), tools_allow: z.array(z.string()).nullable(), tools_deny: z.array(z.string()), kinds: z.array(z.string()).nullable(),
    wikis: z.array(z.string()).nullable(), writes_per_hour: z.number().int().nullable(),
  }).nullable().describe("The owner's narrowing of this device (null: none, the default)."),
}).openapi("Device");
/** What the owner sends to narrow a device: the name of a built-in profile and the fields that replace its own (`shapa remote devices --profile`). */
export const ProfileSpec = z.object({
  name: z.string().min(1).max(32),
  tools_allow: z.array(z.string().max(40)).max(64).nullable().optional(),
  tools_deny: z.array(z.string().max(40)).max(64).optional(),
  kinds: z.array(z.string().max(40)).max(16).nullable().optional(),
  wikis: z.array(z.string().max(64)).max(100).nullable().optional(),
  writes_per_hour: z.number().int().nullable().optional(),
}).strict().openapi("ProfileSpec");
export const CallOut = z.object({
  id: z.number().int(), ts: z.string(), device: z.string(), tool: z.string(), wiki: z.string(), outcome: z.enum(["ok", "denied", "quota", "gate", "error"]),
  code: z.string(), detail: z.string(), ip: z.string(), country: z.string(), session: z.string(),
}).openapi("DeviceCall");
export const EventOut = z.object({
  id: z.number().int(), ts: z.string(), device: z.string(), event: z.string(), ip: z.string(), country: z.string(), asn: z.string(), ua: z.string(), detail: z.string(),
}).openapi("DeviceEvent");
