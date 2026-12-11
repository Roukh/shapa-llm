// OAuth 2.1 through @cloudflare/workers-oauth-provider: the authorization server (discovery,
// dynamic registration, PKCE, token endpoint) and, for the MCP endpoint, the resource server.
// A token issued after the owner approves a client carries a device id; like a device token it is
// resolved to a live device row on every request, so revoking the device refuses it at once.

import { OAuthAuthorizationServer, OAuthError, OAuthResourceServer, type OAuthResourceContext } from "@cloudflare/workers-oauth-provider";
import { liveCred, resolveDeviceBearer, store } from "./auth.js";
import { ApiError } from "./errors.js";
import { currentMeta } from "./meta.js";
import { SCOPES } from "./records.js";
import type { Cred } from "./store.js";
import { ACCESS_TOKEN_TTL_S, REFRESH_MAX_AGE_S } from "./verify.js";

export interface AuthProps extends Record<string, unknown> {
  cred: Cred;
}

export interface OAuthKit {
  origin: string;
  mcpResource: string;
  server: OAuthAuthorizationServer<Env>;
  mcp: OAuthResourceServer<Env, AuthProps>;
}

const kits = new Map<string, OAuthKit>();

/** The origin this request was served at (the OAuth issuer and resource are built from it). */
export function originOf(request: Request): string {
  return new URL(request.url).origin;
}

/** The OAuth role objects for an origin. The issuer and resource URL are absolute, so they are
 * built on first use (per origin) rather than at module load. */
export function oauthKit(
  origin: string,
  mcpHandler: (request: Request, env: Env, ctx: OAuthResourceContext<AuthProps>) => Promise<Response>,
): OAuthKit {
  const cached = kits.get(origin);
  if (cached) return cached;
  const mcpResource = `${origin}/mcp`;
  const server = new OAuthAuthorizationServer<Env>({
    issuer: origin,
    resources: [mcpResource],
    authorizeEndpoint: "/authorize",
    tokenEndpoint: "/token",
    clientRegistrationEndpoint: "/register",
    scopesSupported: [...SCOPES],
    // An access token lives an hour; a refresh token rotates on every use and the grant ends 14 days after the sign-in
    // however often it is refreshed (a fixed lifetime, never an idle one: using it does not extend it).
    accessTokenTTL: ACCESS_TOKEN_TTL_S,
    refreshTokenTTL: REFRESH_MAX_AGE_S,
    // Every code exchange and every refresh asks the store again: a revoked grant, a lapsed verification and a new place
    // end the grant here (`invalid_grant` also revokes it in the provider), so a client must sign in again.
    tokenExchangeCallback: async (options) => {
      const r = await store(options.env).checkGrant(options.userId, currentMeta());
      if (!r.ok) throw new OAuthError("invalid_grant", { description: r.message });
    },
  });
  const mcp = new OAuthResourceServer<Env, AuthProps>({
    resourceMetadata: { resource: mcpResource, authorization_servers: [origin], resource_name: "shapa" },
    validateToken: (env) => async (resource, token) => {
      try {
        const cred = await resolveBearer(server, env, resource, token);
        return cred ? { props: { cred }, audience: resource } : null;
      } catch (e) {
        if (e instanceof ApiError) throw new OAuthError("invalid_token", { description: e.message });
        throw e;
      }
    },
    handler: { fetch: (request, env, ctx) => mcpHandler(request, env, ctx) },
  });
  if (kits.size >= 8) kits.clear();
  const kit = { origin, mcpResource, server, mcp };
  kits.set(origin, kit);
  return kit;
}

/** A bearer token to a store credential: a device token, or an OAuth access token for the MCP
 * resource. Returns null unless the device behind it is live and verified (so revocation takes effect now), and throws
 * the reason (`ApiError` 401) when the owner can fix it by verifying again. */
export async function resolveBearer(
  server: OAuthAuthorizationServer<Env>, env: Env, resource: string, token: string,
): Promise<Cred | null> {
  if (token.startsWith("shp_")) return resolveDeviceBearer(env, token);
  const t = await server.validateToken<{ deviceId?: string }>(resource, token, env);
  const id = t?.props?.deviceId;
  if (typeof id !== "string") return null;
  return liveCred(env, { device: id, meta: currentMeta() });
}

/** Drop a device's OAuth grants so it cannot refresh (best effort: the revoked device row is what refuses its tokens at once). */
export async function dropGrants(kit: OAuthKit, env: Env, deviceId: string): Promise<void> {
  const api = kit.server.getOAuthApi(env);
  try {
    const grants = await api.listUserGrants(deviceId);
    await Promise.all(grants.items.map((g) => api.revokeGrant(g.id, deviceId)));
  } catch {
    // Nothing to drop, or KV is unwell: the device row still refuses every token.
  }
}

