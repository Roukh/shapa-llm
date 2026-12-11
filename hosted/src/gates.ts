// The rules about tags and kinds, in one place so REST, MCP and sync apply the same ones:
// what a tag list may hold (stages, one project, one task owner), what the global wiki accepts,
// who may put a record into the baseline (stage:0) and how much baseline there may be.
//
// Stage 0 is the operator's. Only a sync put from a device TOKEN holding the delete scope (the
// operator's own machine, `shapa stage set`) may add or remove it or edit the text of a record
// that carries it. Everyone else's `stage:0` is stored as `stage-proposed:0`, which no session
// text ever serves, and an edit of a stored stage:0 record is refused.

import type { Device } from "./devices.js";
import { ACTIONS, ACTION_PREFIX, AGENT_PREFIX, FOLDER_PREFIX, Invalid, LIMITS, MAX_SCOPE_TAGS, ROLES, ROLE_PREFIX, SERIAL_PREFIX, SERVICE_PREFIX, TYPE_PREFIX, WORKFLOW_PREFIX, WORKFLOW_TAG, cleanProject, normTags, type Kind, type Normalized } from "./records.js";
import type { Repo, Stored } from "./repo.js";
import { splitSkill } from "./skills.js";
import {
  BASELINE_TAG, PROPOSED_PREFIX, PROPOSED_TAG, STAGE_MAX, STAGE_PREFIX, canonTag, hasBaseline, isLookalike, ownerOf, projectKeyOf,
} from "./tags.js";

/** The stage-0 set of the global wiki (a rule or memory: its one-line summary, the only text a session start prints; a skill: its description) is capped here, in characters. */
export const BASELINE_BUDGET = 6000;

export const BASELINE_EDIT_REFUSAL = "a stage:0 (baseline) record changes only from a device token with the delete scope, by sync (the operator's machine: `shapa stage`)";

/** A tag as written, whitespace folded, before any length cut. */
const folded = (t: unknown): string => String(t ?? "").split(/\s+/).filter(Boolean).join(" ");
const canon = canonTag;

const STAGE_TAG_RE = /^stage:[0-9]$/;
/** The local engine's `db._SERIAL_TAG_RE`, exactly (tests/test_parity.py holds the two equal). */
export const SERIAL_TAG_RE = /^serial:S[1-9][0-9]{0,8}$/;
const stagedKind = (kind: Kind, tags: readonly string[]) => kind === "R" || kind === "M" || (kind === "D" && (tags.includes("skill") || tags.includes(WORKFLOW_TAG)));
/** The local engine's `db._FOLDER_RE`, `db._SERVICE_RE` and `db._WORKFLOW_NAME_RE`, exactly (tests/test_parity.py holds them equal). */
export const SERVICE_RE = /^[a-z0-9][a-z0-9._-]{0,63}$/;
export const FOLDER_RE = /^[A-Za-z0-9._-]+(?:\/[A-Za-z0-9._-]+)*$/;
export const WORKFLOW_NAME_RE = /^[a-z0-9][a-z0-9-]{0,63}$/;
/** The longest `folder:PATH` tag, prefix included. */
export const FOLDER_TAG_MAX = 80;

export interface TagCtx {
  kind: Kind;
  /** The tags as sent (no length cut); the record's own list decides the kind-specific rules. */
  tags: unknown[];
  /** `global` or `repo`: the global wiki's tasks name one owner. */
  wikiKind: "global" | "repo";
}

/** Why a tag list is no good for a record, or null. Applied wherever tags are accepted: REST create and
 *  PATCH, MCP save and update (they call the same), and a sync put. */
export function tagProblem(c: TagCtx): string | null {
  const tags = c.tags.map(folded).filter(Boolean);
  // A lookalike of any system tag (a name, or a prefix family) is refused, never stored: it would read as the
  // system tag to a person and as another tag to the engine.
  const alike = tags.find(isLookalike);
  if (alike !== undefined) return `invalid tag ${JSON.stringify(alike.slice(0, 40))}: it imitates a system tag (write it exactly, or choose another word)`;
  const scoped = scopeProblem(tags, c);
  if (scoped) return scoped;
  // Stage tags: exact, one marker per record, only on rules, memories, skill versions and workflows.
  const family = tags.filter((t) => canon(t).startsWith(STAGE_PREFIX) || canon(t).startsWith(PROPOSED_PREFIX));
  if (family.length) {
    for (const t of family) {
      if (!STAGE_TAG_RE.test(t) && t !== PROPOSED_TAG) return `invalid stage tag ${JSON.stringify(t.slice(0, 40))}: stage:0 to stage:${STAGE_MAX}, or stage-proposed:0`;
    }
    // A note takes `stage:0` as an access marker (the one stage tag it may carry): the notes a baseline device may read.
    if (c.kind === "N") {
      if (family.some((t) => t !== BASELINE_TAG)) return "a note takes only the access marker stage:0 (no other stage tag, no stage-proposed:0)";
      return projectAndOwnerProblem(tags, c);
    }
    if (tags.filter((t) => STAGE_TAG_RE.test(t)).length > 1) return "a record carries at most one stage tag";
    if (tags.some((t) => STAGE_TAG_RE.test(t)) && tags.includes(PROPOSED_TAG)) return "a record carries one stage marker: stage:N or stage-proposed:0, not both";
    if (!stagedKind(c.kind, tags)) return "stage tags apply to rules, memories, skill versions and workflows only";
    // The baseline is the global wiki's: stage 0 (and its proposal) has no meaning in a repo wiki.
    if (c.wikiKind !== "global" && (tags.includes(BASELINE_TAG) || tags.includes(PROPOSED_TAG))) return "stage:0 and stage-proposed:0 exist only in the global wiki (a repo wiki uses stage:1 to stage:9)";
  }
  return projectAndOwnerProblem(tags, c);
}

/** The scope and workflow-name rules of a tag list (the local engine's `db.check_scope_tags`): `action:NAME` with NAME in ACTIONS,
 *  `service:NAME` a slug, `folder:PATH` a repo-relative path, up to MAX_SCOPE_TAGS of each family, only on a record that takes a
 *  stage; `workflow:NAME` a slug, one per record, on a workflow document or on a rule, memory or issue that names it; `role:` (one of ROLES)
 *  and `agent:NAME` (a slug) on a workflow document only. */
function scopeProblem(tags: string[], c: TagCtx): string | null {
  const acts = [...new Set(tags.filter((t) => t.startsWith(ACTION_PREFIX)))];
  const svcs = [...new Set(tags.filter((t) => t.startsWith(SERVICE_PREFIX)))];
  const folders = [...new Set(tags.filter((t) => t.startsWith(FOLDER_PREFIX)))];
  const types = [...new Set(tags.filter((t) => t.startsWith(TYPE_PREFIX)))];
  const named = [...new Set(tags.filter((t) => t.startsWith(WORKFLOW_PREFIX)))];
  const roles = [...new Set(tags.filter((t) => t.startsWith(ROLE_PREFIX)))];
  const agentTags = [...new Set(tags.filter((t) => t.startsWith(AGENT_PREFIX)))];
  for (const t of acts) {
    if (!ACTIONS.includes(t.slice(ACTION_PREFIX.length))) return `invalid action tag ${JSON.stringify(t.slice(0, 40))}: action:${ACTIONS.join("|")}`;
  }
  for (const t of svcs) {
    if (t.length > FOLDER_TAG_MAX || !SERVICE_RE.test(t.slice(SERVICE_PREFIX.length))) return `invalid service tag ${JSON.stringify(t.slice(0, 40))}: service:NAME, a slug of a-z, 0-9, . _ and -, up to 64`;
  }
  for (const t of folders) {
    const path = t.slice(FOLDER_PREFIX.length);
    if (t.length > FOLDER_TAG_MAX || !FOLDER_RE.test(path) || path.split("/").some((p) => p === "." || p === "..")) {
      return `invalid folder tag ${JSON.stringify(t.slice(0, 40))}: a repo-relative path of letters, digits . _ - and / (no .. or . part, no leading or trailing slash), at most ${FOLDER_TAG_MAX} characters`;
    }
  }
  for (const t of types) {
    if (t.length > FOLDER_TAG_MAX || !SERVICE_RE.test(t.slice(TYPE_PREFIX.length))) return `invalid type tag ${JSON.stringify(t.slice(0, 40))}: type:NAME, a slug of a-z, 0-9, . _ and -, up to 64`;
  }
  for (const [fam, group] of [["action", acts], ["service", svcs], ["folder", folders], ["type", types]] as const) {
    if (group.length > MAX_SCOPE_TAGS) return `a record carries at most ${MAX_SCOPE_TAGS} ${fam} tags`;
  }
  if ((svcs.length || folders.length || types.length) && !stagedKind(c.kind, tags)) return "an action, service, folder or type scope applies to rules, memories, skill versions and workflows only";
  if (acts.length && !stagedKind(c.kind, tags) && c.kind !== "J" && c.kind !== "T") return "an action, service or folder scope applies to rules, memories, skill versions and workflows only (and an action to a job or task)";
  const isWorkflowDoc = c.kind === "D" && tags.includes(WORKFLOW_TAG);
  if (named.length && !(c.kind === "R" || c.kind === "M" || c.kind === "I" || isWorkflowDoc)) return "a workflow:NAME tag goes on a workflow document, or on a rule, memory or issue that names it";
  if ((roles.length || agentTags.length) && !isWorkflowDoc) return "a role:NAME or agent:NAME tag goes on a workflow document only";
  for (const t of roles) {
    if (!ROLES.includes(t.slice(ROLE_PREFIX.length))) return `invalid role tag ${JSON.stringify(t.slice(0, 40))}: role:${ROLES.join("|")}`;
  }
  for (const t of agentTags) {
    if (t.length > FOLDER_TAG_MAX || !SERVICE_RE.test(t.slice(AGENT_PREFIX.length))) return `invalid agent tag ${JSON.stringify(t.slice(0, 40))}: agent:NAME, a slug of a-z, 0-9, . _ and -, up to 64`;
  }
  if (agentTags.length > MAX_SCOPE_TAGS) return `a record carries at most ${MAX_SCOPE_TAGS} agent tags`;
  for (const t of named) {
    if (!WORKFLOW_NAME_RE.test(t.slice(WORKFLOW_PREFIX.length))) return `invalid workflow tag ${JSON.stringify(t.slice(0, 40))}: workflow:NAME, a slug of a-z, 0-9 and -, up to 64`;
  }
  if (named.length > 1) return "a workflow has one name";
  return null;
}

/** The project and task-owner rules of a tag list (everything in `tagProblem` after the stage tags). */
function projectAndOwnerProblem(tags: string[], c: TagCtx): string | null {
  const projects = tags.filter((t) => t.startsWith("project:"));
  if (new Set(projects).size > 1) return "a record carries at most one project tag";
  for (const t of projects) {
    try {
      const key = t.slice("project:".length);
      if (t.length > LIMITS.tag) return `invalid project tag ${JSON.stringify(t.slice(0, 90))}: at most ${LIMITS.tag} characters`;
      if (!key || cleanProject(key) !== key) return `invalid project tag ${JSON.stringify(t.slice(0, 90))}: lowercase letters, digits and . _ / - only, one key as written`;
    } catch (e) {
      if (e instanceof Invalid) return `invalid project tag ${JSON.stringify(t.slice(0, 90))}: lowercase letters, digits and . _ / - only, one key as written`;
      throw e;
    }
  }
  const human = tags.includes("human_task");
  const agent = tags.includes("agent_task");
  const serials = tags.filter((t) => t.startsWith(SERIAL_PREFIX));
  if (serials.some((t) => !SERIAL_TAG_RE.test(t))) return "invalid serial tag: serial:S followed by a number";
  if (new Set(serials).size > 1) return "a record carries one serial";
  if (serials.length && (c.kind !== "T" || c.wikiKind !== "global" || !agent)) return "a serial goes on an agent_task of the global wiki";
  if ((human || agent) && c.kind !== "T") return "the tags human_task and agent_task apply to tasks only";
  if (human && agent) return "a task is a human_task or an agent_task, not both";
  if (c.kind === "T" && c.wikiKind === "global" && !human && !agent) return "a task in the global wiki is a human_task or an agent_task";
  return null;
}

/** What the global wiki accepts: tasks only, standalone. Features and jobs are bound to a branch and a commit. */
export function kindProblem(wikiKind: "global" | "repo", kind: Kind, parent: unknown): string | null {
  if (wikiKind !== "global") return null;
  if (kind === "F" || kind === "J") return "the global wiki has no features or jobs (they are bound to a branch and a commit): it holds standalone tasks";
  if (kind === "T" && parent !== null && parent !== undefined && parent !== "") return "a task in the global wiki stands alone: it has no parent";
  return null;
}

// --- the stage gate --------------------------------------------------------------------------------

/** Whether a writer may put a record into the baseline: a sync put from a device token with the delete scope. */
export const mayBaseline = (d: Device, viaSync: boolean): boolean => viaSync && d.source === "token" && d.reach === "full" && d.scopes.includes("delete");

export interface GateIn {
  /** The tags of the stored live record this write changes, null for a new record. */
  stored: readonly string[] | null;
  next: readonly string[];
  privileged: boolean;
  /** The record's kind: a note's `stage:0` is an access marker, not the baseline, and is never gated here. */
  kind?: Kind;
  /** An agent device (baseline reach) writes a rule: its `stage:0` is stored as written (the personal-data gate and the
   *  baseline budget still apply to it, and `budgetProblem` is the caller's). Never true for a sync put. */
  agent?: boolean;
  /** A full agent device edits a stored stage-0 RULE (`reach.mayEditBaseline`): it keeps the tag `stage:0` and no other change of
   *  stage is made. Never true for a sync put. */
  baselineEdit?: boolean;
}
export type GateOut = { tags: string[]; notice?: string } | { error: string };

/** The stage-0 rule: refuse any change of a stored stage:0 record, and keep a new or retagged `stage:0` out of the baseline
 *  (except a rule written by an agent device, which is the operator's own agent: T123). */
export function gateStage(g: GateIn): GateOut {
  if (g.kind === "N") return { tags: [...g.next] };
  if (g.privileged) return { tags: [...g.next] };
  if (g.stored && hasBaseline(g.stored)) {
    if (g.baselineEdit && g.kind === "R") return hasBaseline(g.next) ? { tags: [...g.next] } : { error: "an agent device keeps a stage-0 rule at stage 0 (the operator takes a rule out of the baseline with `shapa stage`)" };
    return { error: BASELINE_EDIT_REFUSAL };
  }
  if (!hasBaseline(g.next)) return { tags: [...g.next] };
  if (g.agent && g.kind === "R") return { tags: [...g.next] };
  const tags = normTags([...g.next.filter((t) => t !== BASELINE_TAG), PROPOSED_TAG]);
  return { tags, notice: "stage:0 is the operator's: stored as stage-proposed:0 for review (the operator sets stage 0 with `shapa stage set`)" };
}

// --- the baseline budget -----------------------------------------------------------------------------

const chars = (s: unknown): number => Array.from(String(s ?? "")).length;

/** What a stage-0 record counts against the budget: a rule or memory its one-line summary (the session start never prints a body), an ACTIVE skill version its
 *  description (a pending or previous version is never printed, so it costs nothing). */
export function baselineCost(kind: Kind, tags: readonly string[], data: Record<string, unknown>): number {
  if (kind === "D" && tags.includes("skill")) return tags.includes("status:active") ? chars(splitSkill(String(data["body"] ?? "")).fields["description"]) : 0;
  if (kind === "D" && tags.includes(WORKFLOW_TAG)) return tags.includes("status:active") ? chars(data["title"]) : 0; // a workflow counts its title
  return chars(data["summary"]);
}

/** The refusal when putting `n` at stage 0 would take the global wiki's baseline past the budget, else null. `replaced` are the ids
 *  of the stage-0 rules the write retires (a supersede): they leave the baseline with it, so they do not count against it. */
export function budgetProblem(repo: Repo, wiki: string, n: Normalized, replaced: readonly string[] = []): string | null {
  if (wiki !== "global" || !hasBaseline(n.tags) || !stagedKind(n.kind, n.tags)) return null;
  let held = 0;
  for (const s of baselineSet(repo.raw, wiki)) {
    if (s.uid === n.uid || s.id === n.id || replaced.includes(s.id)) continue;
    held += baselineCost(s.kind, s.tags, s.data);
  }
  const need = baselineCost(n.kind, n.tags, n.data);
  return held + need > BASELINE_BUDGET
    ? `the baseline holds ${held} of ${BASELINE_BUDGET} characters; this record needs ${need} more (shorten it, or take a record out of stage 0 first)`
    : null;
}

/** The live stage-0 records of a wiki (at most 2000: the budget keeps the set small). */
export function baselineSet(repo: Repo, wiki: string): Stored[] {
  const ids = repo.sql
    .exec(`SELECT id FROM record_tags WHERE wiki = ? AND tag = ? AND kind != 'N' LIMIT 2000`, wiki, BASELINE_TAG) // a note's stage:0 is access, not baseline
    .toArray().map((r) => r["id"] as string);
  return ids.map((id) => repo.get(wiki, id)).filter((s): s is Stored => s !== null && !s.deleted);
}

export { ownerOf, projectKeyOf };
