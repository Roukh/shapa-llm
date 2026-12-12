// Durable Object SQLite schema. One object (name "main") is the single writer, so a global
// `rev` counter plus per-wiki id counters need no merge engine. Additive migrations only.

import { dropResearchMarkers, rebuildRelations, quarantineLegacyStage } from "./relations.js";

export const SCHEMA_VERSION = 1;
/** Meta key: set once the relation index (record_tags, record_links, tag_counts) and the reach column are built. */
export const RELATIONS_KEY = "relations_v1";
/** Meta key: set once `base_vis` and the relation index were rebuilt for the notes' access marker (a note is visible to a baseline device only with `stage:0`). */
export const NOTE_ACCESS_KEY = "note_access_v1";
/** Meta key: set once `base_vis` and the relation index were rebuilt for the skills' access rule (a baseline device sees every ACTIVE skill version, not only stage 0). */
export const SKILL_ACCESS_KEY = "skill_access_v1";
/** Meta key: set once `base_vis` and the relation index were rebuilt for the global wiki's live issues (a baseline device reads them). */
export const ISSUE_ACCESS_KEY = "issue_access_v1";
/** Meta key: set once the access marker `stage:0` was taken off every stored note under `research/` (research is never a baseline device's). */
export const RESEARCH_MARKER_KEY = "research_marker_v1";

const DDL: string[] = [
  `CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)`,
  `CREATE TABLE IF NOT EXISTS wikis (
     key TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
     origin TEXT NOT NULL DEFAULT '', created TEXT NOT NULL)`,
  `CREATE TABLE IF NOT EXISTS counters (
     wiki TEXT NOT NULL, kind TEXT NOT NULL, next INTEGER NOT NULL,
     PRIMARY KEY (wiki, kind)) WITHOUT ROWID`,
  `CREATE TABLE IF NOT EXISTS records (
     seq INTEGER PRIMARY KEY AUTOINCREMENT,
     wiki TEXT NOT NULL, id TEXT NOT NULL, uid TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL,
     created TEXT NOT NULL, updated TEXT NOT NULL,
     rev INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
     device TEXT NOT NULL DEFAULT '', alias TEXT NOT NULL DEFAULT '',
     data TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '[]', links TEXT NOT NULL DEFAULT '[]',
     UNIQUE (wiki, id))`,
  `CREATE INDEX IF NOT EXISTS records_rev ON records (wiki, rev)`,
  `CREATE INDEX IF NOT EXISTS records_kind ON records (wiki, kind, deleted)`,
  // A uid is the identity of a record and is stored under exactly one id per wiki (tombstones keep theirs).
  `CREATE UNIQUE INDEX IF NOT EXISTS records_uid ON records (wiki, uid) WHERE uid != ''`,
  `CREATE UNIQUE INDEX IF NOT EXISTS records_alias ON records (wiki, alias) WHERE alias != '' AND deleted = 0`,
  `CREATE INDEX IF NOT EXISTS records_alias_any ON records (alias) WHERE alias != ''`,
  // An agent device's deletes in the last hour (its hourly cap counts tombstones by device).
  `CREATE INDEX IF NOT EXISTS records_tombs ON records (device, updated) WHERE deleted = 1`,
  // `get` by id across wikis: without it the lookup scans every record.
  `CREATE INDEX IF NOT EXISTS records_id_any ON records (id)`,
  // Full-text index over live records only; rowid = records.seq. Columns: title/summary, body, tags, ids.
  `CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(summary, body, tags, ident, tokenize = 'unicode61')`,
  `CREATE TABLE IF NOT EXISTS devices (
     id TEXT PRIMARY KEY, name TEXT NOT NULL, scopes TEXT NOT NULL, wikis TEXT,
     token_hash TEXT NOT NULL DEFAULT '', source TEXT NOT NULL,
     created TEXT NOT NULL, last_seen TEXT NOT NULL DEFAULT '', revoked TEXT)`,
  `CREATE TABLE IF NOT EXISTS attempts (ip TEXT NOT NULL, ts INTEGER NOT NULL)`,
  // The writes of a device with a profile that caps them (profiles.ts): one row per write attempt, kept an hour, so the count
  // is exact over a sliding hour and never more than the cap (a refused attempt writes no row).
  `CREATE TABLE IF NOT EXISTS write_log (device TEXT NOT NULL, ts INTEGER NOT NULL, n INTEGER NOT NULL DEFAULT 1)`,
  `CREATE INDEX IF NOT EXISTS write_log_dev ON write_log (device, ts)`,
  `CREATE INDEX IF NOT EXISTS attempts_ip ON attempts (ip, ts)`,
  // The second factor: one row. `seed` is the active seed and `pending` one awaiting its first code, each AES-GCM sealed
  // (totp.ts); `last_step` is the newest time step ever accepted, so a code is used once.
  `CREATE TABLE IF NOT EXISTS totp (
     id INTEGER PRIMARY KEY CHECK (id = 1), seed TEXT NOT NULL DEFAULT '', pending TEXT NOT NULL DEFAULT '',
     last_step INTEGER NOT NULL DEFAULT 0, updated TEXT NOT NULL)`,
  // The redirect hosts the owner approved on the consent page (consent.ts): one is asked for once, then remembered.
  `CREATE TABLE IF NOT EXISTS approved_hosts (host TEXT PRIMARY KEY, ts TEXT NOT NULL) WITHOUT ROWID`,
  // The audit log (audit.ts), 90 days.
  `CREATE TABLE IF NOT EXISTS device_events (
     id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, device TEXT NOT NULL, event TEXT NOT NULL,
     ip TEXT NOT NULL DEFAULT '', country TEXT NOT NULL DEFAULT '', asn TEXT NOT NULL DEFAULT '',
     ua TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '')`,
  `CREATE INDEX IF NOT EXISTS device_events_dev ON device_events (device, event, ts)`,
  // The per-call audit log (calls.ts): bounded per device, in all, and by age, apart from device_events so it never crowds it.
  `CREATE TABLE IF NOT EXISTS call_log (
     id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, device TEXT NOT NULL, tool TEXT NOT NULL, wiki TEXT NOT NULL DEFAULT '',
     outcome TEXT NOT NULL, code TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', ip TEXT NOT NULL DEFAULT '',
     country TEXT NOT NULL DEFAULT '', session TEXT NOT NULL DEFAULT '')`,
  `CREATE INDEX IF NOT EXISTS call_log_dev ON call_log (device, id)`,
  // The skill gate (sessions.ts): one row per agent device, the session the SERVER made for it and when skill_match last ran in it.
  `CREATE TABLE IF NOT EXISTS device_sessions (
     device TEXT PRIMARY KEY, session TEXT NOT NULL, started INTEGER NOT NULL, matched INTEGER NOT NULL DEFAULT 0, last INTEGER NOT NULL,
     stage0 TEXT NOT NULL DEFAULT '', scopes TEXT NOT NULL DEFAULT '[]', carried TEXT NOT NULL DEFAULT '[]') WITHOUT ROWID`,
  // Hashes of refresh tokens the provider accepted once: presenting one again is a replay (index.ts).
  `CREATE TABLE IF NOT EXISTS refresh_seen (hash TEXT PRIMARY KEY, device TEXT NOT NULL, ts INTEGER NOT NULL) WITHOUT ROWID`,
  // The relation index: tags and links are the relations. Kept in step by Repo.save (every write path)
  // and backfilled once. `kind` is the record's bucket (tags.ts), `open` an open task, `vis` a record a
  // baseline device may see, `rank` the rank:N tag (1000 = none), `seq` creation order, `rev` last change.
  `CREATE TABLE IF NOT EXISTS record_tags (
     wiki TEXT NOT NULL, tag TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL,
     open INTEGER NOT NULL DEFAULT 0, vis INTEGER NOT NULL DEFAULT 1, rank INTEGER NOT NULL DEFAULT 1000,
     seq INTEGER NOT NULL, rev INTEGER NOT NULL,
     PRIMARY KEY (wiki, tag, id)) WITHOUT ROWID`,
  `CREATE INDEX IF NOT EXISTS record_tags_tag ON record_tags (tag, wiki)`,
  `CREATE INDEX IF NOT EXISTS record_tags_rev ON record_tags (wiki, tag, kind, open, rev)`,
  `CREATE INDEX IF NOT EXISTS record_tags_seq ON record_tags (tag, kind, open, rank, seq)`,
  // A tag listing pages by revision: this order lets it stop after one page instead of sorting every record of the tag.
  `CREATE INDEX IF NOT EXISTS record_tags_tagrev ON record_tags (wiki, tag, rev)`,
  `CREATE TABLE IF NOT EXISTS record_links (
     wiki TEXT NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL, rel TEXT NOT NULL,
     PRIMARY KEY (wiki, src, dst, rel)) WITHOUT ROWID`,
  `CREATE INDEX IF NOT EXISTS record_links_dst ON record_links (wiki, dst)`,
  // Live records per (wiki, tag, bucket, vis): the tag index and the project and task counts read this, not the records.
  `CREATE TABLE IF NOT EXISTS tag_counts (
     wiki TEXT NOT NULL, tag TEXT NOT NULL, bucket TEXT NOT NULL, vis INTEGER NOT NULL, n INTEGER NOT NULL,
     PRIMARY KEY (wiki, tag, bucket, vis)) WITHOUT ROWID`,
];

/** Additive columns: SQLite has no ADD COLUMN IF NOT EXISTS, so a repeat is the expected error. */
const COLUMNS: string[] = [
  `ALTER TABLE records ADD COLUMN base_vis INTEGER NOT NULL DEFAULT 1`,
  `ALTER TABLE devices ADD COLUMN reach TEXT NOT NULL DEFAULT ''`,
  // When the owner last proved themselves (owner key + TOTP) for this device or grant; '' = never, which is a lapsed device.
  `ALTER TABLE devices ADD COLUMN verified_at TEXT NOT NULL DEFAULT ''`,
  // The OAuth client a grant came from (deleting the client revokes these devices) and the places it is known from.
  `ALTER TABLE devices ADD COLUMN client_id TEXT NOT NULL DEFAULT ''`,
  `ALTER TABLE devices ADD COLUMN places TEXT NOT NULL DEFAULT '[]'`,
  // The new place that withdrew the trust; the owner's next verification of this device accepts it.
  `ALTER TABLE devices ADD COLUMN pending_place TEXT NOT NULL DEFAULT ''`,
  // A new place withdrew the trust: the device is refused until the owner verifies it again. Kept apart from verified_at,
  // which stays the true time of the last check (blanking it made an old device look unverified for 90 days and purged it).
  `ALTER TABLE devices ADD COLUMN lapsed INTEGER NOT NULL DEFAULT 0`,
  // The second factor's lockout: the steps reached (and when last), the time the lock ends, and the day's failure count (totp.ts).
  `ALTER TABLE totp ADD COLUMN strikes INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE totp ADD COLUMN strike_ts INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE totp ADD COLUMN locked_until INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE totp ADD COLUMN day_start INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE totp ADD COLUMN day_fails INTEGER NOT NULL DEFAULT 0`,
  // The owner's narrowing of one device (profiles.ts): the profile as JSON, empty for none.
  `ALTER TABLE devices ADD COLUMN profile TEXT NOT NULL DEFAULT ''`,
  // Bot freshness (sessions.ts): the stage-0 digest last delivered to the session, and the scope_load calls it made.
  `ALTER TABLE device_sessions ADD COLUMN stage0 TEXT NOT NULL DEFAULT ''`,
  `ALTER TABLE device_sessions ADD COLUMN scopes TEXT NOT NULL DEFAULT '[]'`,
  // The stage-0 rules (`wiki/id@rev`) a delivery that was cut carried, so the rest is offered without repeating them.
  `ALTER TABLE device_sessions ADD COLUMN carried TEXT NOT NULL DEFAULT '[]'`,
  // The stage-0 delivery's cursor (sessions.ts): the rule number the last page ended at, and the digest the drain started under. `carried`
  // above is no longer read (a list of refs cannot be bounded, and a stage 0 of any size has no room for one); the column stays, additive only.
  `ALTER TABLE device_sessions ADD COLUMN cursor INTEGER NOT NULL DEFAULT 0`,
  `ALTER TABLE device_sessions ADD COLUMN drain TEXT NOT NULL DEFAULT ''`,
];
/** Meta key: set once the devices stored before verification existed were graded (see `gradeOnce`). */
export const VERIFY_KEY = "verify_v1";

export function migrate(sql: SqlStorage): void {
  for (const stmt of DDL) sql.exec(stmt);
  for (const stmt of COLUMNS) {
    try {
      sql.exec(stmt);
    } catch (e) {
      if (!/duplicate column/i.test(String((e as Error)?.message ?? e))) throw e;
    }
  }
  sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES ('schema', ?)`, String(SCHEMA_VERSION));
  sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES ('rev', '0')`);
  backfillOnce(sql);
  gradeOnce(sql);
}

/** Devices stored before verification existed. A device token was minted with the owner key, so it is treated as
 *  verified now and has the usual days to be verified again; an OAuth grant was always a baseline agent and stays one
 *  (reach is explicit now), and is never verified, so it asks for a new sign-in. */
export function gradeOnce(sql: SqlStorage): void {
  if (sql.exec(`SELECT 1 FROM meta WHERE key = ?`, VERIFY_KEY).toArray().length > 0) return;
  sql.exec(`UPDATE devices SET reach = 'baseline' WHERE source = 'oauth' AND reach = ''`);
  sql.exec(`UPDATE devices SET verified_at = ? WHERE source = 'token' AND revoked IS NULL AND verified_at = ''`, new Date().toISOString().replace(/\.\d{3}Z$/, "Z"));
  sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES (?, '1')`, VERIFY_KEY);
}

/** The one-time step for rows stored before the relation index: a stage:0 tag stored before stages existed was
 *  never the operator's, so it becomes stage-proposed:0 first; then the index and the reach column are built. */
export function backfillOnce(sql: SqlStorage): void {
  const has = (key: string) => sql.exec(`SELECT 1 FROM meta WHERE key = ?`, key).toArray().length > 0;
  if (!has(RELATIONS_KEY)) {
    quarantineLegacyStage(sql);
    rebuildRelations(sql);
    sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES (?, '1')`, RELATIONS_KEY);
    sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES (?, '1')`, NOTE_ACCESS_KEY);
    sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES (?, '1')`, SKILL_ACCESS_KEY);
    sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES (?, '1')`, ISSUE_ACCESS_KEY);
    researchOnce(sql, has);
    return;
  }
  // A store built before the notes' access marker, before every active skill was readable by a baseline device, or
  // before the global wiki's live issues were: recompute `base_vis` and the index once. No relabelling here: a stored
  // stage:0 is the operator's by now.
  if (!has(NOTE_ACCESS_KEY) || !has(SKILL_ACCESS_KEY) || !has(ISSUE_ACCESS_KEY)) {
    rebuildRelations(sql);
    sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES (?, '1')`, NOTE_ACCESS_KEY);
    sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES (?, '1')`, SKILL_ACCESS_KEY);
    sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES (?, '1')`, ISSUE_ACCESS_KEY);
  }
  researchOnce(sql, has);
}

/** Take the access marker off the research notes already stored, once (and again only if the flag is removed: it finds nothing). */
function researchOnce(sql: SqlStorage, has: (key: string) => boolean): void {
  if (has(RESEARCH_MARKER_KEY)) return;
  dropResearchMarkers(sql);
  sql.exec(`INSERT OR IGNORE INTO meta (key, value) VALUES (?, '1')`, RESEARCH_MARKER_KEY);
}
