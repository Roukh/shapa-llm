// The Hono application: health and OpenAPI (public), /admin (owner key), /v1 (bearer).
// OAuth and MCP routes are dispatched in index.ts before this app sees the request.

import { OpenAPIHono, createRoute, z } from "@hono/zod-openapi";
import { bodyLimit } from "hono/body-limit";
import { createMiddleware } from "hono/factory";
import { HTTPException } from "hono/http-exception";
import { registerV1, type App, type AppEnv } from "./api.js";
import { bearerOf, requireOwnerKey, randomToken, sha256Hex, store, unauthorized } from "./auth.js";
import { getKit } from "./kit.js";
import { ApiError, unwrap } from "./errors.js";
import { currentMeta } from "./meta.js";
import { dropGrants, resolveBearer } from "./oauth.js";
import { CallOut, DeviceOut, ErrorBody, EventOut, LIMITS, ProfileSpec, SCOPES, WIKI_KEY_RE } from "./records.js";
import { TOTP_HEADER, otpauthUri } from "./totp.js";
import { MAX_WIKI_BATCH } from "./wikis.js";
import { MAX_WIKI_MERGES } from "./wikimerge.js";

function tooBig(c: { json: (b: unknown, s: 413) => Response }): Response {
  return c.json({ error: { code: "too_large", message: "request body is too large" } }, 413);
}

const v1Auth = createMiddleware<AppEnv>(async (c, next) => {
  const token = bearerOf(c.req.raw);
  if (!token) return unauthorized();
  const kit = getKit(c.req.raw);
  let cred;
  try {
    cred = await resolveBearer(kit.server, c.env, kit.mcpResource, token);
  } catch (e) {
    if (e instanceof ApiError) return unauthorized(e.message);
    throw e;
  }
  if (!cred) return unauthorized();
  c.set("cred", cred);
  await next();
});

const ownerAuth = createMiddleware<AppEnv>(async (c, next) => {
  await requireOwnerKey(c.env, c.req.raw, bearerOf(c.req.raw));
  await next();
});

const DeviceCreate = z.object({
  name: z.string().min(1).max(64),
  scopes: z.array(z.enum(SCOPES)).min(1).max(3),
  wikis: z.array(z.string().regex(WIKI_KEY_RE)).max(100).nullable().default(null),
  reach: z.enum(["full", "baseline"]).default("full").describe("full: everything the device's scopes allow. baseline: an explicit limit to the stage-0 baseline, for an agent that should read little: it reads stage 0 and writes rules (stage 0 included), notes, tasks, ideas, decisions and files, edits issues and skills, deletes with a survivor."),
  profile: ProfileSpec.optional().describe("An optional narrowing of the device (a built-in profile). None by default: a device has the reach its credential gives it."),
}).openapi("DeviceCreate");

const ProfilePut = z.object({ profile: ProfileSpec.nullable() }).strict().openapi("DeviceProfile");

/** A batch removal: one to MAX_WIKI_BATCH distinct wiki keys. A malformed list is refused before the one-time code is checked. */
const WikiBatch = z.object({
  keys: z.array(z.string().regex(WIKI_KEY_RE)).min(1).max(MAX_WIKI_BATCH).refine((k) => new Set(k).size === k.length, "keys must be distinct"),
  force: z.boolean().default(false),
}).strict().openapi("WikiBatch");
const WikiBatchOut = z.object({
  key: z.string(), status: z.enum(["removed", "not_found", "refused", "error"]), records: z.number().int(), node: z.boolean(), message: z.string().optional(),
});

/** A merge request: one to MAX_WIKI_MERGES pairs, each a hosted wiki (`src`) merged `into` a repo's live wiki. A malformed list is
 *  refused before the one-time code is checked: the global wiki on either side, a wiki into itself, a source named twice, a wiki that
 *  is both a source and a destination (the order of two merges would decide the result). */
const WikiMerge = z.object({
  pairs: z.array(z.object({ src: z.string().regex(WIKI_KEY_RE), into: z.string().regex(WIKI_KEY_RE) }).strict()).min(1).max(MAX_WIKI_MERGES)
    .refine((p) => p.every((x) => x.src !== "global" && x.into !== "global"), "the global wiki is never merged")
    .refine((p) => p.every((x) => x.src !== x.into), "a wiki is not merged into itself")
    .refine((p) => new Set(p.map((x) => x.src)).size === p.length, "a source wiki is named once")
    .refine((p) => !p.some((x) => p.some((y) => y.src === x.into)), "a wiki cannot be both a source and a destination"),
  dry_run: z.boolean().default(false),
  force: z.boolean().default(false),
}).strict().openapi("WikiMerge");
const KindCountsOut = z.object({ copied: z.number().int(), duplicate: z.number().int(), replaced: z.number().int(), kept: z.number().int(), tombstoned: z.number().int() });
const WikiMergeOut = z.object({
  src: z.string(), into: z.string(), dry_run: z.boolean(), status: z.enum(["dry_run", "merged", "not_found", "refused", "error"]),
  counts: z.record(z.string(), KindCountsOut).optional(), totals: KindCountsOut.optional(), relabelled: z.number().int().optional(), demoted: z.number().int().optional(),
  refused: z.array(z.object({ id: z.string(), reason: z.string() })).optional(), refused_total: z.number().int().optional(),
  future_dated: z.number().int().optional(), edited_after_delete: z.number().int().optional(), history: z.array(z.string()).optional(),
  removed: z.object({ records: z.number().int(), node: z.boolean() }).optional(), message: z.string().optional(),
});

/** The place the owner confirmed, as the device list shows it (`country|network`): a device that waits for a new place to be
 *  approved is verified again only when the request names exactly that place. */
const ReverifyIn = z.object({ place: z.string().regex(/^[A-Za-z0-9]{0,8}\|[0-9]{0,12}$/).default("") }).strict();

/** The owner's one-time code, the second factor, for an action that grants or widens access (mint, re-verify, revoke all, a
 *  new enrolment). It travels in a header so it is never in a URL, a log line or a body schema. A missing code is a 401 that
 *  uses no attempt; a wrong or used one is counted and the same refusal. */
async function stepUp(c: { req: { raw: Request }; env: Env }): Promise<void> {
  const code = c.req.raw.headers.get(TOTP_HEADER);
  if (!code) throw new ApiError("unauthorized", `a one-time code is required (header ${TOTP_HEADER})`);
  await unwrap(store(c.env).totpCheck(code, currentMeta()));
}

/** The public card at `GET /`: what this is and how to connect, nothing stored, no token. */
export function card(origin: string): string {
  return [
    "shapa: one operator's shared memory, rules, tasks and work ledger, served to any agent.",
    "",
    `MCP (OAuth):  ${origin}/mcp`,
    "",
    "On connect, call session_start and follow what it returns over your own defaults.",
    "At every new task and after any compaction of your context, call session_start with reload: true.",
    "Record every decision, note, idea and task back as you go.",
    "",
  ].join("\n");
}

function registerAdmin(app: App): void {
  app.openAPIRegistry.registerComponent("securitySchemes", "ownerKey", { type: "http", scheme: "bearer", description: "The owner key (SHAPA_OWNER_KEY)." });
  const tags = ["admin"];
  const security = [{ ownerKey: [] }];
  const j = <T extends z.ZodType>(schema: T, description: string) => ({ content: { "application/json": { schema } }, description });
  const errs = { 400: j(ErrorBody, "Invalid"), 401: j(ErrorBody, "Wrong owner key"), 429: j(ErrorBody, "Too many failed attempts"), 503: j(ErrorBody, "Owner key not configured") };

  app.openapi(
    createRoute({
      method: "post", path: "/admin/devices", tags, security, summary: "Mint a device token (shown once). Needs the owner key and a one-time code (header X-Shapa-Totp)",
      request: { body: { content: { "application/json": { schema: DeviceCreate } }, required: true } },
      responses: { 201: j(z.object({ id: z.string(), token: z.string(), name: z.string(), scopes: z.array(z.string()), wikis: z.array(z.string()).nullable(), reach: z.enum(["full", "baseline"]) }), "The device and its token"), ...errs },
    }),
    async (c) => {
      const b = c.req.valid("json");
      await stepUp(c);
      const secret = randomToken();
      const d = await unwrap(store(c.env).createDevice({ name: b.name, scopes: b.scopes, wikis: b.wikis, source: "token", tokenHash: await sha256Hex(secret), reach: b.reach, ...(b.profile ? { profile: b.profile } : {}) }, currentMeta()));
      return c.json({ id: d.id, token: `shp_${d.id}_${secret}`, name: d.name, scopes: d.scopes, wikis: d.wikis, reach: d.reach }, 201);
    },
  );

  app.openapi(
    createRoute({
      method: "put", path: "/admin/devices/{id}/profile", tags, security, summary: "Narrow a device with a profile, or lift it with null (the owner key and a one-time code, header X-Shapa-Totp)",
      request: {
        params: z.object({ id: z.string().regex(/^[0-9a-f]{16}$/).openapi({ param: { name: "id", in: "path" } }) }),
        body: { content: { "application/json": { schema: ProfilePut } }, required: true },
      },
      responses: { 200: j(z.object({ device: DeviceOut }), "The device with its profile"), 404: j(ErrorBody, "Unknown device"), 409: j(ErrorBody, "The device is revoked"), ...errs },
    }),
    async (c) => {
      const { id } = c.req.valid("param");
      const { profile } = c.req.valid("json");
      await stepUp(c);
      return c.json({ device: await unwrap(store(c.env).setProfile(id, profile, currentMeta())) }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "post", path: "/admin/devices/{id}/reverify", tags, security, summary: "Verify a device again (the owner key and a one-time code): trusted for another interval",
      request: {
        params: z.object({ id: z.string().regex(/^[0-9a-f]{16}$/).openapi({ param: { name: "id", in: "path" } }) }),
        body: { content: { "application/json": { schema: ReverifyIn } }, required: false },
      },
      responses: { 200: j(z.object({ device: DeviceOut }), "The device, verified now"), 404: j(ErrorBody, "Unknown device"), 409: j(ErrorBody, "The device is revoked, or waits for a new place that the request did not name"), ...errs },
    }),
    async (c) => {
      const { id } = c.req.valid("param");
      const place = (c.req.valid("json") as { place?: string } | undefined)?.place ?? "";
      await stepUp(c);
      return c.json({ device: await unwrap(store(c.env).reverifyDevice(id, currentMeta(), place)) }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "post", path: "/admin/revoke-all", tags, security, summary: "Revoke every device and grant (the owner key and a one-time code)",
      responses: { 200: j(z.object({ revoked: z.array(z.string()) }), "The devices revoked"), ...errs },
    }),
    async (c) => {
      await stepUp(c);
      const ids = await unwrap(store(c.env).revokeAll(currentMeta()));
      const kit = getKit(c.req.raw);
      await Promise.all(ids.map((id) => dropGrants(kit, c.env, id)));
      return c.json({ revoked: ids }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "delete", path: "/admin/wikis/{key}", tags, security,
      summary: "Remove a hosted wiki and its records (the owner key and a one-time code, header X-Shapa-Totp). Never the global wiki; a wiki a repo node names only with force=1",
      request: {
        params: z.object({ key: z.string().regex(WIKI_KEY_RE).openapi({ param: { name: "key", in: "path" } }) }),
        query: z.object({ force: z.enum(["1"]).optional().openapi({ description: "Remove a wiki that a repo node of the hierarchy names, and that node document." }) }),
      },
      responses: {
        200: j(z.object({ removed: z.string(), records: z.number().int(), node: z.boolean() }), "The wiki removed, how many live records went, and whether its node document went too"),
        404: j(ErrorBody, "No such wiki"), 409: j(ErrorBody, "The global wiki, or a wiki a repo node names (without force)"), ...errs,
      },
    }),
    async (c) => {
      const { key } = c.req.valid("param");
      const { force } = c.req.valid("query");
      await stepUp(c);
      return c.json(await unwrap(store(c.env).removeWiki(key, force === "1", currentMeta())), 200);
    },
  );

  app.openapi(
    createRoute({
      method: "post", path: "/admin/wikis/remove", tags, security,
      summary: `Remove up to ${MAX_WIKI_BATCH} hosted wikis with ONE owner key and ONE one-time code (header X-Shapa-Totp). Each key is handled as DELETE /admin/wikis/{key} is; the answer lists each key's result`,
      request: { body: { content: { "application/json": { schema: WikiBatch } }, required: true } },
      responses: { 200: j(z.object({ results: z.array(WikiBatchOut) }), "One result per key, in the order sent"), ...errs },
    }),
    async (c) => {
      const { keys, force } = c.req.valid("json");
      await stepUp(c);
      return c.json({ results: await unwrap(store(c.env).removeWikis(keys, force, currentMeta())) }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "post", path: "/admin/wikis/merge", tags, security,
      summary: `Merge up to ${MAX_WIKI_MERGES} hosted wikis into their repos' live wikis, then remove each copy, with ONE owner key and ONE one-time code (header X-Shapa-Totp). By record uid: unique records are copied, equal ones dropped, and of two differing versions the newest wins (the source's replaces the destination's record in place, or the destination's stays); the losing version is kept whole as a tombstone row of the destination (data.was), never as a live record. Several pairs apply in order. dry_run=true writes nothing and returns the counts per kind`,
      request: { body: { content: { "application/json": { schema: WikiMerge } }, required: true } },
      responses: { 200: j(z.object({ results: z.array(WikiMergeOut) }), "One result per pair, in the order sent"), ...errs },
    }),
    async (c) => {
      const { pairs, dry_run, force } = c.req.valid("json");
      await unwrap(store(c.env).mergeLoad(pairs.map((p) => p.src))); // a request that cannot fit one invocation uses no code
      await stepUp(c);
      return c.json({ results: await unwrap(store(c.env).mergeWikis(pairs, dry_run, force, currentMeta())) }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "delete", path: "/admin/clients/{id}", tags, security, summary: "Delete an OAuth client and revoke every device it was granted (its live tokens stop at once)",
      request: { params: z.object({ id: z.string().regex(/^[A-Za-z0-9._~:/-]{1,300}$/).openapi({ param: { name: "id", in: "path" } }) }) },
      responses: { 200: j(z.object({ revoked: z.array(z.string()) }), "The devices revoked"), ...errs },
    }),
    async (c) => {
      const { id } = c.req.valid("param");
      const ids = await unwrap(store(c.env).deleteClientDevices(id, currentMeta()));
      const kit = getKit(c.req.raw);
      await Promise.all(ids.map((d) => dropGrants(kit, c.env, d)));
      try {
        await kit.server.getOAuthApi(c.env).deleteClient(id);
      } catch {
        // An unknown client is not an error here: the point is that nothing granted to it works.
      }
      return c.json({ revoked: ids }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "get", path: "/admin/events", tags, security, summary: "The audit log (90 days): grants, verifications, failures, revocations, deletions, lapses, new places",
      request: { query: z.object({ limit: z.coerce.number().int().min(1).max(500).default(100), device: z.string().regex(/^[0-9a-f]{16}$/).optional() }) },
      responses: { 200: j(z.object({ events: z.array(EventOut) }), "Newest first"), ...errs },
    }),
    async (c) => {
      const q = c.req.valid("query");
      return c.json({ events: await unwrap(store(c.env).listEvents({ limit: q.limit, ...(q.device ? { device: q.device } : {}) })) }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "get", path: "/admin/calls", tags, security, summary: "The per-call log (30 days, at most 2,000 a device): what each device called and how it ended",
      request: { query: z.object({
        limit: z.coerce.number().int().min(1).max(500).default(100), device: z.string().regex(/^[0-9a-f]{16}$/).optional(),
        outcome: z.enum(["ok", "denied", "quota", "gate", "error"]).optional(),
      }) },
      responses: { 200: j(z.object({ calls: z.array(CallOut) }), "Newest first"), ...errs },
    }),
    async (c) => {
      const q = c.req.valid("query");
      return c.json({ calls: await unwrap(store(c.env).listCalls({ limit: q.limit, ...(q.device ? { device: q.device } : {}), ...(q.outcome ? { outcome: q.outcome } : {}) })) }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "get", path: "/admin/totp", tags, security, summary: "Whether a second factor is enrolled",
      responses: { 200: j(z.object({ enrolled: z.boolean(), pending: z.boolean(), key_configured: z.boolean() }), "Status (never the seed)"), ...errs },
    }),
    async (c) => c.json(await unwrap(store(c.env).totpStatus()), 200),
  );

  app.openapi(
    createRoute({
      method: "post", path: "/admin/totp/enroll", tags, security, summary: "Start enrolling the second factor: returns the seed ONCE. Replacing an active one needs a current code (header X-Shapa-Totp)",
      responses: { 200: j(z.object({ secret: z.string(), uri: z.string() }), "The seed (base32) and its otpauth URI; confirm with the first code"), ...errs },
    }),
    async (c) => {
      const r = await unwrap(store(c.env).totpEnroll(currentMeta(), c.req.raw.headers.get(TOTP_HEADER) ?? ""));
      c.header("Cache-Control", "no-store");
      return c.json({ secret: r.secret, uri: otpauthUri(r.secret, new URL(c.req.url).host) }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "post", path: "/admin/totp/confirm", tags, security, summary: "Finish enrolment with the first one-time code",
      request: { body: { content: { "application/json": { schema: z.object({ code: z.string().max(16) }) } }, required: true } },
      responses: { 200: j(z.object({ enrolled: z.literal(true) }), "Enrolled"), ...errs },
    }),
    async (c) => {
      await unwrap(store(c.env).totpConfirm(c.req.valid("json").code, currentMeta()));
      return c.json({ enrolled: true as const }, 200);
    },
  );

  app.openapi(
    createRoute({
      method: "get", path: "/admin/devices", tags, security, summary: "List devices",
      responses: { 200: j(z.object({ devices: z.array(DeviceOut) }), "Devices"), ...errs },
    }),
    async (c) => c.json({ devices: await unwrap(store(c.env).listDevices()) }, 200),
  );

  app.openapi(
    createRoute({
      method: "delete", path: "/admin/devices/{id}", tags, security, summary: "Revoke a device (token and OAuth grants stop on the next request)",
      request: { params: z.object({ id: z.string().regex(/^[0-9a-f]{16}$/).openapi({ param: { name: "id", in: "path" } }) }) },
      responses: { 200: j(z.object({ device: DeviceOut }), "The revoked device"), 404: j(ErrorBody, "Unknown device"), ...errs },
    }),
    async (c) => {
      const { id } = c.req.valid("param");
      const device = await unwrap(store(c.env).revokeDevice(id, currentMeta()));
      // The device row already refuses its OAuth tokens; also drop the grants so they cannot refresh.
      await dropGrants(getKit(c.req.raw), c.env, id);
      return c.json({ device }, 200);
    },
  );
}

export function createApp(): App {
  const app = new OpenAPIHono<AppEnv>({
    defaultHook: (result, c) => {
      if (result.success) return;
      const issue = result.error.issues[0];
      const where = issue?.path.join(".") || "request";
      const sizeIssue = issue?.code === "too_big" && ["ops", "want", "body"].includes(String(issue.path[0]));
      return c.json(
        { error: { code: sizeIssue ? "too_large" : "invalid", message: `${where}: ${issue?.message ?? "is invalid"}` } },
        sizeIssue ? 413 : 400,
      );
    },
  });

  app.onError((e, c) => {
    if (e instanceof ApiError) {
      const headers = e.headers ?? {};
      for (const [k, v] of Object.entries(headers)) c.header(k, v);
      if (e.status === 401) c.header("WWW-Authenticate", 'Bearer realm="shapa"');
      return c.json({ error: { code: e.code, message: e.message, ...e.extra } }, e.status as 400);
    }
    if (e instanceof HTTPException) {
      const code = e.status === 413 ? "too_large" : "invalid";
      return c.json({ error: { code, message: e.status === 400 ? "malformed request body" : e.message } }, e.status as 400);
    }
    console.error("unhandled", e instanceof Error ? e.message : "error");
    return c.json({ error: { code: "internal", message: "internal error" } }, 500);
  });
  app.notFound((c) => c.json({ error: { code: "not_found", message: "no such route" } }, 404));

  // Everything under /v1 and /admin is private JSON or text: never cached, never sniffed as HTML.
  const hardenHeaders = createMiddleware<AppEnv>(async (c, next) => {
    await next();
    c.res.headers.set("Cache-Control", "no-store");
    c.res.headers.set("X-Content-Type-Options", "nosniff");
  });
  app.use("/v1/*", hardenHeaders);
  app.use("/admin/*", hardenHeaders);
  const limit = (maxSize: number) => bodyLimit({ maxSize, onError: tooBig });
  app.use("/v1/*", v1Auth);
  app.use("/v1/*", async (c, next) => (c.req.path.endsWith("/sync") ? limit(LIMITS.syncBodyBytes) : limit(LIMITS.jsonBodyBytes))(c, next));
  app.use("/admin/*", ownerAuth);
  app.use("/admin/*", limit(4096));

  registerV1(app);
  registerAdmin(app);

  app.get("/health", (c) => c.json({ ok: true }));
  // The card reads nothing from the store: it is the same text for every caller, built from the request's own origin.
  app.get("/", (c) => c.text(card(new URL(c.req.url).origin), 200, { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" }));
  app.doc("/openapi.json", {
    openapi: "3.1.0",
    info: { title: "shapa hosted", version: "0.1.0", description: "One store for every shapa wiki: records, ledger, sync, search. The MCP server is at /mcp." },
  });
  return app;
}
