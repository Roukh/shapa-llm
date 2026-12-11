// Workflows as stored, versioned records, mirroring shapa/workflow.py: a checklist agents follow. A workflow version is a
// document tagged `workflow`, `workflow:NAME`, `v:N` and `status:active|pending|previous`; the body is a markdown checklist
// (`- [ ] step`). The Worker reads and lists them, and creates a NEW workflow as a PENDING version: creating is never
// activating, and an agent device (an OAuth grant, or a baseline device) never writes one at all (`agentWrites`). The
// operator's `shapa workflow` writes, edits and activates them locally, and they reach this store as ordinary record syncs,
// where a sync put that carries `status:active` needs a device token with the delete scope (skills.ts `activationGate`).
// A baseline device reads only the ACTIVE version (tags.ts `baseVisible`).

import { type Device, needScope, needWiki, randomHex } from "./devices.js";
import { fail } from "./errors.js";
import { piiGate } from "./piigate.js";
import { buildData, normTags, nowIso, WORKFLOW_PREFIX, WORKFLOW_TAG, type Normalized } from "./records.js";
import type { Repo } from "./repo.js";
import { isAgent } from "./reach.js";
import { scopesOf } from "./tags.js";

/** The local engine's `workflow.NAME_RE` and `workflow.ITEM_RE`, `BODY_MAX` and `MAX_PENDING` (tests/test_parity.py holds them equal). */
export const WORKFLOW_NAME_RE = /^[a-z0-9][a-z0-9-]{0,63}$/;
export const WORKFLOW_ITEM_RE = /^[ \t]*(?:[-*+]|\d{1,3}[.)])[ \t]+\[[ xX]\][ \t]+\S/m;
export const WORKFLOW_BODY_MAX = 50_000;
export const WORKFLOW_MAX_PENDING = 5;
const LISTED = 2000; // workflow versions of one wiki looked at
const STATUSES = ["active", "pending", "previous"] as const;
export type WorkflowStatus = (typeof STATUSES)[number];

export interface WorkflowVersion {
  name: string;
  version: number;
  status: WorkflowStatus;
  body: string;
  id: string;
  scopes: { action: string[]; service: string[]; folder: string[]; type: string[] };
}
export interface WorkflowSummary { name: string; active: number | null; pending: number[]; versions: number; steps: number; scopes: WorkflowVersion["scopes"] }

const stepCount = (body: string): number => body.split(/\r?\n/).filter((l) => WORKFLOW_ITEM_RE.test(l)).length;

/** A workflow version's name, number and status from its tags alone, or null (a record that only looks like one). */
export function workflowHead(tags: readonly string[]): { name: string; version: number; status: WorkflowStatus } | null {
  if (!tags.includes(WORKFLOW_TAG)) return null;
  const tag = (prefix: string) => [...tags].sort().find((t) => t.startsWith(prefix))?.slice(prefix.length) ?? "";
  const name = tag(WORKFLOW_PREFIX);
  const version = tag("v:");
  const status = tag("status:") || "pending";
  if (!WORKFLOW_NAME_RE.test(name) || !/^\d{1,6}$/.test(version) || !(STATUSES as readonly string[]).includes(status)) return null;
  return { name, version: Number(version), status: status as WorkflowStatus };
}

/** Every workflow version of a wiki the device may see, by the tag index (the wiki's other documents are never read). */
function versionsOf(repo: Repo, wiki: string, name?: string): WorkflowVersion[] {
  const ids = repo.sql
    .exec(`SELECT id FROM record_tags WHERE wiki = ? AND tag = ? AND kind = 'D'${repo.vis("vis")} ORDER BY seq LIMIT ?`, wiki, WORKFLOW_TAG, LISTED)
    .toArray().map((r) => r["id"] as string);
  const out: WorkflowVersion[] = [];
  for (const id of ids) {
    const s = repo.get(wiki, id);
    if (!s || s.deleted || s.kind !== "D") continue;
    const h = workflowHead(s.tags);
    if (!h || (name !== undefined && h.name !== name)) continue;
    out.push({ ...h, body: String(s.data["body"] ?? ""), id: s.id, scopes: scopesOf(s.tags) });
  }
  return out.sort((a, b) => a.version - b.version);
}

/** The version served by name: the active one (the highest if a race left two), never a pending one. */
const served = (vs: WorkflowVersion[]): WorkflowVersion | undefined => vs.filter((v) => v.status === "active").pop();

export function summaries(repo: Repo, wiki: string): WorkflowSummary[] {
  const by = new Map<string, WorkflowVersion[]>();
  for (const v of versionsOf(repo, wiki)) by.set(v.name, [...(by.get(v.name) ?? []), v]);
  return [...by.entries()].sort(([a], [b]) => (a < b ? -1 : 1)).map(([name, vs]) => {
    const cur = served(vs) ?? vs[vs.length - 1]!;
    return {
      name, active: served(vs)?.version ?? null, pending: vs.filter((v) => v.status === "pending").map((v) => v.version),
      versions: vs.length, steps: stepCount(cur.body), scopes: cur.scopes,
    };
  });
}

export function listWorkflows(repo: Repo, d: Device, wiki: string): WorkflowSummary[] {
  needScope(d, "read");
  needWiki(d, wiki);
  if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}`);
  return summaries(repo, wiki);
}

export function getWorkflow(repo: Repo, d: Device, wiki: string, name: string, version?: number): WorkflowVersion {
  needScope(d, "read");
  needWiki(d, wiki);
  if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}`);
  const vs = versionsOf(repo, wiki, name);
  const v = version === undefined ? served(vs) : vs.find((x) => x.version === version);
  if (!v) fail("not_found", `no ${version === undefined ? "active " : ""}workflow ${name}${version === undefined ? " (a pending version is read with ?version=N)" : ` version ${version}`} in ${wiki}`);
  return v;
}

/** The body as stored: non-empty, at most WORKFLOW_BODY_MAX characters, with a checklist step. A message for each. */
export function workflowBodyProblem(body: unknown): string | null {
  const text = typeof body === "string" ? body.trim() : "";
  if (!text) return "a workflow needs a body: a markdown checklist";
  if (Array.from(text).length > WORKFLOW_BODY_MAX) return `a workflow is at most ${WORKFLOW_BODY_MAX} characters`;
  if (!WORKFLOW_ITEM_RE.test(text)) return "a workflow is a checklist: at least one step written `- [ ] text`";
  return null;
}

/** Create a NEW workflow as a pending version 1 (REST and MCP). Not an agent device: a workflow is read by agents as
 *  instructions, so one is never written by one, and it is never active until the operator activates it (`shapa workflow
 *  activate`). An existing name is a conflict: new versions are written by `shapa workflow edit` on the operator's machine. */
export function createWorkflow(repo: Repo, d: Device, wiki: string, input: { name: unknown; body: unknown }): WorkflowVersion {
  needScope(d, "write");
  needWiki(d, wiki);
  if (isAgent(d)) fail("forbidden", "this device does not write workflows: they are the operator's (`shapa workflow add`)");
  if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}`);
  const name = typeof input.name === "string" ? input.name.trim() : "";
  if (!WORKFLOW_NAME_RE.test(name)) fail("invalid", "a workflow name is a slug: a-z, 0-9 and -, up to 64");
  const bad = workflowBodyProblem(input.body);
  if (bad) fail("invalid", bad);
  const body = String(input.body).trim();
  const tags = normTags([WORKFLOW_TAG, `${WORKFLOW_PREFIX}${name}`, "v:1", "status:pending"]);
  piiGate([name, body], tags);
  // Any live version of that name, hidden from this device or not: a name is one workflow.
  if (repo.raw.sql.exec(`SELECT 1 FROM record_tags WHERE wiki = ? AND tag = ? LIMIT 1`, wiki, `${WORKFLOW_PREFIX}${name}`).toArray().length) {
    fail("conflict", `workflow ${name} exists: a new version is written with \`shapa workflow edit ${name}\` on the operator's machine`);
  }
  const id = repo.allocId(wiki, "D");
  const alias = `${WORKFLOW_PREFIX}${name}.v1`;
  const built = buildData("D", id, { title: name, body, alias: repo.aliasHolder(wiki, alias) ? "" : alias, mime: "text/markdown", source: `workflow:${d.name}` });
  const ts = nowIso();
  const n: Normalized = { id, uid: randomHex(16), kind: "D", created: ts, updated: ts, deleted: false, alias: built.alias, data: built.data, tags, links: [] };
  repo.save(wiki, n, d.name, null);
  return { name, version: 1, status: "pending", body, id, scopes: scopesOf(tags) };
}
