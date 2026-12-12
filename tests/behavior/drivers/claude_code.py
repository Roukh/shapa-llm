"""Driver: a REAL headless Claude Code session (``claude -p``) in a throwaway shapa sandbox.

What makes the session "blank": ``--safe-mode`` drops every customization of the machine's own Claude
config (its CLAUDE.md, skills, plugins, hooks, MCP servers, agents); the default Claude Code system
prompt stays. What a normal shapa install adds is then wired back explicitly, from the sandbox only:

- hooks: the ones ``shapa connect`` writes (``connectclaude.table``: the sync and session start, the ledger,
  commit and prompt hooks, capture at Stop and SubagentStop, the SessionEnd commit), pointed at the sandbox
  launcher;
- the ``shapa`` MCP server (``shapa mcp``) from the sandbox launcher;
- shapa's own system prompt (core plus the Claude Code adapter, `shapa harness` append mode), added with
  ``--append-system-prompt-file``.

The agent gets no hint about shapa beyond that. Output is stream-json with hook events; the raw stream
is kept on disk and is the only evidence the graders read (plus wiki state).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..kit import REPO, Sandbox
from .neutral import Call, Run, scrub

DEFAULT_MODEL = "claude-sonnet-5-5"
WIRING_MODEL = "wiring-check-no-such-model"
# the parent session's identifiers must not leak into a nested one
_STRIP = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_BRIDGE_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET",
          "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_CHILD_NOTES_DIR",
          "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_PID", "CLAUDE_CODE_EXECPATH", "AI_AGENT")

SHAPA_READ = ("mcp__shapa__search", "mcp__shapa__get", "mcp__shapa__tasks", "mcp__shapa__skill_match",
              "mcp__shapa__skill", "mcp__shapa__projects", "mcp__shapa__project", "mcp__shapa__tags",
              "mcp__shapa__related", "mcp__shapa__focus", "mcp__shapa__placement", "mcp__shapa__partition",
              "mcp__shapa__scope_load")


def claude_available() -> str | None:
    return shutil.which("claude")


def hook_settings(sb: Sandbox, enabled: bool = True, extra: dict[str, list[str]] | None = None,
                  guard: bool = False, gates: bool = False) -> dict:
    """The hooks `shapa connect` writes (``connectclaude.table``, the one table), with the sandbox launcher as the shapa
    command. ``guard`` adds the guard hooks (`shapa hook pretool` before every tool, `shapa hook posttool` after an MCP
    tool), set to block on failure. ``gates`` adds the session gates (`shapa hook subagent-start|subagent-stop|stop`),
    which the sandbox policy turns on and the policy compile writes beside the guard.
    *extra* adds shapa commands per event (``{"SessionStart": ["lifecycle prune --session-start"]}``), run with the
    harness config directory pointed at the sandbox so a housekeeping hook never reaches the machine's own."""
    if not enabled:
        return {"hooks": {}}
    s = str(sb.launcher)

    def h(cmd: str, matcher: str = "") -> dict:
        return {"matcher": matcher, "hooks": [{"type": "command", "command": cmd, "timeout": 60}]}

    hooks = connect_hooks(s, guard)
    # the scope hook is the policy compile's (``policycompile.CONTEXT_HOOKS``), not the connect table's; a behavior run
    # that reads what the scope load delivers needs it wired
    from shapa import scope  # noqa: PLC0415 - the checkout under test
    hooks.setdefault("PreToolUse", []).append(h(f"{s} scope --hook", scope.HOOK_TOOLS))
    hooks.setdefault("UserPromptSubmit", []).append(h(f"{s} scope --hook"))
    if gates:  # the session gates are the policy compile's, written only while a gate is on
        for event, name in (("SubagentStart", "subagent-start"), ("SubagentStop", "subagent-stop"), ("Stop", "stop")):
            hooks[event] = [h(f"{s} hook {name} --harness claude"), *hooks.get(event, [])]
    if guard:  # the pre-tool guard is the policy compile's, not the table's
        hooks["PreToolUse"] = [{"matcher": "", "hooks": [{"type": "command", "command": f"{s} hook pretool --harness claude",
                                                         "timeout": 10}]}, *hooks.get("PreToolUse", [])]
    for event, commands in (extra or {}).items():
        hooks.setdefault(event, []).extend(h(shlex.join(hook_argv(sb, c))) for c in commands)
    return {"hooks": hooks}


def hook_argv(sb: Sandbox, sub: str) -> list[str]:
    """One extra hook command as an argv: a wrapper that appends ``<command> <exit code>`` to the sandbox's
    ``hooks.log`` (the evidence that a housekeeping hook ran and how it ended), then the shapa command with the
    harness config directory pointed at the sandbox so it never reaches the machine's own."""
    wrapper = sb.bin / "logged-hook"
    if not wrapper.exists():
        wrapper.write_text('#!/bin/sh\nlog=$1; name=$2; shift 2\n"$@"\nrc=$?\necho "$name $rc" >> "$log"\nexit $rc\n',
                           encoding="utf-8")
        wrapper.chmod(0o755)
    return [str(wrapper), str(sb.root / "hooks.log"), sub.replace(" ", "_"), "env",
            f"CLAUDE_CONFIG_DIR={sb.root}/harness-config", str(sb.launcher), *sub.split()]


def connect_hooks(s: str, guard: bool) -> dict:
    """The session hooks of ``connectclaude.table`` with *s* as the shapa command. The lifecycle housekeeping is left
    out: a session adds it through ``extra`` with the harness config directory pointed at the sandbox."""
    sys.path.insert(0, str(REPO))
    from shapa import connect, connectclaude, connecthooks  # noqa: PLC0415 - the checkout under test

    specs = [sp for sp in connectclaude.table(connect.Ctx(connect.Opts()), guard) if " lifecycle " not in f" {sp.command} "]
    hooks: dict = {}
    connecthooks.add(hooks, specs)
    connecthooks.retarget(hooks, s)
    return hooks


def mcp_settings(sb: Sandbox, files_server: bool = False, extra: dict | None = None, local: bool = True) -> dict:
    servers = {**({"shapa": {"command": str(sb.launcher), "args": ["mcp"]}} if local else {}), **(extra or {})}
    if files_server:  # the stand-in file tool of the guard test (drivers/fsmcp.py)
        servers["files"] = {"command": sys.executable, "args": [str(Path(__file__).with_name("fsmcp.py"))]}
    return {"mcpServers": servers}


def harness_prompt(sb: Sandbox) -> Path:
    """shapa's composed system prompt for Claude Code (what `shapa harness install` appends)."""
    import sys
    sys.path.insert(0, str(REPO))
    from shapa import harness  # noqa: PLC0415 - the checkout under test
    p = sb.root / "shapa-harness-prompt.md"
    p.write_text(harness.render("claude-code"), encoding="utf-8")
    return p


def build_command(sb: Sandbox, *, prompt: str | None, model: str, max_turns: int, max_budget: float,
                  hooks: bool, harness_prompt_file: Path | None, stream_input: bool,
                  slash_commands: bool = False, guard: bool = False, extra_hooks: dict[str, list[str]] | None = None,
                  extra_allow: tuple[str, ...] = (), allowed: list[str] | None = None,
                  disallowed: list[str] | None = None, gates: bool = False, mcp_extra: dict | None = None,
                  local_mcp: bool = True) -> list[str]:
    """``local_mcp=False`` leaves the sandbox's own shapa MCP server out (a bot that holds the hosted one alone). ``mcp_extra`` adds MCP servers by name (the hosted Worker of H1), each allowed whole. ``allowed`` replaces the
    default allow list, ``extra_allow`` adds to whichever list is used, ``disallowed`` adds a deny list."""
    root = sb.root
    (root / "settings.json").write_text(json.dumps(hook_settings(sb, hooks, extra_hooks, guard, gates)), encoding="utf-8")
    (root / "mcp.json").write_text(json.dumps(mcp_settings(sb, files_server=guard, extra=mcp_extra, local=local_mcp)), encoding="utf-8")
    allowed = [*(allowed if allowed is not None else [
        "Read", "Write", "Edit", "Glob", "Grep", "mcp__shapa", *(["mcp__files"] if guard else []),
        *(f"mcp__{n}" for n in (mcp_extra or {})), "Bash(shapa:*)", "Bash(git:*)", "Bash(python3:*)", "Bash(ls:*)", "Bash(cat:*)", "Bash(mkdir:*)",
        "Bash(mv:*)", "Bash(pytest:*)", "Bash(python3 -m pytest:*)"]), *extra_allow]
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--include-hook-events",
           "--setting-sources", "project", *([] if slash_commands else ["--disable-slash-commands"]),
           "--settings", str(root / "settings.json"),
           "--mcp-config", str(root / "mcp.json"), "--strict-mcp-config",
           "--model", model, "--max-turns", str(max_turns), "--max-budget-usd", str(max_budget),
           "--permission-mode", "acceptEdits", "--allowedTools", ",".join(allowed),
           *(["--disallowedTools", ",".join(disallowed)] if disallowed else []),
           "--no-session-persistence"]
    if harness_prompt_file is not None:
        cmd += ["--append-system-prompt-file", str(harness_prompt_file)]
    if stream_input:
        cmd += ["--input-format", "stream-json"]
    elif prompt is not None:
        cmd += ["--", prompt]
    return cmd


def session_env(sb: Sandbox) -> dict[str, str]:
    e = sb.env()
    for k in _STRIP:
        e.pop(k, None)
    # the model's Bash resolves `shapa` to the sandbox launcher, never an installed one
    e["PATH"] = f"{sb.bin}{os.pathsep}{e.get('PATH', '')}"
    # the machine's own CLAUDE.md files and auto-memory are not part of a blank session
    e["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
    e["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    # claude keeps its own login: the real config dir is kept, only HOME-relative state is the sandbox's
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        e["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
    else:
        e["HOME"] = os.environ["HOME"]
    return e


def _user_line(text: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"


def run_session(sb: Sandbox, project: str, prompts: list[str], *, label: str, out_dir: Path,
                hooks: bool = True, harness: bool = True, model: str = DEFAULT_MODEL, max_turns: int = 30,
                max_budget: float = 1.5, timeout: int = 900, init_only: bool = False,
                slash_commands: bool = False, guard: bool = False, extra_hooks: dict[str, list[str]] | None = None,
                extra_allow: tuple[str, ...] = (), allowed: list[str] | None = None,
                disallowed: list[str] | None = None, gates: bool = False, mcp_extra: dict | None = None,
                between=None, local_mcp: bool = True) -> Run:
    """Run one session: the first prompt, then each further prompt after the previous turn's result. *between* is called with the
    number of turns finished, after each turn's result and before the next prompt is sent (the harness changes the world there)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if init_only:
        model = WIRING_MODEL  # the session starts and its hooks run; the first API call fails, billing nothing
    stream_path = out_dir / f"{label}.stream.jsonl"
    err_path = out_dir / f"{label}.stderr.txt"
    hp = harness_prompt(sb) if harness else None
    multi = len(prompts) > 1
    cmd = build_command(sb, prompt=prompts[0] if prompts else None, model=model, max_turns=max_turns,
                        max_budget=max_budget, hooks=hooks, harness_prompt_file=hp, stream_input=multi,
                        slash_commands=slash_commands, guard=guard, extra_hooks=extra_hooks, extra_allow=extra_allow,
                        allowed=allowed, disallowed=disallowed, gates=gates, mcp_extra=mcp_extra, local_mcp=local_mcp)
    started = time.time()
    with open(err_path, "w", encoding="utf-8") as err:
        proc = subprocess.Popen(cmd, cwd=str(sb.project_dir(project)), env=session_env(sb), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=err, text=True, bufsize=1)
        watchdog = threading.Timer(timeout, proc.kill)
        watchdog.start()
        events: list[dict] = []
        turns_done = 0
        pending = list(prompts[1:]) if multi else []
        try:
            if multi:
                proc.stdin.write(_user_line(prompts[0]))
                proc.stdin.flush()
            else:
                proc.stdin.close()  # closed stdin: nothing can answer a question
            with open(stream_path, "w", encoding="utf-8") as raw:
                for line in proc.stdout:
                    raw.write(scrub(line))
                    raw.flush()
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    events.append(ev)
                    # init_only: a wiring check that stops once the SessionStart hooks have answered,
                    # before any model output is produced
                    if init_only and ev.get("type") in ("assistant", "result"):
                        break
                    if ev.get("type") == "result":
                        turns_done += 1
                        if between is not None:
                            between(turns_done)
                        if multi and pending:
                            proc.stdin.write(_user_line(pending.pop(0)))
                            proc.stdin.flush()
                        elif multi:
                            proc.stdin.close()
        finally:
            watchdog.cancel()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
    err_path.write_text(scrub(err_path.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
    run = parse_stream(events)
    run.label, run.driver, run.cmd = label, "claude-code", cmd
    run.stream_path, run.stderr_path = str(stream_path), str(err_path)
    run.seconds = round(time.time() - started, 1)
    run.exit_code = proc.returncode
    return run


def parse_stream(events: list[dict]) -> Run:
    """Stream-json events -> the neutral `Run`: ordered tool calls (with results) and hook outputs."""
    run = Run(events=events)
    by_id: dict[str, Call] = {}
    pending: dict[str, Call] = {}     # calls requested and not yet answered: the ones a PreToolUse hook running now can belong to
    seq = 0
    for ev in events:
        t, st = ev.get("type"), ev.get("subtype")
        if t == "system" and st == "init":
            run.session_id = ev.get("session_id", "")
            run.model = ev.get("model", "")
            run.tools = list(ev.get("tools") or [])
            run.mcp_servers = {m.get("name"): m.get("status") for m in ev.get("mcp_servers") or []}
        elif t == "system" and st in ("hook_started", "hook_response"):
            run.hooks.append({"seq": seq, "phase": st, "event": ev.get("hook_event"), "name": ev.get("hook_name"),
                              "exit_code": ev.get("exit_code"), "outcome": ev.get("outcome"),
                              "output": ev.get("output") or ev.get("stdout") or "", "context": _hook_context(ev, pending)})
        elif t == "assistant":
            for b in (ev.get("message") or {}).get("content") or []:
                if b.get("type") == "tool_use":
                    c = Call(seq=seq, id=b.get("id", ""), name=b.get("name", ""), input=b.get("input") or {},
                             parent=ev.get("parent_tool_use_id") or "")
                    run.calls.append(c)
                    by_id[c.id] = c
                    pending[c.id] = c
                    seq += 1
        elif t == "user":
            content = (ev.get("message") or {}).get("content")
            if isinstance(content, list):
                for b in content:
                    if b.get("type") == "tool_result" and b.get("tool_use_id") in by_id:
                        c = by_id[b["tool_use_id"]]
                        pending.pop(c.id, None)
                        c.result = _text(b.get("content"))
                        c.is_error = bool(b.get("is_error"))
        elif t == "result":
            run.results.append({"subtype": st, "is_error": ev.get("is_error"), "num_turns": ev.get("num_turns"),
                                "cost": ev.get("total_cost_usd"), "terminal_reason": ev.get("terminal_reason")})
            run.cost = ev.get("total_cost_usd") or run.cost
        # additional context a hook injected may also arrive as an attachment-style event
        if t == "attachment" or (t == "system" and st == "hook_additional_context"):
            run.injected.append({"seq": seq, "event": ev})
    return run


def _hook_context(ev: dict, pending: dict[str, Call]) -> str | None:
    """The agent a hook's output went to, from the stream's own identity: ``""`` for the main agent, else the id of the Agent call that
    started the subagent (``parent_tool_use_id`` of its events). A hook event carries no identity itself, but a PreToolUse hook runs
    between its call's request and its answer, so it belongs to an unanswered call of the tool its name gives. When those calls all
    belong to one context that is the answer; when parallel calls of two contexts are open at once, or none is, the hook cannot be
    placed and the answer is ``None``: a grader must not guess it from the order of events."""
    if ev.get("hook_event") == "UserPromptSubmit":
        return ""
    if ev.get("hook_event") != "PreToolUse":
        return None
    tool = str(ev.get("hook_name") or "").partition(":")[2]
    contexts = {c.parent for c in pending.values() if c.name == tool}
    return contexts.pop() if len(contexts) == 1 else None


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
    return ""
