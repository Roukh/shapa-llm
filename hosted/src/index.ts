// Entry point. Dispatch by path:
//   /mcp and its protected-resource metadata (also at the root path) -> OAuth resource server (device token or OAuth token) -> MCP
//   /authorize                               -> consent page (owner key + one-time code)
//   /token                                   -> refresh-replay check, then the OAuth authorization server
//   /.well-known/*, /register                -> OAuth authorization server
//   everything else                          -> Hono app (/health, /openapi.json, /admin, /v1)
// Every request runs with the address, country and network Cloudflare saw (meta.ts), for the audit log and the new-place check.

import { createApp } from "./app.js";
import { sha256Hex, store } from "./auth.js";
import { authorize } from "./consent.js";
import { unwrap } from "./errors.js";
import { getKit } from "./kit.js";
import { currentMeta, metaOf, withMeta } from "./meta.js";
import { dropGrants, type OAuthKit } from "./oauth.js";

export { ShapaStore } from "./store.js";

const app = createApp();
const PRM_ROOT_PATH = "/.well-known/oauth-protected-resource";
const PRM_PATH = `${PRM_ROOT_PATH}/mcp`;
/** A token request is a short form. A longer body is refused here, before the library reads it: the library parses the whole
 *  form, so a refresh token padded past a limit that only this check applied would skip the replay detection below. */
const TOKEN_BODY_MAX = 8192;

/** The body as text, or null when it is longer than the cap (read as a stream, so an unbounded body is never buffered). */
async function cappedText(request: Request): Promise<string | null> {
  const declared = Number(request.headers.get("content-length"));
  if (Number.isFinite(declared) && declared > TOKEN_BODY_MAX) return null;
  const body = request.clone().body;
  if (!body) return "";
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > TOKEN_BODY_MAX) {
      await reader.cancel();
      return null;
    }
    chunks.push(value);
  }
  const all = new Uint8Array(size);
  let at = 0;
  for (const c of chunks) {
    all.set(c, at);
    at += c.byteLength;
  }
  return new TextDecoder().decode(all);
}

/** A refresh token is single-use: the provider accepts the previous one once more (a lost response), which would let a stolen
 *  token and the real one race. Here a token it already accepted, presented again, ends the grant (OAuth 2.1, s4.3.1: replay of
 *  an invalidated refresh token revokes the grant). What is remembered is the token's hash, and only after the provider
 *  accepted it, so a made-up token can never name someone else's device. */
async function token(request: Request, env: Env, ctx: ExecutionContext, kit: OAuthKit): Promise<Response> {
  if (request.method !== "POST") return kit.server.fetch(request, env, ctx);
  const text = await cappedText(request);
  if (text === null) {
    return Response.json(
      { error: "invalid_request", error_description: `the request body is longer than ${TOKEN_BODY_MAX} bytes` },
      { status: 400, headers: { "Cache-Control": "no-store", Pragma: "no-cache" } },
    );
  }
  const form = new URLSearchParams(text);
  const refresh = form.get("grant_type") === "refresh_token" ? form.get("refresh_token") : null;
  if (!refresh) return kit.server.fetch(request, env, ctx);

  const s = store(env);
  const hash = await sha256Hex(refresh);
  const meta = currentMeta();
  const replayed = await unwrap(s.refreshUsed(hash));
  if (replayed) {
    await unwrap(s.replayDetected(replayed, meta));
    await dropGrants(kit, env, replayed);
    return Response.json(
      { error: "invalid_grant", error_description: "this refresh token was already used: the grant is revoked, sign in again" },
      { status: 400, headers: { "Cache-Control": "no-store", Pragma: "no-cache" } },
    );
  }
  const res = await kit.server.fetch(request, env, ctx);
  if (res.ok) {
    const device = refresh.split(":")[0] ?? "";
    // Two requests with one token can both pass the check above before either is noted: the second to be noted is the replay.
    if (!(await unwrap(s.refreshNote(hash, device)))) {
      await unwrap(s.replayDetected(device, meta));
      await dropGrants(kit, env, device);
    }
  }
  return res;
}

function dispatch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> | Response {
  const { pathname } = new URL(request.url);
  const kit = getKit(request);
  if (pathname === "/mcp" || pathname.startsWith("/mcp/") || pathname === PRM_PATH) {
    return kit.mcp.fetch(request, env, ctx);
  }
  // Some clients probe the root metadata path first: serve the same document as the /mcp one.
  if (pathname === PRM_ROOT_PATH && (request.method === "GET" || request.method === "HEAD")) {
    const url = new URL(request.url);
    url.pathname = PRM_PATH;
    return kit.mcp.fetch(new Request(url, request), env, ctx);
  }
  if (pathname === "/authorize") return authorize(request, env, kit);
  if (pathname === "/token") return token(request, env, ctx, kit);
  if (pathname.startsWith("/.well-known/") || pathname === "/register") {
    return kit.server.fetch(request, env, ctx);
  }
  return app.fetch(request, env, ctx);
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    return withMeta(metaOf(request), () => dispatch(request, env, ctx));
  },
} satisfies ExportedHandler<Env>;
