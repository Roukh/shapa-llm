// How long a credential is trusted before the operator proves themselves again (hosted-reach.md, "Unified access").
// Every number is here so the docs, the CLI (tests/test_parity.py) and the tests read one value.

/** An OAuth access token lives one hour. */
export const ACCESS_TOKEN_TTL_S = 3600;
/** A refresh token (a grant) lives 14 days from the code exchange, however often it is used: the library's fixed lifetime. */
export const REFRESH_MAX_AGE_S = 1_209_600;
/** A grant or a device token is trusted this many days after the last owner key + TOTP check; `SHAPA_REVERIFY_DAYS` sets it. */
export const REVERIFY_DAYS_DEFAULT = 14;
/** The most `SHAPA_REVERIFY_DAYS` may say: a longer value would outlive the 90-day purge below. */
export const REVERIFY_DAYS_MAX = 90;
/** A device unverified this long is revoked (not just locked). */
export const PURGE_AFTER_DAYS = 90;
/** The audit log keeps events this long. */
export const EVENT_KEEP_DAYS = 90;
/** At most this many events are kept whatever their age (the oldest go first). */
export const EVENT_MAX_ROWS = 20_000;
/** Places (country + network) one device is known from; the oldest is forgotten past this. */
export const PLACES_MAX = 8;

export const DAY_MS = 86_400_000;

/** The re-verification interval in days. Anything that is not a whole number from 1 to 90 (0, negative, a word, empty) is
 *  the default, never "no limit": a mistyped variable cannot switch the check off. */
export function reverifyDays(env: { SHAPA_REVERIFY_DAYS?: unknown }): number {
  const raw = env.SHAPA_REVERIFY_DAYS;
  const n = typeof raw === "string" && /^\d{1,2}$/.test(raw.trim()) ? Number(raw.trim()) : typeof raw === "number" ? raw : NaN;
  return Number.isInteger(n) && n >= 1 && n <= REVERIFY_DAYS_MAX ? n : REVERIFY_DAYS_DEFAULT;
}

export const LAPSED_MESSAGE = "verification lapsed: prove yourself again (owner key and a one-time code): `shapa remote reverify`, or sign in again from the app";
export const PLACE_MESSAGE = "this credential came from a new place: prove yourself again (owner key and a one-time code): `shapa remote reverify`, or sign in again from the app";
