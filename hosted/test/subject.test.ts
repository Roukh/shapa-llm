import { describe, expect, it } from "vitest";
import { SAME_SUBJECT, dice, sameSubject, tokens } from "../src/subject.js";
import cases from "./subject-cases.json";

// The same cases as tests/test_parity.py runs through the local engine's `learn._same_subject`: the lexical test an agent's
// supersede passes before it may delete a rule.

describe("same subject (the lexical half of learn._same_subject)", () => {
  it.each(cases.map((c, i) => [i, c] as const))("case %i agrees with the local engine", (_i, c) => {
    expect(sameSubject(c.text, c.summary, c.body), `${c.text} | ${c.summary}`).toBe(c.same);
  });

  it("tokenises like the engine: stop and negation words out, a light stem, short words out, digits kept", () => {
    expect([...tokens("Never commit the secrets using pnpm, it's wrong")].sort()).toEqual(["commit", "pnpm", "secret"]);
    expect([...tokens("Version 12 of ab")].sort()).toEqual(["12", "version"]);
    expect(dice(new Set(["a", "b"]), new Set(["b", "c"]))).toBe(0.5);
    expect(dice(new Set(), new Set(["a"]))).toBe(0);
    expect(SAME_SUBJECT).toBe(0.2);
  });
});
