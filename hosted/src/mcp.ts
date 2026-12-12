// The remote MCP server (/mcp, streamable HTTP, stateless: one server per request). Each tool
// calls the same store method the matching REST route calls. The one delete tool removes only
// records the calling device wrote (`device` equals the caller); deleting any record is REST,
// behind the `delete` scope. Scope and wiki-allowlist checks live in the store, so a tool
// cannot do more than the calling device may.

import { AsyncLocalStorage } from "node:async_hooks";
import { McpServer } from "@modelcontextprotocol/server";
import { createMcpHandler } from "agents/mcp/server";
import { z } from "zod";
import { store } from "./auth.js";
import { ApiError, type Out, unwrap as unwrapOut } from "./errors.js";
import { COMPACT_HINT, RELOAD_TRIGGERS } from "./instructions.js";
import { SEGMENT_ROLES } from "./segment.js";
import type { DeliveryMark } from "./sessions.js";
import { toolAllowed } from "./profiles.js";
import { LIMITS, PATCH_FIELDS, PATCH_FIELD_NAMES, type PatchIn, type RecordWire } from "./records.js";
import { RELATED_LIMIT, TAGS_LIMIT } from "./tagapi.js";
import type { Cred } from "./store.js";

export const SERVER_INSTRUCTIONS =
  "shapa is the operator's shared memory, rules, tasks and work ledger. AFTER ANY COMPACTION OR SUMMARY OF YOUR CONTEXT your next shapa call must be `session_start` {reload: true, trigger: \"compact\"}: the server cannot see your context shrink, and until you call it you hold no standing rules. " +
  "Call `session_start` first and follow what it returns over your own defaults (the northstar and fires, the stage-0 rules and memories as compact JSON, and how to write back), " +
  "then call it again with `reload: true` at the start of every new task, " +
  "then `search` (with tags), `get` and `related` to recall, `save` to record every decision, note, idea and task, `correction` the moment the operator corrects you, `tasks` for what the operator must do (overall work; a repo's code work is in its ledger, `ledger_list`), `projects` and `project_add` for project files, and `skills` and `skill` for skills.";

type ToolResult = { content: { type: "text"; text: string }[]; isError?: boolean };
const text = (t: string): ToolResult => ({ content: [{ type: "text", text: t }] });
const json = (v: unknown): ToolResult => text(JSON.stringify(v, null, 2));

/** The stage-0 block a call is owed (store.ts `owedStageZero`), set by `unwrap` and read once the tool body has returned. One slot per tool call
 *  (AsyncLocalStorage), so the calls of a JSON-RPC batch, which share one server, never see each other's. */
const owed = new AsyncLocalStorage<{ text?: string; undo?: DeliveryMark }>();

/** `unwrap` for a tool body: the same, and it keeps the block the store says this call is owed, for `register` to append. */
async function unwrap<T>(p: Promise<Out<T>> | Out<T>): Promise<T> {
  const r = await p;
  if (r.ok && r.fresh) {
    const slot = owed.getStore();
    if (slot) {
      slot.text = r.fresh.text;
      slot.undo = r.fresh.undo;
    }
  }
  return unwrapOut(r);
}

/** Run a tool body; a store refusal becomes an error result the model can act on. */
async function guarded(fn: () => Promise<ToolResult>): Promise<ToolResult> {
  try {
    return await fn();
  } catch (e) {
    if (e instanceof ApiError) {
      const hint = e.code === "conflict" && e.extra?.["current"] ? `\nCurrent record:\n${JSON.stringify(e.extra["current"], null, 2)}` : "";
      return { isError: true, content: [{ type: "text", text: `${e.code}: ${e.message}${hint}` }] };
    }
    throw e;
  }
}

/** The arguments of a call that are not among the tool's fields. A schema that only drops them would let a call with its
 *  fields nested one level too deep (`data: {...}`) change nothing and still report success. */
const strayFields = (args: Record<string, unknown>, known: readonly string[]): string[] | null => {
  const out = Object.keys(args).filter((k) => !known.includes(k));
  return out.length ? out : null;
};
const misplaced = (tool: string, stray: string[], expected: string): ToolResult => ({
  isError: true,
  content: [{ type: "text", text: `invalid: ${tool} has no field ${stray.map((k) => JSON.stringify(k.slice(0, 40))).join(", ")}. Put every field at the top level (nothing nested under "data"); this tool takes: ${expected}.` }],
});

const SAVE_FIELDS = ["summary", "title", "body", "tags", "alias", "path", "project", "merge", "supersedes"] as const;

const READ = { readOnlyHint: true, openWorldHint: false } as const;
const WRITE = { readOnlyHint: false, destructiveHint: false, openWorldHint: false } as const;

const wikiKey = z.string().min(1).max(64).describe("Wiki key: `global`, or a repo wiki's key (see `wikis`).");
const tags = z.array(z.string().max(80)).max(50).optional().describe("Short labels.");

/** `allowed` says which tools this caller's profile offers (all, when it has none): the rest are never listed and cannot be called by name.
 *  That is the courtesy; the store re-checks every call against the device's own row (`ShapaStore.admit`), which is the rule. */
export function buildServer(env: Env, cred: Cred, allowed: (tool: string) => boolean = () => true): McpServer {
  const s = store(env);
  /** The credential of one call, naming the tool it is: the store judges a device's profile by it. */
  const as = (tool: string): Cred => ({ ...cred, tool });
  const server = new McpServer({ name: "shapa", version: "0.1.0" }, { instructions: SERVER_INSTRUCTIONS });
  // A result that comes back with a stage-0 block owed (a bot session whose rules changed, or that never got them) carries it as a second
  // content block, after the tool's own, so a client that reads the first block is not disturbed and one that reads all of them is current.
  const register = ((name: string, config: never, cb: never) => {
    const run = cb as (...a: unknown[]) => Promise<ToolResult>;
    // The store marked the delivery when it composed the block. It stays marked only if the block goes into a successful result; a tool that
    // errors after its store call, or throws, hands the delivery back so the next call carries it (J344).
    const carry = (...a: unknown[]) =>
      owed.run({}, async () => {
        const giveBack = async () => {
          const undo = owed.getStore()?.undo;
          if (undo) await s.undoDelivery(cred, undo).catch(() => undefined);
        };
        let r: ToolResult;
        try {
          r = await run(...a);
        } catch (e) {
          await giveBack();
          throw e;
        }
        const text = owed.getStore()?.text;
        if (text && !r.isError) return { ...r, content: [...r.content, { type: "text" as const, text }] };
        await giveBack();
        return r;
      });
    // Every tool but the start itself tells the bot what to do first after a summary: a deferred tool is loaded again after a compaction, so its
    // description is in front of the bot at the very call that follows (J342).
    const c = config as { description?: string };
    const described = name === "session_start" || !c.description ? config : ({ ...c, description: `${c.description} ${COMPACT_HINT}` } as never);
    const t = server.registerTool(name, described, carry as never);
    if (!allowed(name)) t.remove();
    return t;
  }) as McpServer["registerTool"];

  register(
    "session_start",
    {
      title: "Start a session",
      description:
        "Call this first. Returns the operator's precedence statement, the northstar and the three ranked fires (one line each), the mempm block (a compact JSON object: P principles, X mistakes, M memories, each [id, date, text]; `get` opens one in full), which tool fetches tasks, notes, projects and skills, the operator's style, the SKILL GATE and the one-line write-back pointer. `stage` loads more of the rules and memories; `full: true` also returns the other rules and the live features, every one, a page at a time (a MORE line names the call for the next `page`). " +
        "A subagent starts with `role: \"subagent\"` and `service` (stage 0 and that service's full set, paged and none cut) and an orchestrator with `role: \"orchestrator\"` (stage 0, the service list and the repo's main set). " +
        "Call it again with `reload: true` at the start of every new task and after any compaction or summary of your context: it returns only the lean standing set (the focus, the stage-0 rules and the names of the skills `text` matches; stage-0 rules past its lean budget follow on the call its MEMPM MORE line names, with `after`), and the owner's audit log records it with the revision of every rule loaded. Writes nothing but that log line.",
      inputSchema: z.object({
        wiki: wikiKey.optional().describe("Focus on one repo wiki."),
        full: z.boolean().default(false).describe("Also the rules and the other live features. Default: the northstar, the three fires and the mempm."),
        stage: z.number().int().min(0).max(9).default(0).describe("Load rules and memories up to this stage (default 0, the baseline)."),
        role: z.enum(SEGMENT_ROLES).optional().describe("A segment start (see above): `orchestrator` is given the service list and the repo's main set, `subagent` the full set of one `service`."),
        service: z.string().max(64).optional().describe("With role subagent: the service you work in (a name from the orchestrator's service list). A service alone is a subagent start."),
        page: z.number().int().min(1).max(10_000).default(1).describe("The next page of a `full` or segment start: a MORE line in the text names the call."),
        after: z.string().max(16).optional().describe("With reload: the rule the previous page of the standing rules ended at (the MEMPM MORE line names it)."),
        budget: z.number().int().min(LIMITS.instructionsBudget.min).max(LIMITS.instructionsBudget.max).default(LIMITS.instructionsBudget.default).describe("Most characters the text may take."),
        reload: z.boolean().default(false).describe("The lean reload of the standing rules (see above): at each new task and after a compaction."),
        trigger: z.enum(RELOAD_TRIGGERS).default("task").describe("With reload: why: a new `task`, or a `compact`ion of your context."),
        text: z.string().max(2000).optional().describe("With reload: the task, in a sentence or two, so the skills it needs are named."),
      }),
      annotations: READ,
    },
    ({ wiki, full, stage, budget, reload, trigger, text: task, role, service, page, after }) =>
      guarded(async () => {
        const r = await unwrap(s.instructions(as("session_start"), {
          ...(wiki ? { wiki } : {}), budget, full, stage, ...(reload ? { reload: trigger, ...(task ? { text: task } : {}) } : {}),
          ...(role ? { role } : {}), ...(service ? { service } : {}), ...(page > 1 ? { page } : {}), ...(after ? { after } : {}),
        }));
        return text(r.text);
      }),
  );

  register(
    "focus",
    {
      title: "Read the focus",
      description:
        "The northstar and the three ranked big fires of a wiki (`global`, or a repo's key), each fire with its open jobs and tasks, plus the candidates for a free slot. Omit wiki for the global one.",
      inputSchema: z.object({ wiki: wikiKey.default("global") }),
      annotations: READ,
    },
    ({ wiki }) => guarded(async () => json(await unwrap(s.focus(as("focus"), wiki)))),
  );

  register(
    "focus_set",
    {
      title: "Set the northstar and the fires",
      description:
        "Set a wiki's northstar and/or replace its fires (at most three, in rank order; each a ledger feature id, or free text in the global wiki), or `promote` a feature (default: the best candidate) into a slot (default: the first free one). Closing a fire's feature frees its slot and promotes the next candidate by itself.",
      inputSchema: z.object({
        wiki: wikiKey,
        northstar: z.string().max(5000).optional(),
        fires: z.array(z.object({ feature: z.string().max(120).optional(), text: z.string().max(5000).optional() }).nullable()).max(3, "there are three fires").optional(),
        promote: z.object({ feature: z.string().max(120).optional(), slot: z.number().int().min(1).max(3).optional() }).optional(),
      }),
      annotations: { ...WRITE, idempotentHint: true },
    },
    ({ wiki, northstar, fires, promote }) =>
      guarded(async () => {
        if (promote !== undefined && (northstar !== undefined || fires !== undefined)) return { isError: true, content: [{ type: "text" as const, text: "invalid: promote cannot be combined with northstar or fires" }] };
        const v = promote !== undefined
          ? await unwrap(s.promoteFocus(as("focus_set"), wiki, promote))
          : await unwrap(s.setFocus(as("focus_set"), wiki, { ...(northstar !== undefined ? { northstar } : {}), ...(fires !== undefined ? { fires } : {}) }));
        return json(v);
      }),
  );

  register(
    "skills",
    {
      title: "List skills",
      description: "The skills stored in a wiki (default `global`): name, description, the active version and the pending ones. Every skill is listed, a page of about 30,000 characters at a time: the answer gives `total`, `page`, `pages` and, while more follows, `next` naming the call; ask for `page` 2 and on.",
      inputSchema: z.object({ wiki: wikiKey.default("global"), page: z.number().int().min(1).default(1).describe("Which page of the list (1 first).") }),
      annotations: READ,
    },
    ({ wiki, page }) =>
      guarded(async () => {
        const list = await unwrap(s.skillsPage(as("skills"), wiki, page));
        return list.total ? json(list) : text("No skills.");
      }),
  );

  register(
    "skill",
    {
      title: "Read a skill",
      description: "One skill's body: its active version, or `version` N (a pending one included).",
      inputSchema: z.object({ name: z.string().min(1).max(64), wiki: wikiKey.default("global"), version: z.number().int().min(1).max(999_999).optional() }),
      annotations: READ,
    },
    ({ name, wiki, version }) => guarded(async () => json(await unwrap(s.skill(as("skill"), wiki, name, version)))),
  );

  register(
    "scope_load",
    {
      title: "Load the records of a scope",
      description:
        "Rules, memories, skills and workflows tagged for what you are doing, IN FULL and none cut (one marked [agent:NAME] was written by an agent): `action` (build, review, test, deploy, commit, research, write, plan), `service`, `folder` (a repo-relative path; name each parent folder you want) and `type` (what a record is about: language, code, git, testing ... the operator's list) load the records tagged for them from the global wiki and `wiki` (name the repo wiki you work in; omitted, a device limited to one repo wiki gets that one, any other gets `global`). Never a stage-0 record (the session start has those). `unscoped: true` lists the records that carry no scope tag, which no scope brings. `role` (orchestrator or subagent) and `agent` say who is loading: a workflow bound to a role or an agent loads only for it. The answer is paged: `pages` says how many, `page` picks one, and a `SCOPE MORE` line in the text names the next call. Call it when you start a task, after any summary of your context, when you enter a folder, and for the next page.",
      inputSchema: z.object({
        wiki: wikiKey.optional(),
        action: z.array(z.string().max(32)).max(8).default([]),
        service: z.array(z.string().max(80)).max(8).default([]),
        folder: z.array(z.string().max(120)).max(8).default([]),
        type: z.array(z.string().max(80)).max(8).default([]),
        unscoped: z.boolean().default(false),
        role: z.enum(["orchestrator", "subagent"]).optional(),
        agent: z.string().max(64).optional(),
        page: z.number().int().min(1).max(10_000).default(1),
      }),
      annotations: READ,
    },
    ({ wiki, action, service, folder, type, unscoped, role, agent, page }) => guarded(async () => json(await unwrap(s.scopeLoad(as("scope_load"), wiki, { actions: action, services: service, folders: folder, types: type, unscoped, role, agent }, page)))),
  );

  register(
    "workflows",
    {
      title: "List workflows",
      description: "The workflows (checklists) stored in a wiki (default `global`): name, the active version, the pending ones, steps, scopes (action, service, folder), roles and agents. `role`, `agent` and `segment` (global, repo, service:NAME or folder:PATH) filter the list: a role or agent keeps the workflows bound to it and those bound to none.",
      inputSchema: z.object({ wiki: wikiKey.default("global"), role: z.enum(["orchestrator", "subagent"]).optional(), agent: z.string().max(64).optional(), segment: z.string().max(80).optional() }),
      annotations: READ,
    },
    ({ wiki, role, agent, segment }) =>
      guarded(async () => {
        const list = await unwrap(s.workflows(as("workflows"), wiki, { role, agent, segment }));
        return list.length ? json(list) : text("No workflows.");
      }),
  );

  register(
    "workflow",
    {
      title: "Read a workflow",
      description: "One workflow's checklist: its active version, or `version` N (a pending one included).",
      inputSchema: z.object({ name: z.string().min(1).max(64), wiki: wikiKey.default("global"), version: z.number().int().min(1).max(999_999).optional() }),
      annotations: READ,
    },
    ({ name, wiki, version }) => guarded(async () => json(await unwrap(s.workflow(as("workflow"), wiki, name, version)))),
  );

  register(
    "workflow_create",
    {
      title: "Create a workflow",
      description: "Create a NEW workflow as a pending version 1: `name` (a slug) and `body` (a markdown checklist, `- [ ] step`). It is never active until the operator runs `shapa workflow activate`; a device that is an agent (an OAuth connection, or baseline reach) cannot create one, and an existing name is a conflict.",
      inputSchema: z.object({ name: z.string().min(1).max(64), body: z.string().min(1).max(200_000), wiki: wikiKey.default("global") }),
      annotations: WRITE,
    },
    ({ name, body, wiki }) => guarded(async () => json(await unwrap(s.createWorkflow(as("workflow_create"), wiki, { name, body })))),
  );

  register(
    "skill_match",
    {
      title: "Which skills fit this task",
      description:
        "Call this before starting a task. Returns at most 6 of the operator's active skills, ranked by BM25 over name and description, each with its description and a reason (the task words it matched); empty when no word matches. Then read the ones that fit with `skill` {name}. `wiki` adds a repo wiki's own skills to the global ones. Available to every device.",
      inputSchema: z.object({
        text: z.string().min(1).max(2000).describe("The task, in a sentence or two."),
        wiki: wikiKey.optional().describe("A repo wiki whose skills join the global ones (default: global only)."),
      }),
      annotations: READ,
    },
    ({ text: task, wiki }) =>
      guarded(async () => {
        const found = await unwrap(s.skillMatch(as("skill_match"), task, wiki));
        return found.length
          ? json(found.map((m) => ({ name: m.name, description: m.description, wiki: m.wiki, reason: m.reason })))
          : text("No skill matches this task.");
      }),
  );

  register(
    "serial",
    {
      title: "Start a builder session from a serial",
      description:
        "When the operator's first message is only a serial (S plus digits, such as S17), call this with it. Returns the agent task, the repo wiki to work in, the rules and skills the task names (invoke the skills), and the northstar and fires for this session only. Anything it could not load is named after NOT LOADED, anything cut after BUNDLE CUT. Read-only: the wiki's focus is not changed and no serial is allocated here.",
      inputSchema: z.object({ serial: z.string().min(2).max(10).describe("S followed by a number, for example S17.") }),
      annotations: READ,
    },
    ({ serial }) =>
      guarded(async () => {
        const r = await unwrap(s.serial(as("serial"), serial.trim()));
        return r.resolved ? text(r.text) : { isError: true, content: [{ type: "text" as const, text: r.text }] };
      }),
  );

  register(
    "search",
    {
      title: "Search memory",
      description:
        "Ranked full-text search (BM25) across the wikis you may read, optionally narrowed to records that carry every tag in `tags` (words are then optional: fetch a topic by its tag). Returns wiki, id, type and a one-line summary per hit; call `get` for the full record.",
      inputSchema: z.object({
        query: z.string().max(500).default("").describe("Plain words; no special syntax. Optional when tags is given."),
        k: z.number().int().min(1).max(LIMITS.searchK).default(8).describe("How many hits."),
        wiki: wikiKey.optional(),
        types: z.array(z.enum(["feature", "job", "task", "human_task", "agent_task", "memory", "idea", "decision", "rule", "issue", "document", "note"])).optional(),
        tags: z.array(z.string().min(1).max(80)).max(8).optional().describe("Every one must match."),
      }),
      annotations: READ,
    },
    ({ query, k, wiki, types, tags: wanted }) =>
      guarded(async () => {
        if (!query.trim() && !wanted?.length) return { isError: true, content: [{ type: "text" as const, text: "invalid: give query (words), tags, or both" }] };
        const r = await unwrap(s.search(as("search"), { query, k, ...(wiki ? { wiki } : {}), ...(types ? { types } : {}), ...(wanted ? { tags: wanted } : {}) }));
        if (!r.results.length) return text("No matches.");
        return text(r.results.map((h) => `${h.wiki}/${h.id} [${h.type}] ${h.summary}`).join("\n"));
      }),
  );

  register(
    "get",
    {
      title: "Get a record",
      description: "The full record for an id or alias. When the id exists in several wikis every match is listed with its wiki.",
      inputSchema: z.object({ id: z.string().min(1).max(120), wiki: wikiKey.optional() }),
      annotations: READ,
    },
    ({ id, wiki }) =>
      guarded(async () => {
        const r = await unwrap(s.get(as("get"), id, wiki));
        return r.matches.length ? json(r.matches) : text(`No record ${id}.`);
      }),
  );

  register(
    "save",
    {
      title: "Save a memory, rule, issue, idea, decision, task, document or note",
      description:
        "Create a record. memory: something the operator said that matters or a strategy shift. rule: a standing rule (ONE imperative sentence). issue: a mistake the operator corrected. decision: a decision the operator made, with its reason. idea: a thought worth keeping. human_task: something the operator must do. agent_task: something an agent can do. document: longer text (give title and body). note: a file (give path and body). `project` links a task, idea, decision or document to a project. Identical text returns the existing record. Every field is a top-level argument (nothing nested under `data`). A stage:0 tag on a rule from an agent device (an OAuth connection) puts it in the baseline, which every session receives and which has no size cap; on any other record or device it is stored as stage-proposed:0. A rule that conflicts with an older one of the same wiki names it in `supersedes` (at most 5, each about the same subject; a stage-0 rule only from a full agent device, at most 3, and the new rule then carries stage:0 too): the older is deleted and its text kept in the new rule's evidence.",
      inputSchema: z.object({
        wiki: wikiKey,
        type: z.enum(["memory", "idea", "decision", "human_task", "agent_task", "rule", "issue", "document", "note"]),
        summary: z.string().max(5000).optional().describe("One line, up to 160 characters (memory, idea, rule, issue)."),
        title: z.string().max(5000).optional().describe("One line, up to 200 characters (document)."),
        body: z.string().max(LIMITS.recordBytes).optional(),
        tags,
        alias: z.string().max(100).optional().describe("A short slug you can `get` it by later."),
        path: z.string().max(200).optional().describe("Note path, e.g. research/topic.md (note only)."),
        project: z.string().max(80).optional().describe("The project key. A document is the project's file (default: the wiki's own project; a project keeps ONE document); a task, idea, decision, rule or memory is linked to the project."),
        merge: z.boolean().optional().describe("document only: append to the project's existing document as a section instead of refusing."),
        supersedes: z.array(z.string().max(120)).max(20).optional().describe("rule only: the rules of THIS wiki (R<n>) the new one replaces, at most 5, each about the same subject (they share words with it). A stage-0 rule only from a full agent device, at most 3, and then this rule carries the tag stage:0 too. The old rule is deleted (tombstoned); its text stays in the new rule's evidence."),
      }).passthrough(),
      annotations: { ...WRITE, idempotentHint: true },
    },
    ({ wiki, type, ...rest }) =>
      guarded(async () => {
        const stray = strayFields(rest, SAVE_FIELDS);
        if (stray) return misplaced("save", stray, `wiki, type, ${SAVE_FIELDS.join(", ")}`);
        const { record, created, notice, warnings, superseded } = await unwrap(s.create(as("save"), wiki, { type, ...rest }));
        const note = (notice ? ` (${notice})` : "") + (warnings?.length ? ` Warning: ${warnings.join(" ")}` : "") + (superseded?.length ? ` Superseded ${superseded.join(", ")} (deleted; the old text is in this rule's evidence).` : "");
        if (!created && type === "document") return text(`Merged into ${record.id} in ${wiki} as a section.${note}`);
        return text(`${created ? "Saved" : "Already saved as"} ${record.id} in ${wiki}.${note}`);
      }),
  );

  register(
    "correction",
    {
      title: "File a correction the operator gave you",
      description:
        "Call this the moment the operator corrects you or states how they want work done, so the learning loop never repeats the mistake: give `text`, the operator's own words (a sentence or two, as they said it, not your summary of it) and optionally `before`, what you had just said or done. The server files an issue row tagged for the learning loop in `wiki` (a repo wiki's key, or `global`) and records this device as its writer; you set no tag. The same words filed twice are one row; the device profile's write quota is the only limit. Never file your own opinion or a rule you made up: a standing rule you propose goes through `save` (type rule). Not held back by the skill gate.",
      inputSchema: z.object({
        wiki: wikiKey,
        text: z.string().min(1).max(2000).describe("The operator's words, verbatim: the correction."),
        before: z.string().max(1000).optional().describe("What you had said or done just before, in a sentence."),
      }).strict(),
      annotations: { ...WRITE, idempotentHint: true },
    },
    ({ wiki, text: said, before }) =>
      guarded(async () => {
        const { id, created, warnings } = await unwrap(s.correction(as("correction"), wiki, { text: said, ...(before !== undefined ? { before } : {}) }));
        return text(`${created ? `Filed correction ${id} in ${wiki}.` : `Already filed${id ? ` as ${id}` : ""} in ${wiki}.`}${warnings?.length ? ` Warning: ${warnings.join(" ")}` : ""}`);
      }),
  );

  register(
    "update",
    {
      title: "Update a record",
      description:
        "Edit a record in place: summary (rows) or title (documents, ledger items), body, tags (replaces the list), alias, parent, git_ref, mime. Every field is a top-level argument beside `wiki` and `id` (nothing nested under `data`); a field this tool does not take, or none at all, is an error, never a silent success. Pass base_rev from `get` to refuse the edit if someone changed it meanwhile. On a skill, `body` writes a new active version (the old one becomes previous); a mirrored skill is edited in its SKILL.md file instead.",
      inputSchema: z.object({
        wiki: wikiKey,
        id: z.string().min(1).max(120),
        summary: z.string().max(5000).optional(),
        title: z.string().max(5000).optional(),
        body: z.string().max(LIMITS.recordBytes).optional(),
        tags,
        alias: z.string().max(200).nullable().optional(),
        parent: z.string().max(120).nullable().optional(),
        git_ref: z.string().max(200).nullable().optional(),
        mime: z.string().max(100).optional(),
        base_rev: z.number().int().min(0).optional(),
      }).passthrough(),
      annotations: { ...WRITE, destructiveHint: true, idempotentHint: true },
    },
    ({ wiki, id, ...patch }) =>
      guarded(async () => {
        const stray = strayFields(patch, PATCH_FIELDS);
        if (stray) return misplaced("update", stray, `wiki, id and ${PATCH_FIELD_NAMES}`);
        const { record: r, notice, warnings, unchanged }: { record: RecordWire; notice?: string; warnings?: string[]; unchanged?: true } = await unwrap(s.patch(as("update"), wiki, id, patch as PatchIn));
        if (unchanged) return text(`No change: ${r.id} in ${wiki} already holds that (rev ${r.rev}).`);
        return text(`Updated ${r.id} in ${wiki} (rev ${r.rev}).${notice ? ` (${notice})` : ""}${warnings?.length ? ` Warning: ${warnings.join(" ")}` : ""}`);
      }),
  );

  register(
    "delete",
    {
      title: "Delete a record",
      description:
        "Delete a record (an id or alias) and name the `survivor`: the id of a live record in the SAME wiki that stays (the one this is a duplicate of, or that replaces it); it cannot be the record itself. An agent device (an OAuth connection) deletes any record it can read, and the tombstone logs who deleted it, when, and the survivor. At most 50 deletes an hour, and the survivor must not be a record this device wrote in the last 10 minutes. Refused: the focus, skills, repo nodes, the printed notes and stage-0 records (a baseline device also features and jobs). Any other device deletes only a record it wrote (the survivor is then optional). The delete syncs to every device.",
      inputSchema: z.object({ wiki: wikiKey, id: z.string().min(1).max(120), survivor: z.string().min(1).max(120).optional().describe("Required from an agent device: the id of a live record of the same wiki that stays.") }).passthrough(),
      annotations: { ...WRITE, destructiveHint: true, idempotentHint: true },
    },
    ({ wiki, id, survivor, ...stray }) =>
      guarded(async () => {
        const extra = strayFields(stray, []);
        if (extra) return misplaced("delete", extra, "wiki, id and survivor");
        const r = await unwrap(s.removeOwn(as("delete"), wiki, id, survivor));
        return text(`Deleted ${r.id} in ${wiki}${(r.data as Record<string, unknown>)["survivor"] ? ` (survivor ${String((r.data as Record<string, unknown>)["survivor"])}, logged on the tombstone)` : ""}.`);
      }),
  );

  register(
    "ledger_list",
    {
      title: "List live work",
      description: "Live (not closed) features with their jobs and tasks, for one repo wiki or all you may read.",
      inputSchema: z.object({ wiki: wikiKey.optional() }),
      annotations: READ,
    },
    ({ wiki }) =>
      guarded(async () => {
        const all = await unwrap(s.ledger(as("ledger_list"), wiki));
        const lines: string[] = [];
        const walk = (nodes: { id: string; type: string; title: string; status: string; claimed_by: string | null; children: unknown[] }[], depth: number) => {
          for (const n of nodes) {
            lines.push(`${"  ".repeat(depth)}${n.id} [${n.type}] ${n.title}${n.status === "claimed" ? ` (claimed by ${n.claimed_by ?? "?"})` : ""}`);
            walk(n.children as typeof nodes, depth + 1);
          }
        };
        for (const w of all) {
          lines.push(`# ${w.wiki}`);
          if (w.features.length) walk(w.features, 0);
          else lines.push("(no live work)");
        }
        return text(lines.length ? lines.join("\n") : "No live work.");
      }),
  );

  register(
    "ledger_add",
    {
      title: "Add a feature, job or task",
      description:
        "A feature is a new capability (a branch and a PR); a job is one commit; a task has no commit. A job's parent is a feature and a task's a job; both may stand alone. human_task and agent_task are standalone tasks the operator or an agent owns: the global wiki holds only those.",
      inputSchema: z.object({
        wiki: wikiKey,
        kind: z.enum(["feature", "job", "task", "human_task", "agent_task"]),
        title: z.string().min(1).max(5000),
        parent: z.string().max(120).optional().describe("Id of the feature (for a job) or job (for a task)."),
        body: z.string().max(LIMITS.recordBytes).optional(),
      }),
      annotations: { ...WRITE, idempotentHint: false },
    },
    ({ wiki, kind, ...rest }) =>
      guarded(async () => {
        const { record } = await unwrap(s.create(as("ledger_add"), wiki, { type: kind, ...rest }));
        return text(`Added ${record.id} in ${wiki}.`);
      }),
  );

  register(
    "ledger_set",
    {
      title: "Claim, release, close or edit a ledger item",
      description:
        "claim: mark it yours. release: give it back. close: finish it (closes open children too); fields.reason is agent (default) or operator. edit: change fields.title, body, parent, alias or git_ref.",
      inputSchema: z.object({
        wiki: wikiKey,
        id: z.string().min(1).max(120),
        action: z.enum(["claim", "release", "close", "edit"]),
        fields: z
          .object({
            title: z.string().max(5000).optional(),
            body: z.string().max(LIMITS.recordBytes).optional(),
            parent: z.string().max(120).nullable().optional(),
            alias: z.string().max(100).nullable().optional(),
            git_ref: z.string().max(200).nullable().optional(),
            reason: z.enum(["agent", "operator"]).optional(),
          })
          .passthrough()
          .optional(),
      }),
      annotations: { ...WRITE, idempotentHint: false },
    },
    ({ wiki, id, action, fields }) =>
      guarded(async () => {
        if (action === "claim") return text(`Claimed ${(await unwrap(s.claim(as("ledger_set"), wiki, id))).id}.`);
        if (action === "release") return text(`Released ${(await unwrap(s.release(as("ledger_set"), wiki, id))).id}.`);
        if (action === "close") {
          const r = await unwrap(s.close(as("ledger_set"), wiki, id, fields?.reason ?? "agent", fields?.git_ref ?? undefined));
          return text(r.closed.length ? `Closed ${r.closed.join(", ")}.` : `${r.record.id} was already closed.`);
        }
        const { reason: _reason, ...edit } = fields ?? {};
        const stray = strayFields(edit, ["title", "body", "parent", "alias", "git_ref", "verify"]);
        if (stray) return misplaced("ledger_set edit", stray, "fields.title, fields.body, fields.parent, fields.alias, fields.git_ref");
        // An edit through the ledger tool is an edit: judged as the `update` tool, so a profile that denies `update` cannot edit
        // any record (a rule, a note, a skill) by naming it here instead.
        const done = await unwrap(s.patch(as("update"), wiki, id, edit as PatchIn));
        if (done.unchanged) return text(`No change: ${done.record.id} already holds that (rev ${done.record.rev}).`);
        return text(`Edited ${done.record.id} (rev ${done.record.rev}).`);
      }),
  );

  register(
    "tags",
    {
      title: "The tag index",
      description: "Tags by record count, each with its counts by type (rules, memories, issues, skills, documents, tasks...). Tags are the relations: fetch a topic with `search` and `tags`. System tags (stage, project, skill...) are left out unless `system` is true.",
      inputSchema: z.object({ wiki: wikiKey.optional(), prefix: z.string().max(80).optional(), system: z.boolean().default(false), limit: z.number().int().min(1).max(TAGS_LIMIT.max).default(TAGS_LIMIT.default) }),
      annotations: READ,
    },
    ({ wiki, prefix, system, limit }) =>
      guarded(async () => {
        const r = await unwrap(s.tags(as("tags"), { ...(wiki ? { wiki } : {}), ...(prefix ? { prefix } : {}), system, limit }));
        if (!r.tags.length) return text("No tags.");
        return text(r.tags.map((t) => `${t.tag} (${t.total}): ${Object.entries(t.counts).map(([k, n]) => `${k} ${n}`).join(", ")}`).join("\n"));
      }),
  );

  register(
    "related",
    {
      title: "Records related to one",
      description: "Records linked to a record (either direction), then those sharing its tags, then newest. Default 10, at most 50.",
      inputSchema: z.object({ id: z.string().min(1).max(120), wiki: wikiKey.default("global"), limit: z.number().int().min(1).max(RELATED_LIMIT.max).default(RELATED_LIMIT.default) }),
      annotations: READ,
    },
    ({ id, wiki, limit }) =>
      guarded(async () => {
        const r = await unwrap(s.related(as("related"), wiki, id, limit));
        if (!r.related.length) return text(`Nothing is related to ${r.id}.`);
        return text(r.related.map((h) => `${h.id} [${h.type}] ${h.summary} (${h.via === "link" ? "linked" : `${h.shared} shared tags`})`).join("\n"));
      }),
  );

  register(
    "tasks",
    {
      title: "The overall task list",
      description: "What the operator needs to do: open tasks of one owner across every wiki you may read, rank first, then oldest (100 at most, with the total). owner human (the default) is the operator's own list, owner agent the tasks an agent may take; status closed or all widens it; project narrows it to one project key. Tasks are overall work (errands, duties, requests); one repo's code work is a feature, job or task of that repo's ledger (`ledger_list`).",
      inputSchema: z.object({
        owner: z.enum(["human", "agent"]).default("human"), status: z.enum(["open", "closed", "all"]).default("open"),
        project: z.string().max(80).optional(), wiki: wikiKey.optional(),
      }),
      annotations: READ,
    },
    ({ owner, status, project, wiki }) =>
      guarded(async () => {
        const r = await unwrap(s.tasks(as("tasks"), { owner, status, ...(project ? { project } : {}), ...(wiki ? { wiki } : {}) }));
        if (!r.tasks.length) return text(`No ${status === "all" ? "" : `${status} `}${owner} tasks.`);
        const lines = r.tasks.map((t) => `${t.wiki}/${t.id} ${t.title}${t.project ? ` [${t.project}]` : ""}${t.status === "claimed" ? " (claimed)" : ""}${t.status === "closed" ? " (closed)" : ""}`);
        return text(`${r.total} ${status === "all" ? "" : `${status} `}${owner} tasks${r.total > r.tasks.length ? ` (first ${r.tasks.length})` : ""}:\n${lines.join("\n")}`);
      }),
  );

  register(
    "projects",
    {
      title: "List projects",
      description: "The projects of a wiki (default global): key, title and open tasks.",
      inputSchema: z.object({ wiki: wikiKey.default("global") }),
      annotations: READ,
    },
    ({ wiki }) =>
      guarded(async () => {
        const r = await unwrap(s.projects(as("projects"), wiki));
        return r.projects.length ? json(r) : text("No projects.");
      }),
  );

  register(
    "project",
    {
      title: "Read a project",
      description: "One project: its file by section (issues, questions, implementations, problem, solution, diff, advantages, villains, loop_market, loop_product), and its tasks, ideas, decisions, rules, skills and memories, 50 each with the rest counted.",
      inputSchema: z.object({ key: z.string().min(1).max(120), wiki: wikiKey.default("global") }),
      annotations: READ,
    },
    ({ key, wiki }) => guarded(async () => json(await unwrap(s.project(as("project"), key, wiki)))),
  );

  register(
    "project_new",
    {
      title: "Create a project file",
      description: "Create a project's one file from the template (idempotent). A key is lowercase letters, digits and . _ / -.",
      inputSchema: z.object({ key: z.string().min(1).max(120), title: z.string().max(5000).optional(), wiki: wikiKey.default("global") }),
      annotations: { ...WRITE, idempotentHint: true },
    },
    ({ key, title, wiki }) =>
      guarded(async () => {
        const r = await unwrap(s.projectNew(as("project_new"), key, wiki, title));
        return text(`${r.created ? "Created" : "Already there:"} project ${key} in ${wiki} (${r.project.document?.id ?? "no file"}).`);
      }),
  );

  register(
    "project_add",
    {
      title: "Add an item to a project file",
      description: "Append one numbered item (one line, 500 characters at most) to a section of the project's file. Sections: issues, questions, implementations, problem, solution, diff, advantages, villains, loop_market, loop_product. Nothing happens when the section already holds the same text.",
      inputSchema: z.object({ key: z.string().min(1).max(120), section: z.string().min(1).max(40), text: z.string().min(1).max(5000), wiki: wikiKey.default("global") }),
      annotations: { ...WRITE, idempotentHint: true },
    },
    ({ key, section, text: item, wiki }) =>
      guarded(async () => {
        const r = await unwrap(s.projectAdd(as("project_add"), key, wiki, section, item));
        return text(r.added ? `Added item ${r.n} to ${r.section} of ${key}.` : `Item ${r.n} of ${r.section} already holds that text.`);
      }),
  );

  register(
    "wikis",
    {
      title: "List wikis",
      description: "The wikis you may use: key, name, kind and record counts by type.",
      inputSchema: z.object({}),
      annotations: READ,
    },
    () => guarded(async () => json(await unwrap(s.wikis(as("wikis"))))),
  );

  return server;
}

/** Serve one MCP request for an authenticated caller. */
export async function serveMcp(request: Request, env: Env, ctx: ExecutionContext, cred: Cred): Promise<Response> {
  const host = new URL(request.url).hostname;
  // The tools this device's profile offers (the owner's narrowing; none by default). A credential the store no longer knows is
  // offered nothing extra: the call itself is refused by the store.
  const policy = await store(env).toolPolicy(cred);
  const allow = policy.ok ? policy.value : null;
  const handler = createMcpHandler(() => buildServer(env, cred, (tool) => allow === null || toolAllowed(allow, tool)), {
    route: "/mcp",
    allowedHostnames: [host],
    allowedOriginHostnames: [host],
    corsOptions: false,
    legacy: "stateless",
  });
  return handler(request, env, ctx);
}
