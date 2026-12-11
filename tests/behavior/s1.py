"""S1 (F46): ``replay-s1`` runs the REAL hook commands in a sandbox, no model call: the orchestrator's start, two subagents each
started in its own service folder, and the guard that keeps the main agent from editing code while they work. ``--code DIR`` runs
every replayed command from another source tree (a clean extract of ``origin/main``): the checks must FAIL there."""

from __future__ import annotations

import json
from pathlib import Path

from . import graders_s1 as g1
from . import scenarios_s1 as s1
from .drivers.neutral import Run
from .scenarios import STAGE0

PARTS_SUBAGENT = 4
PARTS_ORCHESTRATOR = 3


def _payload(event: str, cwd: Path, **kw) -> str:
    return json.dumps({"session_id": s1.SESSION, "cwd": str(cwd), "hook_event_name": event, **kw})


def _subagent(sb, cwd: Path, agent: str) -> list[str]:
    """The outputs of the SubagentStart entries the hook table runs, one per part."""
    return [g1.ctx_of(sb.shapa("hook", "subagent-load", "--part", str(k), "--harness", "claude", cwd=cwd, check=False,
                               stdin=_payload("SubagentStart", cwd, agent_id=agent, agent_type="general-purpose")).stdout)
            for k in range(1, PARTS_SUBAGENT + 1)]


def _guard(sb, proj: Path, rel: str, **kw) -> int:
    payload = _payload("PreToolUse", proj, tool_name="Write", tool_input={"file_path": str(proj / rel), "content": "x"}, **kw)
    return sb.shapa("hook", "pretool", "--harness", "claude", cwd=proj, check=False, stdin=payload).returncode


def replay(args, new_sandbox, record) -> int:
    code = getattr(args, "code", None)
    sb = new_sandbox(args, s1.seed_s1(), "s1")
    s1.populate_s1(sb)
    sb.use_code(code)
    proj = sb.project_dir(s1.S1_PROJECT)
    run = Run(label="s1-replay", driver="replay:shapa hooks", session_id=s1.SESSION)
    start = sb.shapa("bootstrap", cwd=proj, check=False, stdin=_payload("SessionStart", proj, source="startup"))
    start_text = g1.ctx_of(start.stdout)
    orch = [g1.ctx_of(sb.shapa("hook", "orchestrator-load", "--part", str(k), "--harness", "claude", cwd=proj, check=False,
                               stdin=_payload("SessionStart", proj, source="startup")).stdout) for k in range(1, PARTS_ORCHESTRATOR + 1)]
    api = _subagent(sb, proj / "api", "agent-api")
    worker = _subagent(sb, proj / "worker", "agent-wrk")
    codes = {"main_code_while": _guard(sb, proj, "api/server.ts"), "main_plan_while": _guard(sb, proj, "README.md"),
             "agent_code_while": _guard(sb, proj, "api/server.ts", agent_id="agent-api")}
    for agent in ("agent-api", "agent-wrk"):
        sb.shapa("hook", "subagent-end", "--harness", "claude", cwd=proj, check=False,
                 stdin=_payload("SubagentStop", proj, agent_id=agent, agent_type="general-purpose"))
    codes["main_code_after"] = _guard(sb, proj, "api/server.ts")
    elsewhere = s1.S1_ELSEWHERE
    verdicts = {
        "orchestrator": g1.grade_orchestrator(start_text, orch, stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE],
                                              elsewhere=elsewhere, service_records=[*s1.S1_API, *s1.S1_WORKER], cap=s1.HOOK_CAP),
        "api": g1.grade_subagent("api", api, stage0=STAGE0, own=s1.S1_API, others=[*s1.S1_WORKER, *elsewhere], cap=s1.HOOK_CAP),
        "worker": g1.grade_subagent("worker", worker, stage0=STAGE0, own=s1.S1_WORKER, others=[*s1.S1_API, *elsewhere], cap=s1.HOOK_CAP),
        "guard": g1.grade_guard(codes),
    }
    for part, v in verdicts.items():
        v.test += " (replayed commands)" + (f" on {code}" if code else "")
        record(args, v, run, label=f"s1-replay-{part}")
    sb.cleanup()
    return 0
