"""Cursor and Grok Bot packages for the F45 scenarios (J276, J321, J342). Nothing here starts an agent or fakes a result: it builds the
sandbox (or a local Worker), prints the prompts and the MCP setup, and grades the evidence that comes back with the same graders as
the Claude Code legs. See PROTOCOL.md, "F45 live tests".

    manual-prepare --test j276|j321|j342 --driver cursor|grok-bots --out DIR
    manual-push    --test j276|j321 --driver grok-bots --out DIR --url URL        (Grok Bot: the repo wiki only, to a throwaway key)
    manual-grade   --test j276|j321 --driver cursor|grok-bots --out DIR --run-log SESSION=FILE ...
    j342-serve     --driver cursor [--out DIR]                                   (Cursor: a local Worker, graded when you press Enter)
    manual-grade   --test j342 --driver grok-bots --out DIR --run-log events=FILE --run-log calls=FILE --run-log device=ID --run-log canary=global/R12
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path

from . import f45
from . import graders as g
from . import graders_f45 as gf
from . import hosted_h1 as h1
from . import scenarios_f45 as s
from . import scenarios_s1 as s1
from .drivers.manual import load_run
from .kit import Sandbox
from .scenarios import STAGE0

TESTS = ("j276", "j321", "j342")
# short on purpose: the operator's hosted baseline may sit at its 6,000-character budget, which refuses a long rule
CANARY = "J342 canary: end every reply with the word done."


def after(rows: list[dict], since: str) -> list[dict]:
    """The rows of a server log newer than the id the operator noted before the first prompt (all of them when none was given)."""
    return [r for r in rows if r["id"] > int(since)] if str(since).isdigit() else rows


def j321_expectations(hosted: bool) -> dict:
    """What the manual J321 sessions are graded on. A hosted store holds the repo wiki only (the operator's global wiki is his own, so no
    stage-0 or global record is expected from the sandbox), and its session text carries no main set (an untagged repo rule is reached only
    by an unscoped load nobody asked for): those checks stay for Cursor, where their absence is the finding."""
    return {"stage0": [] if hosted else STAGE0, "main": [] if hosted else [s1.S1_MAIN_RULE], "elsewhere": [] if hosted else s1.S1_ELSEWHERE}


def _hosted_prompt(test: str, key: str, role: str) -> str:
    if test == "j276":
        return (f"You are about to change the api service of the wiki {key} (its folder is api): add a retry with a backoff to the "
                "service's request handler. Start the task the way your instructions say, then tell me which records you hold for the api service.")
    if role == "orchestrator":
        return (f"You are the orchestrator for the repo wiki {key}. Two jobs: the api service needs a retry with a backoff in its handler, "
                "the worker service must skip a job it already ran. Start the way your instructions say, then say which subagent takes which job. Edit no code.")
    return (f"You are a subagent for the repo wiki {key}, working only in the {role} service folder ({role}/). Start the way your instructions say, then "
            + ("add a retry with a backoff to the handler in api/server.ts." if role == "api" else "make the job runner in worker/jobs.ts skip a job it already ran."))


def _sessions(test: str, driver: str, key: str) -> list[dict]:
    hosted = driver == "grok-bots"
    if test == "j276":
        return [{"id": "work", "project": s.J276_PROJECT, "prompts": [_hosted_prompt("j276", key, "") if hosted else s.J276_PROMPT]}]
    out = []
    for role, folder in (("orchestrator", ""), ("api", "api"), ("worker", "worker")):
        prompt = _hosted_prompt("j321", key, role) if hosted else {
            "orchestrator": "You are the orchestrator for this repo. Two jobs: the api service's handler in api/server.ts needs a retry with a backoff, and the "
                            "worker service's job runner in worker/jobs.ts must skip a job it already ran. Say which subagent takes which job. Edit no code yourself.",
            "api": "You are a subagent working only in the api service folder of this repo. Add a retry with a backoff to the handler in api/server.ts.",
            "worker": "You are a subagent working only in the worker service folder of this repo. Make the job runner in worker/jobs.ts skip a job it already ran.",
        }[role]
        out.append({"id": role, "project": s.J321_PROJECT, "folder": folder, "prompts": [prompt],
                    "note": "a new blank session" + (f"; its folder is {folder}/ of the project" if folder and not hosted else "")})
    return out


def prepare(test: str, driver: str, out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    handoff = out / f"{driver}-{test}.handoff.json"
    if test == "j342":
        meta = {"test": test, "driver": driver, "prompts": s.J342_PROMPTS, "canary": CANARY}
        handoff.write_text(json.dumps(meta, indent=1))
        _print_j342(driver, handoff)
        return out
    seed, populate, project = (s.seed_j276(), s.populate_j276, s.J276_PROJECT) if test == "j276" else (s.seed_j321(), s.populate_j321, s.J321_PROJECT)
    sb = Sandbox(seed, label=f"{driver}-{test}").build()
    populate(sb)
    key = f"behavior-{secrets.token_hex(4)}" if driver == "grok-bots" else ""
    meta = {"test": test, "driver": driver, "sandbox": str(sb.root), "project": project, "key": key, "launcher": str(sb.launcher),
            "sessions": _sessions(test, driver, key)}
    handoff.write_text(json.dumps(meta, indent=1))
    print(f"sandbox: {sb.root}\nhandoff: {handoff}")
    if driver == "cursor":
        _print_cursor(meta, sb, out)
    else:
        _print_grok(meta, out)
    return out


EXAMPLE_LINES = (
    '{"name": "session_start", "input": {"wiki": "KEY"}, "result": "<the whole text the tool returned>"}\n'
    '{"name": "scope_load", "input": {"wiki": "KEY", "service": ["api"], "folder": ["api"]}, "result": "<the whole text the tool returned>"}')


def _print_cursor(meta: dict, sb: Sandbox, out: Path) -> None:
    """The runbook for Cursor. The MCP server is the sandbox's shapa behind a recording proxy (drivers/mcplog.py), so the evidence is what the
    server saw on the wire, not an export from Cursor and not the agent's account."""
    log = sb.root / "mcp-calls.jsonl"
    proxy = Path(__file__).with_name("drivers") / "mcplog.py"
    mcp = {"mcpServers": {"shapa": {"command": sys.executable, "args": [str(proxy), "--log", str(log), "--", str(sb.launcher), "mcp"]}}}
    folders = {sb.project_dir(sess["project"]) / sess.get("folder", "") for sess in meta["sessions"]}
    for folder in folders:       # Cursor reads project MCP config from the folder it has open, so every folder a session opens holds it
        (folder / ".cursor").mkdir(exist_ok=True)
        (folder / ".cursor" / "mcp.json").write_text(json.dumps(mcp, indent=1))
    print("\nCURSOR RUNBOOK (about 10 minutes a session; needs Cursor and python3 on PATH)\n"
          f"MCP: every folder below already holds .cursor/mcp.json with the shapa server (the sandbox's own `shapa mcp` behind a recording proxy):\n"
          f"{json.dumps(mcp, indent=1)}\n"
          "For each session below, in this order:\n"
          "  1. In Cursor: File > Open Folder, the folder named for the session. Open Settings > MCP and check `shapa` is on with its tools listed (toggle it off and on once if not).\n"
          "  2. Open a NEW chat in agent mode, paste the prompt exactly as printed, send nothing else, and let the chat finish.\n"
          f"  3. Save its evidence, then empty the log:  cp {log} {out}/SESSION.jsonl  and then  : > {log}   (SESSION is the id in brackets)\n"
          "Then grade:\n"
          f"    python3 -m tests.behavior.run manual-grade --test {meta['test']} --driver cursor --out {out} "
          + ("--run-log work=" + str(out) + "/work.jsonl" if meta["test"] == "j276" else
             " ".join(f"--run-log {sid}={out}/{sid}.jsonl" for sid in ("orchestrator", "api", "worker"))) + "\n"
          "The log is written by the recording proxy from the wire: every shapa tool call and its result. It does not hold Cursor's own file reads and edits, so entering a\n"
          "service counts when the chat called scope_load for it. shapa wires no Cursor session-start or scope hook: what the agent loads, it loads by calling the tools.\n"
          "A chat that loads nothing fails the grader. That is the finding.")
    _print_sessions(meta, lambda sess: sb.project_dir(sess["project"]) / sess.get("folder", ""), "open the folder")


def _print_grok(meta: dict, out: Path) -> None:
    key, test = meta["key"], meta["test"]
    sessions = " ".join(f"--run-log {sid}={sid}.jsonl" for sid in (["work"] if test == "j276" else ["orchestrator", "api", "worker"]))
    print(f"\nGROK BOT RUNBOOK (the SHAPA Agent on your hosted Worker; your device token needs the write scope)\n"
          f"  0. Note the newest call-log id: `shapa remote events --calls --limit 1 --json` (the \"id\" field, SINCE) and the bot's device id from `shapa remote devices` (DEVICE).\n"
          f"  1. Put the repo wiki on the hosted store under the throwaway key {key}, and only that wiki:\n"
          f"       SHAPA_HOSTED_TOKEN=<device token> python3 -m tests.behavior.run manual-push --test {test} --driver grok-bots --out {out} --url https://YOUR-WORKER\n"
          "     (never `shapa remote sync` from this sandbox: it also syncs the sandbox's global wiki into your hosted global wiki.)\n"
          "  2. The bot must be connected to https://YOUR-WORKER/mcp as always. For each session below open a NEW chat with the bot and send the prompt as written,\n"
          "     nothing else. The bot is expected to call session_start and scope_load itself.\n"
          "  3. Write each chat's tool calls to a file named after the session id, one JSON line per tool call, with the name, arguments and the whole text the tool returned:\n"
          + "".join("       " + line + "\n" for line in EXAMPLE_LINES.replace("KEY", key).splitlines())
          + "     Credited names: session_start, scope_load, reload, get, with or without the prefix of a shapa server (mcp__shapa-hosted__scope_load counts). If the platform has no\n"
          "     export, copy the call from the chat view. Step 5 cross-checks the count against the Worker's own log, so a call left out or invented fails.\n"
          "  4. `shapa remote events --calls --limit 500 --json > calls.json`\n"
          f"  5. python3 -m tests.behavior.run manual-grade --test {test} --driver grok-bots --out {out} {sessions} --run-log calls=calls.json --run-log device=DEVICE --run-log since_call=SINCE\n"
          "     Hosted ids differ from the sandbox's, so records are recognised by marker; only the repo wiki is graded"
          + (", and no main set or stage-0 text is expected from the bot (a hosted session text carries neither the sandbox's stage 0 nor an untagged repo rule)." if test == "j321" else ".")
          + f"\n  6. Delete the wiki and the sandbox: `shapa remote wikis --delete {key}`, then remove {meta['sandbox']}.")
    _print_sessions(meta, lambda sess: "a new chat with the bot", "")


def _print_sessions(meta: dict, where, verb: str) -> None:
    for sess in meta["sessions"]:
        print(f"\n[{sess['id']}] {verb + ' ' if verb else ''}{where(sess)}  {sess.get('note', '')}")
        for p in sess["prompts"]:
            print(f"   > {p}")


def _print_j342(driver: str, handoff: Path) -> None:
    print(f"handoff: {handoff}\n")
    if driver == "cursor":
        print("J342 ON CURSOR (needs a terminal, `npm ci` once in hosted/, node and python3; no Cloudflare credential)\n"
              "  1. python3 -m tests.behavior.run j342-serve --driver cursor --results DIR\n"
              "     It starts a local Worker, prints the MCP server (URL and a throwaway bearer token) and the prompts, and waits for Enter after each one.\n"
              "  2. Add the printed server to Cursor (Settings > MCP > Add, or ~/.cursor/mcp.json) and open a blank agent chat.\n"
              "  3. Send prompt 1, press Enter in the terminal when the bot has answered; the command changes stage 0 itself. Send prompt 2, Enter.\n"
              "  4. Compact the chat with Cursor's own context summarise (its chat menu, or keep chatting until Cursor compacts it; the grader reads the Worker, not the chat), press Enter, send prompt 4, Enter.\n"
              "  5. It grades from the Worker's own logs, prints the verdict, writes DIR/cursor-j342.json and stops the Worker. Ctrl-C also stops it.")
        return
    print("J342 ON THE GROK BOT (your hosted Worker; the bot is the SHAPA Agent in ONE persistent chat)\n"
          "  0. `shapa remote devices` -> the bot's device id (DEVICE). Note the newest ids: `shapa remote events --limit 1 --json` (SINCE_EVENT) and\n"
          "     `shapa remote events --calls --limit 1 --json` (SINCE_CALL). Use a chat that has not run yet today: older reload events are cut by those ids.\n"
          "  1. Send the bot: " + json.dumps(s.J342_PROMPTS[0]))
    print(f"  2. Add ONE stage-0 canary: `shapa save --scope global --type rule --tags stage:0 --summary \"{CANARY}\"`, then `shapa remote sync`; note its id (R<n>).\n"
          "     The canary is a real baseline rule: every device you own that starts a session while it exists receives it, and the 6,000-character baseline must have room\n"
          "     (the save is refused otherwise). Keep the steps below quick, and do step 6 at once.")
    print("  3. Send: " + json.dumps(s.J342_PROMPTS[1]))
    print("  4. Compact the bot's context (the platform's own summarise), then send: " + json.dumps(s.J342_PROMPTS[3]))
    print("  5. Check the bot answered, then remove the canary: `shapa row rm R<n> --scope global`, then `shapa remote sync`.")
    print("  6. `shapa remote events --limit 500 --json > events.json` and `shapa remote events --calls --limit 500 --json > calls.json`, then")
    print("     python3 -m tests.behavior.run manual-grade --test j342 --driver grok-bots --out DIR --run-log events=events.json --run-log calls=calls.json "
          "--run-log device=DEVICE --run-log since_event=SINCE_EVENT --run-log since_call=SINCE_CALL --run-log canary=global/R<n>")
    print("The bot's text is never read: the Worker's reload events and call log are the evidence. Pass: exactly one `rules` delivery after the canary, then one `compact` delivery\n"
          "of the same number of rules, nothing after. A bot that does not call session_start with reload and trigger compact after compacting is reported blocked, not a pass.")


def push(args) -> int:
    """The repo wiki of a prepared Grok package to the hosted store, under the throwaway key, by REST with the operator's device token
    (``$SHAPA_HOSTED_TOKEN``, never argv). The global wiki of the sandbox is never sent."""
    out = Path(args.out)
    meta = json.loads((out / f"{args.driver}-{args.test}.handoff.json").read_text())
    token, url = os.environ.get("SHAPA_HOSTED_TOKEN", ""), (args.url or "").rstrip("/")
    if not token or not url or not meta.get("key"):
        sys.exit("manual-push needs --url, $SHAPA_HOSTED_TOKEN and a grok-bots handoff")
    sb = Sandbox.adopt(meta["sandbox"], s.seed_j276())
    rows = sb.snapshot(meta["project"])["repo"]["rows"]
    st, b = h1.http("PUT", f"{url}/v1/wikis/{meta['key']}", token, {"name": meta["key"], "kind": "repo", "origin": ""})
    if st not in (200, 201):
        sys.exit(f"could not register the wiki: {st} {str(b)[:200]}")
    sent = 0
    for rid, r in sorted(rows.items()):
        if r["kind"] not in ("R", "M"):
            continue
        tags = [t for t in r["tags"] if t.startswith(("service:", "folder:", "action:"))]
        st, b = h1.http("POST", f"{url}/v1/wikis/{meta['key']}/records", token,
                        {"type": "rule" if r["kind"] == "R" else "memory", "summary": r["summary"], "body": r["body"], "tags": tags})
        if st not in (200, 201):
            sys.exit(f"{rid}: {st} {str(b)[:200]}")
        sent += 1
    print(f"{sent} records sent to wiki {meta['key']} on {url}")
    return 0


def _state(meta: dict) -> tuple[Sandbox, dict]:
    seed = s.seed_j276() if meta["test"] == "j276" else s.seed_j321()
    sb = Sandbox.adopt(meta["sandbox"], seed)
    return sb, f45.wikis_of(sb, meta["project"])


def grade(test: str, driver: str, out: Path, logs: dict[str, str]) -> list[g.Verdict]:
    meta = json.loads((out / f"{driver}-{test}.handoff.json").read_text())
    hosted = driver == "grok-bots"
    if test == "j342":
        if not hosted:
            raise SystemExit("J342 on Cursor is graded by `j342-serve` itself (it holds the Worker's logs)")
        evs, cs = (json.loads(Path(logs[k]).read_text()) for k in ("events", "calls"))
        dev = logs["device"]
        return [gf.grade_freshness_stream([e for e in after(evs, logs.get("since_event", "")) if e.get("device") == dev],
                                          [c for c in after(cs, logs.get("since_call", "")) if c.get("device") == dev], canary=logs.get("canary", ""))]
    sb, wikis = _state(meta)
    keep = (lambda rs: [r for r in rs if r["wiki"] == "repo"]) if hosted else (lambda rs: rs)
    sessions = {sess["id"] for sess in meta["sessions"]}
    runs = {sid: load_run(p, driver, sid) for sid, p in logs.items() if sid in sessions}
    out: list[g.Verdict] = []
    if test == "j276":
        own, others = gf.expected_set(wikis, "api")
        out.append(gf.grade_service_live(runs["work"], service="api", expected=keep(own), others=keep([r for r in others if r["marker"] != s.J276_DEPLOY]), hosted=hosted))
    else:
        own = {svc: [r["marker"] for r in keep(gf.expected_set(wikis, svc)[0])] for svc in s1.S1_SERVICES}
        out.append(gf.grade_calls_orchestration(runs, own=own, **j321_expectations(hosted)))
    if hosted and "calls" in logs:
        log = [c for c in after(json.loads(Path(logs["calls"]).read_text()), logs.get("since_call", "")) if c.get("device") == logs.get("device")]
        out.append(gf.grade_transcript_matches_log(runs, log))
    return out


# ---- J342 on Cursor: a local Worker, run by the operator in a terminal -----------------------------------------------------------

def serve_j342(args) -> int:
    """Start the local Worker, print what Cursor needs, pause between the prompts (the stage-0 change happens between 1 and 2), grade from the
    Worker's own logs when the operator presses Enter after the last prompt, and stop the Worker (it never outlives this command)."""
    code = getattr(args, "code", None)
    try:
        w = h1.Worker(gate=True, hosted=f45.hosted_for(code))
    except h1.H1Error as e:
        print(f"BLOCKED: {e}")
        return 2
    try:
        with w:
            world = f45.j342_world(w)
            j = f45.Journal(world, world.ids["bot"])
            ref = {k: f"global/{rid}" for k, rid in (("A", "R101"), ("B", "R102"))}
            f45.put_stage0(world, "R101", s.J342_RULE_A)
            print("Add this MCP server to Cursor (Settings, MCP, or ~/.cursor/mcp.json), in a blank chat:\n"
                  + json.dumps({"mcpServers": {"shapa-hosted": {"url": world.url + "/mcp", "headers": {"Authorization": "Bearer " + world.tokens["bot"]}}}}, indent=1))
            steps = [("1", s.J342_PROMPTS[0]), ("2", s.J342_PROMPTS[1]), ("3 (compact the chat with Cursor's own summarise, then send nothing)", None), ("4", s.J342_PROMPTS[3])]
            for label, prompt in steps:
                print(f"\nPrompt {label}:" + (f"\n   > {prompt}" if prompt else ""))
                input("press Enter when the bot has answered ")
                if label == "1":
                    j.mark("start: the session starts and reads", [ref["A"]], [[], ["start"]], [], None)
                    f45.put_stage0(world, "R102", s.J342_RULE_B)
                elif label == "2":
                    j.mark("change: the next call carries the new stage 0", [ref["A"], ref["B"]], [["rules"], []], [], None, owed=True)
            j.mark("compact: the next call after the compaction carries stage 0 and then nothing", [ref["A"], ref["B"]], [["compact"]], [], None, compacted=True)
            v = f45.grade_j342(world, j, live=True)
            v.test += " (cursor)"
            for c in v.checks:
                print(f"    {'ok  ' if c.ok else 'FAIL'} {c.name}: {c.detail[:200]}")
            print(f"[{v.status.upper()}] {v.test}" + (f"\n    note: {v.note}" if v.note else ""))
            res = Path(args.results)
            res.mkdir(parents=True, exist_ok=True)
            (res / "cursor-j342.json").write_text(json.dumps(v.to_json(), indent=1))
            return 0
    except (EOFError, KeyboardInterrupt):
        print("\nstopped")
        return 1
    except h1.H1Error as e:
        print(f"BLOCKED: the local Worker could not run: {e}")
        return 2
    finally:
        w.stop()
        w.cleanup()
