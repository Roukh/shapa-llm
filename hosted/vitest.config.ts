import { cloudflareTest } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

// The tests run inside workerd (miniflare) against the real Worker and Durable Object.
// The owner key is a test-only value injected here; nothing reads a .dev.vars file.
const bindings = {
  SHAPA_OWNER_KEY: "test-owner-key-0123456789abcdef0123456789",
  SHAPA_TOTP_KEY: "test-totp-key-0123456789abcdef0123456789",
};

/** The skill gate (F44, J262) is ON in production: an agent device's writes wait for `skill_match`. The suites that test the OTHER
 *  guards of an agent device (reach, supersede, notes, tags...) write as an agent without matching a skill first, so they run in the
 *  project with the gate switched off (`SHAPA_SKILL_GATE=0`); the gate's own suites, and the ones that run a whole agent session,
 *  run in the project where the binding is absent, which is how the deployed Worker runs. */
const GATED = ["test/skillgate.test.ts", "test/gate-breakit.test.ts", "test/freshness.test.ts"];

const project = (name: string, include: string[], exclude: string[], extra: Record<string, string>) => ({
  plugins: [cloudflareTest({ wrangler: { configPath: "./wrangler.jsonc" }, miniflare: { bindings: { ...bindings, ...extra } } })],
  test: { name, include, exclude, testTimeout: 20_000 },
});

export default defineConfig({
  test: {
    projects: [
      project("store", ["test/**/*.test.ts"], GATED, { SHAPA_SKILL_GATE: "0" }),
      project("gate", GATED, [], {}),
    ],
  },
});
