// What the Worker knows about where a request came from (the audit log and the new-place check read it): the
// address, country and network (ASN) Cloudflare saw, and the user agent. Cloudflare sets `cf-connecting-ip` and
// `request.cf`; nothing here comes from a header a client can choose, except the user agent, which is only logged.
//
// The OAuth resource server calls `validateToken` without the request, so the meta rides in async local storage,
// set once per request in index.ts.

import { AsyncLocalStorage } from "node:async_hooks";

export interface ReqMeta {
  ip: string;
  country: string;
  asn: string;
  ua: string;
}

const NONE: ReqMeta = { ip: "unknown", country: "", asn: "", ua: "" };
const store = new AsyncLocalStorage<ReqMeta>();

const clip = (s: unknown, n: number): string => (typeof s === "string" || typeof s === "number" ? String(s).replace(/[\u0000-\u001f\u007f]/g, " ").slice(0, n) : "");

export function metaOf(request: Request): ReqMeta {
  const cf = (request as Request & { cf?: { country?: unknown; asn?: unknown } }).cf;
  return {
    ip: clip(request.headers.get("cf-connecting-ip"), 64) || "unknown",
    country: /^[A-Z]{2}$|^T1$|^XX$/.test(String(cf?.country ?? "")) ? String(cf?.country) : "",
    asn: /^\d{1,10}$/.test(String(cf?.asn ?? "")) ? String(cf?.asn) : "",
    ua: clip(request.headers.get("user-agent"), 200),
  };
}

export const withMeta = <T>(meta: ReqMeta, fn: () => T): T => store.run(meta, fn);
export const currentMeta = (): ReqMeta => store.getStore() ?? NONE;
