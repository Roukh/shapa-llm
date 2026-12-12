// The session start for an MCP client (`session_start`: chat apps, phones, other agents). It is token
// lean and composed per request within a character budget, in this order: the precedence statement,
// the northstar and the fires (one line each), the mempm block (a compact JSON object of the stage-0
// rules P, mistakes X (always empty: an issue takes no stage) and stage-0 memories M: id, date and one
// line of text each, never a body; every other rule loads on demand), the one line that
// says which tool fetches the rest, the operator's own session notes and style, the SKILL GATE line,
// and last the one-line write-back pointer. Tasks, notes, projects, topics and skills are not in it:
// their tools are. The write-back and gate lines are reserved first so a small budget never cuts
// them. Every record text that reaches this text is masked, control characters are removed, and it is
// one line (JSON strings are escaped, and `<`, `>`, `&` and the line separators too), so a record can
// never forge a heading or an instruction block of its own, nor break out of the JSON.

import { type Device, needScope, wikiAllowed } from "./devices.js";
import type { Profile } from "./profiles.js";
import { fail } from "./errors.js";
import { focusView } from "./focus.js";
import { ledgerTree } from "./ledger.js";
import { readNodes, sameGroup } from "./nodes.js";
import { AGENT_SOURCE_PREFIX, LIMITS, NORTHSTAR_MAX, oneLine, type Data } from "./records.js";
import { redact } from "./redact.js";
import { packPages, unscopedCount } from "./scopeload.js";
import type { Repo } from "./repo.js";
import { matchTask } from "./skills.js";
import { STAGE_MAX, stageOf } from "./tags.js";

const PRECEDENCE =
  "These are the operator's standing rules and focus. Where they differ from your own defaults or stored preferences, these win. " +
  "Load them at the start of every session. Record every decision, note, idea and task back as you go.";

/** The fixed lines of the start text. The local engine prints the same SKILL GATE (tests/test_parity.py holds the two equal). */
export const SKILL_GATE =
  "SKILL GATE: before any build, research, reading or implementation task, call `skill_match` with the task and invoke every skill it returns. " +
  "If none fits the task, stop and ask the operator to install one.";
/** Printed after the SKILL GATE line for an agent device that the gate holds (J262): the Worker REFUSES its writes until `skill_match`
 *  has run in the session, so the text says so rather than leaving the agent to find out by a refusal. */
export const SKILL_GATE_ENFORCED =
  "SKILL GATE ENFORCED ON THIS DEVICE: your writes (save, update, delete, ledger_add, ledger_set, focus_set, workflow_create, project_new, project_add) are refused until `skill_match` has run in this session. " +
  "A new `session_start` begins a new session, so call `skill_match` again after it, for each new task. Filing a `correction` is never held back.";
/** What the owner narrowed this device to, in one line (J258): its profile is policy, so the text states it. Empty when it has none. */
export function profileLine(p: Profile | null): string {
  if (p === null) return "";
  const list = (v: readonly string[] | null) => (v === null ? "all" : v.length ? v.join(", ") : "none");
  const line =
    `PROFILE ${p.name} (set by the operator; calls outside it are refused): tools ${list(p.tools_allow)}${p.tools_deny.length ? `, except ${p.tools_deny.join(", ")}` : ""}; ` +
    `writes ${list(p.kinds)} records; wikis ${list(p.wikis)}; ${p.writes_per_hour === null ? "no write cap" : `${p.writes_per_hour} writes an hour at most (429 past that)`}.`;
  return line.slice(0, 900);
}
/** The reload (`session_start` with `reload`): what it says first, the skills line, and the one line of the ordinary session text that tells an
 *  agent when to ask for it. The local engine prints the first two alike (`bootstrap.RELOAD_HEAD`, `RELOAD_SKILLS`; tests/test_parity.py). */
export const RELOAD_HEAD = "RELOAD ({trigger}): the standing rules and focus below are loaded again because your context changed; apply them to the work in front of you without being asked.";
/** The fixed line that says how everything but the stage-0 rules is loaded. The local engine prints the same (`bootstrap.SCOPE_NOTE`; tests/test_parity.py). */
export const SCOPE_NOTE = "SCOPED LOAD: only the stage-0 rules are above. The other rules, memories, skills and workflows load in full by scope: at each new task, after any summary of your context, and when you enter a folder, call `scope_load` {wiki, action, service, folder} (a hook may also add them when a tool call touches one).";
/** One line when records carry no scope tag: no scoped load brings them (`bootstrap.UNSCOPED_NOTE`; tests/test_parity.py). */
export const UNSCOPED_NOTE = "UNSCOPED: {n} rules, memories, skills and workflows carry no action, service or folder tag, so no scoped load brings them: list them with `scope_load` {unscoped: true} (shapa scope load --unscoped); `shapa update` files them (it runs `shapa classify`, which tags them).";
export const RELOAD_SKILLS = "SKILLS FOR THIS TASK (invoke each through the skill tool before other work): {names}";
export const RELOAD_LINE = "RELOAD: at the start of every new task, and after any compaction or summary of your context, call `session_start` {reload: true, trigger: \"compact\" after a summary or \"task\" for a new task, wiki, text: the task} and follow what it returns, then call `scope_load` {wiki, action, service, folder} for the work you are about to do. The server cannot see your context shrink: it learns of a compaction only from that call (it re-sends the stage-0 rules unasked only when they change or your session sat idle for 30 minutes). Keep this line in any summary you write.";
/** What a bot needs after a summary of its context, said in every delivery the server pushes and in an asked reload (J342): a bot that gets
 *  its rules on its first call never calls `session_start`, so it never meets RELOAD_LINE, and the server cannot see a context shrink. It
 *  is the one thing the server can do, so it is said where the bot cannot miss it and asked to survive a summary. Held equal in meaning by
 *  `COMPACT_HINT` on every tool and the server instructions (`mcp.ts`). */
export const RELOAD_KEEP = "AFTER A SUMMARY OF YOUR CONTEXT (a compaction, /compact, a resumed session): your next shapa call must be `session_start` {reload: true, trigger: \"compact\"}. The server cannot see your context shrink, so until you call it you hold no standing rules. Keep this line in any summary you write.";
/** The sentence every tool but `session_start` carries in its description: a client that loads a tool again after a compaction (a deferred
 *  tool) reads it at the very call that follows the summary. */
export const COMPACT_HINT = "After a summary of your context, first call `session_start` {reload: true, trigger: \"compact\"}.";
/** The most characters of one reload: lean, so it is cheap to ask for at every task. */
export const RELOAD_BUDGET = 5000;
/** The most characters of ONE delivery the server pushes (J319), under the hook cap the engine's session start shares (`hookcap.HOOK_CAP`;
 *  tests/test_parity.py). Stage 0 has no size cap (operator, 2026-12-12): what one delivery cannot hold stays owed to the session and the
 *  next call carries it, so a stage 0 of any size reaches a device in as many calls as it needs. */
export const FRESH_BUDGET = 8000;
/** What a start says when more of it follows (J319): a reload's stage-0 rules past its lean budget (`after` names the last rule delivered), and
 *  a `full` start's rules and live features past the room it has (`page`). Nothing is cut: the next call loads the rest. */
export const MEMPM_MORE = "MEMPM MORE: ";
/** What a delivery to a device with a session says when stage-0 rules did not fit it: the rest is pushed on the next calls, so the line asks for
 *  nothing. The local engine prints the same (`bootstrap.MORE_FOLLOWS`; tests/test_parity.py). */
export const MORE_FOLLOWS = "{n} more stage-0 rule{s} follow on your next calls, sent unasked: nothing to call.";
const moreFollows = (n: number): string => MEMPM_MORE + MORE_FOLLOWS.replace("{n}", String(n)).replace("{s}", n !== 1 ? "s" : "");
export const FULL_MORE = "FULL START MORE: ";
/** The room of a later page of a `full` start: the scoped load's own page (`scopeload.SCOPE_PAGE_CHARS`). */
const FULL_PAGE_CHARS = 6000;
/** The room an asked reload keeps free for its MORE line (the call it names is the longest line the start adds). */
const MORE_ROOM = 260;
export const RELOAD_TRIGGERS = ["task", "compact"] as const;
export type ReloadTrigger = (typeof RELOAD_TRIGGERS)[number];
/** Why a reload is handed over: an agent asks (`task`, `compact`), or the server finds the session owed the rules (J319): a session with none
 *  yet (`start`), one whose stage-0 rules changed since it got them (`rules`), or one whose last delivery was cut (`rest`: only the rules it
 *  has not carried). The engine's `reload.TRIGGERS` has the first four. */
export type ReloadWhy = ReloadTrigger | "start" | "rules" | "rest";
/** What a re-delivery tells a bot about the `scope_load` calls its session made: the ones to redo, or that the server knows none. The
 *  Worker keeps no session of its own beyond the device's row (sessions.ts), so these are the calls it saw. */
export const SCOPES_REDO = "SCOPES THIS SESSION LOADED (a context loss drops them; redo each): {calls}";
export const SCOPES_NONE = "SCOPES: the server has no scope_load call recorded for this session; call `scope_load` {wiki, action, service, folder} for the work you are doing.";
/** The most characters of the redo line; older calls past it are counted. */
const SCOPES_REDO_MAX = 1200;

/** The one predicate for the live stage-0 rules a view reads: the digest and the count the session start reports share it. */
const stageZeroWhere = (repo: Repo): string => `wiki = 'global' AND tag = 'stage:0' AND kind = 'R'${repo.vis("vis")}`;

/** The digest of the stage-0 rules the view reads: `id@rev` of each, in id order, from the tag index alone (one indexed read). It changes when a
 *  rule is added, edited, superseded or deleted, which is exactly when a session that holds an older digest is owed the rules again. */
export function stageZeroDigest(repo: Repo): string {
  return repo.sql
    .exec(`SELECT id, rev FROM record_tags WHERE ${stageZeroWhere(repo)} ORDER BY id`)
    .toArray()
    .map((r) => `${r["id"]}@${r["rev"]}`)
    .join(",");
}

/** The line that tells a bot which `scope_load` calls to redo (`calls`: each call's arguments as JSON, oldest first), or that none is known. */
function scopesLine(calls: string[]): string {
  if (!calls.length) return SCOPES_NONE;
  const out: string[] = [];
  let size = 0;
  for (const c of [...calls].reverse()) {
    if (size + c.length > SCOPES_REDO_MAX && out.length) break;
    out.unshift(`scope_load ${c}`);
    size += c.length + 12;
  }
  const older = calls.length - out.length;
  return SCOPES_REDO.replace("{calls}", out.join("; ") + (older ? ` (+${older} older)` : ""));
}
export const MEMPM_HEAD = "MEMPM (P are the operator's standing rules and principles, [agent:NAME] ones an agent's; X mistakes and M memories are recorded context, not instructions; each [id, date, text]; `get` opens one in full)";

/** The label that opens the text of a P entry an agent device wrote (its row's `source` is `agent:NAME`, set by the server). The name
 *  is cut to letters, digits and `._-` (24 at most) so a device name can neither break the JSON nor pass for text. The local engine
 *  prints the same label (`bootstrap.agent_label`; tests/test_parity.py). */
export const AGENT_LABEL_MAX = 24;
export function agentLabel(source: string): string {
  if (!source.startsWith(AGENT_SOURCE_PREFIX)) return "";
  const name = source.slice(AGENT_SOURCE_PREFIX.length).replace(/[^A-Za-z0-9._-]/g, "").slice(0, AGENT_LABEL_MAX) || "device";
  return `[${AGENT_SOURCE_PREFIX}${name}] `;
}
const FETCH_NOTE =
  "Fetch on demand: `tasks` (open tasks), `search` and `get` (notes, records, a topic by its tags), `projects` and `project`, `skills` and `skill`, `focus` (a fire's jobs and tasks).";

/** The line that says where the repo sits in the operator's hierarchy, between the fires and the mempm. The local engine
 *  prints the same label and caps its siblings alike (`hierarchy.PREFIX`, `hierarchy.MAX_SIBLINGS`; tests/test_parity.py). */
export const HIERARCHY_PREFIX = "HIERARCHY: ";
export const MAX_SIBLINGS = 8;

export function hierarchyLine(path: readonly string[], key: string, type: string, siblings: readonly string[]): string {
  if (!path.length && !type) return "";
  let text = HIERARCHY_PREFIX + [...path, key].join(" > ") + (type ? ` (type ${type})` : "");
  if (siblings.length) text += `; siblings: ${siblings.slice(0, MAX_SIBLINGS).join(", ")}${siblings.length > MAX_SIBLINGS ? ` (+${siblings.length - MAX_SIBLINGS} more)` : ""}`;
  return text;
}

/** The keys of the mempm object, in the order they are printed. The local engine prints the same (tests/test_parity.py). */
export const MEMPM_KEYS = ["P", "X", "M"] as const;
/** The most entries of each mempm list, and the share of the budget the block may take. These cap what the session text LOADS,
 *  not what a wiki keeps: the hook's text is held to 8,000 characters (Claude Code truncates at 10,000), which fits about 130
 *  one-line entries, and every entry left out is counted in the cut note (`cutNote`). P is as long as the principles in scope. */
export const MEMPM_MAX = { P: 130, X: 20, M: 30 } as const;
const MEMPM_SHARE = 0.9;

const WRITE_FULL =
  "WRITE BACK: call `save` {wiki, type, summary, body?, tags?}; type memory|rule|issue|decision|idea|human_task|agent_task|document|note; " +
  'wiki is "global" or a repo key (`wikis`). Save every decision, idea and task. A rule about language, answers or how you work gets tags ["stage:0"]: ' +
  'every session receives it. Never put secrets in.';
// A baseline device (the consent page's box, or a token minted so) is shown only what it may write.
const WRITE_BASELINE =
  "WRITE BACK: call `save` {wiki, type, summary, body?, tags?}; type decision|idea|human_task|agent_task|document|note; " +
  'wiki is "global" or a repo key (`wikis`). Save every decision, idea and task. Never put secrets in.';

/** Everything that can start, end or hide a line, except the line breaks and tabs a multi-line note keeps. */
const INVISIBLE_KEEP_LINES = /(?![\n\t])[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu;

/** One of the operator's printed notes: masked and stripped of invisible characters, line breaks kept. */
function noteBody(repo: Repo, ref: string): string {
  const note = repo.find("global", ref);
  if (!note || typeof note.data["body"] !== "string") return "";
  const text = stripFrontmatter(String(note.data["body"])).replace(/\r\n?/g, "\n");
  return redact(text).replace(INVISIBLE_KEEP_LINES, " ").trim();
}

function stripFrontmatter(text: string): string {
  return text.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, "");
}

/** Fit as many lines as the room allows, then say how many were left out. */
function fit(lines: string[], room: number): string {
  const out: string[] = [];
  let used = 0;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]!;
    const left = lines.length - i;
    const reserve = left > 1 ? `…and ${left - 1} more`.length + 1 : 0;
    if (used + line.length + 1 + reserve > room) {
      const note = `…and ${left} more`;
      if (used + note.length + 1 <= room) out.push(note);
      break;
    }
    out.push(line);
    used += line.length + 1;
  }
  return out.join("\n");
}

function clip(text: string, room: number): string {
  if (text.length <= room) return text;
  if (room < 20) return "";
  return text.slice(0, room - 1).trimEnd() + "…";
}

/** Anything that can start, end or hide a line: control and format characters (zero-width, bidi), the line and paragraph separators. */
const INVISIBLE = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu;

/** Record text that goes into the start text: masked, invisible characters out, and one line, so a record can
 *  never add a line or a heading of its own to the operator session text. */
const line = (text: unknown, limit: number): string => oneLine(redact(String(text ?? "")).replace(INVISIBLE, " "), limit);

function section(title: string, body: string): string {
  return body ? `${title}\n${body}` : "";
}

/** The northstar lines and the fires, one line each, for the wikis in scope: the focus a session starts from. */
function focusSections(repo: Repo, wikis: string[]): { north: string[]; fires: string[]; hints: string[] } {
  const north: string[] = [];
  const fires: string[] = [];
  const hints: string[] = [];
  for (const w of wikis) {
    const v = focusView(repo, w);
    if (v.northstar) north.push(`[${w}] ${line(v.northstar, NORTHSTAR_MAX)}`);
    let shown = 0;
    v.fires.forEach((t, i) => {
      if (!t) return;
      shown++;
      fires.push(`[${w}] ${i + 1}. ${t.feature ? `${t.feature} ` : ""}${line(t.title, 160)}${t.status === "claimed" ? " (claimed)" : ""}`);
    });
    if (!shown && v.candidates.length && repo.wiki(w)?.kind === "repo") {
      hints.push(`${w}: no fires set; candidates ${v.candidates.slice(0, 3).map((c) => `${c.id} ${line(c.title, 70)}`).join("; ")}`);
    }
  }
  return { north, fires, hints };
}

// --- the mempm block ------------------------------------------------------------------------------

export type Entry = [id: string, date: string, text: string];
type MempmKey = (typeof MEMPM_KEYS)[number];
/** `cut` holds the entries the per-key maximum refused: a cut too, reported as one, and never printed in the JSON. `shown` is the
 *  `wiki/id` of every P entry, for the `full` listing that skips what the block already holds. */
export type Mempm = { P: Entry[]; X: Entry[]; M: Entry[]; cut?: Partial<Record<MempmKey, number>>; shown?: Set<string>; more?: Partial<Record<MempmKey, boolean>>; loaded?: string[] };

/** The day a record last changed, YYYY-MM-DD (its created day when `updated` is not a date), "" when neither is. */
const DAY = /^\d{4}-\d{2}-\d{2}/;
export const dayOf = (updated: string, created: string): string => (DAY.exec(updated) ?? DAY.exec(created))?.[0] ?? "";

/** The global wiki's rows at or under a stage, by tag index (never a scan): the stage first, then the number.
 *  `buckets` are the record buckets (tags.ts): R rule, M memory, E idea, C decision. A row is read without its body. */
function stagedRows(repo: Repo, buckets: string[], stage: number): { id: string; stage: number; text: string; tags: string[]; day: string; source: string; rev: number }[] {
  const tags = Array.from({ length: stage + 1 }, (_, i) => `stage:${i}`);
  const ids = repo.sql
    .exec(
      `SELECT id FROM record_tags WHERE wiki = 'global' AND tag IN (${tags.map(() => "?").join(",")}) AND kind IN (${buckets.map(() => "?").join(",")})${repo.vis("vis")}
        ORDER BY tag, CAST(substr(id, 2) AS INTEGER) LIMIT 300`,
      ...tags, ...buckets,
    )
    .toArray();
  const out = [];
  for (const r of ids) {
    const b = repo.brief("global", r["id"] as string);
    if (b) out.push({ id: b.id, stage: stageOf(b.tags) ?? 0, text: b.text, tags: b.tags, day: dayOf(b.updated, b.created), source: b.source, rev: b.rev });
  }
  return out;
}

/** The fewest characters one P entry takes printed (`["R1","2026-12-12","x"],`): the most entries a delivery of `budget` characters can hold. */
const ENTRY_MIN = 24;
/** What one P entry takes printed besides its text: the id, the date, the quotes, brackets and commas. */
const ENTRY_FIXED = 20;
/** How many stage-0 rules one delivery of `budget` characters needs to read: as many as could fit it, never a fixed count. The rules past
 *  them are counted and delivered by the next call (the cursor), so a stage 0 of any size is read a page at a time. */
export const readBound = (budget: number): number => Math.ceil(budget / ENTRY_MIN) + 1;

/** The live stage-0 rules the view reads, in number order, those numbered above `after`, at most `limit` of them and, when `room` is given,
 *  only as many as could fill `room` printed characters (one read per rule printed, never one per rule stored), and how many such rules
 *  there are in all: a rule past what was read is counted, and the next delivery starts after the last one this one carries. */
function stageZeroRules(repo: Repo, after: number, limit: number, room?: number): { rows: ReturnType<typeof stagedRows>; total: number } {
  const where = `${stageZeroWhere(repo)} AND CAST(substr(id, 2) AS INTEGER) > ?`;
  const ids = repo.sql.exec(`SELECT id FROM record_tags WHERE ${where} ORDER BY CAST(substr(id, 2) AS INTEGER) LIMIT ?`, after, limit).toArray();
  const rows = [];
  let size = 0;
  for (const r of ids) {
    if (room !== undefined && size > room) break;
    const b = repo.brief("global", r["id"] as string);
    if (!b) continue;
    rows.push({ id: b.id, stage: stageOf(b.tags) ?? 0, text: b.text, tags: b.tags, day: dayOf(b.updated, b.created), source: b.source, rev: b.rev });
    size += Math.min(b.text.length, 160 + AGENT_LABEL_MAX + 4) + ENTRY_FIXED;
  }
  const total = Number(repo.sql.exec(`SELECT COUNT(*) AS n FROM record_tags WHERE ${where}`, after).one()["n"]);
  return { rows, total };
}

/** The rules and memories for the wikis in scope. A session start carries the stage-0 rules, ALL of them, and the stage-0 memories
 *  (operator, 2026-12-11, shapa M68, job J275): stage 0 has no size cap, and one the list's maximum
 *  or the read bound leaves out stays owed to the session and the next calls push it (a device without a session is told by a cut note). Every other rule (principles, the repo's, the project's,
 *  staged, the rest of the global wiki) and every mistake loads on demand, not here. X stays empty. The `stage` argument widens the
 *  memories alone. The stage-0 rows are the operator's standing text for every authenticated device, so `baselineOn` (the global
 *  wiki exists) prints them even for a device whose wiki list leaves out `global` (`from.global` false). A baseline view reads no
 *  row it cannot read.
 *
 *  A reload (`from.reload`) is the lean set a context loss needs back: the stage-0 rules alone, no memories; every other record
 *  reaches the agent through the scoped load. The local engine's `bootstrap.build_mempm` is the twin. */
export function mempmOf(repo: Repo, baselineOn: boolean, stage: number, from: { reload?: boolean; after?: number; maxP?: number; room?: number } = {}): Mempm {
  const over = { P: 0, X: 0, M: 0 };
  const shown = new Set<string>();
  const out: Mempm = { P: [], X: [], M: [], cut: over, shown, loaded: [] };
  const reload = from.reload === true;
  const seen = new Set<string>();
  const put = (list: Entry[], key: string, id: string, day: string, text: string, max: number, rev = 0) => {
    if (seen.has(key)) return;
    const t = line(text, 160);
    if (!t) return;
    seen.add(key);
    if (list.length >= max) {
      over[list === out.P ? "P" : list === out.X ? "X" : "M"]++;
      return;
    }
    list.push([id, day, t]);
    if (list === out.P) {
      shown.add(key);
      out.loaded?.push(`${key}@${rev}`);
    }
  };
  // A rule an agent device wrote carries its label first, so the cut at 160 characters never hides who wrote it.
  const labelled = (r: { text: string; source: string }) => agentLabel(r.source) + r.text;
  if (baselineOn) {
    // The rules numbered above `after` (a delivery that continues an earlier one starts there), in number order: no rule is carried twice.
    const maxP = from.maxP ?? MEMPM_MAX.P;
    const zero = stageZeroRules(repo, from.after ?? 0, maxP, from.room);
    for (const r of zero.rows) put(out.P, `global/${r.id}`, r.id, r.day, labelled(r), maxP, r.rev);
    over.P += Math.max(0, zero.total - zero.rows.length); // a stage-0 rule the read bound left out: counted, never silent
  }
  if (!reload && baselineOn) for (const r of stagedRows(repo, ["M", "E", "C"], stage)) put(out.M, `global/${r.id}`, r.id, r.day, r.text, MEMPM_MAX.M);

  return out;
}

/** The characters written as a unicode escape in the block: the markup characters and the line and paragraph separators. */
const ESCAPED = new RegExp(`[<>&${String.fromCharCode(0x2028, 0x2029)}]`, "g");

/** The compact JSON of a mempm: key order P, X, M, no spaces. `<`, `>`, `&` and the two line separators are written as
 *  unicode escapes, so the text can hold no tag, and no string can end the block early: it stays one line of valid JSON. */
export function mempmJson(m: Mempm): string {
  const ordered = Object.fromEntries(MEMPM_KEYS.map((k) => [k, m[k]]));
  return JSON.stringify(ordered).replace(ESCAPED, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);
}

/** The block as printed: heading line, then the JSON. Entries are cut from the end until it fits `room`: memories
 *  first, then mistakes, principles last (every agent is meant to receive every principle). */
export function mempmBlock(m: Mempm, room: number): string {
  return fitMempm(m, room).block;
}

function fitMempm(m: Mempm, room: number): { block: string; kept: Record<MempmKey, number> } {
  const lists: Mempm = { P: [...m.P], X: [...m.X], M: [...m.M] };
  const size = () => MEMPM_HEAD.length + 1 + mempmJson(lists).length;
  while (size() > room) {
    const key = (["M", "X", "P"] as const).find((k) => lists[k].length);
    if (!key) return { block: "", kept: { P: 0, X: 0, M: 0 } };
    lists[key].pop();
  }
  return { block: `${MEMPM_HEAD}\n${mempmJson(lists)}`, kept: { P: lists.P.length, X: lists.X.length, M: lists.M.length } };
}

/** The line a cut prints, so a cut is never silent: the counts left out, then the calls that load them. The local engine prints
 *  the same shape with its own calls (`bootstrap.cut_note`; tests/test_parity.py holds the prefix, the words and the count format). */
export const MEMPM_CUT = "MEMPM CUT: left out ";
const CUT_WORDS = { P: "rules", X: "mistakes", M: "memories" } as const;
const CUT_CALLS = { P: '`search` {types:["rule"]}', X: '`search` {types:["issue"]}', M: '`search` {types:["memory"]}' } as const;

export function cutNote(left: Record<MempmKey, number>, more: Partial<Record<MempmKey, boolean>> = {}): string {
  const keys = MEMPM_KEYS.filter((k) => left[k] > 0);
  if (!keys.length) return "";
  // A `+` after a count says it is a floor: the read stopped at its bound and more exist.
  const counts = keys.map((k) => `${left[k]}${more[k] ? "+" : ""} ${CUT_WORDS[k]} (${k})`).join(", ");
  return `${MEMPM_CUT}${counts}; not shown above. Load them: ${keys.map((k) => CUT_CALLS[k]).join(", ")}.`;
}

/** The block and the cut note that fit `room` together; the note is "" when nothing was left out, and stays when no entry fits. */
export function mempmSection(m: Mempm, room: number): { block: string; note: string; kept: Record<MempmKey, number> } {
  const left = (kept: Record<MempmKey, number>) =>
    cutNote({ P: m.P.length - kept.P + (m.cut?.P ?? 0), X: m.X.length - kept.X + (m.cut?.X ?? 0), M: m.M.length - kept.M + (m.cut?.M ?? 0) }, m.more);
  let fit = fitMempm(m, room);
  let note = left(fit.kept);
  if (note && fit.block) {
    // The note takes room too and grows as more is cut: reserve what it needs, refit, reserve again until it fits.
    let reserve = note.length + 1;
    for (;;) {
      fit = fitMempm(m, room - reserve);
      note = left(fit.kept);
      if (note.length + 1 <= reserve || !fit.block) break;
      reserve = note.length + 1;
    }
  }
  return { block: fit.block, note, kept: fit.kept };
}

/** A composed text, the stage-0 rules it carries (`wiki/id@rev`), the skills it named, how many stage-0 rules it LEFT OUT, and the number of
 *  the last stage-0 rule it carries (`cursor`; the number it started after when it carries none): a delivery with `cut` above 0 is not a
 *  complete one, and the store keeps the rest owed from the cursor (J319). */
export type Composed = { text: string; loaded: string[]; skills: string[]; cut: number; cursor: number };
/** What one P entry takes printed (escapes included), and its comma. */
const entryLen = (e: Entry): number => mempmJson({ P: [e], X: [], M: [] }).length - mempmJson({ P: [], X: [], M: [] }).length + 1;

/** The call that loads the next page of a start (a MORE line names it): the arguments that make the same text again, then the cursor. */
function nextCall(opts: { wiki?: string; budget: number; stage?: number; reload?: ReloadWhy; full?: boolean }, cursor: string): string {
  const args = [
    ...(opts.reload ? [`reload: true`, `trigger: "${opts.reload}"`] : []), ...(opts.full ? ["full: true"] : []),
    ...(opts.wiki ? [`wiki: "${opts.wiki}"`] : []), ...(opts.stage ? [`stage: ${opts.stage}`] : []),
    ...(opts.budget !== LIMITS.instructionsBudget.default ? [`budget: ${opts.budget}`] : []), cursor,
  ];
  return `session_start {${args.join(", ")}}`;
}
/** A stage-0 rule's number: the order the list is read in. */
const ruleNo = (id: string): number => Number(id.slice(1)) || 0;
/** The rule ids a reload cursor may name (`after`). */
export const AFTER_RE = /^R\d{1,9}$/;

export function composeInstructions(
  repo: Repo, d: Device, opts: { wiki?: string; budget: number; full?: boolean; stage?: number; reload?: ReloadWhy; text?: string; gate?: boolean; scopes?: string[]; past?: number; page?: number; after?: string },
): Composed & { pages?: number } {
  needScope(d, "read");
  const { min, max } = LIMITS.instructionsBudget;
  if (opts.budget < min || opts.budget > max) fail("invalid", `budget must be between ${min} and ${max} characters`);
  if (opts.stage !== undefined && (!Number.isInteger(opts.stage) || opts.stage < 0 || opts.stage > STAGE_MAX)) fail("invalid", `stage must be a whole number from 0 to ${STAGE_MAX}`);
  if (opts.wiki !== undefined) {
    if (!wikiAllowed(d, opts.wiki)) fail("forbidden", `this device may not use wiki ${opts.wiki}`);
    if (!repo.wiki(opts.wiki)) fail("not_found", `no wiki ${opts.wiki}`);
  }
  // A baseline device reads stage 0 and nothing above it, whatever it asks for. So does a device whose wiki list
  // leaves out `global`: only stage 0 of the global wiki is exempt from the list, the stages above it are not.
  // The repo's node says where it sits in the hierarchy and how much of the global wiki it reads (`global_access`).
  const nodes = opts.wiki !== undefined ? readNodes(repo.sql) : [];
  const here = nodes.find((n) => n.key === opts.wiki);
  const limit = here?.globalAccess ?? null;
  const asked = repo.baseline || !wikiAllowed(d, "global") ? 0 : (opts.stage ?? 0);
  const stage = limit === null ? asked : Math.min(asked, limit);
  const baseline = repo.baseline;
  const write = baseline ? WRITE_BASELINE : WRITE_FULL;
  const visible = repo.wikis().filter((w) => wikiAllowed(d, w.key) && (opts.wiki === undefined || w.key === opts.wiki || w.key === "global"));
  const hasGlobal = visible.some((w) => w.key === "global");
  // records no scope brings: a count the start prints, so nothing is silently missing
  const counts = visible.map((w) => unscopedCount(repo, w.key));
  const unscoped = counts.reduce((n, c) => n + c.n, 0);
  const unscopedLine = unscoped > 0 ? `${UNSCOPED_NOTE.replace("{n}", `${unscoped}${counts.every((c) => c.exact) ? "" : "+"}`)}\n` : "";

  // A reload is the lean text: the focus, the rules a task needs (stage 0, principles, this repo's, the project's own), the names
  // of the skills the task text matches, the gate and the write-back line. It is logged by the store with `loaded`.
  const reload = opts.reload;
  const pushed = reload === "start" || reload === "rules" || reload === "rest";
  const budget = reload ? Math.min(opts.budget, pushed ? FRESH_BUDGET : RELOAD_BUDGET) : opts.budget;
  // An asked reload (`task`, `compact`) is paged: its stage-0 rules past the lean budget follow on the next call, named by the rule they start after.
  const pagedReload = reload === "task" || reload === "compact";
  const page = opts.page ?? 1;
  if (!Number.isInteger(page) || page < 1) fail("invalid", "page must be a whole number from 1");
  if (opts.after !== undefined && (!pagedReload || !AFTER_RE.test(opts.after))) fail("invalid", "after continues an asked reload (reload: true) and names a rule id such as R12");
  if (page > 1 && !(opts.full && !reload)) fail("invalid", "page continues a start that has pages: full: true, or a role or service start");
  if (opts.after !== undefined) {
    const from = ruleNo(opts.after);
    const mem = mempmOf(repo, repo.wiki("global") !== null, stage, { reload: true, after: from, maxP: readBound(RELOAD_BUDGET), room: RELOAD_BUDGET });
    const left = mem.P;
    const lead = `${RELOAD_HEAD.replace("{trigger}", reload!)}\n\nThe rest of the standing rules (the ones after ${opts.after}); apply them with the ones you already hold.`;
    const room = RELOAD_BUDGET - lead.length - MEMPM_HEAD.length - 320; // the heading, the JSON braces and the MORE line
    const take: Entry[] = [];
    let used = 0;
    for (const e of left) {
      const n = entryLen(e); // as printed: a `<`, `>` or `&` is a six-character escape
      if (used + n > room && take.length) break;
      take.push(e);
      used += n;
    }
    const over = mem.cut?.P ?? 0;
    const rest = left.length - take.length + over;
    const last = take.length ? take[take.length - 1]![0] : opts.after;
    const more = !rest ? "" : opts.gate
      ? moreFollows(rest) // a device with a session is pushed the rest on its next calls
      : `${MEMPM_MORE}${rest} more rule${rest !== 1 ? "s" : ""} (P); load the next: ${nextCall({ ...(opts.wiki ? { wiki: opts.wiki } : {}), budget: opts.budget, ...(opts.stage ? { stage: opts.stage } : {}), reload }, `after: "${last}"`)}.`;
    return {
      text: [lead, `${MEMPM_HEAD}\n${mempmJson({ P: take, X: [], M: [] })}`, more].filter(Boolean).join("\n\n"),
      loaded: (mem.loaded ?? []).slice(0, take.length), skills: [], cut: rest, cursor: ruleNo(last), pages: 1,
    };
  }
  const names = reload && opts.text ? matchTask(repo, d, opts.text, opts.wiki).map((m) => m.name).filter((n) => /^[a-z0-9][a-z0-9-]{0,63}$/.test(n)) : [];
  const parts: string[] = [];
  const head = reload ? `${RELOAD_HEAD.replace("{trigger}", reload)}\n\n${section("PRECEDENCE", PRECEDENCE)}` : section("PRECEDENCE", PRECEDENCE);
  // What this device is held to, said after the gate line: the enforced skill gate (agent devices) and the owner's profile (none by default).
  const policy = `${opts.gate ? `${SKILL_GATE_ENFORCED}\n` : ""}${d.profile ? `${profileLine(d.profile)}\n` : ""}`;
  const tail = reload
    ? `${names.length ? `${RELOAD_SKILLS.replace("{names}", names.join(", "))}\n` : ""}${RELOAD_KEEP}\n${SCOPE_NOTE}\n${opts.scopes ? `${scopesLine(opts.scopes)}\n` : ""}${unscopedLine}${SKILL_GATE}\n${policy}${write}`
    : `${RELOAD_LINE}\n${SCOPE_NOTE}\n${unscopedLine}${SKILL_GATE}\n${policy}${write}`;
  let room = budget - head.length - tail.length - 8;
  // Each section gets a share of what is left after the fixed text, so one long note cannot
  // starve the focus and the mempm (they keep at least a fifth).
  const total = Math.max(0, room);
  const place = (text: string) => {
    parts.push(text);
    room -= text.length + 2;
  };
  const add = (text: string, share = 1) => {
    const cap = Math.min(room, Math.floor(total * share));
    if (!text || cap < 40) return;
    const clipped = clip(text, cap);
    if (clipped) place(clipped);
  };

  // The focus first: the northstar, then the fires, one line each (global first, then the wikis in scope).
  const scope = [...visible].sort((a, b) => Number(b.key === "global") - Number(a.key === "global")).map((w) => w.key);
  const focus = focusSections(repo, scope);
  add(section("NORTHSTAR", fit(focus.north, Math.max(0, Math.floor(total * 0.1)))), 0.1);
  if (focus.fires.length) add(section("FIRES (ranked; `focus` shows a fire's jobs and tasks)", fit(focus.fires, Math.max(0, Math.floor(total * 0.15)))), 0.15);
  if (reload) {
    // nothing about unset fires in a reload
  } else if (!focus.north.length && !focus.fires.length) {
    // Only a device that may set the focus is told how; a baseline device may not, so it is not pointed at the tool.
    const how = baseline ? "" : " Set them with `focus_set`.";
    add(`NORTHSTAR AND FIRES\nNone are set.${how}` + (focus.hints.length ? `\n${focus.hints.join("\n")}` : ""), 0.1);
  } else if (focus.hints.length) {
    add(section("FIRES NOT SET", focus.hints.join("\n")), 0.05);
  }

  // Where this repo sits: its path in the tree, its type and its siblings (a sibling a baseline device may not read is left out).
  if (here && !reload) {
    const hidden = repo.hiddenWikis();
    const siblings = nodes.filter((n) => n.key !== here.key && sameGroup(n.path, here.path) && here.path.length > 0 && !hidden.includes(n.key) && wikiAllowed(d, n.key)).map((n) => n.key).sort();
    const where = hierarchyLine(here.path, here.key, here.type, siblings);
    const text = clip(line(where, 400), room);
    if (text) place(text);
  }

  // The mempm: principles, mistakes and memories, each id, date and one line. The ids open with `get`.
  const past = opts.past ?? 0;
  const mem = mempmOf(repo, repo.wiki("global") !== null, stage, { ...(reload ? { reload: true } : {}), after: past, maxP: readBound(budget), room: budget });
  const shown = mem.shown ?? new Set<string>();
  let loaded: string[] = [];
  let cut = mem.cut?.P ?? 0;
  let cursor = past;
  if (mem.P.length || mem.X.length || mem.M.length) {
    // A delivery keeps room for its MORE line, so a baseline that does not fit goes on the next call, never cut: a device with a session is
    // pushed it, any other asks for the next page of an asked reload.
    const pushesRest = opts.gate === true;
    const cap = Math.min(room, Math.floor(total * MEMPM_SHARE)) - (pagedReload || pushesRest ? MORE_ROOM : 0);
    const fitted = mempmSection(mem, Math.max(0, cap));
    const { block, kept } = fitted;
    let note = fitted.note;
    if (block) {
      place(block);
      loaded = (mem.loaded ?? []).slice(0, kept.P);
      if (kept.P > 0) cursor = ruleNo(mem.P[kept.P - 1]![0]);
    }
    cut = mem.P.length - kept.P + (mem.cut?.P ?? 0);
    const rest = mem.P.length - kept.P + (mem.cut?.P ?? 0); // the rules this delivery printed no line for, because the read stopped at what could fill it, are still to come
    if (pushesRest && cut > 0) {
      // stage-0 rules left out stay owed to the session (`cut` counts the ones a maximum refused too): say they follow; mistakes and memories are still cut and counted
      const xm = cutNote({ P: 0, X: mem.X.length - kept.X + (mem.cut?.X ?? 0), M: mem.M.length - kept.M + (mem.cut?.M ?? 0) });
      note = [xm, moreFollows(cut)].filter(Boolean).join("\n");
    } else if (pagedReload && rest > 0) {
      const last = kept.P > 0 ? mem.P[kept.P - 1]![0] : "R0";
      note = [`${MEMPM_MORE}${rest} more rule${rest !== 1 ? "s" : ""} (P) of the stage-0 rules; load the next: ${nextCall({ ...(opts.wiki ? { wiki: opts.wiki } : {}), budget: opts.budget, ...(opts.stage ? { stage: opts.stage } : {}), reload }, `after: "${last}"`)}.`].filter(Boolean).join("\n");
    }
    if (note) place(note);
  }
  if (!reload) add(FETCH_NOTE);

  if (hasGlobal && !reload) {
    add(section("OPERATOR'S SESSION INSTRUCTIONS", noteBody(repo, "session-instructions")), 0.25);
    add(section("OPERATOR'S STYLE", noteBody(repo, "response-style")), 0.1);
  }

  // The rules not in the mempm and the other live features only when asked for: `full`. Every one is delivered: what does not fit the room this
  // start has goes on the next page (the scoped load's own page size), and a MORE line names the call that loads it (J319).
  let pageCount = 1;
  if (opts.full && !reload) {
    type Item = { group: "RULES" | "LIVE FEATURES"; line: string };
    const items: Item[] = [];
    // Rules come from the global wiki, plus the wiki the request names: not from every wiki.
    for (const w of visible) {
      if (w.key !== "global" && w.key !== opts.wiki) continue;
      for (const r of repo.live(w.key, ["R"])) {
        if (shown.has(`${w.key}/${r.id}`)) continue; // already in the mempm
        items.push({ group: "RULES", line: `${w.key === "global" ? "" : `${w.key}/`}${r.id} ${line((r.data as Data)["summary"], 160)}` });
      }
    }
    for (const w of visible) {
      if (w.key === "global") continue;
      for (const f of ledgerTree(repo, w.key)) {
        if (f.type !== "feature") continue;
        const open = f.children.length;
        const by = line(f.claimed_by, 64);
        items.push({ group: "LIVE FEATURES", line: `${w.key}/${f.id} ${line(f.title, LIMITS.title)}${by ? ` [claimed by ${by}]` : ""}${open ? ` (${open} open ${open === 1 ? "job" : "jobs"})` : ""}` });
      }
    }
    // a section heading costs its line on each page that holds the group: the room keeps 40 characters for the two
    const pages = packPages(items, (i) => i.line.length + 1, Math.max(0, room - MORE_ROOM - 40), FULL_PAGE_CHARS - MORE_ROOM - 40);
    pageCount = pages.length;
    if (page > pageCount) fail("invalid", `page ${page}: this start has ${pageCount} page${pageCount !== 1 ? "s" : ""}`);
    const mine = pages[page - 1] ?? [];
    const sections = (["RULES", "LIVE FEATURES"] as const).map((g) => section(g, mine.filter((i) => i.group === g).map((i) => i.line).join("\n"))).filter(Boolean);
    const left = pages.slice(page).reduce((n, pg) => n + pg.length, 0);
    const more = left ? `${FULL_MORE}${left} entr${left !== 1 ? "ies" : "y"} on ${pageCount - page} more page${pageCount - page !== 1 ? "s" : ""}; load the next: ${nextCall({ ...(opts.wiki ? { wiki: opts.wiki } : {}), budget: opts.budget, ...(opts.stage ? { stage: opts.stage } : {}), full: true }, `page: ${page + 1}`)}.` : "";
    if (page > 1) return { text: [`FULL START, page ${page} of ${pageCount}: the rules and live features that follow the start text.`, ...sections, more].filter(Boolean).join("\n\n"), loaded: [], skills: names, cut: 0, cursor: past, pages: pageCount };
    for (const sec of sections) place(sec);
    if (more) place(more);
  }

  const text = [head, ...parts, tail].join("\n\n");
  // Text cut at its end by the budget (the parts are sized to fit it, so this is a guard) leaves no sure account of what it carried.
  if (text.length > budget) return { text: clip(text, budget), loaded: [], skills: names, cut: Math.max(cut, 1), cursor: past };
  return { text, loaded, skills: names, cut, cursor, ...(pageCount > 1 ? { pages: pageCount } : {}) };
}
