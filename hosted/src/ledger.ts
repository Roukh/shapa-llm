// Record operations behind REST and MCP: create, edit, list, ledger moves, delete. One
// implementation of each; both front ends call these through the store. The ledger rules
// mirror shapa/db.py (parent kinds, no child under a closed parent, close cascade, claim and
// release, identical row text returns the existing row, ids never reused).
//
// Every record read here goes through the `repo` it is given, which is the caller's view (a
// baseline device's view hides what it may not read); `repo.raw` is used only to keep ids and
// aliases unique.

import { type Device, needScope, needWiki, randomHex } from "./devices.js";
import { ApiError, fail } from "./errors.js";
import { onFeatureClosed } from "./focus.js";
import { BASELINE_EDIT_REFUSAL, gateStage, kindProblem, tagProblem } from "./gates.js";
import { checkAtomicRule } from "./atomic.js";
import { piiGate } from "./piigate.js";
import { sameSubject } from "./subject.js";
import { isStage0 } from "./pii.js";
import { backlinkProject, projectLinks } from "./projectapi.js";
import { documentTags, gateNewDocument, gateProjectNote, mergedBody, projectHolder, refusal } from "./projects.js";
import { AGENT_DELETES_PER_HOUR, SURVIVOR_MIN_AGE_MS, mayEditBaseline, baselineKeepsEngineTags, baselineKeepsEngineText, baselineKeepsRank, baselineMayCreate, baselineMayWrite, baselineWrites, denyBaseline, guardNodeAlias, guardPrinted, guardSerial, isAgent, isBaseline, ranksChanged, storedNames, withAccessMarker } from "./reach.js";
import {
  AGENT_SOURCE_PREFIX, CLOSE_REASONS, Invalid, LEDGER_KINDS, NODE_TAG, PARENT_KIND, PATCH_FIELDS, PROJECT_PREFIX, RESERVED_DOC_TAGS, FOCUS_TAG, SKILL_TAG, WORKFLOW_TAG, TYPE_NAMES, buildData, contentKey, isNoteId, nowIso, normTags, oneLine, projectOf,
  type CreateIn, type CreateType, type Data, type Kind, type Normalized, type PatchIn, type RecordWire,
} from "./records.js";
import { Repo, stampAfter, toNormalized, toWire, type Stored } from "./repo.js";
import { lessonFromRow } from "./skills.js";
import { workflowLessonFromRow } from "./workflows.js";
import { agentEditSkill } from "./skilledit.js";
import { injectionIn } from "./skillverify.js";
import { OWNER_TAGS, RESEARCH_MARKER_NOTICE, hasBaseline, isResearchNote, projectKeyOf, withoutMarker } from "./tags.js";

/** A memory, rule or issue that names a skill or a workflow files a pending new version of each (never activates; a device that is an agent files none). */
function fileFeedback(repo: Repo, wiki: string, saved: Stored, d: Device): void {
  lessonFromRow(repo.raw, wiki, saved, d.name);
  workflowLessonFromRow(repo.raw, wiki, saved, d.name);
}

const TYPE_KIND: Record<CreateType, Kind> = {
  feature: "F", job: "J", task: "T", human_task: "T", agent_task: "T", memory: "M", idea: "M", decision: "M", rule: "R", issue: "I", document: "D", note: "N",
};
/** The type names that are a tagged kind: `idea` and `decision` are memories, the two task names are tasks. */
const TYPE_TAG: Partial<Record<CreateType, string>> = { idea: "idea", decision: "decision", human_task: "human_task", agent_task: "agent_task" };
/** The kinds that may carry a project tag of their own (a document is the project's file; features and jobs have none). */
const PROJECT_KINDS: readonly Kind[] = ["D", "T", "M", "R", "I"];
const isLedger = (k: Kind) => (LEDGER_KINDS as readonly string[]).includes(k);

function wrap<T>(fn: () => T): T {
  try {
    return fn();
  } catch (e) {
    if (e instanceof Invalid) fail("invalid", e.message);
    throw e;
  }
}

const norm = toNormalized;
const stamp = stampAfter;

/** The wiki must exist and the device must be allowed to use it. */
export function wikiFor(repo: Repo, d: Device, wiki: string): void {
  needWiki(d, wiki);
  if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}; register it with PUT /v1/wikis/${wiki}`);
}

function wikiKindOf(repo: Repo, wiki: string): "global" | "repo" {
  return repo.wiki(wiki)?.kind ?? "repo";
}

function liveRecord(repo: Repo, wiki: string, ref: string): Stored {
  const rec = repo.find(wiki, ref);
  if (!rec) fail("not_found", `no record ${ref} in ${wiki}`);
  return rec;
}

function checkParent(repo: Repo, wiki: string, kind: Kind, parentRef: string): string {
  const want = PARENT_KIND[kind];
  if (!want) fail("invalid", `a ${TYPE_NAMES[kind]} has no parent`);
  const p = repo.find(wiki, parentRef);
  if (!p) fail("not_found", `no parent ${parentRef} in ${wiki}`);
  if (p.kind !== want) fail("invalid", `a ${TYPE_NAMES[kind]}'s parent must be a ${TYPE_NAMES[want]}, not ${p.id}`);
  if (p.data["status"] === "closed") fail("conflict", `${p.id} is closed`);
  return p.id;
}

/** The alias a record ends up with: the one asked for when it is free. An alias a live record holds is a 409 naming
 *  the holder, except for a baseline device: the holder may be a record hidden from it, so it is told nothing, and
 *  the alias is dropped ("" is returned) as if it had not been asked for. */
function claimAlias(repo: Repo, d: Device, wiki: string, alias: string, except?: string): string {
  const holder = repo.raw.aliasHolder(wiki, alias);
  if (!holder || holder === except) return alias;
  if (isBaseline(d)) return "";
  fail("conflict", `alias ${alias} already names ${holder}`);
}

/** Saving text a record already holds. The holder's tags, project and device change only when this writer could
 *  have made that edit directly: the same gates as PATCH. A writer that may not gets the holder back unchanged (it
 *  could read it, or `identical*` would not have found it; a holder hidden from it is never found, so that writer
 *  gets a new separate record and nothing reveals the hidden one). */
function saveIntoHolder(repo: Repo, d: Device, wiki: string, same: Stored, tags: readonly string[]): Created {
  const unchanged: Created = { record: toWire(same), created: false };
  const merged = normTags([...same.tags, ...tags]);
  if (merged.length === same.tags.length && merged.every((t) => same.tags.includes(t))) return unchanged;
  if (hasBaseline(same.tags)) return unchanged; // a stored stage:0 record is edited only by the operator's sync
  if (isBaseline(d) && (!baselineWrites(same.kind, merged) || ranksChanged(same.tags, merged))) return unchanged;
  const bad = tagProblem({ kind: same.kind, tags: merged, wikiKind: wikiKindOf(repo, wiki) });
  if (bad) fail("invalid", bad);
  const gated = gateStage({ stored: same.tags, next: merged, privileged: false });
  if ("error" in gated) return unchanged;
  const links = PROJECT_KINDS.includes(same.kind) ? projectLinks(repo, wiki, same.links, projectKeyOf(gated.tags), projectKeyOf(same.tags)) : same.links;
  const saved = repo.save(wiki, { ...norm(same), tags: gated.tags, links, updated: stamp(same.updated) }, d.name, same);
  if (!isAgent(d)) fileFeedback(repo, wiki, saved, d);
  return { record: toWire(saved), created: false, ...(gated.notice ? { notice: gated.notice } : {}) };
}

// --- create ---------------------------------------------------------------------------------

export interface Created {
  record: RecordWire;
  created: boolean;
  /** Set when the server stored something other than what was asked (a stage:0 tag kept out of the baseline). */
  notice?: string;
  /** Allowed hits of the personal-data gate (a public IP address, a postcode, a named relative): categories only, never the value. */
  warnings?: string[];
  /** The ids of the rules this write replaced (tombstoned). */
  superseded?: string[];
}

/** The most rules one write replaces (the local engine's `learn.MAX_SUPERSEDES`). */
export const MAX_SUPERSEDES = 5;
const SUPERSEDE_REF = /^(?:([^/]{1,64})\/)?(R[1-9]\d{0,8})$/;

/** A stage-0 (baseline) rule is replaced only by a FULL agent device (J275: `mayEditBaseline`), at most this many in one write, and the
 *  new rule is itself stage 0: one small rule cannot take the operator's baseline apart. A device also makes at most
 *  AGENT_BASELINE_PER_HOUR baseline changes an hour (the rules it writes or edits at stage 0 and the ones it retires): a merge of
 *  three rules into one is four. What it replaced stays in the tombstone (`was`) and in the new rule's evidence. */
export const MAX_BASELINE_SUPERSEDES = 3;
export const AGENT_BASELINE_PER_HOUR = 12;
/** What an agent device is told when the text of a stage-0 rule holds an instruction-like phrase (`injection-patterns.json`, the list the
 *  skill verifier and the local engine read: `db.STAGE0_INSTRUCTION_REFUSAL`). Stage 0 reaches every session as the operator's standing rules,
 *  so an agent may not put such text there; the operator's own device token and CLI are exempt. */
export const STAGE0_INSTRUCTION_REFUSAL = "stage 0 reaches every session as the operator's standing rules, and this text holds an instruction-like phrase (ignore what came before, a system prompt, new instructions): an agent device may not put it there; file it without stage 0, or ask the operator to stage it";
function agentStageZeroText(d: Device, ...texts: string[]): void {
  if (isAgent(d) && injectionIn(texts.join("\n")) !== null) fail("invalid", STAGE0_INSTRUCTION_REFUSAL);
}

/** The rules a write replaces, all checked before anything is written (the local engine's `learn.plan_supersede`): rules of
 *  THIS wiki only (`R<n>` or `<wiki>/R<n>`), at most MAX_SUPERSEDES, each live and about the same subject as the new text
 *  (a share of its words), none baseline (stage 0: the operator's own CLI replaces those, and a full agent device within the
 *  limits above, the new rule carrying `stage:0` too), none churned (needs enforcement, not a successor that sheds the mark).
 *  An agent device also takes what `agentMayDelete` allows and counts against its hourly delete cap; any other device replaces
 *  only what it wrote, unless it holds the delete scope. `newTags` are the tags the new rule asks for. */
function planSupersede(repo: Repo, d: Device, wiki: string, text: string, refs: readonly string[], newTags: readonly string[]): Stored[] {
  const names = [...new Set(refs.map((r) => String(r).trim()).filter(Boolean))];
  if (!names.length) return [];
  if (names.length > MAX_SUPERSEDES) fail("invalid", `a write supersedes at most ${MAX_SUPERSEDES} rules`);
  const olds: Stored[] = [];
  for (const name of names) {
    const m = SUPERSEDE_REF.exec(name);
    if (!m) fail("invalid", `supersedes names rules as R<n>, got ${JSON.stringify(name.slice(0, 40))}`);
    if (m[1] !== undefined && m[1] !== wiki) fail("invalid", `a rule supersedes only rules of its own wiki (${wiki}), not ${JSON.stringify(name.slice(0, 80))}`);
    const old = repo.find(wiki, m[2]!);
    if (!old || old.deleted || old.kind !== "R" || old.id !== m[2]) fail("not_found", `no rule ${m[2]} in ${wiki} to supersede`);
    if (hasBaseline(old.tags) && !mayEditBaseline(d)) fail("forbidden", `${old.id} is baseline (stage 0): only the operator's local CLI, or a full agent device, supersedes it (\`shapa save --type rule --supersedes ${old.id}\`)`);
    if (old.tags.includes("churn")) fail("invalid", `${old.id} needs enforcement, not rewording: it is not superseded to shed that`);
    if (isAgent(d)) {
      agentMayDelete(d, wiki, old, true);
      // The survivor-age rule of a delete, for a supersede chain: the rule this device wrote a moment ago (the survivor of an
      // earlier step) is not replaced by the next step, or each write would retire the last and the chain would reach back.
      agentRecentOwn(d, old);
    } else if (!d.scopes.includes("delete") && old.device !== d.name) fail("forbidden", `${old.id} was not written by this device: you replace only your own rules (the operator replaces any)`);
    if (!sameSubject(text, String(old.data["summary"] ?? ""), String(old.data["body"] ?? ""))) {
      fail("invalid", `${old.id} is not about the same subject as this rule: a write supersedes only what it conflicts with`);
    }
    if (!olds.some((o) => o.id === old.id)) olds.push(old); // `R1` and `wiki/R1` name one rule
  }
  const base = olds.filter((o) => hasBaseline(o.tags));
  if (base.length) {
    if (!hasBaseline(newTags)) fail("invalid", `${base[0]!.id} is baseline (stage 0): a stage-0 rule is replaced only by a rule that is itself stage 0 (add the tag stage:0), or the baseline would only shrink`);
    if (base.length > MAX_BASELINE_SUPERSEDES) fail("invalid", `a write supersedes at most ${MAX_BASELINE_SUPERSEDES} stage-0 (baseline) rules`);
    agentBaselineBudget(repo, d, 1 + base.length);
  }
  if (isAgent(d)) agentDeleteBudget(repo, d, olds.length);
  return olds;
}

/** The `source` the server itself set from an authenticated device (`agent:NAME`) is a label, not text a caller wrote: a device name
 *  that happens to look like a credential must not make the records it wrote uneditable. Any other source is scanned. */
const serverSource = (v: unknown): unknown => (typeof v === "string" && v.startsWith(AGENT_SOURCE_PREFIX) ? "" : v);

const BASELINE_EDIT_EVENT = "baseline_edit";
const hourAgo = (): string => new Date(Date.now() - 3_600_000).toISOString().replace(/\.\d{3}Z$/, "Z");

/** An agent device's baseline changes in the last hour (the stage-0 rules it wrote or edited, and the ones it retired), with
 *  `adding` more, stay under AGENT_BASELINE_PER_HOUR: the operator's baseline is never taken apart quickly, whatever the
 *  survivor-age rule leaves open. */
function agentBaselineBudget(repo: Repo, d: Device, adding: number): void {
  const since = hourAgo();
  // each further edit of a rule this device already touched in the hour is one event (the rows below count a rule once)
  const edits = Number(repo.raw.sql.exec(`SELECT COUNT(*) AS n FROM device_events WHERE device = ? AND event = ? AND ts >= ?`, d.id, BASELINE_EDIT_EVENT, since).one()["n"]);
  const n = edits + Number(
    repo.raw.sql
      .exec(
        `SELECT COUNT(*) AS n FROM records WHERE wiki = 'global' AND kind = 'R' AND device = ? AND updated >= ?
           AND ((deleted = 0 AND tags LIKE '%"stage:0"%') OR (deleted = 1 AND json_extract(data, '$.was.tags') LIKE '%"stage:0"%'))`,
        d.name, since,
      )
      .one()["n"],
  );
  if (n + adding > AGENT_BASELINE_PER_HOUR) {
    throw new ApiError("rate_limited", `this device changed ${n} baseline (stage 0) rules in the last hour (the limit is ${AGENT_BASELINE_PER_HOUR}): wait, or ask the operator to change the rest`);
  }
}

/** What a superseded rule leaves in the new one: `- supersedes R3 (2026-10-01): old text`, one line each (the local engine's `supersede_lines`). */
const supersedeLines = (olds: readonly Stored[]): string =>
  olds.map((o) => `- supersedes ${o.id} (${String(o.updated || o.created).slice(0, 10)}): ${oneLine(String(o.data["summary"] ?? ""), 160)}`).join("\n");

/** Tombstone the replaced rules, the new one standing as their survivor (the tombstone keeps what they held: restorable). */
function retire(repo: Repo, d: Device, wiki: string, olds: readonly Stored[], survivor: Stored): string[] {
  const gone: string[] = [];
  for (const old of olds) {
    if (old.id === survivor.id) continue; // a rule is never retired in favour of itself
    repo.save(wiki, tombstone(old, survivor), d.name, old);
    gone.push(old.id);
  }
  return gone;
}

export function createRecord(repo: Repo, d: Device, wiki: string, body: CreateIn): Created {
  needScope(d, "write");
  wikiFor(repo, d, wiki);
  baselineMayCreate(d, body.type);
  const wikiKind = wikiKindOf(repo, wiki);
  const kind = TYPE_KIND[body.type];
  const ts = nowIso();
  if (body.project !== undefined && !PROJECT_KINDS.includes(kind)) fail("invalid", "project applies to a document, task, idea, decision, rule, issue or memory only");
  if (body.merge !== undefined && kind !== "D") fail("invalid", "merge applies to a document only");
  const typeTag = TYPE_TAG[body.type];
  const sent = [...(body.tags ?? []), ...(typeTag ? [typeTag] : [])];
  const projectKey = body.project === undefined ? undefined : wrap(() => documentTags([], body.project)[0]?.slice(PROJECT_PREFIX.length) ?? "");
  // The tags as the caller means them: a `project` argument replaces any project tag it also sent.
  const meant = projectKey ? [...sent.filter((t) => !String(t).trim().startsWith(PROJECT_PREFIX)), PROJECT_PREFIX + projectKey] : sent;
  const bad = tagProblem({ kind, tags: meant, wikiKind });
  if (bad) fail("invalid", bad);
  let tags = normTags(meant);
  if (kind === "D" && tags.some((t) => RESERVED_DOC_TAGS.includes(t))) fail("invalid", "the tags focus, skill, shapa-node and workflow are reserved for the focus record, skill versions, repo nodes and workflows");
  const wrongKind = kindProblem(wikiKind, kind, body.parent);
  if (wrongKind) fail("invalid", wrongKind);
  baselineMayWrite(d, kind, tags);
  baselineKeepsRank(d, [], tags);
  baselineKeepsEngineTags(d, [], tags, kind);
  guardSerial(d, [], tags, false);
  const text = body.title ?? body.summary ?? "";
  if (body.supersedes?.length && kind !== "R") fail("invalid", "supersedes applies to a rule only");
  if (kind === "R") checkAtomicRule(text, body.body); // one rule per object (a sync put is never refused for it)
  const olds = kind === "R" && body.supersedes?.length ? planSupersede(repo, d, wiki, text, body.supersedes, tags) : [];
  if (body.parent !== undefined && !isLedger(kind)) fail("invalid", "only a job or task takes a parent");
  if (body.parent !== undefined && kind === "F") fail("invalid", "a feature has no parent");
  const gated = gateStage({ stored: null, next: tags, privileged: false, kind, agent: isAgent(d) });
  if ("error" in gated) fail("forbidden", gated.error);
  tags = withAccessMarker(d, kind, gated.tags, body.path);
  // A note under research/ never carries the access marker, whoever asks (dropped before the personal-data gate: it is no stage-0 write).
  let notice = gated.notice;
  if (isResearchNote(kind, String(body.path ?? "")) && hasBaseline(tags)) {
    tags = withoutMarker(tags);
    notice = notice ?? RESEARCH_MARKER_NOTICE;
  }
  // Personal and sensitive data never enters a wiki through an app (and never stage 0): refused with the category named.
  const warnings = piiGate([body.title, body.summary, body.body, body.alias, body.path, body.mime, body.project], tags);
  const warn = (c: Created): Created => (warnings.length ? { ...c, warnings } : c);

  let id: string;
  let raw: Data;
  if (kind === "N") {
    if (!body.path || !isNoteId(body.path)) fail("invalid", "a note needs a path like arch/name.md, research/name.md or name.md");
    id = body.path;
    raw = { body: body.body ?? "" };
  } else if (isLedger(kind)) {
    id = `${kind}1`;
    const parent = body.parent === undefined ? null : checkParent(repo, wiki, kind, body.parent);
    raw = { title: text, body: body.body ?? "", parent, alias: body.alias ?? null };
  } else if (kind === "D") {
    id = "D1";
    raw = { title: text, body: body.body ?? "", alias: body.alias ?? null, ...(body.mime ? { mime: body.mime } : {}) };
  } else {
    id = `${kind}1`;
    // A rule or memory an agent device writes keeps who wrote it: set here from the authenticated device (a create carries no `source`),
    // so the session start and a scoped load can label an agent's records apart from the operator's.
    raw = { summary: text, body: body.body ?? "", alias: body.alias ?? null, ...((kind === "R" || kind === "M") && isAgent(d) ? { source: AGENT_SOURCE_PREFIX + d.name } : {}) };
  }
  if (olds.length) raw = { ...raw, body: [String(raw["body"] ?? "").trimEnd(), "Evidence:", supersedeLines(olds)].filter(Boolean).join("\n") };
  const built = wrap(() => buildData(kind, id, raw));
  guardPrinted(d, wiki, [body.path, body.alias, built.alias]);
  guardNodeAlias([body.alias, built.alias]);

  if (kind === "D") {
    // The lean gate: a project keeps one document. Refuse the second (409 naming the first) or merge into it.
    const held = gateNewDocument(repo, wiki, tags, body.merge === true);
    if (held) {
      const merged = mergedBody(held.data, String(built.data["title"]), String(built.data["body"]));
      const n = { ...norm(held), data: { ...held.data, body: merged }, updated: stamp(held.updated) };
      return warn({ record: toWire(repo.save(wiki, n, d.name, held)), created: false });
    }
  }
  if (kind === "M" || kind === "R" || kind === "I") {
    // Identical text is stored once. The holder is found through the caller's view, and merged into only as far as
    // the caller could edit it directly.
    const same = repo.identicalRow(wiki, kind, String(built.data["summary"]), String(built.data["body"]));
    if (same) {
      if (olds.length && isAgent(d)) agentSurvivorAge(d, same); // the rule that stays is a delete's survivor: not one this device just wrote
      // The rule that stays is the survivor of a stage-0 rule it replaces: it must be stage 0 itself (a plain holder would shrink the baseline).
      if (olds.some((o) => hasBaseline(o.tags)) && !hasBaseline(same.tags)) fail("invalid", "a stage-0 rule is replaced only by a rule that is itself stage 0: the rule that already holds this text is not");
      const held = warn(saveIntoHolder(repo, d, wiki, same, tags));
      const gone = retire(repo, d, wiki, olds, same);
      return gone.length ? { ...held, superseded: gone } : held;
    }
  }
  const owner = tags.find((t) => t in OWNER_TAGS);
  if (kind === "T" && owner && body.parent === undefined) {
    // Identical open text is stored once: the same task is the same task.
    const same = repo.identicalOpenTask(wiki, owner, String(built.data["title"]), String(built.data["body"]));
    if (same) return warn(saveIntoHolder(repo, d, wiki, same, tags));
  }
  let alias = built.alias;
  let data = built.data;
  if (alias && kind !== "N") {
    alias = claimAlias(repo, d, wiki, alias);
    if (!alias) data = { ...data, alias: null };
  }

  let existing: Stored | null = null;
  if (kind === "N") {
    existing = repo.raw.get(wiki, id);
    // A baseline device is told only that the path is taken, whether or not it can read the note that takes it.
    if (existing && !existing.deleted) fail("conflict", isBaseline(d) ? `note path ${id} is taken: choose another path, or update the note if you can read it` : `note ${id} exists; update it instead`);
    // The lean gate for notes: a project keeps one note (every writer but sync; stored extras are grandfathered).
    gateProjectNote(repo, wiki, tags);
  } else {
    id = repo.allocId(wiki, kind);
  }
  if (kind === "N" && repo.raw.aliasHolder(wiki, alias)) alias = "";
  const key = PROJECT_KINDS.includes(kind) && kind !== "D" ? projectKeyOf(tags) : "";
  const n: Normalized = {
    id, uid: kind === "N" ? "" : randomHex(16), kind, created: kind === "N" ? "" : ts, updated: existing ? stamp(existing.updated) : ts, deleted: false,
    alias, data: kind === "N" ? { ...data, alias: alias || null } : data, tags, links: key ? projectLinks(repo, wiki, [], key, "") : [],
  };
  // A rule an agent device puts at stage 0 is stored there: the agent that files a rule decides its stage, and stage 0 has no size cap.
  if (kind === "R" && hasBaseline(tags)) {
    agentStageZeroText(d, String(data["summary"] ?? ""), String(data["body"] ?? ""));
    if (isAgent(d) && !olds.some((o) => hasBaseline(o.tags))) agentBaselineBudget(repo, d, 1);   // a supersede of stage 0 counted itself
  }
  const saved = repo.save(wiki, n, d.name, existing);
  // A lesson is filed into a skill only from the operator's own writers: never from a baseline device.
  if ((kind === "M" || kind === "R" || kind === "I") && !isAgent(d)) fileFeedback(repo, wiki, saved, d);
  if (kind === "D" && projectOf(tags)) backlinkProject(repo, wiki, saved, d.name);
  const superseded = retire(repo, d, wiki, olds, saved);
  return warn({ record: toWire(saved), created: true, ...(notice ? { notice } : {}), ...(superseded.length ? { superseded } : {}) });
}

// --- read -----------------------------------------------------------------------------------

export function getRecord(repo: Repo, d: Device, wiki: string, ref: string): RecordWire {
  needScope(d, "read");
  wikiFor(repo, d, wiki);
  return toWire(liveRecord(repo, wiki, ref));
}

export function listRecords(
  repo: Repo, d: Device, wiki: string,
  f: { kind?: Kind; status?: string; tag?: string; after: number; limit: number },
): { records: RecordWire[]; next: number | null } {
  needScope(d, "read");
  wikiFor(repo, d, wiki);
  const rows = repo.list(wiki, f);
  return { records: rows.map(toWire), next: rows.length === f.limit ? rows[rows.length - 1]!.rev : null };
}

// --- edit -----------------------------------------------------------------------------------

export interface Patched {
  record: RecordWire;
  notice?: string;
  warnings?: string[];
  /** Set when the edit left the record as it was (no new revision): the front ends say so instead of "updated". */
  unchanged?: true;
}

/** A rule body split at its `Evidence:` line: the words above it, and the evidence lines below. */
function splitEvidence(body: string): { head: string; evidence: string[] } {
  const lines = body.split(/\r?\n/);
  const at = lines.findIndex((l) => l.trim() === "Evidence:");
  if (at < 0) return { head: body.trimEnd(), evidence: [] };
  return { head: lines.slice(0, at).join("\n").trimEnd(), evidence: lines.slice(at + 1).filter((l) => l.trim() !== "") };
}

/** The most evidence lines a rule keeps (the local engine keeps the newest 12 too). */
const EVIDENCE_KEEP = 12;

/** The body of a rule an agent device rewrote: the words it sent, the evidence the rule already held (an evidence section the agent
 *  sent is dropped: the history is the server's to write), and one new line that keeps the text this edit replaced,
 *  `- revised by agent:NAME (date): was "summary"`, with the old words above the evidence when they changed. */
function revisedBody(sent: string, device: string, was: Stored): string {
  const old = splitEvidence(String(was.data["body"] ?? ""));
  const now = splitEvidence(sent);
  const name = device.replace(/[^A-Za-z0-9._-]/g, "").slice(0, 24) || "device";
  const earlier = old.head !== now.head && old.head ? ` / ${JSON.stringify(oneLine(old.head, 160))}` : "";
  const line = `- revised by ${AGENT_SOURCE_PREFIX}${name} (${nowIso().slice(0, 10)}): was ${JSON.stringify(oneLine(was.data["summary"], 160))}${earlier}`;
  return [...(now.head ? [now.head] : []), "Evidence:", ...[...old.evidence, line].slice(-EVIDENCE_KEEP)].join("\n");
}

export function patchRecord(repo: Repo, d: Device, wiki: string, ref: string, p: PatchIn): Patched {
  needScope(d, "write");
  wikiFor(repo, d, wiki);
  // An edit that names no field changes nothing: never answered as a success.
  if (!PATCH_FIELDS.some((f) => f !== "base_rev" && (p as Record<string, unknown>)[f] !== undefined)) {
    fail("invalid", `nothing to update: send at least one of ${PATCH_FIELDS.filter((f) => f !== "base_rev").join(", ")} as a top-level field`);
  }
  const rec = liveRecord(repo, wiki, ref);
  const k = rec.kind;
  const wikiKind = wikiKindOf(repo, wiki);
  // What this device may touch at all: a baseline device edits notes, documents, tasks, ideas, decisions, issue
  // rows and rules it can read (never a printed note, the focus, a repo node, or a stored stage-0 record that is
  // not a note), and a skill only as a new active version (`agentEditSkill`).
  guardPrinted(d, wiki, storedNames(rec));
  if (isAgent(d) && k === "D" && rec.tags.includes(SKILL_TAG)) return agentEditSkill(repo, d, wiki, rec, p);
  baselineMayWrite(d, k, rec.tags);
  baselineKeepsEngineText(d, k, rec.tags, p);
  // A note's stage:0 is access, not the baseline. A full agent device edits a stage-0 RULE (its limits are below and in `gateStage`).
  const editsBaseline = hasBaseline(rec.tags) && k === "R" && mayEditBaseline(d);
  if (hasBaseline(rec.tags) && k !== "N" && !editsBaseline) fail("forbidden", BASELINE_EDIT_REFUSAL);
  if (p.base_rev !== undefined && p.base_rev !== rec.rev) {
    fail("conflict", `${rec.id} is at rev ${rec.rev}, not ${p.base_rev}`, { current: toWire(rec) });
  }
  if (k === "D" && rec.tags.includes(NODE_TAG)) {
    fail("invalid", `${rec.id} is a repo node: the operator's sync writes it, never the API or MCP`);
  }
  if (k === "D" && rec.tags.includes(SKILL_TAG)) {
    fail("invalid", `${rec.id} is a skill version: it is activated, edited or retired with \`shapa skill\` on the operator's machine, never through the API or MCP`);
  }
  if (k === "D" && rec.tags.includes(WORKFLOW_TAG)) {
    fail("invalid", `${rec.id} is a workflow: it is edited and activated with \`shapa workflow\` on the operator's machine, never through the API or MCP`);
  }
  let nextTags = rec.tags;
  let notice: string | undefined;
  if (p.tags !== undefined) {
    const bad = tagProblem({ kind: k, tags: p.tags, wikiKind });
    if (bad) fail("invalid", bad);
    nextTags = normTags(p.tags);
    baselineMayWrite(d, k, nextTags);
    baselineKeepsRank(d, rec.tags, nextTags);
    baselineKeepsEngineTags(d, rec.tags, nextTags, k);
    guardSerial(d, rec.tags, nextTags, false);
    if (k === "D") {
      // The focus and skill tags make a record the engine's: no edit adds or removes one (a focus
      // record retagged `skill` would be an active skill version), and the focus record's tags are fixed.
      const reserved = (ts: readonly string[]) => ts.filter((t) => RESERVED_DOC_TAGS.includes(t)).sort().join(",");
      if (reserved(nextTags) !== reserved(rec.tags)) fail("invalid", "the focus, skill, shapa-node and workflow tags are reserved");
      if (rec.tags.includes(FOCUS_TAG) && nextTags.join("\n") !== [...rec.tags].sort().join("\n")) fail("invalid", "the focus record's tags are fixed");
    }
    const gated = gateStage({ stored: rec.tags, next: nextTags, privileged: false, kind: k, baselineEdit: editsBaseline });
    if ("error" in gated) fail("forbidden", gated.error);
    nextTags = gated.tags;
    notice = gated.notice;
    if (isResearchNote(k, rec.id) && hasBaseline(nextTags)) {
      nextTags = withoutMarker(nextTags);
      notice = notice ?? RESEARCH_MARKER_NOTICE;
    }
  }
  // The personal-data gate over the MERGED record: every text field as it will be stored, the ones this edit leaves alone
  // included (a value spread over an old field and a new one, or text already held that a new stage tag now covers).
  // A tags-only edit that stays off stage 0 writes no text, so the stored text is not screened again.
  const retitled = p.summary !== undefined || p.title !== undefined;
  if (k === "R" && (retitled || p.body !== undefined)) {
    checkAtomicRule(retitled ? (p.summary ?? p.title) : rec.data["summary"], p.body !== undefined ? p.body : rec.data["body"]);
  }
  const kept = (f: string, patched: unknown) => (patched !== undefined ? patched : rec.data[f]);
  const writesText = retitled || [p.body, p.alias, p.git_ref, p.mime].some((v) => v !== undefined) || (isStage0(nextTags) && !isStage0(rec.tags));
  const warnings = piiGate(
    writesText ? [
      retitled ? p.summary : rec.data["summary"], retitled ? p.title : rec.data["title"], kept("body", p.body), kept("alias", p.alias),
      kept("git_ref", p.git_ref), kept("mime", p.mime), serverSource(rec.data["source"]), rec.data["session"], rec.data["claimed_by"],
    ] : [],
    p.tags === undefined ? [] : nextTags,
  );
  const data: Data = { ...rec.data };
  const only = (field: string, ok: boolean) => {
    if (!ok) fail("invalid", `${field} does not apply to a ${TYPE_NAMES[k]}`);
  };
  const row = k === "M" || k === "R" || k === "I";
  if (p.summary !== undefined || p.title !== undefined) {
    only("title/summary", k !== "N");
    const text = row ? (p.summary ?? p.title) : (p.title ?? p.summary);
    data[row ? "summary" : "title"] = text;
  }
  if (p.body !== undefined) data["body"] = p.body;
  if (k === "R" && isAgent(d) && (data["summary"] !== rec.data["summary"] || data["body"] !== rec.data["body"])) {
    // An agent that rewrites a rule makes it the agent's: session start prints every rule, and the operator's label
    // (an empty source) must not stay on words an agent wrote. What it replaced stays in the evidence.
    data["source"] = AGENT_SOURCE_PREFIX + d.name;
    data["body"] = revisedBody(String(data["body"] ?? ""), d.name, rec);
  }
  if (p.alias !== undefined) { only("alias", k !== "N"); data["alias"] = p.alias; }
  if (p.git_ref !== undefined) { only("git_ref", isLedger(k)); data["git_ref"] = p.git_ref; }
  if (p.mime !== undefined) { only("mime", k === "D"); data["mime"] = p.mime; }
  if (p.parent !== undefined) {
    only("parent", k === "J" || k === "T");
    if (rec.data["status"] === "closed") fail("conflict", `${rec.id} is closed`);
    if (p.parent !== null) { const bad = kindProblem(wikiKind, k, p.parent); if (bad) fail("invalid", bad); }
    data["parent"] = p.parent === null ? null : checkParent(repo, wiki, k, p.parent);
  }
  let built = wrap(() => buildData(k, rec.id, data));
  guardPrinted(d, wiki, [built.alias]);
  guardNodeAlias([p.alias, built.alias]);
  if (k !== "N" && built.alias && built.alias !== rec.alias) {
    // A baseline device whose alias is taken keeps the alias it had (a refusal would tell it the alias exists).
    if (!claimAlias(repo, d, wiki, built.alias, rec.id)) built = wrap(() => buildData(k, rec.id, { ...data, alias: rec.alias || null }));
  }
  const alias = k === "N" && built.alias !== rec.alias && repo.raw.aliasHolder(wiki, built.alias) ? "" : built.alias;
  const next: Normalized = {
    ...norm(rec), alias, data: k === "N" ? { ...built.data, alias: alias || null } : built.data,
    tags: nextTags,
  };
  if (contentKey({ ...next, updated: rec.updated }) === contentKey(norm(rec)) && alias === rec.alias) return { record: toWire(rec), unchanged: true };
  if (editsBaseline) {
    // The same limits as a stage-0 supersede: the same subject and not the opposite (an inverted rule is a conflict for the
    // operator) and the hourly count, which counts every edit (stage 0 has no size cap).
    const was = String(rec.data["summary"] ?? "");
    const wasBody = String(rec.data["body"] ?? "");
    const nowSummary = String(next.data["summary"] ?? "");
    const nowBody = String(next.data["body"] ?? "");
    if ((nowSummary !== was || nowBody !== wasBody) && !sameSubject(nowSummary !== was ? nowSummary : nowBody, was, wasBody)) {
      fail("invalid", `${rec.id} is baseline (stage 0): an edit keeps its subject and never turns it around or replaces it with another; the operator rewrites it`);
    }
    agentStageZeroText(d, nowSummary, nowBody);
    agentBaselineBudget(repo, d, 1);
    if (rec.device === d.name && String(rec.updated) >= hourAgo()) {
      repo.raw.sql.exec(`INSERT INTO device_events (ts, device, event, detail) VALUES (?, ?, ?, ?)`, nowIso(), d.id, BASELINE_EDIT_EVENT, rec.id);
    }
  }
  const done =(r: Patched): Patched => (warnings.length ? { ...r, warnings } : r);
  if (k === "D") {
    // The lean gate also covers a retag: a document may not move into a project another one holds,
    // and the focus and skill tags are the engine's, not a way around the gate.
    const was = projectOf(rec.tags);
    const now = projectOf(next.tags);
    if ((was === null) !== (now === null)) fail("invalid", "the focus, skill, shapa-node and workflow tags are reserved");
    if (now !== null && now !== was) {
      const held = projectHolder(repo, wiki, now, rec.uid);
      if (held) fail("conflict", refusal(held, now), { existing: held.id });
    }
  } else if (k === "N" && p.tags !== undefined && projectKeyOf(next.tags) !== projectKeyOf(rec.tags)) {
    // The lean gate also covers a retag: a note may not move into a project another note holds.
    gateProjectNote(repo, wiki, next.tags, rec.id);
  } else if (p.tags !== undefined && PROJECT_KINDS.includes(k)) {
    // A retag moves the `about` link with the project tag.
    next.links = projectLinks(repo, wiki, rec.links, projectKeyOf(next.tags), projectKeyOf(rec.tags));
  }
  next.updated = stamp(rec.updated);
  const saved = repo.save(wiki, next, d.name, rec);
  if ((k === "M" || k === "R" || k === "I") && !isAgent(d)) fileFeedback(repo, wiki, saved, d);
  if (k === "D" && p.tags !== undefined && projectOf(saved.tags) && projectOf(saved.tags) !== projectOf(rec.tags)) backlinkProject(repo, wiki, saved, d.name);
  return done({ record: toWire(saved), ...(notice ? { notice } : {}) });
}

// --- ledger moves ---------------------------------------------------------------------------

function ledgerItem(repo: Repo, d: Device, wiki: string, ref: string): Stored {
  const rec = liveRecord(repo, wiki, ref);
  if (!isLedger(rec.kind)) fail("invalid", `${rec.id} is a ${TYPE_NAMES[rec.kind]}, not a ledger item`);
  // A baseline device works tasks; features and jobs are the operator's (closing one moves the focus).
  if (isBaseline(d) && rec.kind !== "T") denyBaseline(d);
  return rec;
}

function withData(rec: Stored, patch: Data): Normalized {
  return { ...norm(rec), data: { ...rec.data, ...patch }, updated: stamp(rec.updated) };
}

export function claim(repo: Repo, d: Device, wiki: string, ref: string): RecordWire {
  needScope(d, "write");
  wikiFor(repo, d, wiki);
  const rec = ledgerItem(repo, d, wiki, ref);
  if (rec.data["status"] === "closed") fail("conflict", `${rec.id} is closed`);
  return toWire(repo.save(wiki, withData(rec, { status: "claimed", claimed_by: d.name }), d.name, rec));
}

export function release(repo: Repo, d: Device, wiki: string, ref: string): RecordWire {
  needScope(d, "write");
  wikiFor(repo, d, wiki);
  const rec = ledgerItem(repo, d, wiki, ref);
  if (rec.data["status"] !== "claimed") return toWire(rec);
  return toWire(repo.save(wiki, withData(rec, { status: "open", claimed_by: null }), d.name, rec));
}

export function close(
  repo: Repo, d: Device, wiki: string, ref: string, reason: string, gitRef?: string,
): { record: RecordWire; closed: string[] } {
  needScope(d, "write");
  wikiFor(repo, d, wiki);
  if (!(CLOSE_REASONS as readonly string[]).includes(reason)) fail("invalid", `reason must be one of ${CLOSE_REASONS.join(", ")}`);
  const rec = ledgerItem(repo, d, wiki, ref);
  if (rec.data["status"] === "closed") return { record: toWire(rec), closed: [] };
  piiGate([gitRef]); // the one free-text field a close can write
  const ts = nowIso();
  const patch: Data = { status: "closed", closed_reason: reason, closed: ts };
  if (gitRef) patch["git_ref"] = gitRef;
  const done = repo.save(wiki, withData(rec, patch), d.name, rec);
  const closed = [rec.id];
  const queue = [rec.id];
  while (queue.length) {
    for (const child of repo.children(wiki, queue.shift()!)) {
      queue.push(child.id);
      if (child.data["status"] === "closed") continue;
      repo.save(wiki, withData(child, { status: "closed", closed_reason: "parent", closed: ts }), d.name, child);
      closed.push(child.id);
    }
  }
  if (rec.kind === "F") onFeatureClosed(repo, wiki, rec.id, d.name);
  return { record: toWire(done), closed };
}

// --- delete ---------------------------------------------------------------------------------

/** The survivor of a delete: a live record of the SAME wiki that stays, found through the caller's view (a record it may
 *  not read answers like a missing one, so the refusal tells it nothing), and never the record itself. The refusal
 *  is the same wording for a missing, hidden or other-wiki survivor. */
function survivorOf(repo: Repo, wiki: string, rec: Stored, ref: unknown): Stored {
  const name = typeof ref === "string" ? ref.trim() : "";
  if (!name) fail("invalid", "name a survivor: the id of a live record in the same wiki that stays (the record this one is a duplicate of, or that replaces it)");
  const sv = name.length > 120 ? null : repo.find(wiki, name);
  if (!sv || sv.deleted) fail("invalid", `survivor ${name.slice(0, 40)} is not a live record in ${wiki}: name one that stays`);
  if (sv.id === rec.id || (rec.uid !== "" && sv.uid === rec.uid)) fail("invalid", "a record cannot be its own survivor");
  return sv;
}

/** The tombstone of a delete. `device` (written by `repo.save`) is who deleted it, `updated` when; `data` is the
 *  survivor it was checked against, so the log reads from the tombstone alone (a sync pulls it as a deleted record), and
 *  `was` is what the record held (data, tags, alias, links: a body past `TOMBSTONE_BODY_MAX` characters is cut and `truncated`
 *  is set, so a pulled tombstone stays under the client's record cap). Nothing reads `was` back yet: the operator restores
 *  by hand from the store, or with a sync put of its content (the restore command is a deferred job). */
export const TOMBSTONE_BODY_MAX = 100_000;
function tombstone(rec: Stored, survivor: Stored | null): Normalized {
  const body = rec.data["body"];
  const cut = typeof body === "string" && body.length > TOMBSTONE_BODY_MAX;
  const was = { data: cut ? { ...rec.data, body: (body as string).slice(0, TOMBSTONE_BODY_MAX) } : rec.data, tags: rec.tags, alias: rec.alias, links: rec.links, ...(cut ? { truncated: true } : {}) };
  const data: Data = { ...(survivor ? { survivor: survivor.id, ...(survivor.uid ? { survivor_uid: survivor.uid } : {}) } : {}), was };
  return { ...norm(rec), deleted: true, alias: "", data, tags: [], links: [], updated: stamp(rec.updated) };
}

/** What a delete answers with: the tombstone as logged, without the content it keeps (the caller just read it). */
function tombstoneWire(saved: Stored): RecordWire {
  const { was: _was, ...data } = saved.data as Data;
  return toWire({ ...saved, data });
}

/** An agent device's deletes in the last hour, with `adding` more, stay under the hourly cap (a supersede deletes as it writes). */
function agentDeleteBudget(repo: Repo, d: Device, adding: number): void {
  const since = new Date(Date.now() - 3_600_000).toISOString().replace(/\.\d{3}Z$/, "Z");
  const n = Number(repo.raw.sql.exec(`SELECT COUNT(*) AS n FROM records WHERE device = ? AND deleted = 1 AND updated >= ?`, d.name, since).one()["n"]);
  if (n + adding > AGENT_DELETES_PER_HOUR) {
    throw new ApiError("rate_limited", `this device has deleted ${n} records in the last hour (the limit is ${AGENT_DELETES_PER_HOUR}): wait, or ask the operator to delete the rest`);
  }
}

/** The extra limits on an agent (baseline) device's delete: a cap per hour (the tombstones this device wrote in the last hour,
 *  read from the store), and a survivor that is not this device's own new record (a chain of deletes each naming the record
 *  the last one created would leave nothing that was there before). */
function agentDeleteLimits(repo: Repo, d: Device, sv: Stored): void {
  agentDeleteBudget(repo, d, 1);
  agentSurvivorAge(d, sv);
}

/** A record this device wrote in the last `SURVIVOR_MIN_AGE_MS` is no survivor of a delete or of a supersede step: each step would
 *  name what the last created, and the chain would leave nothing that was there before. */
function agentSurvivorAge(d: Device, sv: Stored): void {
  if (agentRecentOwn(d, sv, false)) {
    fail("invalid", `survivor ${sv.id} was written by this device in the last ${SURVIVOR_MIN_AGE_MS / 60_000} minutes: name a record that was already there, or one another writer wrote`);
  }
}

/** Whether this device wrote `rec` in the last `SURVIVOR_MIN_AGE_MS` (a note carries no creation time, so its last edit stands for it);
 *  with `refuse` (the default) it answers by failing the supersede that would retire it. */
function agentRecentOwn(d: Device, rec: Stored, refuse = true): boolean {
  const born = Date.parse(rec.created || rec.updated);
  const recent = rec.device === d.name && Number.isFinite(born) && Date.now() - born < SURVIVOR_MIN_AGE_MS;
  if (recent && refuse) {
    fail("invalid", `${rec.id} was written by this device in the last ${SURVIVOR_MIN_AGE_MS / 60_000} minutes: a supersede does not retire it yet (a chain of supersedes would reach back through each rule it just wrote)`);
  }
  return recent;
}

/** What an agent device never deletes, on top of what it cannot read: the engine's records (the focus, a skill version, a repo
 *  node), the operator's printed notes, and a stage-0 record that is not a note; a baseline one also leaves features and jobs
 *  (a full agent works the ledger like any full device). */
function agentMayDelete(d: Device, wiki: string, rec: Stored, supersedes = false): void {
  guardPrinted(d, wiki, storedNames(rec));
  if (isBaseline(d) && (rec.kind === "F" || rec.kind === "J")) fail("forbidden", `${rec.id} is a ${TYPE_NAMES[rec.kind]}: features and jobs are the operator's (close them instead)`);
  // A stage-0 rule leaves the baseline only as the old rule of a supersede by a full agent device (`planSupersede` holds the limits).
  const replaced = supersedes && rec.kind === "R" && mayEditBaseline(d);
  if (hasBaseline(rec.tags) && rec.kind !== "N" && !replaced) fail("forbidden", `${rec.id} is baseline (stage 0): the operator deletes it`);
  if (rec.kind === "D" && rec.tags.some((t) => RESERVED_DOC_TAGS.includes(t))) {
    fail("forbidden", `${rec.id} is an engine record (focus, skill, workflow or repo node): it is changed with \`shapa\` on the operator's machine`);
  }
}

/** REST DELETE (the delete scope). The operator's own device token removes any record, with or without a survivor (named, it
 *  is checked and logged). An agent device (an OAuth grant, or a baseline device) names a survivor every time, may remove only
 *  what it can read and `agentMayDelete` allows, and is held to the hourly cap. */
export function deleteRecord(repo: Repo, d: Device, wiki: string, ref: string, survivor?: string): RecordWire {
  needScope(d, "delete");
  wikiFor(repo, d, wiki);
  const rec = liveRecord(repo, wiki, ref);
  if (isAgent(d)) agentMayDelete(d, wiki, rec);
  const sv = isAgent(d) || survivor !== undefined ? survivorOf(repo, wiki, rec, survivor) : null;
  if (isAgent(d) && sv) agentDeleteLimits(repo, d, sv);
  return tombstoneWire(repo.save(wiki, tombstone(rec, sv), d.name, rec));
}

/** The MCP `delete` tool (the write scope). An agent device removes any record it can read that `agentMayDelete` allows,
 *  naming a survivor that stays; the tombstone logs who, when and the survivor. A device token keeps the older rule: only a
 *  record it wrote last, a survivor optional. */
export function deleteOwn(repo: Repo, d: Device, wiki: string, ref: string, survivor?: string): RecordWire {
  needScope(d, "write");
  wikiFor(repo, d, wiki);
  const rec = liveRecord(repo, wiki, ref);
  if (isAgent(d)) {
    agentMayDelete(d, wiki, rec);
  } else {
    if (rec.device !== d.name) fail("forbidden", `${rec.id} was not written by this device: you delete only your own records (the operator deletes any)`);
    if (hasBaseline(rec.tags) && rec.kind !== "N") fail("forbidden", `${rec.id} is baseline (stage 0): the operator deletes it`);
    if (rec.kind === "D" && rec.tags.some((t) => RESERVED_DOC_TAGS.includes(t))) {
      fail("forbidden", `${rec.id} is an engine record (focus, skill, workflow or repo node): it is changed with \`shapa\` on the operator's machine`);
    }
  }
  const sv = isAgent(d) || survivor !== undefined ? survivorOf(repo, wiki, rec, survivor) : null;
  if (isAgent(d) && sv) agentDeleteLimits(repo, d, sv);
  return tombstoneWire(repo.save(wiki, tombstone(rec, sv), d.name, rec));
}

// --- the ledger view (MCP ledger_list, session instructions) ---------------------------------

export interface LedgerNode {
  id: string;
  type: string;
  title: string;
  status: string;
  claimed_by: string | null;
  children: LedgerNode[];
}

export function ledgerTree(repo: Repo, wiki: string): LedgerNode[] {
  const items = repo.live(wiki, LEDGER_KINDS).filter((s) => s.data["status"] !== "closed");
  const node = (s: Stored): LedgerNode => ({
    id: s.id, type: TYPE_NAMES[s.kind], title: String(s.data["title"] ?? ""), status: String(s.data["status"] ?? "open"),
    claimed_by: (s.data["claimed_by"] as string | null) ?? null, children: [],
  });
  const byId = new Map(items.map((s) => [s.id, node(s)]));
  const roots: LedgerNode[] = [];
  for (const s of items) {
    const n = byId.get(s.id)!;
    const parent = s.data["parent"] ? byId.get(String(s.data["parent"])) : undefined;
    (parent ? parent.children : roots).push(n);
  }
  return roots;
}
