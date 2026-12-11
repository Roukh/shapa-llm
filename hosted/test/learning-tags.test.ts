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
    // R1 is churned (it needs enforcement, not rewording): it is no principle for the ranking, but it is a live rule, so a reload loads
    // it after the principles. A principle that is not churned prints as a P entry: its summary, never a tag. The session start itself
    // carries the stage-0 rules alone (M68, J275), so the principles are read through the reload.
    const live = await sync(token, w, { ops: [put(row("R2", "Run the formatter first", { tags: PRINCIPLE_TAGS.filter((t) => t !== "churn") }))] });
    expect(live.body.results[0].status).toBe("accepted");
    expect(mempmIn(await sessionText(token, { wiki: w })).P).toEqual([]);
    const session = await sessionText(token, { wiki: w, reload: true, trigger: "task" });
    expect(mempmIn(session).P.map((e) => e[2])).toEqual(["Run the formatter first", "Install with npm in a worktree"]);
    for (const t of PRINCIPLE_TAGS) expect(JSON.stringify(mempmIn(session)), t).not.toContain(t);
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

describe("a wiki keeps every principle (no count cap): the reload loads a bounded part and says what it left out", () => {
  it("syncs more than 60 principles in, prints the newest ones in a reload, and counts the rest in the cut note", async () => {
    const { token, w } = await setup();
    const ops = Array.from({ length: 180 }, (_, i) => put(row(`R${100 + i}`, `Principle number ${i} says keep the plan in step`, { tags: ["principle"] })));
    for (let i = 0; i < ops.length; i += 60) {
      const r = await sync(token, w, { ops: ops.slice(i, i + 60) });
      expect(r.body.results.every((x: { status: string }) => x.status === "accepted")).toBe(true);
    }
    expect(mempmIn(await sessionText(token, { wiki: w, budget: 40_000 })).P).toEqual([]); // the session start carries stage 0 alone
    const session = await sessionText(token, { wiki: w, reload: true, trigger: "task" });
    const p = mempmIn(session).P;
    expect(p.length).toBeGreaterThan(30);
    expect(p.length).toBeLessThanOrEqual(130); // the load cap (MEMPM_MAX.P)
    const cut = /MEMPM CUT: left out (\d+) rules \(P\)/.exec(session);
    expect(cut, session.slice(-600)).not.toBeNull();
    expect(Number(cut![1]) + p.length).toBe(180);
  });
});
