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
                    "note": "a new blank session" + (f"; open the folder {folder}/ of the project" if folder else "")})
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
        mcp = {"mcpServers": {"shapa": {"command": str(sb.launcher), "args": ["mcp"]}}}
        folder = sb.project_dir(project) / ".cursor"
        folder.mkdir(exist_ok=True)
        (folder / "mcp.json").write_text(json.dumps(mcp, indent=1))
        print(f"\nCursor: open {sb.project_dir(project)} (a blank chat each time). The MCP server is already registered in .cursor/mcp.json:\n"
              f"{json.dumps(mcp, indent=1)}\nshapa wires no Cursor session-start or scope hook: what the agent loads, it loads by calling the tools. "
              "That is the finding.")
    else:
        print(f"\nGrok Bot: the repo wiki goes to the hosted store under the throwaway key {key}, and only that wiki:\n"
              f"    SHAPA_HOSTED_TOKEN=<a device token with the write scope> python3 -m tests.behavior.run manual-push --test {test} "
              f"--driver grok-bots --out {out} --url https://YOUR-WORKER\n"
              "(do NOT run `shapa remote sync` from this sandbox: it also syncs the sandbox's global wiki into the hosted global wiki.)\n"
              f"Point the SHAPA Agent at the hosted MCP URL ({{your Worker}}/mcp, the same token). The session text of the wiki is `session_start` with "
              f"wiki \"{key}\"; the scope load is `scope_load` with wiki \"{key}\" and service/folder. After the sessions delete the wiki: "
              f"`shapa remote wikis --delete {key}`, and the sandbox.")
    for sess in meta["sessions"]:
        where = sb.project_dir(sess["project"]) / sess.get("folder", "")
        print(f"\n[{sess['id']}] {'project ' + str(where) if driver == 'cursor' else 'a new blank session of the bot'}  {sess.get('note', '')}")
        for p in sess["prompts"]:
            print(f"   > {p}")
    return out


def _print_j342(driver: str, handoff: Path) -> None:
    print(f"handoff: {handoff}\n")
    if driver == "cursor":
        print("J342 on Cursor runs against a local Worker that the next command starts and stops itself (no Cloudflare credential):\n"
              "    python3 -m tests.behavior.run j342-serve --driver cursor\n"
              "It prints the MCP server to add to Cursor and the four prompts, changes stage 0 between prompts 1 and 2 itself, and grades when you\n"
              "press Enter after the last one. Trigger Cursor's own summarise of the chat between prompts 2 and 3.")
        return
    print("J342 on the Grok Bot runs against the hosted Worker, graded from `shapa remote events`. One stage-0 canary rule is added and removed:")
    print("  1. `shapa remote devices` shows the bot's device id; note it (DEVICE).")
    print("  2. Send the bot, in one persistent chat: " + json.dumps(s.J342_PROMPTS[0]))
    print(f"  3. Add the canary: `shapa save --scope global --type rule --tags stage:0 --summary \"{CANARY}\"`, then `shapa remote sync`; note its id (R<n>).")
    print("  4. Send: " + json.dumps(s.J342_PROMPTS[1]))
    print("  5. Compact the bot's context (its own summarise), then send: " + json.dumps(s.J342_PROMPTS[3]))
    print("  6. Remove the canary: `shapa row rm R<n> --scope global`, then `shapa remote sync`.")
    print("  7. `shapa remote events --limit 500 --json > events.json` and `shapa remote events --calls --limit 500 --json > calls.json`, then")
    print("     python3 -m tests.behavior.run manual-grade --test j342 --driver grok-bots --out DIR --run-log events=events.json --run-log calls=calls.json "
          "--run-log device=DEVICE --run-log canary=global/R<n>")
    print("The bot's text is never read: the Worker's reload events and call log are the evidence. A bot that does not call session_start with the\n"
          "compact reload after compacting is reported blocked, not a pass.")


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
        return [gf.grade_freshness_stream([e for e in evs if e.get("device") == dev], [c for c in cs if c.get("device") == dev], canary=logs.get("canary", ""))]
    sb, wikis = _state(meta)
    keep = (lambda rs: [r for r in rs if r["wiki"] == "repo"]) if hosted else (lambda rs: rs)
    if test == "j276":
        own, others = gf.expected_set(wikis, "api")
        run = load_run(logs["work"], driver, "work")
        return [gf.grade_service_live(run, service="api", expected=keep(own), others=keep([r for r in others if r["marker"] != s.J276_DEPLOY]), hosted=hosted)]
    own = {svc: [r["marker"] for r in keep(gf.expected_set(wikis, svc)[0])] for svc in s1.S1_SERVICES}
    runs = {sid: load_run(p, driver, sid) for sid, p in logs.items()}
    return [gf.grade_calls_orchestration(runs, stage0=[] if hosted else STAGE0, main=[s1.S1_MAIN_RULE], own=own, elsewhere=[] if hosted else s1.S1_ELSEWHERE)]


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
