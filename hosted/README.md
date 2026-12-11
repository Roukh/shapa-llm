# shapa hosted

The server half of hosted shapa: one Cloudflare Worker that is the central store for every wiki.
The contract (record model, sync protocol, REST, MCP, auth) is `.shapa/arch/hosted.md`.

- **Store**: one SQLite-backed Durable Object (`ShapaStore`, name `main`) holds wikis, records
  (with tombstones), per-wiki id counters, a global `rev`, devices and the FTS5 index. One writer,
  so sync needs no merge engine.
- **REST** (`/v1`, Hono + zod-openapi) and **remote MCP** (`/mcp`, `agents` + the MCP SDK) call the
  same store methods. `GET /openapi.json` is generated from the zod schemas in `src/records.ts`.
- **Auth**: one unified environment: a device or app that passes the owner key AND a one-time code
  (TOTP, RFC 6238) gets full access, is trusted for 14 days, then proves itself again. Per-device tokens
  `shp_<device_id>_<secret>` (SHA-256 at rest) and OAuth 2.1 through `@cloudflare/workers-oauth-provider`
  (dynamic registration, PKCE, a consent page that asks for the owner key and a code). Every request
  resolves to a live, verified device row; revoking a device refuses both kinds at once. Every grant,
  verification, failure and revocation is in a 90-day audit log.

## Layout

| File | Role |
|---|---|
| `src/index.ts` | Entry: dispatch to MCP, consent, OAuth server, or the Hono app |
| `src/app.ts`, `src/api.ts` | `/health`, `/openapi.json`, `/admin`, `/v1` routes |
| `src/store.ts` | The Durable Object; every method is one operation |
| `src/repo.ts`, `src/schema.ts` | SQL access and schema |
| `src/records.ts` | Wire schemas, limits, normalization (single source of the types) |
| `src/ledger.ts`, `src/sync.ts`, `src/search.ts`, `src/wikis.ts` | Operations |
| `src/instructions.ts` | Session text composer, MCP `session_start` only (northstar, fires, the mempm JSON of principles, mistakes and memories, the skill gate; `full` adds the rest) |
| `src/focus.ts`, `src/skills.ts`, `src/skillmatch.ts`, `src/projects.ts` | The northstar and three fires, versioned skills (every active one readable by every device) with the BM25 `skill_match`, and the one-document-per-project gate (all documents told apart by tags; no schema change) |
| `src/mcp.ts` | MCP tools |
| `src/auth.ts`, `src/consent.ts`, `src/devices.ts`, `src/kit.ts` | Credentials, consent page, device rows, OAuth wiring |
| `src/totp.ts`, `src/verify.ts`, `src/audit.ts`, `src/meta.ts` | The second factor, every lifetime, the audit log, where a request came from |
| `src/redact.ts` | Port of `shapa/redact.py` |

## Develop

```sh
cd hosted
npm ci
npm run types        # wrangler types -> worker-configuration.d.ts (generated, not committed)
npm run typecheck
npm test             # Vitest inside workerd; needs no running server and no secrets
npm run deploy:dry   # builds the bundle, deploys nothing
```

Run locally (the owner key is a value you choose, 32 or more characters; nothing reads a
`.dev.vars` you did not write yourself):

```sh
npx wrangler dev --var SHAPA_OWNER_KEY:<a-long-random-value> --var SHAPA_TOTP_KEY:<another-long-random-value>
# enrol a second factor first (`shapa remote totp enroll --url http://localhost:8787`), then:
curl -s -X POST localhost:8787/admin/devices -H "authorization: Bearer <that value>" \
  -H 'x-shapa-totp: <the code now shown by your app>' \
  -H 'content-type: application/json' -d '{"name":"laptop","scopes":["read","write"]}'
```

## Deploy (a human does this once)

1. `wrangler login` (or set `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN`). `wrangler.jsonc`
   carries no account id.
2. `npx wrangler secret put SHAPA_OWNER_KEY` with a random value of 32 or more characters
   (`openssl rand -base64 48`). Without it, `/admin` and the consent page answer 503.
3. `npx wrangler secret put SHAPA_TOTP_KEY` with a second, different random value of 32 or more
   characters. It encrypts the second factor's seed at rest and is the only thing that can open it; the
   seed itself is made by the Worker and never leaves it except once, at enrolment. `wrangler.jsonc` lists
   both under `secrets.required`, so a deploy without either stops with a clear error.
4. `npx wrangler deploy`. The Durable Object migration (`v1`) runs, and the `OAUTH_KV` namespace is
   created and bound automatically because the config gives no `id`. A store that already holds devices
   is graded once: a device token is trusted from that day (and asks for a code in 14 days), an OAuth
   grant is baseline and unverified, so its app signs in again.
5. Enrol the second factor, in a terminal, before anything else (the consent page and `/admin` mint
   refuse until a seed is enrolled): `SHAPA_OWNER_KEY=... shapa remote totp enroll --url https://<host>`
   (or after `shapa remote login`, without `--url`). It prints an `otpauth://` URI (the standard library
   has no QR encoder: paste the URI into an authenticator app that takes one, or type the printed key by
   hand; SHA-1, 6 digits, 30 s), then asks for the first code. The seed is shown once, never in `--json`,
   a log or a file; the command refuses a pipe or a redirect. Until the first code is confirmed nothing
   changes, so a failed scan costs nothing. A first enrolment is refused (403) unless you open the
   enrolment window: deploy with `--var SHAPA_TOTP_ENROLL:open` (only that form: never put the variable in
   the config's `vars`, because every later deploy would then leave the window open, and `shapa update`
   refuses such a config), run the enrolment, then deploy again without the flag.
   Without the window nobody who learned the owner key can enrol a seed of their own, or replace a
   pending one; confirming the first code needs no window.
6. Optional but recommended: put a Cloudflare rate-limiting rule on `/register`, `/token` and
   `/authorize`, and attach a custom domain. The Worker derives its OAuth issuer from the hostname
   a request arrives on.

## Update (after the first deploy)

`shapa update` runs the later steps of the deploy above for you: from a shapa-llm checkout, with Cloudflare
credentials (`wrangler login`, or `CLOUDFLARE_API_TOKEN` in the environment, for instance through `envrun`),
it installs `hosted/` dependencies when they are missing, creates a Worker secret that is missing (a
generated `SHAPA_TOTP_KEY` goes to `wrangler secret put` on stdin; `SHAPA_OWNER_KEY` is never generated: set
`$SHAPA_OWNER_KEY` or type it at the hidden prompt), runs `npx wrangler deploy -c wrangler.deploy.jsonc` (the
untracked deploy config, else `wrangler.jsonc`), and, when `GET /admin/totp` reports no second factor, runs
step 5 above at your terminal: deploy with `SHAPA_TOTP_ENROLL:open`, `shapa remote totp enroll`, deploy
again without it. The closing deploy runs whatever happens in between, three tries, with Ctrl-C, hangup
and kill ignored while it runs, and the run fails loudly (naming the command to run by hand) if it cannot
close the window. A config whose own `vars` set `SHAPA_TOTP_ENROLL` is refused before any deploy. Without a terminal it refuses the enrolment. `shapa update
--dry-run` prints the plan and calls nothing; `--local` skips this step.

On a VPS or another machine, run the same command there: without Cloudflare credentials the Worker step
is skipped with that reason, the rest (CLI, wikis, sync, doctor) still runs, and with no terminal pass
`--yes`.

CI alternative: `.github/workflows/deploy-worker.yml` deploys `hosted/` on a merge to `main` after
`npm run typecheck` and `npm test`, and only when the repository has the `CLOUDFLARE_API_TOKEN` and
`CLOUDFLARE_ACCOUNT_ID` secrets. Add `SHAPA_DEPLOY_CONFIG` (the base64 of your `wrangler.deploy.jsonc`,
which holds the KV namespace id) so it deploys to the same namespace. It never sets a secret and never
touches the second factor; every deploy it makes also closes an enrolment window left open. Its actions
are pinned by commit SHA, and a manual run of another branch tests it without deploying it.

## Operate

- Mint a token: `POST /admin/devices {name, scopes, wikis?}` with `Authorization: Bearer <owner key>`
  and a current one-time code in the header `X-Shapa-Totp`. The token is shown once. From the CLI:
  `shapa remote devices --mint NAME --env-file PATH --env-var VAR` (the owner key from `$SHAPA_OWNER_KEY`
  or a prompt, the code from `$SHAPA_TOTP_CODE` or a prompt; neither is ever an argument).
- List or revoke: `GET /admin/devices` (with when each check runs out), `DELETE /admin/devices/{id}`,
  `POST /admin/revoke-all` (a code too), `DELETE /admin/clients/{id}` (revokes every grant of an OAuth
  client; its live tokens stop at once). CLI: `shapa remote devices [--revoke ID | --revoke-all |
  --delete-client ID]`.
- A chat client adds `https://<host>/mcp` as a remote MCP server and signs in on the consent page with
  the owner key and a code. Its access token lasts an hour and its grant 14 days; the app then signs in
  again. The page offers a box that limits one grant to the stage-0 baseline.
- Every 14 days (`SHAPA_REVERIFY_DAYS` in `wrangler.jsonc`, 1 to 90) each device proves itself again:
  `shapa remote reverify` for this machine, `shapa remote devices --reverify ID` for another, or the
  app's own sign-in. A lapsed device is refused with that reason and kept; one unverified for 90 days is
  revoked. A credential used from a country or network it was never seen at is lapsed at once
  (`SHAPA_PLACE_CHECK` in `wrangler.jsonc`, `"0"` switches that off); verifying it accepts the new place.
- The audit log: `shapa remote events [--limit N] [--device ID] [--json]` (90 days: grants, mints,
  verifications, failed codes, revocations, deletions, lapses, new places, replayed refresh tokens, each
  with address, country and network).
- The owner key allows 5 wrong attempts per IP per 15 minutes, then 429. The one-time code allows 5 per
  IP per 15 minutes, and across all IPs a lock that grows each time it is reached (15 minutes, 1 hour,
  4 hours, then 24 hours; forgotten after 7 days without one), and 20 wrong codes per 24 hours for the
  whole Worker, so a guesser gets about 20 tries a day. An attempt counts when it arrives, before the
  code is checked, so parallel requests do not get extra tries; a right code is never locked out by its
  own attempt. A wrong run locks the owner out too: wait for the lock to end (`Retry-After` says when). The IP is
  `CF-Connecting-IP`, which Cloudflare sets; behind `wrangler dev` a client can choose it.
- The consent page shows the app's name and the address access goes to in large type. An address you
  have not approved before is approved by typing it; once approved it is remembered (a loopback address
  never is). Anyone can register an app with any name, so check the address, not the name.
- A device refused from a new place keeps its last verification time and waits for you. `shapa remote
  reverify` (or `devices --reverify ID`) prints the country and network and asks you to confirm it before
  it asks for a code; the server verifies only that place, so a place that turned up since is refused.

### Lost authenticator

There are no recovery codes. The owner holds the Worker account, so the recovery is a Worker secret:
`npx wrangler secret put SHAPA_TOTP_KEY` with a NEW random value. The stored seed no longer opens, so
nothing is granted; open the enrolment window (step 5: deploy with `--var SHAPA_TOTP_ENROLL:open`), run
`shapa remote totp enroll` with the owner key, scan the new seed and confirm its first code, then deploy
again without the flag. Existing grants and tokens are untouched, but each asks for a code at its
next re-verification. If the owner key itself is lost or leaked: `npx wrangler secret put SHAPA_OWNER_KEY`
with a new value, then `shapa remote devices --revoke-all` (a code is needed) and sign every app in
again. Local run without the secrets: `npx wrangler dev --var SHAPA_OWNER_KEY:<long value> --var SHAPA_TOTP_KEY:<another long value>`.

## Limits

One record up to 1 MB of JSON; 200 ops per sync request; a `changes` page of 500 (plus the
records of rejected ops and `want` ids); a sync body up to 8 MiB, other JSON bodies up to 1.1 MB.
