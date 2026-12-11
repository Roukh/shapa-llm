---
id: mcp-auth-2fa
type: reference
created: "2026-12-10T00:00:00Z"
consequence: 9
locus: output-meta
scope: repo
summary: MCP spec 2026-07-28, six remote servers' TTLs and re-checks, second-factor options for one operator, and shapa defaults (owner key + TOTP, 14-day re-verify).
---

# Secure MCP auth: second factor, token lifetimes, re-checks (research 2026-12-10)

## Question

Operator decision (global M284): hosted shapa's MCP becomes one environment where any device or agent that passes authentication and a second factor gets full access, re-checked periodically. What do the MCP spec and established servers do, which second factor fits one operator on a Worker, and what defaults follow? The anti-forgery guards on non-CLI writers (learning-loop tags, correction text, serial task text, engine records) are out of scope and stay.

## Method

Sources stored whole under `.shapa/temp/mcp-auth/` (gitignored) and read; 372 quotes checked word for word against the stored text (`check_quotes.py`, all found). Two readers took the server and the second-factor/audit axes; a fresh-context checker then support-checked about 88 sourced claims in this note: 83 supported, 5 partly (corrected), none unsupported. Full counts at the end. Source ids (S, A, B) are listed at the bottom.

## Today (code, not research)

`@cloudflare/workers-oauth-provider` 1.2.4 (`hosted/package.json`). `hosted/src/oauth.ts` sets no token TTL, so the library defaults apply: access 3,600 s, refresh and grant 30 days fixed from code exchange, no idle limit (S9 d.ts; A02:233-235). Consent (`consent.ts`) asks only for the owner key (5 failures per IP per 15 min) and creates a `baseline` device. Every request re-resolves the device row (`oauth.ts` `resolveBearer`), so revoking a device is immediate whatever the token TTL.

## 1. MCP authorization spec (revision 2026-07-28, latest; S0)

- Authorization is optional; HTTP transports SHOULD follow it (S1). Authorization servers MUST implement OAuth 2.1 (S1).
- MCP servers MUST serve OAuth Protected Resource Metadata (RFC 9728), via `WWW-Authenticate` `resource_metadata` or a well-known URI (S1, S5). shapa serves both (`index.ts`).
- Clients MUST send the RFC 8707 `resource` parameter in authorization and token requests; servers MUST accept only tokens issued for them, and MUST NOT pass tokens through (S1, S4, S7).
- PKCE is MUST for clients, `S256` MUST "when technically capable", and the AS metadata must advertise `code_challenge_methods_supported` (S7). Exact-match redirect URIs MUST (S7). The consent page MUST show the redirect host (S7), which shapa's does.
- Registration: Client ID Metadata Documents are the SHOULD; Dynamic Client Registration is deprecated as of 2026-07-28 and stays at least twelve months (S1, S2, S6). The library supports CIMD, off unless `clientIdMetadataDocumentEnabled` (S9).
- Token lifetime: "SHOULD issue short-lived access tokens", no figure; for public clients refresh tokens MUST rotate (S7). Clients MUST NOT assume a refresh token is issued, so lifetime is the AS's choice (S1, S8: refresh lifetime "at the discretion of the authorization server"; inactive tokens SHOULD expire).
- Rotation (OAuth 2.1 draft-13 s4.3.1): public clients need sender-constrained tokens or rotation; replay of an invalidated token revokes the active one and the grant (S8, A21).
- Scopes: start minimal, escalate by challenge, log elevation events (S4).

## 2. Six remote MCP servers

| Server | Sign-in / 2FA | Access TTL | Refresh | Re-auth and revocation |
|---|---|---|---|---|
| GitHub (App/OAuth tokens) | GitHub account; 2FA applies at sign-in and sensitive actions (B25, A37); the MCP page has no OAuth text (A05) | 8 h (A06) | 6 months, rotates on use (A06, A08) | An OAuth token or PAT unused 1 year is auto-revoked (A07). Only the user revokes; org owners cannot (A36) |
| Cloudflare library / Access | Library "is not an identity provider" (A02); Access adds IdP or one-time PIN (A09) | 3,600 s default (A02) | 30 d fixed, optional sliding idle, one-token rotation grace (A02) | Consent each time unless remembered 30 d; `invalid_grant` revokes the grant (A02). Access session 15 min to 1 month, default 24 h (A40) |
| Linear | OAuth 2.1 | 24 h (A11) | 30 d, new pair each refresh, API use does not extend (A11); the MCP FAQ says 25 days (A12) | `prompt=consent`, `/oauth/revoke` (A11) |
| Atlassian | OAuth 2.1; second factor is org policy (not read) | not documented | Rotating, 90-day inactivity, 10-min reuse leeway (A14) | Users revoke; an admin can only uninstall the app (A14) |
| Stripe MCP | Stripe sign-in; 2FA not documented | not documented | 14 days absolute; refreshing does not extend (A17) | Users and admins list and revoke sessions (A17) |
| Sentry | Delegated to Sentry, dual consent (A23) | 1 h wrapper; upstream 30 d (A24, A28) | 30 d fixed grant (A28) | Grant revoked on upstream 401 (A24) |

Pattern: nobody builds a second factor into the MCP layer. Each delegates to the account provider. Lifetimes run from 14 days absolute (Stripe, the strictest) and 30 days (library, Sentry, Linear per refresh) to 90 days idle (Atlassian) and 6 months (GitHub). None publishes a re-check interval stricter than its refresh lifetime. GitHub's reference for tokens left unused is one year (B42), Atlassian's 90 days (A14).

## 3. Second factor for one operator on a Worker

| Option | Effort | Security | Operator once |
|---|---|---|---|
| TOTP, RFC 6238, owner key plus code | About 3 days with audit and tests | Medium: NIST says typed OTPs are not phishing-resistant (B10:972) | Scan a QR once |
| WebAuthn passkey or key (SimpleWebAuthn) | Plus 2 to 3 days: needs script on the consent page (today script-free), challenge store, counter | High: bound to RP ID and origin (B07); a lost authenticator needs a second one or account recovery (B07 SHOULD) | Register two authenticators |
| Cloudflare Access on `/authorize` | About 0.5 day: check `ctx.access` (B37); `/admin` and the CLI mint stay outside it | High with security-key MFA (B17, B36) | Zero Trust org, policy; free to 50 users (B41) |
| GitHub as upstream | About 1 day | Unreliable: no document says an app can require or read GitHub's 2FA (B25); 2FA is mandatory only for contributors (B25) | None |

TOTP facts: secret at least 128 bits, 160 recommended (B04); one step of drift (B03); a validated code MUST NOT be accepted twice (B03); encrypting the secret at rest is RECOMMENDED (B03); lockout counters must span login sessions (B04), at most 100 consecutive failures (B10). My measurement: workerd 2026-11-10 `crypto.subtle` HMAC-SHA-1 returns 94287082 for the RFC 6238 vector, and `crypto.subtle.timingSafeEqual` exists. Cloudflare's table does not name HMAC with SHA-1 (B06), so keep that test in the suite.

WebAuthn facts: `userVerification: "required"` gives two factors in one gesture (B09, B33); the RP must validate origin (B07); challenges are single-use and 16 bytes or more (B07, B33); the sign counter is a signal, not proof (B07). SimpleWebAuthn's root README names Workers (B08), its server README does not (B31): prove it in workerd first.

## 4. Audit and revocation patterns

- Per-grant listing: the library has `listUserGrants` and `revokeGrant`, but a grant summary has no last-used field (S9). shapa's device row already carries `last_seen`, so `GET /admin/devices` is the per-grant list. Stripe lists sessions per user with Revoke and Revoke all (A17).
- Revoke: RFC 7009 says revoking a refresh token SHOULD invalidate its access tokens (B05); revocation through the device row is immediate. Do not use `deleteClient` to cut access: tokens already issued stay valid until expiry (S9).
- Log: GitHub keeps a 90-day security log with action, actor, country (B24). Google sends unusual-sign-in and new-device notices (B27).
- Anomaly signals NIST names: usage patterns and timing, device and browser characteristics, geolocation, IP characteristics; on fraud the RP SHOULD reauthenticate, terminate or notify (B10:1494-1504).

## Defaults for shapa

| Item | Default | Source |
|---|---|---|
| Sign-in + 2FA | Owner key plus TOTP (SHA-1, 6 digits, 30 s, 20-byte secret, current and one previous step, a used step rejected) on the consent page, on `/admin` mint and on re-verification. WebAuthn is the next step, as it resists phishing | B03, B04, B10, B07 |
| TOTP storage and throttle | Seed encrypted with a Worker secret; last accepted step stored; keep 5 per IP per 15 min and add a per-seed lockout across IPs | B03, B04, B10 |
| Access-token TTL | 3,600 s (keep the library default) | S7, A02, A28 |
| Refresh rotation | Keep rotate-on-use with the one-token grace; no idle TTL | S7, S8, A02 |
| Refresh max age | `refreshTokenTTL` 14 days, fixed from code exchange | A17, A02:244 |
| Re-auth interval | 14 days: a stored `verified_at` on every device, checked in `resolveBearer` (401 `invalid_token`) and in `tokenExchangeCallback` (throw `invalid_grant`, which revokes the grant). One variable, `SHAPA_REVERIFY_DAYS`; 1 day matches NIST AAL2 | S9, A02, B10 |
| Device tokens | Same 14-day `verified_at`; `shapa remote devices --reverify ID` takes a code; a device unverified 90 days is revoked | A14, B42 |
| Step-up | A fresh code for mint, revoke-all, TOTP reset and any reach change | B10:1474 |
| Revocation | `DELETE /admin/devices/{id}` (immediate), cascade to its refresh token, plus revoke-all | B05, S9 |
| Audit | `device_events` kept 90 days: time, device, event, IP, country, ASN, user agent. The device list adds `verified_at` and expiry | B24, S4 |
| Anomaly | New country or ASN since the grant, TOTP failure burst, dormant grant used, verification lapsed: force re-verification, never delete | B10:1494-1504, B27 |
| Registration | Keep DCR; enable CIMD; keep the redirect host and localhost warning | S1, S6, S7 |

`verified_at` has to be ours: NIST says an access token is not proof of presence (B10:1474).

## What the operator does once

Run `shapa remote totp enroll`: scan the QR, type the first code. Then enter a code every 14 days per device. Recovery for a lost phone is account level: `wrangler` clears the TOTP row, since the operator owns the Worker. No recovery codes.

## Effort

About 3 days: TOTP module 0.5, consent and `/admin` 0.5, `verified_at` enforcement 0.5, events table and list 0.5, CLI enroll and reverify 0.5, tests and break-it pass 0.5 to 1. WebAuthn adds 2 to 3.

## Gaps

Not documented by the vendor: Atlassian and Stripe MCP access TTL; GitHub per-app last-used time. The library revokes nothing on refresh-token reuse (one-generation grace, A04:3792). The Access service-token route for the CLI was not read. NIST's AAL figures are for interactive sessions and exceed practical limits for unattended agents, hence 14 days with a dial. Linear's two pages disagree (30 vs 25 days).

## Coverage

Stored whole: 46 A, 41 B and 10 spec or library files (S0-S9; S3, the 2025-11-25 authorization page, is stored and not relied on). Read to the end, skipped lines being navigation: S1, S2, S5, S6, S7, A01, A02 with its three sibling docs, A07, A11, A12, A15, A20, A23, A24, A25, A30, A31, A41, B01-B03, B05, B06, B08, B09, B11-B17, B20, B22, B24-B26, B29, B31-B35, B37-B39, B41, B42. Partial: S0 (header and grep), S4 (283-357, 800-994), S8 (540-660, 2437-2640), S9 (selected ranges), RFC 9700, NIST (150-440, 1390-1530), WebAuthn; others as listed in `sources-A.md` and `sources-B.md`. Not read or not relied on: A22, A27, A29, A32, A33, B19, B40.

## Sources

S0 modelcontextprotocol.io/specification/versioning; S1 .../specification/2026-07-28/basic/authorization; S2 .../2026-07-28/changelog; S4 .../docs/2026-07-28/tutorials/security/security_best_practices; S5 .../authorization/authorization-server-discovery; S6 .../authorization/client-registration; S7 .../authorization/security-considerations; S8 ietf.org/archive/id/draft-ietf-oauth-v2-1-13.txt; S9 `workers-oauth-provider` 1.2.4 `dist/oauth-provider.d.ts`; A02 same package `docs/advanced-configuration.md`, `authorization-server.md`; A04 same `dist/oauth-provider.js`.
A05 github/github-mcp-server `docs/remote-server.md`; A06 docs.github.com refreshing-user-access-tokens; A07 and B42 docs.github.com token-expiration-and-revocation; A08 authorizing-oauth-apps; A36 reviewing-and-revoking-authorization-of-github-apps; A37 and B25 about 2FA pages; A09 developers.cloudflare.com/agents/model-context-protocol/authorization; A40 .../cloudflare-one/access-controls/access-settings/session-management; A11 linear.app/developers/oauth-2-0-authentication; A12 linear.app/docs/mcp; A14 developer.atlassian.com/cloud/jira/platform/oauth-2-3lo-apps; A17 docs.stripe.com/mcp; A23, A24, A28 getsentry/sentry-mcp `docs/cloudflare/oauth-architecture.md`, `docs/operations/oauth-signout-playbook.md`, `packages/mcp-cloudflare/src/server/index.ts`; A21 rfc-editor.org/rfc/rfc9700.
B03 rfc6238; B04 rfc4226; B05 rfc7009; B06 developers.cloudflare.com/workers/runtime-apis/web-crypto; B07 w3.org/TR/webauthn-3; B08 and B31 MasterKale/SimpleWebAuthn READMEs; B09 and B33 simplewebauthn.dev docs; B10 pages.nist.gov/800-63-4/sp800-63b.html; B17 and B36 Cloudflare Access MFA and independent-MFA pages; B24 docs.github.com reviewing-your-security-log; B27 support.google.com/accounts/answer/6294825; B37 developers.cloudflare.com/workers/configuration/cloudflare-access; B41 cloudflare.com/plans/sase-zero-trust.
