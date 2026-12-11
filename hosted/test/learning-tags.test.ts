import { describe, expect, it } from "vitest";
import { freshKey, get, put, rec, row, send, setup, sync } from "./helpers.js";
import { mempmIn, sessionText } from "./mcp-helpers.js";

// The learning loop's tags (`shapa learn`) are system tags like stage:* and project:*: never a topic, listed only with
// `system=1`, and a principle row written on another machine still syncs in from a full device.

const PRINCIPLE_TAGS = [
  "principle", "evidence:3", "serves:my-repo/F1", "violations:2", "revisions:1", "last-seen:2026-11-13T10:00:00Z",
  "repeats:1", "learned", "learned-at:2026-11-13T10:00:00Z", "generalized-into:global:R1", "repeat-of:R7", "churn",
];

const tagsOf = async (token: string, q: string) => (await get(`/v1/tags${q}`, token)).body.tags as { tag: string }[];

describe("the learning loop's tags are system tags", () => {
  it("accepts a principle from a full device on sync, and keeps its tags out of the topics and the tag index", async () => {
    const { token, w } = await setup();
    const topic = `topic-${freshKey()}`;
    const r = await sync(token, w, { ops: [put(row("R1", "Install with npm in a worktree", { tags: [...PRINCIPLE_TAGS, topic] }))] });
    expect(r.body.results.map((x: { status: string }) => x.status)).toEqual(["accepted"]);
    expect((await get(rec(w, "/R1"), token)).body.tags).toEqual(expect.arrayContaining(PRINCIPLE_TAGS));

    expect((await tagsOf(token, `?wiki=${w}`)).map((x) => x.tag)).toEqual([topic]);
    expect((await tagsOf(token, `?wiki=${w}&system=1`)).map((x) => x.tag)).toEqual(expect.arrayContaining([topic, ...PRINCIPLE_TAGS]));
    // R1 is churned (it needs enforcement, not rewording) and R2 is a plain principle: both are live rules, stored with their tags. Neither
    // the session start nor a reload prints them (M68, J275, F45: stage 0 alone; the rest loads by scope), and no tag is ever printed.
    const live = await sync(token, w, { ops: [put(row("R2", "Run the formatter first", { tags: PRINCIPLE_TAGS.filter((t) => t !== "churn") }))] });
    expect(live.body.results[0].status).toBe("accepted");
    expect(mempmIn(await sessionText(token, { wiki: w })).P).toEqual([]);
    const session = await sessionText(token, { wiki: w, reload: true, trigger: "task" });
    expect(mempmIn(session).P).toEqual([]);
    for (const t of PRINCIPLE_TAGS) expect(session, t).not.toContain(`"${t}"`);
    expect(JSON.stringify((await get(rec(w, "/R2"), token)).body)).toContain("Run the formatter first");
  });

  it("refuses a lookalike of a learning tag, and still takes the exact words as ordinary topics where they are not the tag", async () => {
    const { token, w } = await setup();
    for (const tag of ["Principle", "ＰRINCIPLE", "Serves:x", "violations​:2"]) {
      const r = await send("POST", rec(w), { token, body: { type: "rule", summary: `look ${freshKey()}`, tags: [tag] } });
      expect(r.status, tag).toBe(400);
    }
    const ok = await send("POST", rec(w), { token, body: { type: "rule", summary: `plain ${freshKey()}`, tags: ["principles", "servers"] } });
    expect(ok.status).toBe(201);
  });
});

describe("a wiki keeps every principle (no count cap): none is printed by the session start or a reload", () => {
  it("syncs more than 60 principles in and keeps each one, while the start and the reload carry stage 0 alone", async () => {
    const { token, w } = await setup();
    const ops = Array.from({ length: 180 }, (_, i) => put(row(`R${100 + i}`, `Principle number ${i} says keep the plan in step`, { tags: ["principle"] })));
    for (let i = 0; i < ops.length; i += 60) {
      const r = await sync(token, w, { ops: ops.slice(i, i + 60) });
      expect(r.body.results.every((x: { status: string }) => x.status === "accepted")).toBe(true);
    }
    for (const id of ["R100", "R279"]) expect((await get(rec(w, `/${id}`), token)).status).toBe(200);
    expect(mempmIn(await sessionText(token, { wiki: w, budget: 40_000 })).P).toEqual([]);
    const session = await sessionText(token, { wiki: w, reload: true, trigger: "task" });
    expect(mempmIn(session).P).toEqual([]);
    expect(session).not.toContain("MEMPM CUT");   // nothing was left out of a list that never held them
  });
});
