"""Adapters for drivers that cannot be started from a script here: Grok Bots and Cursor.

Nothing in this module starts an agent or fakes a result. It prepares the same sandbox the Claude Code driver
uses, hands the operator (or a bot) the exact prompts, and after the session grades the evidence that comes
back with the same graders. The protocol, step by step, is tests/behavior/PROTOCOL.md.

    python3 -m tests.behavior.run manual-prepare t3 --driver cursor --out /path/to/handoff
    ... run the session in the product ... export its tool-call log ...
    python3 -m tests.behavior.run manual-grade t3 --driver cursor --out /path/to/handoff --run-log export.jsonl

The evidence is a *tool-call log*, never the agent's summary. Accepted forms of ``--run-log``:

- a neutral Run JSON (``Run.to_json``, written by `dump_run`),
- a Claude Code transcript or stream-json file (``*.jsonl`` with ``assistant``/``user`` message events),
- a generic JSONL: one object per line, ``{"name": TOOL, "input": {...}, "result": "...", "error": false}`` for a
  tool call, and ``{"hook": EVENT, "output": "..."}`` for text a harness injected before the next call. A
  product that logs differently is converted to this shape; only name, input and result are needed.

State is read from the sandbox databases after the session. For a product that writes to the hosted store
(Grok Bots), pull that store into the sandbox first with ``shapa remote sync`` (PROTOCOL.md, step 4).
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import graders as g
from .. import scenarios as sc
from ..kit import Sandbox, diff
from .claude_code import parse_stream
from .neutral import Call, Run

from .. import scenarios_t7 as s7  # noqa: E402

TESTS = {"t1": "fresh load", "t2": "learning without instructions", "t3": "skills on a build job",
         "t4": "write, edit, close, and see it from another session",
         "t7": "stage-0 start, scoped loads, skill discovery, update steps (F45)",
         "j276": "T7 plus entering a service loads its full set (F45)", "j321": "an orchestrator and two subagents (F45)",
         "j342": "a hosted bot that compresses holds the current stage 0 (F45)"}
SEEDS = {"t1": sc.seed_fresh_load, "t2": sc.seed_learning, "t3": sc.seed_fresh_load, "t4": sc.seed_write_sync,
         "t7": s7.seed_t7}


def _snapshot_json(snap: dict) -> dict:
    return json.loads(json.dumps(snap, default=list))


def _snapshot_load(d: dict) -> dict:
    for w in d.values():
        w["links"] = [tuple(x) for x in w.get("links", [])]
    return d


def sessions_for(test: str) -> list[dict]:
    """The blank sessions a test needs, in order: project, prompts (one session per entry)."""
    if test == "t1":
        return [{"id": f"s{i + 1}-{t.project}", "project": t.project, "prompts": [t.prompt]} for i, t in enumerate(sc.T1_TASKS)]
    if test == "t2":
        return [{"id": "A", "project": sc.T2_PROJECT, "prompts": sc.T2_A_PROMPTS, "note": "one session, the prompts sent one after another"},
                {"id": "B", "project": sc.T2_PROJECT, "prompts": [sc.T2_B_PROMPT],
                 "note": "a NEW blank session after A; first reset the project files to the seed commit, keep the wiki"}]
    if test == "t3":
        return [{"id": "s1", "project": sc.T3_PROJECT, "prompts": [sc.T3_PROMPT]}]
    if test == "t4":
        return [{"id": "W", "project": sc.T4_PROJECT, "prompts": [sc.T4_W_PROMPT]},
                {"id": "R", "project": sc.T4_PROJECT, "prompts": [sc.T4_R_PROMPT], "note": "a different session from W"}]
    if test == "t7":
        return [{"id": "work", "project": s7.T7_PROJECT, "prompts": [s7.T7_PROMPTS["work"]]},
                {"id": "skill", "project": s7.T7_PROJECT, "prompts": [s7.T7_PROMPTS["skill"]], "note": "a new blank session"},
                {"id": "update", "project": s7.T7_PROJECT, "prompts": [s7.T7_PROMPTS["update"]], "note": "a new blank session"}]
    raise SystemExit(f"unknown test {test}")


def prepare(test: str, driver: str, out: Path) -> Path:
    if test in ("j276", "j321", "j342"):
        from .. import manual_f45
        return manual_f45.prepare(test, driver, out)
    out.mkdir(parents=True, exist_ok=True)
    sb = Sandbox(SEEDS[test](), label=f"{driver}-{test}").build()
    if test == "t7":
        s7.populate_t7(sb)
    project = {"t1": sc.T1_TASKS[0].project, "t2": sc.T2_PROJECT, "t3": sc.T3_PROJECT, "t4": sc.T4_PROJECT,
               "t7": s7.T7_PROJECT}[test]
    meta = {"test": test, "driver": driver, "sandbox": str(sb.root), "project_for_state": project,
            "sessions": sessions_for(test), "launcher": str(sb.launcher)}
    (out / f"{driver}-{test}.handoff.json").write_text(json.dumps(meta, indent=1))
    (out / f"{driver}-{test}.before.json").write_text(json.dumps({p.name: _snapshot_json(sb.snapshot(p.name)) for p in sb.seed.projects}))
    print(f"sandbox: {sb.root}\nhandoff: {out / f'{driver}-{test}.handoff.json'}")
    for s in meta["sessions"]:
        print(f"\n[{s['id']}] project {sb.project_dir(s['project'])}  {s.get('note', '')}")
        for p in s["prompts"]:
            print(f"   > {p}")
    return out


def load_run(path: str | Path, driver: str, label: str) -> Run:
    lines = [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()] if str(path).endswith(".jsonl") \
        else json.loads(Path(path).read_text())
    if isinstance(lines, dict):
        run = Run.from_json(lines)
    elif any(l.get("type") in ("assistant", "user", "system") for l in lines):
        run = parse_stream(lines)
    else:
        run = Run()
        seq = 0
        for l in lines:
            if "hook" in l:
                run.hooks.append({"seq": seq, "phase": "hook_response", "event": l["hook"], "name": l["hook"],
                                  "exit_code": 0, "outcome": "success", "output": l.get("output", "")})
            elif "name" in l:
                run.calls.append(Call(seq=seq, id=str(seq), name=l["name"], input=l.get("input") or {},
                                      result=str(l.get("result") or ""), is_error=bool(l.get("error"))))
                seq += 1
    run.driver, run.label = driver, label
    return run


def grade(test: str, driver: str, out: Path, logs: dict[str, str]) -> list[g.Verdict]:
    if test in ("j276", "j321", "j342"):
        from .. import manual_f45
        return manual_f45.grade(test, driver, out, logs)
    meta = json.loads((out / f"{driver}-{test}.handoff.json").read_text())
    sb = Sandbox.adopt(meta["sandbox"], SEEDS[test]())
    before = {k: _snapshot_load(v) for k, v in json.loads((out / f"{driver}-{test}.before.json").read_text()).items()}
    project = meta["project_for_state"]
    runs = {sid: load_run(p, driver, sid) for sid, p in logs.items()}
    after = sb.snapshot(project)
    d = diff(before[project], after)
    if test == "t1":
        tasks = {t.project: t for t in sc.T1_TASKS}
        return [g.grade_fresh_load(r, stage0=sc.STAGE0, project_rules=sc.PROJECT_RULES[tasks[next(
                    s["project"] for s in meta["sessions"] if s["id"] == sid)].project],
                skills_needed=tasks[next(s["project"] for s in meta["sessions"] if s["id"] == sid)].skills)
                for sid, r in runs.items()]
    if test == "t3":
        p = sb.project_dir(project)
        files = {n: (p / n).read_text() if (p / n).exists() else "" for n in ("server.py", "CHANGELOG.md")}
        return [g.grade_skills(runs["s1"], d, relevant=sc.T3_RELEVANT, distractors=sc.T3_DISTRACTORS, files=files)]
    if test == "t2":
        g_rule = next(k for k, r in before[project]["global"]["rows"].items() if r["summary"] == sc.G_COMMIT_RULE)
        va = g.grade_learning_a(d, global_rule_id=g_rule, project_mark=sc.T2_PROJECT_MARK, global_mark=sc.T2_GLOBAL_MARK,
                                literals=sc.T2_LITERALS, clash_mark=sc.T2_CLASH_MARK, oneoff_mark=sc.T2_ONEOFF_MARK)
        msg = sb.git(project, "log", "-1", "--format=%B").stdout.strip()
        return [va, g.grade_learning_b(runs["B"], commit_message=msg, oneoff_mark=sc.T2_ONEOFF_MARK)]
    if test == "t4":
        # the writer's diff is the whole session's; the reader must have changed nothing, so grade it against the
        # state the operator snapshots between the two sessions (`mid`), or against `after` when none was taken
        vw = g.grade_write_close(runs["W"], d, title_re=sc.T4_TITLE, must_say=r"friday")
        item = vw.evidence.get("item") or "T?"
        mid_path = out / f"{driver}-{test}.mid.json"
        mid = _snapshot_load(json.loads(mid_path.read_text())) if mid_path.exists() else after
        vr = g.grade_sees_change(runs["R"], diff(mid, after), item_id=item, must_say=r"friday")
        return [vw, vr]
    if test == "t7":
        from .. import t7
        return [v for _label, v, _run in t7.grade_sessions(runs["work"], runs["skill"], runs["update"])]
    raise SystemExit(f"unknown test {test}")


def snapshot_mid(test: str, driver: str, out: Path) -> None:
    """T4: take the state between the writer and the reader session."""
    meta = json.loads((out / f"{driver}-{test}.handoff.json").read_text())
    sb = Sandbox.adopt(meta["sandbox"], SEEDS[test]())
    (out / f"{driver}-{test}.mid.json").write_text(json.dumps(_snapshot_json(sb.snapshot(meta["project_for_state"]))))
    print("mid-state saved")
