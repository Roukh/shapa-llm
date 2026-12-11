import { describe, expect, it } from "vitest";
import { MEMPM_CUT, MEMPM_HEAD, MEMPM_KEYS, MEMPM_MAX, cutNote, mempmBlock, mempmJson, mempmSection, type Mempm } from "../src/instructions.js";

// The same entries and the same expected text as tests/test_parity.py, so the Worker's and the local engine's blocks
// stay one shape. The escapes are built from a backslash and hex digits, never typed.
const B = String.fromCharCode(92);
const LS = String.fromCharCode(0x2028);
const SAMPLE: Mempm = { P: [["R1", "2026-11-20", `say "hi" <b>&</b>${LS}x`]], X: [], M: [["M2", "2026-11-19", 'a]],["b']] };
const EXPECTED =
  `{"P":[["R1","2026-11-20","say ${B}"hi${B}" ${B}u003cb${B}u003e${B}u0026${B}u003c/b${B}u003e${B}u2028x"]],"X":[],` +
  `"M":[["M2","2026-11-19","a]],[${B}"b"]]}`;

describe("the mempm block", () => {
  it("is compact JSON with the keys P, X, M in that order and the markup characters escaped", () => {
    expect(mempmJson(SAMPLE)).toBe(EXPECTED);
    expect(JSON.parse(EXPECTED)).toEqual(SAMPLE);
    expect([...MEMPM_KEYS]).toEqual(["P", "X", "M"]);
    expect(Object.keys(JSON.parse(mempmJson({ M: [], X: [], P: [] })))).toEqual(["P", "X", "M"]); // the key order is the block's, not the object's
  });

  it("cuts the longest list first, from its end, and prints nothing when nothing fits", () => {
    const entries = (n: number): [string, string, string][] => Array.from({ length: n }, (_, i) => [`R${i}`, "2026-11-20", `text number ${i}`]);
    const full: Mempm = { P: entries(MEMPM_MAX.P), X: entries(3), M: entries(MEMPM_MAX.M) };
    const whole = mempmBlock(full, 100_000);
    expect(whole.startsWith(`${MEMPM_HEAD}\n{"P":`)).toBe(true);
    const cut = mempmBlock(full, whole.length - 200);
    const got = JSON.parse(cut.split("\n")[1]!) as Mempm;
    expect(cut.length).toBeLessThanOrEqual(whole.length - 200);
    expect(got.X).toEqual(full.X); // the short list is left alone while a longer one can give way
    expect(got.P).toEqual(full.P.slice(0, got.P.length));
    expect(got.P.length + got.M.length).toBeLessThan(full.P.length + full.M.length);
    expect(mempmBlock(full, MEMPM_HEAD.length + 10)).toBe("");
  });

  it("fits block, joint and note in the room across a sweep, with exact counts (the local engine's sweep, same entries)", () => {
    const entries = (n: number, tag: string): [string, string, string][] => Array.from({ length: n }, (_, i) => [`${tag}${i + 1}`, "2026-11-20", `${tag} entry ${i + 1} ${"w".repeat(100)}`]);
    const m: Mempm = { P: entries(60, "P"), X: entries(25, "X"), M: entries(40, "M"), cut: { M: 7 } };
    const smallest = cutNote({ P: 60, X: 25, M: 47 }).length + 1;
    for (let room = smallest; room < 12_000; room += 7) {
      const { block, note } = mempmSection(m, room);
      const kept = block ? (JSON.parse(block.split("\n")[1]!) as Mempm) : { P: [], X: [], M: [] };
      const gone = { P: 60 - kept.P.length, X: 25 - kept.X.length, M: 40 - kept.M.length + 7 };
      expect(note, `room ${room}`).toBe(cutNote(gone));
      expect(block.length + (block && note ? 1 : 0) + note.length, `room ${room}`).toBeLessThanOrEqual(room);
    }
    expect(mempmSection(m, 5).block).toBe("");
    expect(mempmSection(m, 5).note).toBe(cutNote({ P: 60, X: 25, M: 47 }));
    expect(cutNote({ P: 3, X: 0, M: 2 }).startsWith("MEMPM CUT: left out 3 rules (P), 2 memories (M); not shown above. Load them: ")).toBe(true);
  });

  it("marks a count that is a floor with a plus, only where the read was bounded", () => {
    expect(cutNote({ P: 470, X: 0, M: 2 }, { P: true })).toContain("left out 470+ rules (P), 2 memories (M);");
    expect(cutNote({ P: 3, X: 1, M: 0 })).toContain("left out 3 rules (P), 1 mistakes (X);");
    expect(cutNote({ P: 0, X: 0, M: 0 }, { P: true })).toBe("");
  });

  it("says what a cut left out: exact counts, one line, never when nothing was cut, and the maximum's refusals count", () => {
    const entries = (n: number): [string, string, string][] => Array.from({ length: n }, (_, i) => [`R${i}`, "2026-11-20", `text number ${i}`]);
    const full: Mempm = { P: entries(20), X: entries(5), M: entries(20) };
    const whole = mempmSection(full, 100_000);
    expect(whole.note).toBe("");
    const room = whole.block.length - 300;
    const cut = mempmSection(full, room);
    const got = JSON.parse(cut.block.split("\n")[1]!) as Mempm;
    expect(cut.block.length + 1 + cut.note.length).toBeLessThanOrEqual(room);
    expect(cut.note.startsWith(MEMPM_CUT)).toBe(true);
    expect(cut.note).toContain(`${full.M.length - got.M.length} memories (M)`);
    expect(cut.note).not.toContain("\n");
    expect(mempmSection(full, 10)).toMatchObject({ block: "", note: cutNote({ P: 20, X: 5, M: 20 }), kept: { P: 0, X: 0, M: 0 } });
    expect(mempmSection({ ...full, X: [], P: [], M: [], cut: { X: 7 } }, 100_000).note).toContain("7 mistakes (X)");
  });
});
