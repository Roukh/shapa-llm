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
import { buildData, normTags, nowIso, AGENT_PREFIX, ROLES, ROLE_PREFIX, SERVICE_PREFIX, FOLDER_PREFIX, WORKFLOW_PREFIX, WORKFLOW_TAG, type Normalized } from "./records.js";
import type { Repo, Stored } from "./repo.js";
import { isAgent } from "./reach.js";
import { scopesOf } from "./tags.js";
import { SERVICE_RE } from "./gates.js";
import { MAX_LESSON_SKILLS } from "./skills.js";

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
  scopes: { action: string[]; service: string[]; folder: string[] };
  roles: string[];
  agents: string[];
}
export interface WorkflowSummary { name: string; active: number | null; pending: number[]; versions: number; steps: number; scopes: WorkflowVersion["scopes"]; roles: string[]; agents: string[] }

/** The roles and agent names a tag list carries (well-formed values only, sorted): `workflow._who_of`. */
export function whoOf(tags: readonly string[]): { roles: string[]; agents: string[] } {
  const roles = tags.filter((t) => t.startsWith(ROLE_PREFIX) && ROLES.includes(t.slice(ROLE_PREFIX.length))).map((t) => t.slice(ROLE_PREFIX.length)).sort();
  const agents = tags.filter((t) => t.startsWith(AGENT_PREFIX) && SERVICE_RE.test(t.slice(AGENT_PREFIX.length))).map((t) => t.slice(AGENT_PREFIX.length)).sort();
  return { roles, agents };
}

export interface WorkflowFit { role?: string; agent?: string; actions?: readonly string[]; services?: readonly string[]; folders?: readonly string[] }

/** `workflow.applies`: does a workflow carrying `tags` fit this role, agent and scope? A role tag limits it to that role (a caller that
 *  names none gets no role-bound workflow), an `agent:` tag to that agent, and in each of the families action, service and folder in
 *  which it carries a tag the caller's active values must hold one of them; a family it carries no tag in does not limit it.
 *  `hosted/test/workflow-segment-cases.json` holds this and the local engine's equal. */
export function workflowApplies(tags: readonly string[], fit: WorkflowFit = {}): boolean {
  const { roles, agents } = whoOf(tags);
  if (roles.length && !(fit.role !== undefined && roles.includes(fit.role))) return false;
  if (agents.length && !(fit.agent !== undefined && agents.includes(fit.agent))) return false;
  const s = scopesOf(tags);
  const fits = (wanted: readonly string[], have: readonly string[] = []) => !wanted.length || wanted.some((w) => have.includes(w));
  return fits(s.action, fit.actions) && fits(s.service, fit.services) && fits(s.folder, fit.folders);
}

/** The `list` filters (`workflow._listed`): a role or agent filter keeps the workflows bound to it and those bound to none; a segment is
 *  `global`, `repo` (the wiki, for a workflow with no service or folder tag), `service:NAME` or `folder:PATH`. */
export interface WorkflowFilter { role?: string; agent?: string; segment?: string }
export function listed(s: WorkflowSummary, label: string, f: WorkflowFilter): boolean {
  if (f.role && s.roles.length && !s.roles.includes(f.role)) return false;
  if (f.agent && s.agents.length && !s.agents.includes(f.agent)) return false;
  if (f.segment) {
    const named = [...s.scopes.service.map((x) => SERVICE_PREFIX + x), ...s.scopes.folder.map((x) => FOLDER_PREFIX + x)];
    return (named.length ? named : [label]).includes(f.segment);
  }
  return true;
}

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
    out.push({ ...h, body: String(s.data["body"] ?? ""), id: s.id, scopes: scopesOf(s.tags), ...whoOf(s.tags) });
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
      versions: vs.length, steps: stepCount(cur.body), scopes: cur.scopes, roles: cur.roles, agents: cur.agents,
    };
  });
}

export function listWorkflows(repo: Repo, d: Device, wiki: string, filter: WorkflowFilter = {}): WorkflowSummary[] {
  needScope(d, "read");
  needWiki(d, wiki);
  if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}`);
  const label = wiki === "global" ? "global" : "repo";
  return summaries(repo, wiki).filter((s) => listed(s, label, filter));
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
  return { name, version: 1, status: "pending", body, id, scopes: scopesOf(tags), roles: [], agents: [] };
}

// --- feedback: a lesson from a row --------------------------------------------------------------------

const LESSON_BODY_MAX = 1500;
const quote = (text: string, limit: number): string => text.trim().slice(0, limit).split(/\r?\n/).filter((l) => l.trim()).map((l) => `> ${l}`).join("\n");

/** Workflows a row names with a `workflow:NAME` tag (the REST and MCP writes carry no links). */
function namedWorkflows(tags: readonly string[]): string[] {
  const out: string[] = [];
  for (const t of tags) {
    if (!t.startsWith(WORKFLOW_PREFIX)) continue;
    const n = t.slice(WORKFLOW_PREFIX.length);
    if (WORKFLOW_NAME_RE.test(n) && !out.includes(n)) out.push(n);
  }
  return out;
}

/** `workflow.lesson_from_row`: file a PENDING version for each workflow the row names (once per row): the workflow's latest version plus
 *  the lesson, every line quoted so it can open no step of its own. Never activates; `shapa workflow activate` does. The new version
 *  keeps the segment tags of the one it builds on. */
export function workflowLessonFromRow(repo: Repo, wiki: string, row: Stored, device: string): number {
  if (row.kind !== "M" && row.kind !== "R" && row.kind !== "I") return 0;
  let filed = 0;
  const heads = repo.docsLight(wiki).flatMap((d) => { const h = workflowHead(d.tags); return h ? [{ ...h, id: d.id, tags: d.tags }] : []; });
  for (const name of namedWorkflows(row.tags).slice(0, MAX_LESSON_SKILLS)) {
    const vs = heads.filter((h) => h.name === name).sort((a, b) => a.version - b.version);
    const last = vs[vs.length - 1];
    if (!last) continue;
    if (repo.lessonFiled(wiki, `${WORKFLOW_PREFIX}${name}`, row.id)) continue;
    if (vs.filter((h) => h.status === "pending").length >= WORKFLOW_MAX_PENDING) continue; // the review queue is full
    const stored = repo.get(wiki, last.id);
    if (!stored) continue;
    const kind = row.kind === "M" ? "memory" : row.kind === "R" ? "rule" : "issue";
    let lesson = `\n\n## Lesson [${row.id}] (${kind}, pending review)\n\n${quote(String(row.data["summary"] ?? ""), 200)}`;
    const text = String(row.data["body"] ?? "");
    if (text.trim()) lesson += `\n>\n${quote(text, LESSON_BODY_MAX)}`;
    const body = String(stored.data["body"] ?? "") + lesson;
    if (Array.from(body).length > WORKFLOW_BODY_MAX) continue;
    const number = last.version + 1;
    const id = repo.allocId(wiki, "D");
    const alias = `${WORKFLOW_PREFIX}${name}.v${number}`;
    const built = buildData("D", id, { title: name, body, alias: repo.aliasHolder(wiki, alias) ? "" : alias, mime: "text/markdown", source: `lesson:${row.id}` });
    const ts = nowIso();
    const segment = last.tags.filter((t) => /^(action|service|folder|role|agent|stage):/.test(t) && t !== "stage:0" && !t.startsWith("stage-proposed:"));
    const n: Normalized = {
      id, uid: randomHex(16), kind: "D", created: ts, updated: ts, deleted: false, alias: built.alias, data: built.data,
      tags: normTags([WORKFLOW_TAG, `${WORKFLOW_PREFIX}${name}`, `v:${number}`, "status:pending", ...segment]), links: [],
    };
    repo.save(wiki, n, device, null);
    filed += 1;
  }
  return filed;
}
