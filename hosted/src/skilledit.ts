// An agent (baseline reach) device edits a skill: the edit writes a NEW version of it, tagged skill, skill:NAME,
// v:N+1 and status:active, and the version it replaced becomes `previous`, so the operator rolls back with
// `shapa skill activate NAME N` (T123). Nothing here edits a stored version in place.
//
// The skill FILES are the source of truth for a skill the mirror wrote (`source` `mirror:<hash>`): such a skill is
// refused here, naming the file to edit instead. The stage-0 budget and the personal-data gate apply to the new
// version exactly as to any other write, and `skill_match` and the session start read ACTIVE versions only, so what
// this writes is what every agent reads next.

import { randomHex, type Device } from "./devices.js";
import { fail } from "./errors.js";
import { budgetProblem } from "./gates.js";
import type { Patched } from "./ledger.js";
import { piiGate } from "./piigate.js";
import { AGENT_SOURCE_PREFIX, Invalid, SKILL_TAG, buildData, normTags, nowIso, oneLine, type Normalized, type PatchIn } from "./records.js";
import { stampAfter, toNormalized, toWire, type Repo, type Stored } from "./repo.js";
import { DESCRIPTION_MAX, compose, headOf, splitSkill, toVersion } from "./skills.js";

/** Versions of one skill an agent may pile up before the operator has to prune. */
export const MAX_SKILL_VERSIONS = 100;
/** The most an agent-written skill body may hold, in bytes (256 KB; the operator's mirrored files keep the document's 1 MB). */
export const AGENT_SKILL_BODY_MAX = 256 * 1024;

const sameTags = (a: readonly string[], b: readonly string[]): boolean => a.length === b.length && a.every((t) => b.includes(t));

export function agentEditSkill(repo: Repo, d: Device, wiki: string, rec: Stored, p: PatchIn): Patched {
  const head = headOf(rec.tags);
  if (!head) fail("invalid", `${rec.id} carries the skill tag without a valid skill:NAME, v:N and status: set: the operator repairs it`);
  const { name } = head;
  // Every version of the skill, read from the tag index and the `source` field (no body is loaded).
  const rows = repo.raw.sql
    .exec(
      `SELECT id, tags, COALESCE(json_extract(data, '$.source'), '') AS source FROM records
        WHERE wiki = ? AND kind = 'D' AND deleted = 0 AND EXISTS (SELECT 1 FROM json_each(records.tags) WHERE value = ?)`,
      wiki, `skill:${name}`,
    )
    .toArray()
    .flatMap((r) => {
      const h = headOf(JSON.parse(r["tags"] as string) as string[]);
      return h ? [{ id: r["id"] as string, source: String(r["source"] ?? ""), version: h.version, status: h.status }] : [];
    });
  if (rows.some((r) => r.source.startsWith("mirror:")) || String(rec.data["source"] ?? "").startsWith("mirror:")) {
    fail("forbidden", `skill ${name} is mirrored from a SKILL.md file, which is the source of truth: edit that file (the skills library's SKILL.md for ${name}, or <repo wiki>/skills/${name}/SKILL.md) and run \`shapa skill mirror\`; no device edits it here`);
  }
  const top = Math.max(0, ...rows.filter((r) => r.status === "active").map((r) => r.version));
  if (head.status !== "active" || head.version !== top) fail("invalid", `edit the active version of ${name} (v${top}): ${rec.id} is v${head.version} (${head.status})`);
  if (p.base_rev !== undefined && p.base_rev !== rec.rev) fail("conflict", `${rec.id} is at rev ${rec.rev}, not ${p.base_rev}`, { current: toWire(rec) });
  const extra = (["summary", "title", "alias", "parent", "git_ref", "mime"] as const).filter((f) => p[f] !== undefined);
  if (extra.length) fail("invalid", `a skill is edited through body only (the SKILL.md text); ${extra.join(", ")} cannot be set`);
  if (p.tags !== undefined && !sameTags(normTags(p.tags), rec.tags)) fail("forbidden", "a skill's tags (name, version, status) are the engine's: send body only");
  if (p.body === undefined) fail("invalid", "nothing to update: send body, the new SKILL.md text (frontmatter name and description, then the text)");
  // An agent's edit goes live at once, so its size is capped well under the 1 MB a document may hold (checked on what was sent, before any parsing).
  if (new TextEncoder().encode(p.body).length > AGENT_SKILL_BODY_MAX) fail("invalid", `a skill body written by a device is at most ${AGENT_SKILL_BODY_MAX / 1024} KB (the operator's skill files may be larger)`);
  if (rows.length >= MAX_SKILL_VERSIONS) fail("conflict", `${name} already holds ${rows.length} versions: the operator prunes old ones before a device adds more`);

  const old = toVersion(rec)!;
  const parsed = splitSkill(p.body);
  const given = parsed.fields["name"];
  if (given !== undefined && given !== name) fail("invalid", `the frontmatter name must be ${name}: an edit cannot rename a skill`);
  const described = parsed.fields["description"];
  if (described !== undefined && Array.from(described).length > DESCRIPTION_MAX) fail("invalid", `the description is at most ${DESCRIPTION_MAX} characters`);
  const description = oneLine(described ?? old.description, DESCRIPTION_MAX);
  if (!description) fail("invalid", "a skill needs a one-line description (frontmatter `description:`)");
  if (!parsed.body) fail("invalid", "a skill needs text after its frontmatter");
  const text = compose(name, description, parsed.body);
  if (new TextEncoder().encode(text).length > AGENT_SKILL_BODY_MAX) fail("invalid", `a skill body written by a device is at most ${AGENT_SKILL_BODY_MAX / 1024} KB`);
  if (text === compose(name, old.description, old.body)) return { record: toWire(rec), unchanged: true };

  const version = Math.max(...rows.map((r) => r.version)) + 1;
  const carried = rec.tags.filter((t) => t !== SKILL_TAG && !t.startsWith("skill:") && !t.startsWith("v:") && !t.startsWith("status:"));
  const tags = normTags([SKILL_TAG, `skill:${name}`, `v:${version}`, "status:active", ...carried]);
  piiGate([text, description], tags);

  const id = repo.allocId(wiki, "D");
  const alias = `skill:${name}.v${version}`;
  let built;
  try {
    built = buildData("D", id, { title: `${name} v${version}`, body: text, alias: repo.aliasHolder(wiki, alias) ? "" : alias, mime: "text/markdown", source: AGENT_SOURCE_PREFIX + d.name });
  } catch (e) {
    if (e instanceof Invalid) fail("invalid", e.message);
    throw e;
  }
  const ts = nowIso();
  const next: Normalized = { id, uid: randomHex(16), kind: "D", created: ts, updated: ts, deleted: false, alias: built.alias, data: built.data, tags, links: [] };
  // The version it replaces steps aside first, so the baseline budget counts only the new description (an inactive version costs none).
  repo.save(wiki, { ...toNormalized(rec), tags: normTags(rec.tags.map((t) => (t === "status:active" ? "status:previous" : t))), updated: stampAfter(rec.updated) }, d.name, rec);
  const over = budgetProblem(repo, wiki, next);
  if (over) fail("invalid", over);
  const saved = repo.save(wiki, next, d.name, null);
  return { record: toWire(saved), notice: `${name} v${version} is now active; v${head.version} is previous (the operator rolls back with \`shapa skill activate ${name} ${head.version}\`)` };
}
