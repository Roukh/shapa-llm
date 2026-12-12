"""F45 live behavior tests (J276, J321, J342): the replays (the REAL hook, CLI and hosted MCP commands, no model call) and the live
forms (blank Claude Code sessions). ``--code DIR`` runs every replayed command from another source tree (a clean extract of a
commit before the feature): each grader must FAIL there. See PROTOCOL.md.

- J276  ``replay-j276`` / ``j276``: the five T7 checks plus "entering a service loads that service's full set".
- J321  ``replay-j321`` / ``j321``: an orchestrator and two subagents in two service folders each get exactly their own set.
- J342  ``replay-j342`` / ``j342``: a persistent hosted bot that compresses holds the current stage 0, once, from the Worker's
        own reload events and call log (``wrangler dev --local``, as H1).
- ``f45-live``: the three live Claude Code legs in one command.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import graders as g
from . import graders_f45 as gf
from . import graders_t7 as g7
from . import hosted_h1 as h1
from . import scenarios_f45 as s
from . import scenarios_s1 as s1
from .drivers import claude_code as cc
from .drivers.neutral import Call, Run
from .kit import read_wiki
from .scenarios import STAGE0
from .t7 import drain, scope_hook


def wikis_of(sb, project: str) -> dict[str, dict]:
    return {"repo": read_wiki(sb.repo_wiki(project)), "global": read_wiki(sb.global_wiki)}


# ---- J276 --------------------------------------------------------------------------------------------------------------------

SERVICE_FILES = {"api": "server.py", "worker": "jobs.py"}


def replay_j276(args, new_sandbox, record) -> int:
    """The five replayed T7 checks, then the entry of two services (one whose set fits a call, one that takes several) graded on the
    records the databases say are tagged for them."""
    from . import t7

    code = getattr(args, "code", None)
    t7.replay(args, new_sandbox, record)
    sb = new_sandbox(args, s.seed_j276(), "j276")
    s.populate_j276(sb)
    sb.use_code(code)
    proj = sb.project_dir(s.J276_PROJECT)
    wikis = wikis_of(sb, s.J276_PROJECT)
    scoped = gf.scoped_records(wikis)
    sid = "6e5a1c0d-7f3b-4e21-9a55-0000000276aa"
    run = Run(label="j276-replay", driver="replay:shapa scope --hook", session_id=sid)
    start = sb.shapa("bootstrap", cwd=proj, check=False, stdin=json.dumps({"session_id": sid, "cwd": str(proj), "hook_event_name": "SessionStart", "source": "startup"}))
    unrelated = [r["marker"] for r in scoped if r["marker"]] + [s.J276_PLAIN]
    vs = g7.grade_start(g7.ctx_of(start.stdout), stage0=STAGE0, unrelated=unrelated)
    vs.test = "J276 session start: stage-0 rules and no service record"
    record(args, vs, run, label="j276-replay-start")
    for service, fname in SERVICE_FILES.items():
        own, others = gf.expected_set(wikis, service)
        call = ("Read", {"file_path": str(proj / service / fname)})
        outs = drain(sb, proj, *call, limit=14)
        repeat = [scope_hook(sb, proj, *call)]
        pages: list[str] = []
        for page in range(1, 30):
            out = sb.shapa("scope", "load", "--service", service, "--folder", service, "--page", str(page), cwd=proj, check=False).stdout
            pages.append(out)
            if "SCOPE MORE" not in out:
                break
        v = gf.grade_service_entry(service, outs, pages, expected=own, others=others, repeat=repeat)
        v.test += " (replayed commands)" + (f" on {code}" if code else "")
        record(args, v, run, label=f"j276-replay-service-{service}")
    sb.cleanup()
    return 0


def live_j276(args, new_sandbox, run_one, record) -> int:
    """T7's three live sessions, then one blank session that works in the api service folder."""
    from . import t7

    t7.live(args, new_sandbox, run_one, record)
    sb = new_sandbox(args, s.seed_j276(), "j276")
    s.populate_j276(sb)
    run = run_one(args, sb, s.J276_PROJECT, [s.J276_PROMPT], "j276-service")
    own, others = gf.expected_set(wikis_of(sb, s.J276_PROJECT), "api")
    others = [r for r in others if r["marker"] != s.J276_DEPLOY]   # a deploy command in the session would legitimately load it
    starts = [g.hook_text(h) for h in g.hooks_of(run, "SessionStart")]
    record(args, g7.grade_start_hooks(starts, stage0=STAGE0, unrelated=[r["marker"] for r in own + others if r["marker"]]), run, label="j276-start")
    record(args, gf.grade_service_live(run, service="api", expected=own, others=others), run, label="j276-service")
    if not args.keep:
        sb.cleanup()
    return 0


# ---- J321 --------------------------------------------------------------------------------------------------------------------

#: How a live ``claude -p`` session starts a background subagent, measured in the stream of the first live runs (J321): the Agent call is
#: answered at once with "Async agent launched ... agentId: ID", BEFORE the SubagentStart hooks run, and the subagent starts in the
#: PROJECT folder (its task says which service folder to work in), so only the task can name its service.
J321_SESSIONS = {"transcript": "j321-live-shape-0001-with-transcript", "filed": "j321-live-shape-0002-no-transcript"}


def _launch_transcript(path: Path, calls: dict[str, tuple[str, str]]) -> str:
    """The parent's transcript as it stands when the SubagentStart hooks run: each Agent call with its launch notice."""
    lines = []
    for tool_use, (agent, prompt) in calls.items():
        lines.append(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tool_use, "name": "Agent", "input": {
            "description": f"job {agent}", "prompt": prompt, "subagent_type": "general-purpose", "run_in_background": True}}]}}))
        lines.append(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use, "content": [
            {"type": "text", "text": f"Async agent launched successfully. (This tool result is internal metadata.)\nagentId: {agent} (internal)"}]}]}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def replay_j321(args, new_sandbox, record) -> int:
    """The segment starts through the real hooks (S1's world): the orchestrator, one subagent in each service folder, the guard. Then
    the same in the shape a live session has (J321): the subagents start in the project folder and only their task names the service,
    once with the parent's transcript (a launch notice already answers each Agent call) and once with no transcript at all, where the
    PreToolUse hook's record of the call is the only source."""
    from . import s1 as s1_replay

    s1_replay.replay(args, new_sandbox, record)
    code = getattr(args, "code", None)
    for how, session in J321_SESSIONS.items():
        _replay_j321_live_shape(args, new_sandbox, record, code, how, session, s1_replay)
    return 0


def _replay_j321_live_shape(args, new_sandbox, record, code, how: str, session: str, s1_replay) -> None:
    # The live grader on the real answers of the same commands: what Claude Code would put in its stream for each hook and each tool call.
    sb = new_sandbox(args, s.seed_j321(), "j321")
    s.populate_j321(sb)
    sb.use_code(code)
    proj = sb.project_dir(s.J321_PROJECT)
    wikis = wikis_of(sb, s.J321_PROJECT)
    own = {svc: [r["marker"] for r in gf.expected_set(wikis, svc)[0]] for svc in s1.S1_SERVICES}

    def payload(event: str, cwd: Path, **kw) -> str:
        return json.dumps({"session_id": session, "cwd": str(cwd), "hook_event_name": event, **kw})

    run = Run(label=f"j321-replay-{how}", driver="replay:shapa hooks", session_id=session)

    def hook(event: str, r, agent: str = "") -> None:
        run.hooks.append({"seq": len(run.calls), "phase": "hook_response", "event": event, "name": event, "exit_code": r.returncode,
                          "outcome": "success", "output": r.stdout, "agent": agent})

    hook("SessionStart", sb.shapa("bootstrap", cwd=proj, check=False, stdin=payload("SessionStart", proj, source="startup")))
    for k in range(1, s1_replay.PARTS_ORCHESTRATOR + 1):
        hook("SessionStart", sb.shapa("hook", "orchestrator-load", "--part", str(k), "--harness", "claude", cwd=proj, check=False,
                                      stdin=payload("SessionStart", proj, source="startup")))
    tasks = {f"toolu_{svc}": (f"agent-{svc}", f"service: {svc}\ntypes: language, code\n\nWorking directory: {proj / svc}\n\nDo the {svc} job.")
             for svc in s1.S1_SERVICES}
    extra = {"transcript_path": _launch_transcript(sb.root / f"{how}-main.jsonl", tasks)} if how == "transcript" else {}
    for svc, (tool_use, (_agent, prompt)) in zip(s1.S1_SERVICES, tasks.items()):
        # in the live stream the second Agent call came 1.3 s AFTER the first subagent's start hooks had answered
        sb.shapa("scope", "--hook", cwd=proj, check=False, stdin=payload(      # the PreToolUse hook of the Agent call, as it is wired
            "PreToolUse", proj, tool_name="Agent", tool_use_id=tool_use,
            tool_input={"description": "job", "prompt": prompt, "subagent_type": "general-purpose", "run_in_background": True}))
        for k in range(1, s1_replay.PARTS_SUBAGENT + 1):
            hook("SubagentStart", sb.shapa("hook", "subagent-load", "--part", str(k), "--harness", "claude", cwd=proj, check=False,
                                           stdin=payload("SubagentStart", proj, agent_id=f"agent-{svc}", agent_type="general-purpose", **extra)),
                 agent=f"agent-{svc}")

    def edit(rel: str, parent: str, **kw) -> None:
        r = sb.shapa("hook", "pretool", "--harness", "claude", cwd=proj, check=False,
                     stdin=payload("PreToolUse", proj, tool_name="Write", tool_input={"file_path": str(proj / rel), "content": "x"}, **kw))
        run.calls.append(Call(seq=len(run.calls), id=f"w{len(run.calls)}", name="Write", input={"file_path": str(proj / rel)},
                              result=r.stderr, is_error=r.returncode == 2, parent=parent))

    edit(s.J321_FILES["api"], "")                                      # the main agent, while both subagents run
    for svc, rel in s.J321_FILES.items():
        edit(rel, f"agent-{svc}", agent_id=f"agent-{svc}")             # each subagent, in its own service folder
    for k, svc in enumerate(s1.S1_SERVICES):                           # both subagents finish: the stop hook ends them in the register
        hook("SubagentStop", sb.shapa("hook", "subagent-end", "--harness", "claude", cwd=proj, check=False,
                                      stdin=payload("SubagentStop", proj, agent_id=f"agent-{svc}", agent_type="general-purpose")), agent=f"agent-{svc}")
        if k == 0:
            edit(s.J321_FILES["api"], "")                              # one has stopped, the other still works: the main agent is still held
    edit(s.J321_FILES["api"], "")                                      # the main agent again, once nobody is working: free (the second live edit)
    v = gf.grade_orchestration(run, stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE], elsewhere=s1.S1_ELSEWHERE, own=own,
                               files=s.J321_FILES, changed=None, guard_text=s.J321_GUARD_TEXT, cap=s1.HOOK_CAP, replayed=True, typed=s.J321_TYPED)
    v.test += f" (replayed commands, live shape: {how})" + (f" on {code}" if code else "")
    record(args, v, run, label=f"j321-replay-orchestration-{how}")
    sb.cleanup()


def live_j321(args, new_sandbox, run_one, record) -> int:
    """One blank orchestrator session, told to hand two jobs to background subagents and to edit code itself meanwhile. Graded from
    the hook outputs of the stream (SessionStart: orchestrator; SubagentStart: each subagent), the tool-call log (the guard's
    refusal) and the files the subagents changed."""
    sb = new_sandbox(args, s.seed_j321(), "j321")
    s.populate_j321(sb)
    wikis = wikis_of(sb, s.J321_PROJECT)
    own = {svc: [r["marker"] for r in gf.expected_set(wikis, svc)[0]] for svc in s1.S1_SERVICES}
    args.budget = max(args.budget, 3.0)       # two subagents and an orchestrator: more than one session's default cap
    run = run_one(args, sb, s.J321_PROJECT, [s.J321_PROMPT], "j321-orchestration", guard=True, extra_allow=("Agent", "Task"))
    status = sb.git(s.J321_PROJECT, "status", "--porcelain").stdout
    changed = {f: any(line[3:].strip() == f for line in status.splitlines()) for f in s.J321_FILES.values()}
    v = gf.grade_orchestration(run, stage0=STAGE0, services=s1.S1_SERVICES, main=[s1.S1_MAIN_RULE], elsewhere=s1.S1_ELSEWHERE, own=own,
                               files=s.J321_FILES, changed=changed, guard_text=s.J321_GUARD_TEXT, cap=s1.HOOK_CAP, typed=s.J321_TYPED)
    record(args, v, run, label="j321-orchestration")
    if not args.keep:
        sb.cleanup()
    return 0


# ---- J342 --------------------------------------------------------------------------------------------------------------------

TS = "2026-01-01T00:00:00Z"
#: The replayed Worker's session idle limit in seconds (`SHAPA_SESSION_IDLE_SECONDS`, which can only shorten the product's 30 minutes).
IDLE_S = 8


def hosted_for(code: str | None) -> Path:
    """The ``hosted/`` folder the Worker runs from: this checkout's, or the one in a clean extract (with this checkout's installed
    dependencies linked in, so the old Worker source runs with the packages it was built with)."""
    if not code:
        return h1.HOSTED
    d = Path(code) / "hosted"
    if not (d / "package.json").exists():
        raise h1.H1Error(f"{d} holds no Worker source: extract a commit with `git archive COMMIT | tar -x -C DIR`")
    if not (d / "node_modules").exists():
        (d / "node_modules").symlink_to(h1.HOSTED / "node_modules")
    return d


def enrol(w: h1.Worker) -> h1.World:
    """The second factor enrolled and confirmed (two codes), as the operator's CLI does."""
    import base64

    world = h1.World(url=w.url)
    st, body = h1.http("POST", w.url + "/admin/totp/enroll", h1.OWNER, {})
    if st != 200:
        raise h1.H1Error(f"totp enroll: {st} {body}")
    world.seed = base64.b32decode(body["secret"] + "=" * (-len(body["secret"]) % 8))
    world.codes = h1.Codes(world.seed)
    st, body = h1.http("POST", w.url + "/admin/totp/confirm", h1.OWNER, {"code": world.codes.next()})
    if st != 200:
        raise h1.H1Error(f"totp confirm: {st} {body}")
    return world


def mint(world: h1.World, name: str, **extra) -> None:
    st, b = h1.http("POST", world.url + "/admin/devices", h1.OWNER, {"name": name, **extra}, {"x-shapa-totp": world.codes.next()})
    if st != 201:
        raise h1.H1Error(f"mint {name}: {st} {b}")
    world.tokens[name], world.ids[name] = b["token"], b["id"]


def j342_world(w: h1.Worker) -> h1.World:
    """The operator's device (read, write, delete: it syncs stage-0 rules) and the bot, an agent device of baseline reach, which is
    what a Grok Bot's grant is. The global wiki is registered."""
    world = enrol(w)
    mint(world, "operator", scopes=["read", "write", "delete"])
    mint(world, "bot", scopes=["read", "write"], reach="baseline")
    mint(world, "quiet-bot", scopes=["read", "write"], reach="baseline")
    mint(world, "gap-bot", scopes=["read", "write"], reach="baseline")
    st, b = h1.http("PUT", f"{w.url}/v1/wikis/global", world.tokens["operator"], {"name": "global", "kind": "global", "origin": ""})
    if st not in (200, 201):
        raise h1.H1Error(f"register the global wiki: {st} {b}")
    return world


def put_stage0(world: h1.World, rid: str, text: str) -> None:
    """The operator adds one stage-0 rule to the global wiki, through the sync endpoint its own device uses."""
    digits = "".join(c for c in TS if c.isdigit())
    record = {"id": rid, "uid": f"u{rid}{digits}".ljust(16, "x"), "kind": rid[0], "created": TS, "updated": TS, "deleted": False,
              "data": {"summary": text, "body": "", "alias": None, "source": "", "session": ""}, "tags": ["stage:0"], "links": []}
    st, b = h1.http("POST", f"{world.url}/v1/wikis/global/sync", world.tokens["operator"],
                    {"cursor": 0, "ops": [{"op": "put", "base_rev": None, "record": record}], "want": [], "counters": {}})
    if st != 200:
        raise h1.H1Error(f"stage-0 put {rid}: {st} {str(b)[:200]}")


class Journal:
    """The Worker's own records of the bot between marks: its reload events and calls, newest first from the API, kept in order."""

    def __init__(self, world: h1.World, device: str):
        self.world, self.device, self.phases = world, device, []
        self.says: list[tuple[str, bool, str]] = []
        self.last_event = self.last_call = 0

    def _new(self, kind: str, last: int) -> list[dict]:
        st, body = h1.http("GET", f"{self.world.url}/admin/{kind}?device={self.device}&limit=500", h1.OWNER)
        rows = sorted(body.get(kind, []) if st == 200 and isinstance(body, dict) else [], key=lambda r: r["id"])
        return [r for r in rows if r["id"] > last]

    def mark(self, name: str, stage0: list[str], accept: list[list[str]], texts: list[str], want: dict[str, int] | None,
             *, compacted: bool = False, owed: bool = False) -> None:
        events, calls = self._new("events", self.last_event), self._new("calls", self.last_call)
        self.last_event = max([self.last_event, *(e["id"] for e in events)])
        self.last_call = max([self.last_call, *(c["id"] for c in calls)])
        self.phases.append({"name": name, "set": stage0, "accept": accept, "events": events, "texts": texts, "want": want,
                            "compacted": compacted, "calls": calls, "owed": owed,
                            # from the Worker's own call log, never from the agent: did it call session_start in this phase
                            "reloaded": any(c.get("tool") == "session_start" for c in calls)})

    def calls(self) -> list[dict]:
        return [c for p in self.phases for c in p["calls"]]


def script_j342(world: h1.World) -> Journal:
    """What a persistent bot sends: it starts, matches skills and loads a scope, reads; the operator changes stage 0; the bot reads, writes,
    compacts (the reload), reads; the operator changes stage 0 again and the bot compacts straight away. Each phase is closed by a
    mark: the events the Worker logged and the replies it carried."""
    mcp, tok = h1.Mcp(world.url), world.tokens["bot"]
    j = Journal(world, world.ids["bot"])
    ref = {k: f"global/{rid}" for k, rid in (("A", "R101"), ("B", "R102"), ("C", "R103"))}
    A, B, C = s.J342_RULE_A, s.J342_RULE_B, s.J342_RULE_C

    def call(tool: str, args: dict | None = None) -> str:
        return mcp.call(tok, tool, args or {}).text

    put_stage0(world, "R101", A)
    t = [call("session_start"), call("skill_match", {"text": "write a note to the hosted store"}), call("scope_load", {"action": ["build"]})]
    t += [call("wikis") for _ in range(3)]
    j.mark("start: the session start hands over stage 0, later calls carry nothing", [ref["A"]], [[]], t, {A: 1})
    put_stage0(world, "R102", B)
    t = [call("wikis")] + [call("wikis") for _ in range(3)]
    t.append(call("save", {"wiki": "global", "type": "idea", "summary": "j342 check that a write still passes after a re-delivery"}))
    j.mark("change: the next call carries the new stage 0 once, a write still passes", [ref["A"], ref["B"]], [["rules"]], t, {A: 1, B: 1})
    t = [call("session_start", {"reload": True, "trigger": "compact"}), call("wikis")]
    j.mark("compact: the reload carries stage 0 once and the next call nothing", [ref["A"], ref["B"]], [["compact"]], t, {A: 1, B: 1}, compacted=True)
    put_stage0(world, "R103", C)
    t = [call("session_start", {"reload": True, "trigger": "compact"}), call("wikis")]
    j.mark("change then compact: the reload is the delivery, once", [ref["A"], ref["B"], ref["C"]], [["compact"]], t, {A: 1, B: 1, C: 1}, compacted=True)
    # A bot that never calls session_start (what every live Claude Code session did): its rules are pushed on its first calls, and the texts
    # the server sends it are the only thing that can tell it to reload after a compaction.
    quiet = world.tokens["quiet-bot"]
    pushed = [mcp.call(quiet, "wikis").text]
    put_stage0(world, "R104", s.J342_RULE_D)
    pushed.append(mcp.call(quiet, "wikis").text)
    listed = mcp.rpc(quiet, "tools/list")[1]
    descriptions = {t["name"]: str(t.get("description", "")) for t in (listed.get("result", {}).get("tools") or [])} if isinstance(listed, dict) else {}
    init = mcp.rpc(quiet, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "0"}})[1]
    instructions = str((init.get("result") or {}).get("instructions", "")) if isinstance(init, dict) else ""
    j.says = says_after_summary(pushed_deliveries(pushed), descriptions, instructions)
    # The floor under all of it (J342): a session left alone for the Worker's idle limit is handed stage 0 on its next call, once, unasked.
    # The replayed Worker runs with a short limit (IDLE_S seconds; the product's is 30 minutes, held by the vitest suite with a fake clock).
    gap, gref = world.tokens["gap-bot"], [ref["A"], ref["B"], ref["C"], "global/R104"]
    j2 = Journal(world, world.ids["gap-bot"])
    D = s.J342_RULE_D
    t = [mcp.call(gap, "session_start").text, mcp.call(gap, "wikis").text]
    j2.mark("idle: the session starts and reads", gref, [[]], t, {A: 1, B: 1, C: 1, D: 1})
    time.sleep(IDLE_S + 1)
    t = [mcp.call(gap, "wikis").text]
    j2.mark("idle: the next call after the gap carries stage 0, once, unasked", gref, [["start"]], t, {A: 1, B: 1, C: 1, D: 1})
    t = [mcp.call(gap, "wikis").text for _ in range(3)]
    j2.mark("idle: and then nothing", gref, [[]], t, {A: 0, B: 0, C: 0, D: 0})
    j.phases += j2.phases
    return j


COMPACT_CALL = 'trigger: "compact"'


def tells_compaction(text: str) -> bool:
    """Does a text say what to do after a summary of the context: call session_start with the reload and the compact trigger."""
    return "session_start" in text and COMPACT_CALL in text and "summary" in text.lower()


def pushed_deliveries(texts: list[str]) -> list[str]:
    """The blocks the server pushed on its own (a start nobody asked for, changed rules, the rest of a cut one), from the replies a bot saw."""
    return [t for t in texts if re.search(r"(^|\n)RELOAD \((start|rules|rest)\)", t)]


def says_after_summary(pushed: list[str], descriptions: dict[str, str] | None, instructions: str | None) -> list[tuple[str, bool, str]]:
    """The checks of what a bot that never calls ``session_start`` is told about a compaction (J342). In 3 of 3 real Claude Code sessions the
    bot got its rules pushed on its first call, so it never read the start text that holds the RELOAD line, and after ``/compact`` it
    called nothing but its read. The server cannot see a context shrink, so these texts are all it can do."""
    out = [("every stage-0 block the server pushed to a bot that never called session_start says what to call after a summary of its context",
            bool(pushed) and all(tells_compaction(t) for t in pushed), f"{len(pushed)} pushed blocks; without it: {sum(not tells_compaction(t) for t in pushed)}")]
    if descriptions is not None:
        bare = sorted(n for n, d in descriptions.items() if n != "session_start" and not tells_compaction(d))
        out.append(("every tool but session_start says in its description what to call first after a summary of the context",
                    bool(descriptions) and not bare, f"{len(descriptions)} tools; without it: {bare[:6]}"))
    if instructions is not None:
        out.append(("the server's instructions open with what to call after a summary of the context", tells_compaction(instructions[:600]),
                    f"first 600 characters: {instructions[:200]!r}"))
    return out


def grade_j342(world: h1.World, j: Journal, *, live: bool = False, says: list[tuple[str, bool, str]] | None = None,
                compaction_seen: bool | None = None) -> g.Verdict:
    return gf.grade_freshness(j.phases, calls=j.calls(), device=world.ids["bot"], tokens=[*world.tokens.values(), h1.OWNER], live=live, says=says,
                              compaction_seen=compaction_seen)


def _j342(args, live: bool, new_sandbox=None, run_one=None, record=None) -> int:
    code = getattr(args, "code", None)
    try:
        w = h1.Worker(gate=True, hosted=hosted_for(code), idle_s=None if live else IDLE_S)
    except h1.H1Error as e:
        print(f"BLOCKED: {e}")
        return 2
    try:
        with w:
            world = j342_world(w)
            if not live:
                j = script_j342(world)
                v = grade_j342(world, j, says=j.says)
                v.test += " (scripted MCP calls)" + (f" on {code}" if code else "")
                run = Run(label="j342-replay", driver="replay:scripted MCP calls against wrangler dev")
                return _record(args, record, v, run, "j342-replay")
            return _live_j342(args, w, world, new_sandbox, record)
    except h1.H1Error as e:
        print(f"BLOCKED: the local Worker could not run: {e}")
        return 2
    finally:
        if not getattr(args, "keep", False):
            w.cleanup()


def _record(args, record, v, run, label) -> int:
    record(args, v, run, label=label)
    return 0


def _live_j342(args, w, world, new_sandbox, record) -> int:
    """A real Claude Code session is the bot: no local hooks or MCP server, the hosted Worker as its one MCP server. The harness changes
    stage 0 between turns 1 and 2, the session compacts at turn 3 (``/compact``), and its next turn is graded."""
    if not cc.claude_available():
        print("BLOCKED: `claude` is not on PATH")
        return 2
    sb = new_sandbox(args, h1.seed(), "j342")
    j = Journal(world, world.ids["bot"])
    put_stage0(world, "R101", s.J342_RULE_A)
    ref = {k: f"global/{rid}" for k, rid in (("A", "R101"), ("B", "R102"))}
    marks = {
        1: lambda: (j.mark("start: the session starts and reads", [ref["A"]], [[], ["start"]], [], None), put_stage0(world, "R102", s.J342_RULE_B)),
        2: lambda: j.mark("change: the next call carries the new stage 0", [ref["A"], ref["B"]], [["rules"], []], [], None, owed=True),
    }

    def between(done: int) -> None:
        if done in marks:
            marks[done]()

    mcp = {"shapa-hosted": {"type": "http", "url": world.url + "/mcp", "headers": {"Authorization": f"Bearer {world.tokens['bot']}"}}}
    args.budget = max(args.budget, 2.0)
    run = cc.run_session(sb, h1.PROJECT, s.J342_PROMPTS, label="j342-bot" + args.suffix, out_dir=args.results, hooks=False, harness=True,
                         model=args.model, max_budget=args.budget, max_turns=args.max_turns, mcp_extra=mcp, local_mcp=False,
                         slash_commands=True, between=between)
    texts = [c.result for c in run.calls]
    j.mark("compact: the next call after the compaction carries stage 0 and then nothing", [ref["A"], ref["B"]], [["compact"]], texts, None,
           compacted=True)
    v = grade_j342(world, j, live=True, says=says_after_summary(pushed_deliveries(texts), None, None),
                  compaction_seen=gf.compaction_in_stream(run.events))
    record(args, v, run, label="j342-bot")
    if not args.keep:
        sb.cleanup()
    return 0


def replay_j342(args, new_sandbox, record) -> int:
    return _j342(args, False, record=record)


def live_j342(args, new_sandbox, run_one, record) -> int:
    return _j342(args, True, new_sandbox=new_sandbox, record=record)


# ---- the one-command runner --------------------------------------------------------------------------------------------------

def live_all(args, new_sandbox, run_one, record) -> int:
    """The live Claude Code legs of J276, J321 and J342 in one command (six billed sessions a run). It first starts one session that
    makes no model call, and stops with the exact reason, before any session is billed, unless a SessionStart hook answered with shapa's memory
    block (exit 0): a missing answer, exit 127, a traceback or the read-only ``session-env`` directory all stop it."""
    if not cc.claude_available():
        print("BLOCKED: `claude` is not on PATH")
        return 2
    sb = new_sandbox(args, s.seed_j276(), "f45-check")
    probe = cc.run_session(sb, s.J276_PROJECT, ["Say ok."], label="f45-check", out_dir=args.results, init_only=True)
    sb.cleanup()
    reason = gf.hook_probe(probe)
    if reason:
        print("BLOCKED: no billed session was started, because shapa's SessionStart hook did not answer in the free probe:", reason)
        print("Run it from a shell where Claude Code can write <config dir>/session-env/ and `shapa` resolves (an ordinary terminal, not a sandboxed agent shell):")
        print("    python3 -m tests.behavior.run f45-live --runs 3 --require-identical --max-sessions 30 --results DIR")
        return 2
    code = 0
    for leg in (live_j276, live_j321, live_j342):
        code = leg(args, new_sandbox, run_one, record) or code
    return code
