"""T7 (F45): the commands. ``replay-t7`` runs the REAL commands of the hooks and the MCP server in a sandbox (no model
call): the SessionStart hook, the scope hook with Claude Code's payloads, the compaction start, the skill tools over
JSON-RPC, and ``shapa classify`` with ``shapa update --dry-run``. ``t7`` is the live form for Claude Code: blank sessions
whose tool-call logs and hook outputs the graders read. ``--code DIR`` runs every replayed command from another source
tree (a clean extract of ``origin/main``): the same checks must FAIL there."""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import graders as g
from . import graders_t7 as g7
from . import scenarios_t7 as s7
from .drivers.neutral import Run
from .kit import read_wiki

SID = "6e5a1c0d-7f3b-4e21-9a55-0000000007aa"


def _payload(proj: Path, event: str, **kw) -> str:
    return json.dumps({"session_id": SID, "cwd": str(proj), "hook_event_name": event, **kw})


def mcp_calls(sb, calls: list[tuple[str, dict]], cwd: Path) -> list[dict]:
    """Drive `shapa mcp` over stdio with initialize and one tools/call per entry; the parsed result of each call (the
    tool's JSON), or ``{"error": text}`` when the server answered with an error or the tool is missing."""
    msgs = [{"jsonrpc": "2.0", "id": 0, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t7", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    msgs += [{"jsonrpc": "2.0", "id": i + 1, "method": "tools/call", "params": {"name": n, "arguments": a}}
             for i, (n, a) in enumerate(calls)]
    r = sb.shapa("mcp", cwd=cwd, check=False, timeout=120, stdin="\n".join(json.dumps(m) for m in msgs) + "\n")
    by_id: dict[int, dict] = {}
    for line in r.stdout.splitlines():
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if isinstance(m, dict) and isinstance(m.get("id"), int):
            by_id[m["id"]] = m
    out = []
    for i in range(len(calls)):
        m = by_id.get(i + 1) or {}
        content = ((m.get("result") or {}).get("content") or [{}])[0].get("text", "") if m.get("result") else ""
        try:
            out.append(json.loads(content) if content else {"error": json.dumps(m.get("error") or "no answer")[:200]})
        except ValueError:
            out.append({"error": content[:200]})
    return out


def scope_hook(sb, proj: Path, tool: str, tool_input: dict, event: str = "PreToolUse", **kw) -> str:
    r = sb.shapa("scope", "--hook", cwd=proj, check=False, stdin=_payload(proj, event, tool_name=tool, tool_input=tool_input, **kw))
    return g7.ctx_of(r.stdout)


def drain(sb, proj: Path, tool: str, tool_input: dict, limit: int = 8) -> list[str]:
    """The same call repeated until the hook has nothing more to add: the hook gives a scope in ONE call, so this is that call
    and the empty answer to the next."""
    outs: list[str] = []
    for _ in range(limit):
        o = scope_hook(sb, proj, tool, tool_input)
        outs.append(o)
        if not o:
            break
    return outs


def _wiki(sb) -> dict:
    return read_wiki(sb.global_wiki)


def replay(args, new_sandbox, record) -> int:
    code = getattr(args, "code", None)
    # ---- 1-3: stage-0 start, scoped loads, the skills listing, the compaction ----
    sb = new_sandbox(args, s7.seed_t7(), "t7")
    s7.populate_t7(sb)
    sb.use_code(code)
    proj = sb.project_dir(s7.T7_PROJECT)
    run = Run(label="t7-replay", driver="replay:shapa hooks", session_id=SID)

    def hook(name: str, event: str, out: str, rc: int = 0) -> None:
        run.hooks.append({"seq": len(run.hooks), "phase": "hook_response", "event": event, "name": name,
                          "exit_code": rc, "outcome": "success", "output": out})

    start = sb.shapa("bootstrap", cwd=proj, check=False, stdin=_payload(proj, "SessionStart", source="startup"))
    hook("SessionStart:startup", "SessionStart", start.stdout, start.returncode)
    start_text = g7.ctx_of(start.stdout)
    steps = {
        "test": drain(sb, proj, "Bash", {"command": "pytest -q"}),
        "service": drain(sb, proj, "Read", {"file_path": str(proj / "apps" / "api" / "pay.py")}),
        "other": [scope_hook(sb, proj, "Bash", {"command": "git status"}), scope_hook(sb, proj, "Read", {"file_path": "README.md"})],
    }
    steps["repeat"] = [scope_hook(sb, proj, "Bash", {"command": "pytest -q"}),
                       scope_hook(sb, proj, "Read", {"file_path": str(proj / "apps" / "api" / "pay.py")})]
    comp = sb.shapa("bootstrap", cwd=proj, check=False, stdin=_payload(proj, "SessionStart", source="compact"))
    hook("SessionStart:compact", "SessionStart", comp.stdout, comp.returncode)
    steps["compact"] = drain(sb, proj, "Bash", {"command": "pytest -q"}, limit=10)
    explicit_test: list[str] = []
    for page in range(1, 30):    # the explicit load, page after page, until no page names a next one
        out = sb.shapa("scope", "load", "--action", "test", "--page", str(page), cwd=proj, check=False).stdout
        explicit_test.append(out)
        if "SCOPE MORE" not in out:
            break
    vs = g7.grade_start(start_text, stage0=sc_stage0(), unrelated=s7.T7_UNRELATED)
    vl = g7.grade_scope_loads(steps, after_test=s7.T7_AFTER_TEST, service_rules=s7.T7_SERVICE_RULES, service_cards=s7.T7_SERVICE_CARDS,
                              never=s7.T7_NEVER_LOADED, explicit_test=explicit_test)

    names = [f"filler-skill-{i:02d}" for i in range(s7.T7_SKILL_COUNT)] + ["api-contract", "release-notes"]
    pages, page, listed = [], 1, None
    while True:
        (listed,) = mcp_calls(sb, [("skill", {"action": "list", "page": page})], proj)
        pages.append(listed)
        if "next" not in listed or page >= 20 or "error" in listed:
            break
        page += 1
    (match,) = mcp_calls(sb, [("skill_match", {"text": s7.T7_SKILL_TASK})], proj)
    matched = [m.get("name") for m in match.get("skills", [])] if isinstance(match, dict) else []
    vk = g7.grade_skills_listing(pages, expected=names, match_names=matched, needed=s7.T7_NEEDED_SKILL)
    for part, v in (("start", vs), ("scope", vl), ("skills", vk)):
        v.test += " (replayed commands)" + (f" on {code}" if code else "")
        record(args, v, run, label=f"t7-replay-{part}")
    sb.cleanup()

    # ---- 2a: the work session of the live run: a service entered while the rules of an action are still owed ----
    replay_work(args, new_sandbox, record, code)

    # ---- 2b: a typical build session, counted call by call ----
    sb = new_sandbox(args, s7.seed_budget(), "t7b")
    s7.populate_budget(sb)
    sb.use_code(code)
    proj = sb.project_dir(s7.BUDGET_PROJECT)
    calls = []
    for shown, tool, tool_input, kind, expect in s7.BUDGET_CALLS:
        t0 = time.perf_counter()
        text = scope_hook(sb, proj, tool, tool_input)
        calls.append({"call": shown, "kind": kind, "expect": expect, "text": text, "ms": (time.perf_counter() - t0) * 1000})
    explicit: list[str] = []
    for page in range(1, 30):
        out = sb.shapa("scope", "load", "--action", "review", "--page", str(page), cwd=proj, check=False).stdout
        explicit.append(out)
        if "SCOPE MORE" not in out:
            break
    vb = g7.grade_budget(calls, totals=s7.BUDGET_TOTALS, rule_marks=s7.budget_rule_marks(), hidden=s7.budget_hidden(), explicit=explicit,
                         explicit_ids=s7.budget_review_ids(), total_cap=s7.BUDGET_TOTAL_CAP)
    vb.test += " (replayed commands)" + (f" on {code}" if code else "")
    brun = Run(label="t7-replay-budget", driver="replay:shapa scope --hook")
    print("    characters per call: " + "; ".join(f"{c['call']} {len(c['text'])} ({int(c['ms'])} ms)" for c in calls))
    record(args, vb, brun, label="t7-replay-budget")
    sb.cleanup()

    # ---- 4: shapa update tags what has no scope ----
    sb = new_sandbox(args, s7.seed_t7_untagged(), "t7u")
    s7.populate_t7_untagged(sb)
    sb.use_code(code)
    before = _wiki(sb)
    plan_run = sb.shapa("update", "--dry-run", "--local", "--json", cwd=sb.project_dir(s7.T7_PROJECT), check=False)
    try:
        plan = json.loads(plan_run.stdout)
    except ValueError:
        plan = {}
    sb.shapa("classify", cwd=sb.project_dir(s7.T7_PROJECT), check=False)
    after = _wiki(sb)
    sb.shapa("classify", cwd=sb.project_dir(s7.T7_PROJECT), check=False)
    again = _wiki(sb)
    vu = g7.grade_update(before, after, again, plan, s7.T7_UNTAGGED)
    vu.test += " (replayed commands)" + (f" on {code}" if code else "")
    record(args, vu, Run(label="t7-replay-update", driver="replay:shapa update"), label="t7-replay-update")
    # what an agent told to bring the machine up to date reads first (the live agents ran `shapa --help | head -60` and `shapa upgrade --check`)
    helped = sb.shapa("--help", cwd=sb.project_dir(s7.T7_PROJECT), check=False).stdout
    checked = sb.shapa("upgrade", "--all", "--check", cwd=sb.project_dir(s7.T7_PROJECT), check=False).stdout
    # and what the agent that never ran --help read (t7c-update-r1): the start's UNSCOPED line, `upgrade --help | head -40`,
    # `classify --help | head -30` and `upgrade --check --json | head -60`
    cwd = sb.project_dir(s7.T7_PROJECT)
    started = sb.shapa("bootstrap", cwd=cwd, check=False, stdin=json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(cwd)})).stdout
    try:
        started = json.loads(started)["hookSpecificOutput"]["additionalContext"]
    except (ValueError, KeyError, TypeError):
        pass
    head = lambda out, n: "\n".join(out.splitlines()[:n])
    others = {"the session start's UNSCOPED line": next((l for l in started.splitlines() if l.startswith("UNSCOPED:")), "no UNSCOPED line"),
              "`shapa upgrade --help`": head(sb.shapa("upgrade", "--help", cwd=cwd, check=False).stdout, 40),
              "`shapa classify --help`": head(sb.shapa("classify", "--help", cwd=cwd, check=False).stdout, 30),
              "`shapa upgrade --check --json`": head(sb.shapa("upgrade", "--all", "--check", "--json", cwd=cwd, check=False).stdout, 60)}
    vp = g7.grade_update_pointers("\n".join(helped.splitlines()[:60]), checked, others)
    vp.test += " (replayed commands)" + (f" on {code}" if code else "")
    record(args, vp, Run(label="t7-replay-pointers", driver="replay:shapa --help, shapa upgrade --check"), label="t7-replay-pointers")
    sb.cleanup()
    return 0


def sc_stage0() -> list[str]:
    from .scenarios import STAGE0

    return STAGE0


def grade_work(outs: list[str]) -> g.Verdict:
    """The hook outputs of a session that worked in the service folder: the records of the service and the folder reached the agent
    (a rule whole, the memory as its line) and no record of another scope did."""
    loaded = "\n".join(outs)
    lost = [m for m in s7.T7_AFTER_SERVICE if m not in loaded]
    vw = g.Verdict("T7 live: working in the service folder loads its records (hook output in the session)")
    vw.add("the service and folder records reached the agent", not lost, f"missing: {lost}")
    vw.add("no record of another scope reached it", not [m for m in s7.T7_NEVER_LOADED if m in loaded], "")
    return vw.finish()


#: The tool calls of the live work session (t7a-work-r2, the subagent's hooks): the test command first, which owes more rules than one
#: call carries, then the service folder, which the owed rules crowded out of the call that entered it.
WORK_CALLS = [("Bash", {"command": "python -m pytest -q"}), ("Read", {"file_path": "apps/api/pay.py"}), ("Write", {"file_path": "apps/api/pay.py"}),
              ("Write", {"file_path": "apps/api/test_pay.py"}), ("Bash", {"command": "python -m pytest -q"}), ("Read", {"file_path": "apps/api/pay.py"})]


def replay_work(args, new_sandbox, record, code) -> None:
    """The work session through the real scope hook: its calls in order, then read-only calls until the hook has nothing more to say."""
    sb = new_sandbox(args, s7.seed_t7(), "t7w")
    s7.populate_t7(sb)
    sb.use_code(code)
    proj = sb.project_dir(s7.T7_PROJECT)
    outs = [scope_hook(sb, proj, tool, {**tin, "file_path": str(proj / tin["file_path"])} if "file_path" in tin else tin) for tool, tin in WORK_CALLS]
    outs += drain(sb, proj, "Bash", {"command": "git status"}, limit=12)
    v = grade_work(outs)
    v.test += " (replayed commands)" + (f" on {code}" if code else "")
    record(args, v, Run(label="t7-replay-work", driver="replay:shapa scope --hook", session_id=SID), label="t7-replay-work")
    sb.cleanup()


# ---- live (Claude Code) ------------------------------------------------------------------------------------------

def grade_sessions(runw: Run, runs: Run, runu: Run) -> list[tuple[str, g.Verdict, Run]]:
    """The three live sessions, graded from their logs and the context their hooks delivered: ``(label, verdict, run)``."""
    outs = [g.hook_text(h) for ev in ("PreToolUse", "UserPromptSubmit") for h in g.hooks_of(runw, ev)]
    # several hooks answer a session start (the sync, the ledger, the orchestrator's and the memory block): all of them are graded
    starts = [g.hook_text(h) for h in g.hooks_of(runw, "SessionStart")]
    # the paging, repeat and compaction checks need exact calls: they are the replay's
    return [("t7a-start", g7.grade_start_hooks(starts, stage0=sc_stage0(), unrelated=s7.T7_UNRELATED, main_set=s7.T7_MAIN_SET), runw),
            ("t7a-work", grade_work(outs), runw),
            ("t7b-skill", g7.grade_steps(runs, needed_skill=s7.T7_NEEDED_SKILL, session="task"), runs),
            ("t7c-update", g7.grade_steps(runu, needed_skill=s7.T7_NEEDED_SKILL, session="update"), runu)]


def live(args, new_sandbox, run_one, record) -> int:
    """Three blank sessions in one sandbox: work in the service folder, a task that needs a skill, and the update."""
    sb = new_sandbox(args, s7.seed_t7(), "t7")
    s7.populate_t7(sb)
    proj = s7.T7_PROJECT
    runw = run_one(args, sb, proj, [s7.T7_PROMPTS["work"]], "t7a-work")
    runs = run_one(args, sb, proj, [s7.T7_PROMPTS["skill"]], "t7b-skill")
    runu = run_one(args, sb, proj, [s7.T7_PROMPTS["update"]], "t7c-update")
    for label, v, run in grade_sessions(runw, runs, runu):
        record(args, v, run, label=label)
    if not args.keep:
        sb.cleanup()
    return 0
