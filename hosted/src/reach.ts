// What a `baseline` device (an explicit per-device setting: the consent page's box, or a token minted so) may write. What it may
// READ is not decided here: it is the Repo's view (repo.ts `view`, tags.ts `baseVisible`), the one
// place every read goes through. Here are the write limits (hosted-reach.md, "Reach"):
//
//   writes   rules (stage 0 included, inside the baseline budget), ideas and decisions, notes, documents,
//            tasks, project files and items, task claim, release and close, edits of the notes, documents,
//            tasks, ideas, decisions and issue rows it can read, a new ACTIVE version of a skill it can read
//            (never a mirrored one), the removal of a note's stage:0 marker, and deletes that name a survivor;
//   never    a memory (other than an idea or a decision), a new issue, sync, the focus, a feature or job,
//            the two notes printed into every session text, a hidden record, an edit of a stored stage-0
//            record, the delete of the focus, a skill version, a repo node or a stage-0 record.

import type { Device } from "./devices.js";
import { ApiError } from "./errors.js";
import { ACTION_PREFIX, FOLDER_PREFIX, LIMITS, NODE_TAG, PROJECT_PREFIX, SERIAL_PREFIX, SERVICE_PREFIX, TYPE_PREFIX, WORKFLOW_PREFIX, WORKFLOW_TAG, isNodeAlias, normTags, type Kind } from "./records.js";
import type { Stored } from "./repo.js";
import { BASELINE_TAG, DECISION_TAG, IDEA_TAG, LEARNING_PREFIXES, LEARNING_TAGS, bucketOf, hasBaseline, isResearchNote, isSystemTag } from "./tags.js";

/** An agent device deletes at most this many records an hour, and names no survivor it wrote itself in the last
 *  `SURVIVOR_MIN_AGE_MS` (ledger.ts `agentDeleteLimits`). */
export const AGENT_DELETES_PER_HOUR = 50;
export const SURVIVOR_MIN_AGE_MS = 10 * 60 * 1000;

export const BASELINE_REFUSAL ="this device writes rules, notes, tasks, ideas, decisions and files";

export const isBaseline = (d: Device): boolean => d.reach === "baseline";

/** An agent device: an app or chat client acting through OAuth (full reach once the owner key and a one-time code passed), or
 *  any device the owner limited to `baseline`. It is not the operator's own CLI. Reach decides what it reads and which kinds
 *  of record it may create; being an agent decides the integrity guards that hold whatever the reach: the engine's tags and
 *  records (the learning loop, a correction's and a serial task's words, the focus, a skill version, a repo node), no sync
 *  (a sync put carries tags the guards would never see), the rule-at-stage-0 label, and deletes that name a survivor under an
 *  hourly cap. A device token the operator minted with a delete scope is the CLI and is none of these. */
export const isAgent = (d: Device): boolean => d.reach === "baseline" || d.source === "oauth";

/** A FULL agent device (an OAuth grant that passed the owner key and a one-time code, reach full) may supersede and edit a stage-0 RULE
 *  of the global baseline (operator, 2026-12-11, global T160/T145: the bots' base instruction is merged into stage 0 from the
 *  hosted store). A baseline-reach device never does, and nothing but a delete-scope device token's sync changes any other
 *  stage-0 record. The limits that go with it are in ledger.ts: the new rule is itself stage 0, inside the budget, and a count per
 *  write and per hour. */
export const mayEditBaseline = (d: Device): boolean => isAgent(d) && !isBaseline(d);

export function denyBaseline(d: Device, what = BASELINE_REFUSAL): void {
  if (isBaseline(d)) throw new ApiError("forbidden", what);
}

/** The notes printed into every session text: a baseline device never creates, edits or deletes them. */
export const PRINTED_NOTES = ["session-instructions", "response-style"] as const;

/** Whether a name is one of them: by id, alias or path, any case, with or without `.md`, in any folder. */
export function printedName(name: unknown): boolean {
  const last = String(name ?? "").split("/").pop() ?? "";
  const base = last.trim().toLowerCase().replace(/\.md$/, "");
  return (PRINTED_NOTES as readonly string[]).includes(base);
}

/** Whether a device may write the operator's printed notes: a device TOKEN with the delete scope and full reach (the
 *  operator's own machine). Any other writer, a read/write token included, never does. */
export const mayWritePrinted = (d: Device): boolean => d.source === "token" && d.reach === "full" && d.scopes.includes("delete");

/** A baseline device may create only these (REST type names). */
const CREATE_OK = new Set(["idea", "decision", "rule", "note", "document", "task", "human_task", "agent_task"]);

export function baselineMayCreate(d: Device, type: string): void {
  if (isBaseline(d) && !CREATE_OK.has(type)) throw new ApiError("forbidden", BASELINE_REFUSAL);
}

/** Whether a baseline device may write a record of this kind with these tags (the tags after the write): not a
 *  feature or job, not a memory other than an idea or a decision, not a skill version (an edit of one is
 *  `agentEditSkill`'s, never a plain write), nothing that names a skill (a `skill:` tag would file a lesson into a
 *  skill it may not even read), never the focus. A rule may carry `stage:0` (stored as written, inside the
 *  baseline budget) and a note the access marker `stage:0`; no other stage tag. An issue row is edited, never
 *  created (`baselineMayCreate`). */
export function baselineWrites(kind: Kind, tags: readonly string[]): boolean {
  if (kind === "F" || kind === "J") return false;
  const b = bucketOf(kind, tags);
  if (b === "M" || b === "S") return false; // an idea or a decision is bucket E or C
  const staged = (t: string) => t.startsWith("stage:") || t.startsWith("stage-proposed:");
  if (tags.some((t) => (staged(t) && !((kind === "N" || kind === "R") && t === BASELINE_TAG)) || t === "skill" || t.startsWith("skill:") || t === WORKFLOW_TAG || t.startsWith(WORKFLOW_PREFIX))) return false;
  if (kind === "D" && (tags.includes("focus") || tags.includes(NODE_TAG))) return false;
  return true;
}

/** Whether a baseline device may EDIT a stored record: what it may write, minus a stage-0 record that is not a note
 *  (the operator's baseline changes only from the operator's own device). */
export const baselineEdits = (kind: Kind, tags: readonly string[]): boolean => baselineWrites(kind, tags) && !(kind !== "N" && hasBaseline(tags));

/** Refuse the write of a record by a baseline device when it is not one it may write (`baselineWrites`). A hidden
 *  record never gets here: the view answers 404 first. */
export function baselineMayWrite(d: Device, kind: Kind, tags: readonly string[]): void {
  if (isBaseline(d) && !baselineWrites(kind, tags)) {
    throw new ApiError("forbidden", kind === "D" && tags.includes("focus") ? "this device does not set the focus" : BASELINE_REFUSAL);
  }
  if (isAgent(d) && !agentWrites(kind, tags)) throw new ApiError("forbidden", ENGINE_RECORD_REFUSAL);
}

export const ENGINE_RECORD_REFUSAL = "this device does not write the engine's own records (the focus, a skill, a repo node): use the focus and skill tools, or the operator's CLI";

/** What an agent device never writes whatever its reach: a record that names a skill (its tag would file a lesson into a skill version), the
 *  focus document, a repo node. The dedicated focus tools, and the skill edit that passes the verifier, are the ways in. */
export function agentWrites(kind: Kind, tags: readonly string[]): boolean {
  if (tags.some((t) => t === "skill" || t.startsWith("skill:") || t === WORKFLOW_TAG || t.startsWith(WORKFLOW_PREFIX))) return false;
  return !(kind === "D" && (tags.includes("focus") || tags.includes(NODE_TAG)));
}

/** The order of the operator's lists (`rank:N`) is the operator's: a baseline device neither sets nor drops a rank tag. */
export const ranksChanged = (before: readonly string[], after: readonly string[]): boolean => {
  const ranks = (ts: readonly string[]) => ts.filter((t) => t.startsWith("rank:")).sort().join(",");
  return ranks(before) !== ranks(after);
};

export function baselineKeepsRank(d: Device, before: readonly string[], after: readonly string[]): void {
  if (isBaseline(d) && ranksChanged(before, after)) throw new ApiError("forbidden", "this device does not rank the operator's tasks");
}

/** The engine tags a baseline device may put on what it writes: the ones its own type names need (idea, decision, the
 *  task owner) and one `project:KEY`. Every other system tag and family (the learning loop's, `serves:`, `v:`,
 *  `status:` ...) is the engine's: an agent that could set them would steer the operator's learning and ranking. */
const BASELINE_ENGINE_TAGS: ReadonlySet<string> = new Set([IDEA_TAG, DECISION_TAG, "human_task", "agent_task"]);

/** Refuse a baseline device any engine tag it adds. A tag the record already held stays (an edit around the
 *  operator's `serves:` tag on a task is not an add); `held` is the record's tags before the write, [] for a create. */
export function baselineKeepsEngineTags(d: Device, held: readonly string[], next: readonly string[], kind?: Kind): void {
  if (!isAgent(d)) return;
  const bad = next.find((t) => !held.includes(t) && isSystemTag(t) && !BASELINE_ENGINE_TAGS.has(t) && !t.startsWith(PROJECT_PREFIX) && !t.startsWith(ACTION_PREFIX) && !t.startsWith(SERVICE_PREFIX) && !t.startsWith(FOLDER_PREFIX) && !t.startsWith(TYPE_PREFIX) && !((kind === "N" || kind === "R") && t === BASELINE_TAG));
  if (bad !== undefined) throw new ApiError("forbidden", `this device does not set engine tags (${JSON.stringify(bad.slice(0, 40))}): only idea, decision, the task owner, one project, and action, service and folder scopes`);
  // An issue row is the learning loop's record: its counters and states (`soft`, `learned`, `repeat-of:` ...) are the
  // engine's, so an edit may not drop one either (a dropped `soft` would count a throwaway remark as a correction).
  if (kind === "I") {
    const gone = held.find((t) => !next.includes(t) && isSystemTag(t) && !t.startsWith(PROJECT_PREFIX));
    if (gone !== undefined) throw new ApiError("forbidden", `this device does not drop engine tags from an issue (${JSON.stringify(gone.slice(0, 40))})`);
  }
}

/** Whether a tag is the learning loop's own (`db.LEARNING_TAGS` and prefixes, here `LEARNING_TAGS` and `LEARNING_PREFIXES`). */
const isLearningTag = (t: string): boolean => LEARNING_TAGS.includes(t) || LEARNING_PREFIXES.some((p) => t.startsWith(p));

/** The words of two records an agent device never rewrites, because something downstream reads them as the operator's:
 *  an issue row of the learning loop (`learn` turns an `Operator:` line of its body into a principle), and a record that holds
 *  a serial (the serial bundle prints its title and body into the builder's session). Its tags are a separate matter
 *  (`baselineKeepsEngineTags`, `guardSerial`). `p` is the edit as sent. */
export function baselineKeepsEngineText(d: Device, kind: Kind, held: readonly string[], p: { summary?: unknown; title?: unknown; body?: unknown }): void {
  if (!isAgent(d) || (p.summary === undefined && p.title === undefined && p.body === undefined)) return;
  if (kind === "I" && held.some(isLearningTag)) {
    throw new ApiError("forbidden", "this device does not rewrite a correction or other learning-loop issue: its words become principles (the operator edits it)");
  }
  if (held.some((t) => t.startsWith(SERIAL_PREFIX))) {
    throw new ApiError("forbidden", "this device does not rewrite a serial task: its title and body are printed into a builder's session (the operator edits it)");
  }
}

/** The access marker of a note: a baseline device reads only notes that carry `stage:0`. It is put on every note a baseline
 *  device creates (so it can read its own back); it may take the marker off a note it reads, which hides that note from
 *  baseline devices (research notes never load at stage 0). A note under `research/` never
 *  gets it (a baseline device does not read research): `path` is the new note's id. */
export function withAccessMarker(d: Device, kind: Kind, tags: string[], path?: string): string[] {
  if (!isBaseline(d) || kind !== "N" || tags.includes(BASELINE_TAG) || isResearchNote(kind, String(path ?? ""))) return tags;
  return normTags([...tags.slice(0, LIMITS.tags - 1), BASELINE_TAG]);
}

/** A record that is, or is named as, a printed note is written only by a device token with the delete scope. */
export function guardPrinted(d: Device, wiki: string, names: unknown[]): void {
  if (wiki !== "global" || mayWritePrinted(d)) return;
  if (names.some(printedName)) throw new ApiError("forbidden", "the notes printed into every session text change only from a device token with the delete scope");
}

/** The alias prefix `node:` belongs to the engine's node documents, which arrive only by the operator's sync: no
 *  create or edit through REST or MCP names one, whoever the device is. */
export function guardNodeAlias(names: unknown[]): void {
  if (names.some(isNodeAlias)) throw new ApiError("invalid", "the alias prefix node: is reserved for the engine's repo nodes");
}

/** A repo node (the tag, or the alias prefix) is written by the operator's own device alone: a device token with the delete scope. */
export function guardNodeSync(d: Device, tags: readonly string[], alias: unknown, storedTags: readonly string[] = []): void {
  if (mayWritePrinted(d)) return;
  if (tags.includes(NODE_TAG) || storedTags.includes(NODE_TAG) || isNodeAlias(alias)) {
    throw new ApiError("forbidden", "repo nodes are written only by the operator's own device (a device token with the delete scope)");
  }
}

/** A serial is the operator's: the CLI allocates it and it arrives by the operator's own sync (a device token with the
 *  delete scope). No other device, and no REST or MCP create or edit, adds one. A serial the record already holds stays
 *  through any edit. `held` is the record's tags before the write, [] for a create. */
export function guardSerial(d: Device, held: readonly string[], next: readonly string[], viaSync: boolean): void {
  const added = next.find((t) => t.startsWith(SERIAL_PREFIX) && !held.includes(t));
  // An agent device does not drop one either: a task with no serial is a task whose title and body it may rewrite.
  const dropped = isAgent(d) ? held.find((t) => t.startsWith(SERIAL_PREFIX) && !next.includes(t)) : undefined;
  if ((added === undefined && dropped === undefined) || (viaSync && mayWritePrinted(d))) return;
  throw new ApiError("forbidden", "a serial is allocated by the operator's CLI (`shapa serial set T<n>`) and arrives by the operator's sync, never by the API or MCP");
}

export const storedNames =(s: Stored): string[] => [s.id, s.alias, String(s.data["alias"] ?? "")];
