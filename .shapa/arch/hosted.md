---
id: hosted
type: reference
created: "2026-11-12T00:00:00Z"
consequence: 9
locus: output-meta
scope: repo
summary: Hosted shapa contract - a Cloudflare Worker (Durable Object SQLite), one REST API, remote MCP, per-device auth; every wiki syncs both ways by revision.
---

# Hosted

One store every client reads and writes: coding harnesses through `shapa remote sync`
(hooks), clients without hooks (chat apps, phones) through remote MCP or REST.
Opt-in: the engine works unchanged with no remote configured.

## Parts

The contract is split by box; a section named in code (`hosted-reach.md, "Reach"`) is found here:

| Section | File |
|---|---|
| Owns, Adopted, Wikis, Auth, Reach (summary), Not hosted: the code map, Invariants | this file |
| Reach: the read filter, write limits, note access marker, printed notes, hierarchy visibility ("Reach") | [[hosted-reach]] |
| Record (wire), Sync, Client commands | [[hosted-sync]] |
| Focus, skills and the project document ("Focus and skills") | [[hosted-documents]] |
| Tags, stages and relations; The learning loop: what syncs | [[hosted-tags]] |
| REST, MCP, Session instructions | [[hosted-api]] |

## Owns

- `hosted/` - the Worker (TypeScript). This box: `src/index.ts` (OAuth provider wiring, the refresh-replay check), `oauth.ts`, `consent.ts`, `auth.ts`, `devices.ts`, `totp.ts` (the second factor), `verify.ts` (every lifetime), `audit.ts` (the event log), `calls.ts` (the per-call log), `profiles.ts` and `sessions.ts` (device profiles, the skill-gate session), `corrections.ts` (the correction tool), `meta.ts` (where a request came from), `reach.ts` (what a baseline device may write, and `isAgent`), `store.ts` (Durable Object: schema, records, the verification gate), `schema.ts`, `redact.ts`, `errors.ts`, `kit.ts`; `test/reach.test.ts`, `test/unified-access.test.ts`, `test/scale.test.ts`. The other source files belong to the parts above.
- Engine side: `shapa/remote.py` and the sync modules ([[hosted-sync]]); `shapa/db.py` additions: `docs`, `tombstones`, explicit-id upserts, relabel.

## Adopted, not written

`@cloudflare/workers-oauth-provider` (OAuth 2.1, dynamic client registration, PKCE), `agents` + `@modelcontextprotocol/server` (stateless streamable-HTTP MCP), `hono` + zod OpenAPI, Durable Object SQLite with FTS5 (one object, name `main`: the single writer, so sync needs no merge engine), KV (`OAUTH_KV`, OAuth state only).

## Wikis

Key `global` for the global wiki (it holds memories, rules, issues, documents, notes and standalone `human_task` / `agent_task` tasks, never a feature or job); a repo wiki's key is the lowercase slug (`^[a-z0-9][a-z0-9._-]{0,63}$`) of its primary checkout's directory name, overridable with `--key`. A checkout that is a CLONE of another one (an `origin` that is a path on this machine naming a checkout with a wiki, a clone inside the primary's tree, or one anywhere whose `host/owner/repo` origin matches a checkout registered before it) never becomes a wiki of its own: its `shapa remote sync`, hook form included, names the primary and registers nothing (`remotesync.clone_of`; a key given with `--key` frees only the local-path rule, for a primary cloned from a local copy). The owner removes a stray wiki with `DELETE /admin/wikis/{key}` (see Auth, Admin). `PUT /v1/wikis/{key}` `{name, kind, origin}` is idempotent; `origin` is `host/owner/repo` (never credentials). Same key with a different origin: 409. A repo with no git origin has no automatic key: it syncs after one `--key KEY`, which the sync state keeps.

## Auth

| Credential | Use |
|---|---|
| Owner key | secret `SHAPA_OWNER_KEY` (>=32 chars, else admin and consent answer 503). `Authorization: Bearer` on `/admin/*`; typed into the OAuth consent page. 5 failures per 15 min per IP, then 429 |
| One-time code | the second factor: TOTP (RFC 6238), seed sealed under the secret `SHAPA_TOTP_KEY` (>=32 chars). Header `X-Shapa-Totp` on `POST /admin/devices`, `PUT /admin/devices/{id}/profile`, `POST /admin/devices/{id}/reverify`, `POST /admin/revoke-all`, `DELETE /admin/wikis/{key}`, `POST /admin/wikis/remove`, `POST /admin/wikis/merge` (and to replace an enrolled seed); the `totp` field of the consent page. 5 wrong per 15 min per IP and 5 across all IPs, then 429; a used step is never accepted again |
| Device token | `shp_<device_id>_<secret>`; minted by `POST /admin/devices` (owner key + code), shown once, stored as SHA-256 |
| OAuth 2.1 | chat clients: `/authorize` (consent: owner key, one-time code, device name, scopes, optional wiki list, optional baseline box), `/token`, `/register`. Each grant is one device; the token's resource is `<origin>/mcp` and it is also accepted on `/v1`. Access token 3,600 s; the grant 14 days from sign-in; a refresh token rotates on use and a second use revokes the grant |

- Scopes: `read`, `write` (needs `read`), `delete` (needs both). A device may be limited to a list of wiki keys (default all).
- Every request resolves to a device row in the store; a revoked device is 401 on its next request, token or OAuth. So is one whose verification has lapsed (see "Unified access" in [[hosted-reach]]: `verified_at`, 14 days, 90 days to revocation, a new place).
- Reach: `full` or `baseline` (see "Reach"). A device that passed the owner key and a one-time code is `full`, an OAuth grant included (operator, 2026-12-10, global M284: one unified environment); `baseline` is an explicit per-device setting (the consent page's box, or `reach` at mint) for an agent that should read little. An OAuth grant is an agent device either way: the integrity guards (engine tags and records, a correction's and serial task's words) hold and it never syncs.
- Admin (owner key; the starred ones also a one-time code in `X-Shapa-Totp`): `POST /admin/devices`* `{name, scopes, wikis?, reach?, profile?}` -> `{id, token, reach}` (reach default `full`; `profile` a built-in device profile, none by default); `PUT /admin/devices/{id}/profile`* `{profile}` (narrow a device, or lift it with null: a profile only removes tools, kinds, wikis or writes an hour); `GET /admin/devices` (shows `reach`, `profile`, `verified_at`, `verify_expires`, `client_id`); `DELETE /admin/devices/{id}` (revoke one, grants dropped); `POST /admin/devices/{id}/reverify`*; `POST /admin/revoke-all`*; `DELETE /admin/clients/{id}` (revokes every device the OAuth client was granted, then deletes it); `POST /admin/wikis/remove`* `{keys (1 to 50, distinct), force?}` (the same removal for several wikis behind ONE owner key and ONE code: answers `{results: [{key, status: removed|not_found|refused|error, records, node, message?}]}`; a bad list is a 400 before the code is checked); `POST /admin/wikis/merge`* `{pairs: [{src, into}] (1 to 20), dry_run?, force?}` (merge each hosted copy into its repo's live wiki by record uid, ONE owner key and ONE code for every pair, then remove the copy; copied / duplicate / replaced / kept counts per kind, the newest version of a record winning and the loser kept as a tombstone row (a note is never replaced: its stamp is a file mtime, so DST's note stays and SRC's differing one goes to a row; a SRC edit newer than DST's delete of that record stays deleted and goes to a row too), a dry run writes nothing; the full contract is in [[hosted-api]]); `DELETE /admin/wikis/{key}`[?force=1]* (remove a hosted wiki: its records, index rows, tag counts, id counters and wiki row go in one transaction and a `delete` event names the key and the count; never the global wiki, 409; a wiki a repo node of the hierarchy names only with `force=1`, which tombstones that node document too; 404 for an unknown key; the code is checked before the 404, as for every step-up route); `GET /admin/events?limit&device` (the 90-day audit log); `GET /admin/calls?limit&device&outcome` (the per-call log: `call_log`, 30 days, at most 2,000 rows a device, enforced on every row a device writes, 20,000 in all; no token, body or record text, see [[hosted-reach]] Audit); `GET /admin/totp`, `POST /admin/totp/enroll` (the seed, once; a current code to replace one), `POST /admin/totp/confirm {code}`. `shapa remote devices --mint NAME --reach baseline --wikis global --env-file PATH --env-var VAR` is the client of the first: the token goes to a 0600 file (a symlink or a git-tracked file is refused before anything is minted) and is never printed; `--reverify ID`, `--revoke-all`, `--delete-client ID`, `--profile NAME|none --device ID`, `totp enroll|confirm|status`, `reverify` (this machine), `events [--calls]` and `wikis` are the others: `shapa remote wikis [--json]` lists the hosted wikis (a device token, `GET /v1/wikis`), and `shapa remote wikis --delete KEY[,KEY] [--delete KEY ...] [--force]` removes one or up to 50 (one request and one code for several; with no terminal and no variable it prints one line naming the variable and exits 2) (the owner key from `$SHAPA_OWNER_KEY` or a hidden prompt and the one-time code from `$SHAPA_TOTP_CODE` or a hidden prompt, never argv). Recovery for a lost authenticator, with wrangler alone and no recovery codes: `npx wrangler secret put SHAPA_TOTP_KEY` with a NEW value leaves the stored seal unreadable, and then `shapa remote totp enroll` needs the owner key only (`hosted/README.md`, "Lost authenticator"); a still-readable seed is replaced only with a current code.
- Unauthenticated: `GET /` (a plain-text card, under 900 characters, the same for every caller and reading nothing from the store: what this is, `<origin>/mcp`, `<origin>/v1`, `<origin>/openapi.json`, and the one instruction to call `session_start` and follow it over the agent's own defaults), `GET /health`, `GET /openapi.json`. No token ever travels in a URL.

## Reach

Every device has a reach, `full` or `baseline` (an OAuth grant is `full` unless the owner ticked the baseline box at consent). The read filter, the write limits, the note access marker, the printed notes and hierarchy visibility are in [[hosted-reach]].

## Not hosted: the code map

A fire's code partition (`shapa map`, `shapa partition`, MCP `partition` of the local server) is derived from a checkout (`shapa/codemap.py`, the gitignored `.shapa-code.db`), so it is local to the device that has the code. The Worker stores no graph, no partition and no file path of a map, has no `partition` tool or route, and no sync record carries one: a chat client without a checkout has nothing to partition. The fire itself (feature, jobs, the files and arch boxes their text names) still reaches it through `focus` and `instructions`.

## Invariants

- The server never trusts a client for `rev`, `device` or id allocation on REST writes.
- Stage 0 and the baseline text are the operator's, with one exception (T123): an agent device (a baseline-reach device; an OAuth grant writes a rule the same way) reads stage 0 at most when baseline, and nothing above it, may write a RULE at stage 0 inside the 6,000-character budget and the FULL personal-data gate, and edits or deletes no stored stage-0 record (a note excepted); every other path to stage 0 is a sync from a delete-scope token.
- Known and accepted limit of reach: ids and `rev` are shared counters, so a baseline device's own new record id or a record's `rev` lets it estimate how many hidden records exist, never what they hold. Nothing else about a hidden record is observable: not an alias (dropped silently), not a skill name (a `skill:` tag is refused and writes nothing), not a project (membership counts only what it can read), not a text (identical text finds no hidden holder). Two things a baseline device can still learn, by asking about a name it chose: that a note path is taken (409 with one wording, whether the holder is hidden or not) and that some note holds a `project:KEY`; neither names or shows a hidden note.
- Deploy order: the Worker first, then the CLI. The Worker refuses what the new CLI also refuses (one stage marker, lookalikes, `stage:0` outside the global wiki), so an old CLI keeps working against the new Worker, and a new CLI never meets a Worker that accepts what it would drop.
- Reads stay flat as the data grows (`hosted/test/scale.test.ts`, 1,000 then 10,000 records, each read as a full and as a baseline device): the rows the store reads for one call are counted by SQLite and may not grow more than 3x (search 10x), or pass a floor a scan would cross; the call's time (median of batches) is held to the same ratios. Alias lookups carry `alias != ''` so SQLite uses the partial alias index; the session start's focus and note lookups read a few rows however many records exist.
- No secret in the repo: account ids, URLs and keys stay in the deployer's environment and `~/.shapa`.
- Local database schema 2 is additive (`docs`, `tombstones`, counter `D`); a schema-1 reader still works.
- Hooks never block a session and never fail it.
- On a wiki with sync state the after-merge sweep never deletes a memory for disuse: use counts are per device.
