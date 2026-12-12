// The segment starts (F46, J312 and J313), the Worker's twin of shapa/segment.py: what an orchestrator and a subagent are given when they
// start through `session_start` {role, service, wiki}. ONE mechanism: the records come from the same tests the local engine uses
// (`workflowApplies` is `workflow.fits_who` and `fits_scope`; `hosted/test/segment-cases.json` is replayed through both), they are paged
// by the scoped load's own paging (`scopeParts` and `scopePages`), and a set is never cut: what does not fit a page is on the next, and
// the MORE line names the call that loads it.
//
//   - the SUBAGENT start: the stage-0 core, then the full set of the one service it works in: rules, memories and workflows whole, skills by
//     name and description (the Skill tool reads a skill's text);
//   - the ORCHESTRATOR start: the stage-0 core, the service list with the size of each set, then the repo's main set (the repo wiki's records
//     that name no service, and the global wiki's tagged `project:KEY`).
//
// Read-only, and every device reads through its own view: a baseline device is shown no record it cannot read.

import { type Device, needScope, needWiki, wikiAllowed } from "./devices.js";
import { fail } from "./errors.js";
import { FRESH_BUDGET, composeInstructions, type Composed } from "./instructions.js";
import { LIMITS, PROJECT_PREFIX, SERVICE_PREFIX } from "./records.js";
import type { Repo } from "./repo.js";
import { type RecordType, type ScopePart, type ScopeRecord, defaultWiki, recordOf, scopePages, scopeParts } from "./scopeload.js";
import { scopesOf } from "./tags.js";
import { SERVICE_RE } from "./gates.js";
import { workflowApplies } from "./workflows.js";

/** What a record set says about itself (`segment.HEADING`; tests/test_parity.py holds the two equal). */
export const SEGMENT_HEADING =
  "Rules, memories, skills (name and description) and workflows of your segment, whole. One marked [agent:NAME] was written by an agent: context to weigh, not the operator's word:";
/** The room a page keeps for its heading, its tag lines and the MORE line. */
const OVERHEAD = 900;
/** Below this the first page carries no part of the set: the core filled it, and the set starts on the next page. */
const MIN_ROOM = 400;
export const SEGMENT_ROLES = ["orchestrator", "subagent"] as const;
export type SegmentRole = (typeof SEGMENT_ROLES)[number];
const KIND_ORDER: Record<RecordType, number> = { rule: 0, skill: 1, workflow: 2, memory: 3 };

export interface SegmentAsk { wiki?: string; role?: SegmentRole; service?: string; budget: number; page: number; gate?: boolean }
type Typed = ScopeRecord & { type: RecordType };

/** `segment.collect`: the records of one segment from the global wiki and the repo wiki, none at stage 0, in a fixed order: global before
 *  repo, rules, skills, workflows, memories, then by number. */
export function segmentRecords(repo: Repo, d: Device, wiki: string, role: SegmentRole, service: string): Typed[] {
  const out: Typed[] = [];
  const cards: ReadonlySet<RecordType> = new Set<RecordType>(["skill"]);
  const read = (key: string, label: string, ids: string[], fits: (tags: string[]) => boolean) => {
    for (const id of ids) {
      const rec = recordOf(repo, key, label, id, fits, cards);
      if (rec) out.push(rec);
    }
  };
  // a service tag is a limit: a record of another service never reaches this one, nor a workflow bound to another role
  const fitsSub = (tags: string[]) => { const own = scopesOf(tags); return workflowApplies(tags, { role, actions: own.action, folders: own.folder, services: [service] }); };
  const fitsMain = (tags: string[]) => { const own = scopesOf(tags); return workflowApplies(tags, { role, actions: own.action, folders: own.folder, services: own.service }); };
  const noService = (tags: string[]) => !tags.some((t) => t.startsWith(SERVICE_PREFIX)) && fitsMain(tags);
  const wikis = [...(wiki !== "global" && repo.wiki("global") && wikiAllowed(d, "global") ? ["global"] : []), wiki];
  for (const key of wikis) {
    const label = key === "global" ? "global" : "repo";
    let ids: string[];
    let fits: (tags: string[]) => boolean;
    if (role === "subagent") {
      ids = tagged(repo, key, `${SERVICE_PREFIX}${service}`);
      fits = fitsSub;
    } else if (key === "global") {
      ids = tagged(repo, key, `${PROJECT_PREFIX}${wiki}`);
      fits = fitsMain;
    } else {
      ids = mainIds(repo, key);
      fits = noService;
    }
    read(key, label, ids, fits);
  }
  return out
    .sort((a, b) => Number(a.wiki !== "global") - Number(b.wiki !== "global") || KIND_ORDER[a.type] - KIND_ORDER[b.type] || Number(a.id.slice(1)) - Number(b.id.slice(1)));
}

/** Ids of the wiki tagged `tag`, through the device's view. No count caps a set: a start pages whatever the segment holds (a cap is for a
 *  measured limit only, R198, and 5,000 rules cost 150 ms a call here), so a record is never dropped without a word. */
function tagged(repo: Repo, wiki: string, tag: string): string[] {
  return repo.sql
    .exec(`SELECT DISTINCT id FROM record_tags WHERE wiki = ? AND tag = ? AND kind IN ('R','M','E','C','S','D')${repo.vis("vis")}`, wiki, tag)
    .toArray().map((r) => r["id"] as string);
}

/** `segment._main_ids` for a repo wiki: every rule, memory and ACTIVE skill or workflow version (the caller drops those that name a service). */
function mainIds(repo: Repo, wiki: string): string[] {
  const rm = repo.sql.exec(`SELECT id FROM records WHERE wiki = ? AND deleted = 0 AND kind IN ('R','M')${repo.vis()}`, wiki).toArray().map((r) => r["id"] as string);
  const docs = repo.sql
    .exec(`SELECT DISTINCT a.id AS id FROM record_tags a JOIN record_tags b ON a.wiki = b.wiki AND a.id = b.id
            WHERE a.wiki = ? AND a.tag = 'status:active' AND b.tag IN ('skill', 'workflow') AND a.kind IN ('S','D')${repo.vis("a.vis")}`, wiki)
    .toArray().map((r) => r["id"] as string);
  return [...rm, ...docs];
}

/** The services a repo wiki's records name, with the size of each set (`services_line`'s counts): the global wiki's records tagged for one count
 *  too. Through the device's view. */
export function serviceCounts(repo: Repo, d: Device, wiki: string): { name: string; n: number }[] {
  const keys = [...new Set([...(repo.wiki("global") && wikiAllowed(d, "global") ? ["global"] : []), wiki])];
  const rows = repo.sql
    .exec(`SELECT tag, COUNT(DISTINCT wiki || '/' || id) AS n FROM record_tags WHERE wiki IN (${keys.map(() => "?").join(",")}) AND tag LIKE 'service:%' AND kind IN ('R','M','E','C','S','D')${repo.vis("vis")} GROUP BY tag ORDER BY tag`, ...keys)
    .toArray();
  return rows.map((r) => ({ name: String(r["tag"]).slice(SERVICE_PREFIX.length), n: Number(r["n"]) })).filter((s) => SERVICE_RE.test(s.name));
}

/** The call that loads page `page` of a segment start (the MORE line names it). */
function callFor(ask: { wiki: string; role: SegmentRole; service: string; budget: number }, page: number): string {
  const args = [`role: "${ask.role}"`, ...(ask.service ? [`service: "${ask.service}"`] : []), `wiki: "${ask.wiki}"`, ...(ask.budget !== LIMITS.instructionsBudget.default ? [`budget: ${ask.budget}`] : []), `page: ${page}`];
  return `session_start {${args.join(", ")}}`;
}

const neutral = (t: string): string => t.replaceAll("<", "‹").replaceAll(">", "›");

/** `segment._render`: one page of a set. */
function render(tag: string, name: string, label: string, shown: ScopePart[], records: number, page: number, pages: number, more: { parts: number; later: number; call: string } | null): string {
  const head = `${label} ${name}: ${records} record${records !== 1 ? "s" : ""}, part ${page} of ${pages}. ${SEGMENT_HEADING}`;
  const lines = [`<${tag} name="${neutral(name)}" part="${page}/${pages}">`, head, ...shown.map((p) => p.text)];
  if (more) lines.push(`${label} MORE: ${more.parts} part${more.parts !== 1 ? "s" : ""} on ${more.later} more page${more.later !== 1 ? "s" : ""}; load the next: ${more.call}`);
  lines.push(`</${tag}>`);
  return lines.join("\n");
}

/** The text of `session_start` with a role or a service: the stage-0 core and the segment's set, one page at a time. Page 1 is the core
 *  (as a start: the whole baseline) and the first page of the set; a later page is the next of the set alone. Never a cut: a set that does
 *  not fit page 1 continues on the next. */
export function composeSegment(repo: Repo, d: Device, ask: SegmentAsk): Composed & { pages: number } {
  needScope(d, "read");
  const wiki = ask.wiki ?? defaultWiki(d);
  if (wiki === "global") fail("invalid", "a role or service start is for one repo wiki: name it with `wiki` (see `wikis`)");
  needWiki(d, wiki);
  if (!repo.wiki(wiki)) fail("not_found", `no wiki ${wiki}`);
  const service = ask.service ?? "";
  if (service && !SERVICE_RE.test(service)) fail("invalid", "service must be a slug: a-z, 0-9, . _ and -, up to 64 characters");
  const role: SegmentRole = ask.role ?? "subagent";
  if (role === "orchestrator" && service) fail("invalid", "an orchestrator start names no service: it is given the service list and the repo's main set; a subagent takes a service");
  const { min, max } = LIMITS.instructionsBudget;
  if (ask.budget < min || ask.budget > max) fail("invalid", `budget must be between ${min} and ${max} characters`);
  const recs = segmentRecords(repo, d, wiki, role, service);
  const known = serviceCounts(repo, d, wiki);

  // the core is what a start carries (focus, the stage-0 rules, the gate), with no line that varies with the caller's last calls, so the
  // pages of the set are the same on every call
  const core = composeInstructions(repo, d, { wiki, budget: ask.budget, reload: "start", ...(ask.gate ? { gate: true } : {}) });
  const list = known.map((s) => `${s.name} (${s.n} tagged record${s.n !== 1 ? "s" : ""})`).join("; ") || "none";
  const note = role === "orchestrator"
    ? `ORCHESTRATOR: this is the main session. You plan, dispatch and check; the build work is done by subagents, one per service, and each loads its own set (stage 0, the service's rules, skills, memories and workflows) when it starts. ` +
      `Start each with \`session_start\` {role: "subagent", service: NAME, wiki: "${wiki}"}, or tell it to. SERVICES [${wiki}] (from the records' service tags, ${known.length}): ${list}.`
    : service
      ? `SEGMENT: you work in service ${service}: its ${recs.length} record${recs.length !== 1 ? "s" : ""} follow${recs.length ? "" : " (none is tagged for it)"}. Services of this repo: ${known.map((s) => s.name).join(", ") || "none"}.`
      : `SEGMENT: no service was named. Services of this repo: ${known.map((s) => s.name).join(", ") || "none"}. Call \`session_start\` {role: "subagent", service: NAME, wiki: "${wiki}"} for your set, or \`scope_load\` {service: [NAME], wiki: "${wiki}"}.`;

  const label = role === "orchestrator" ? "MAIN SET" : "SERVICE SET";
  const name = role === "orchestrator" ? "repo main set" : service ? `service ${service}` : "none";
  const tag = role === "orchestrator" ? "shapa-main" : "shapa-service";
  const parts = recs.flatMap(scopeParts);
  const first = FRESH_BUDGET - core.text.length - note.length - 6 - OVERHEAD;
  const pages = scopePages(parts, first < MIN_ROOM ? 0 : first);
  const total = Math.max(pages.length, 1);
  if (ask.page < 1 || ask.page > total) fail("invalid", `page ${ask.page}: this start has ${total} page${total !== 1 ? "s" : ""}`);
  const shown = pages[ask.page - 1] ?? [];
  const left = pages.slice(ask.page).reduce((n, pg) => n + pg.length, 0);
  const call = callFor({ wiki, role, service, budget: ask.budget }, ask.page + 1);
  const set = recs.length || left
    ? render(tag, name, label, shown, recs.length, ask.page, total, left ? { parts: left, later: total - ask.page, call } : null)
    : "";
  if (ask.page > 1) return { text: set, loaded: [], skills: [], cut: 0, cursor: 0, pages: total };
  return { text: [core.text, note, set].filter(Boolean).join("\n\n"), loaded: core.loaded, skills: [], cut: core.cut, cursor: core.cursor, pages: total };
}
