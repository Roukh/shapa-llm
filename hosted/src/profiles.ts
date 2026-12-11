// Device profiles: a NARROWING of one device, set by the owner (owner key and a one-time code) and never by default. A device with
// no profile has everything its reach and scopes give it (operator, 2026-12-10: unified access). A profile can only take away: a
// tool allow and deny list, the record kinds the device may write, the wikis it may use (inside the device's own list) and an
// hourly cap on writes. The table of built-in profiles, the tool names and the limits are one JSON file, `device-profiles.json`,
// whose canonical copy is `shapa/assets/device-profiles.json` (tests/test_parity.py holds the two equal; `shapa/profiles.py` is
// the Python reader and validates what the operator types the way this does).

import table from "./device-profiles.json";
import { WIKI_KEY_RE } from "./records.js";
import type { Bucket } from "./tags.js";

export interface Profile {
  name: string;
  /** The tools the device may call (null: every tool), minus `tools_deny`. A tool name is an MCP tool; a REST route uses the nearest tool's name (`opOf` in store.ts). */
  tools_allow: string[] | null;
  tools_deny: string[];
  /** The kinds of record it may write, as the tag index names them (null: every kind). */
  kinds: string[] | null;
  /** The wikis it may use, inside the device's own list (null: no further limit). */
  wikis: string[] | null;
  /** Writes an hour, counted in the Durable Object (null: no cap; 0: none). */
  writes_per_hour: number | null;
}

export const TOOL_NAMES: readonly string[] = table.tools;
export const WRITE_TOOLS: readonly string[] = table.write_tools;
export const PROFILE_KINDS: readonly string[] = table.kinds;
export const MAX_WRITES_PER_HOUR: number = table.max_writes_per_hour;
export const PRESETS: Readonly<Record<string, Omit<Profile, "name">>> = table.profiles;
const FIELDS = ["tools_allow", "tools_deny", "kinds", "wikis", "writes_per_hour"] as const;
const NAME_RE = /^[a-z0-9][a-z0-9_-]{0,31}$/;

/** What a stored record is called in a profile's `kinds`: ideas and decisions are their own kinds here, though the tag index counts them as memories. */
export const KIND_OF_BUCKET = { R: "rule", M: "memory", E: "idea", C: "decision", I: "issue", S: "skill", D: "document", T: "task", J: "job", F: "feature", N: "note" } as const satisfies Record<Bucket, string>;

export const isWriteTool = (tool: string): boolean => WRITE_TOOLS.includes(tool);

const names = (field: string, v: unknown, known: readonly string[]): string[] | string => {
  if (!Array.isArray(v) || v.length > known.length) return `${field} must be a list of at most ${known.length} names`;
  if (new Set(v).size !== v.length) return `${field} names one entry twice`;
  const bad = v.find((x) => typeof x !== "string" || !known.includes(x));
  if (bad !== undefined) return `${field}: unknown ${JSON.stringify(String(bad).slice(0, 40))}; known: ${known.join(", ")}`;
  return v as string[];
};

/** The profile as stored (every field present), or the reason it is refused. The same rules as `shapa/profiles.py` `validate`. */
export function checkProfile(raw: unknown): Profile | string {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return "a profile is an object";
  const p = raw as Record<string, unknown>;
  const extra = Object.keys(p).find((k) => k !== "name" && !(FIELDS as readonly string[]).includes(k));
  if (extra !== undefined) return `unknown profile field ${JSON.stringify(extra.slice(0, 40))}`;
  if (typeof p["name"] !== "string" || !NAME_RE.test(p["name"])) return "name must be 1 to 32 lower-case letters, digits, - or _";
  const out: Profile = { name: p["name"], tools_allow: null, tools_deny: [], kinds: null, wikis: null, writes_per_hour: null };
  if (p["tools_allow"] !== undefined && p["tools_allow"] !== null) {
    const r = names("tools_allow", p["tools_allow"], TOOL_NAMES);
    if (typeof r === "string") return r;
    out.tools_allow = r;
  }
  if (p["tools_deny"] !== undefined) {
    const r = names("tools_deny", p["tools_deny"], TOOL_NAMES);
    if (typeof r === "string") return r;
    out.tools_deny = r;
  }
  if (p["kinds"] !== undefined && p["kinds"] !== null) {
    const r = names("kinds", p["kinds"], PROFILE_KINDS);
    if (typeof r === "string") return r;
    out.kinds = r;
  }
  const w = p["wikis"];
  if (w !== undefined && w !== null) {
    if (!Array.isArray(w) || w.length > 100 || !w.every((x) => typeof x === "string" && WIKI_KEY_RE.test(x))) return "wikis must be null or a list of at most 100 wiki keys";
    out.wikis = [...new Set(w as string[])].sort();
  }
  const cap = p["writes_per_hour"];
  if (cap !== undefined && cap !== null) {
    if (typeof cap !== "number" || !Number.isInteger(cap) || cap < 0 || cap > MAX_WRITES_PER_HOUR) return `writes_per_hour must be null or a whole number from 0 to ${MAX_WRITES_PER_HOUR}`;
    out.writes_per_hour = cap;
  }
  return out;
}

/** A built-in profile with the owner's overrides laid over it, or the reason it is refused. */
export function resolveProfile(name: string, overrides: Record<string, unknown> = {}): Profile | string {
  const preset = Object.hasOwn(PRESETS, name) ? PRESETS[name] : undefined;
  if (!preset) return `no profile ${JSON.stringify(name.slice(0, 40))}; the built-in ones are ${Object.keys(PRESETS).sort().join(", ")}`;
  return checkProfile({ ...preset, ...overrides, name });
}

/** What the owner sends: `{name, ...overrides}`, the name of a built-in profile and the fields that replace its own. */
export function fromSpec(spec: unknown): Profile | string {
  if (typeof spec !== "object" || spec === null || Array.isArray(spec)) return "a profile is an object with a name";
  const { name, ...rest } = spec as Record<string, unknown>;
  return typeof name === "string" ? resolveProfile(name, rest) : "a profile needs a name";
}

/** Whether a profile (null: none) lets the device call this tool. Denied wins over allowed. */
export function toolAllowed(p: Profile | null, tool: string): boolean {
  if (p === null) return true;
  if (p.tools_deny.includes(tool)) return false;
  return p.tools_allow === null || p.tools_allow.includes(tool);
}

/** The record kinds a profile lets a device write, or null for every kind. */
export const profileKinds = (p: Profile | null): ReadonlySet<string> | null => (p === null || p.kinds === null ? null : new Set(p.kinds));

/** The wikis a device may use once its profile is applied: the intersection of its own list and the profile's. */
export function narrowWikis(own: string[] | null, p: Profile | null): string[] | null {
  if (p === null || p.wikis === null) return own;
  return own === null ? [...p.wikis] : own.filter((w) => p.wikis!.includes(w));
}
