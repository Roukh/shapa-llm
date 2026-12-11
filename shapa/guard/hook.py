"""``shapa hook pretool --harness NAME``: read one pre-tool payload on stdin, answer in that harness's format.

A guard hook fails closed (the memory hooks fail soft): input that is not read with certainty, a crash, a
check past its deadline all answer *deny* with a reason. Exit codes and formats, checked 2026-12-11:

========  =========================================  ==============================================
harness   deny                                       ask
========  =========================================  ==============================================
claude    exit 2, reason on stderr                   exit 0, JSON ``hookSpecificOutput`` with
                                                     ``permissionDecision: "ask"`` on stdout
codex     exit 2, reason on stderr                   denied (Codex does not support ``ask``: the
                                                     call would run), reason says approval is needed
gemini    exit 2, reason on stderr                   denied (no ``ask`` in ``BeforeTool``)
opencode  exit 2, ``{"decision":"deny","reason"}``   denied; the shim throws on any non-zero exit
          on stdout, reason on stderr
========  =========================================  ==============================================

An allow is exit 0 with no output. Every harness fails OPEN when a hook crashes or times out unless told
otherwise (Claude Code ``onFailure: "block"``, Grok ``failClosed``); the installer sets that, and this
module keeps its own answer under :data:`~shapa.guard.engine.DEADLINE_S` with an alarm so that a stuck check
is still a deny.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
from dataclasses import dataclass

from shapa import policypacks as packmod
from shapa.guard import engine, event as ev, web
from shapa.guard.facts import DeadlineExceeded

#: Bytes of stdin read. A payload over this is refused unparsed.
MAX_INPUT = 1024 * 1024
#: A tool's result can carry an image, so the post hook reads more; past this it withholds the output.
MAX_POST_INPUT = 32 * 1024 * 1024
POST_DEADLINE_S = 5.0
REASON_MAX = 2000


@dataclass(frozen=True)
class Outcome:
    code: int
    stdout: str = ""
    stderr: str = ""


def _clean(text: str) -> str:
    text = "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in text)
    return text if len(text) <= REASON_MAX else text[:REASON_MAX] + "..."


def deny(harness: str, reason: str) -> Outcome:
    reason = _clean(f"shapa guard: {reason}")
    if harness == "opencode":
        return Outcome(2, json.dumps({"decision": "deny", "reason": reason}), reason)
    return Outcome(2, "", reason)


def render(harness: str, decision: ev.Decision) -> Outcome:
    if decision.verdict == ev.ALLOW:
        # guard.mode = warn (or hooks.fail = open) lets the call run and still says what would have been refused.
        return Outcome(0, "", _clean(f"shapa guard: {decision.reason}")) if decision.reason else Outcome(0)
    if decision.verdict == ev.ASK and harness == "claude":
        body = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                       "permissionDecisionReason": _clean(f"shapa guard: {decision.reason}")}}
        return Outcome(0, json.dumps(body))
    prefix = "approval needed, and this harness cannot ask: " if decision.verdict == ev.ASK else ""
    return deny(harness, prefix + decision.reason)


@contextlib.contextmanager
def alarm(seconds: float):
    """Raise DeadlineExceeded in the main thread after ``seconds``. Interrupts even a long regular
    expression (the re module polls signals). Skipped where SIGALRM does not exist or off the main thread."""
    if not hasattr(signal, "setitimer"):
        yield
        return

    def fire(_signum, _frame):
        raise DeadlineExceeded()
    try:
        previous = signal.signal(signal.SIGALRM, fire)
    except ValueError:  # not the main thread
        yield
        return
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def run(harness: str, raw, *, packs: packmod.PackSet | None = None, deadline_s: float = engine.DEADLINE_S) -> Outcome:
    """Payload text or bytes in, the harness's answer out. Never raises."""
    try:
        with alarm(deadline_s):
            if len(raw) > MAX_INPUT:
                return deny(harness, f"the tool call is too large to check (over {MAX_INPUT} bytes)")
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            try:
                payload = json.loads(raw)
                event = ev.normalize(harness, payload)
            except (ValueError, RecursionError) as error:  # JSONDecodeError and Malformed are ValueErrors
                return deny(harness, f"the tool call could not be read ({type(error).__name__}: "
                                     f"{str(error)[:200]})")
            return render(harness, engine.decide(event, packs=packs, deadline_s=deadline_s))
    except DeadlineExceeded:
        return deny(harness, "the check ran past its deadline, so the call is refused")
    except BaseException as error:  # a guard that crashes must not allow
        return deny(harness, f"the check failed ({type(error).__name__}), so the call is refused")


def run_post(harness: str, raw, *, packs: packmod.PackSet | None = None, deadline_s: float = POST_DEADLINE_S) -> Outcome:
    """``shapa hook posttool``: the tab state and the redacted output of an MCP call. Exit 0 always; what it prints is
    the body that replaces the tool's output, or nothing. Only Claude Code lets a hook replace output. A failure
    withholds the output rather than returning it raw."""
    try:
        with alarm(deadline_s):
            if len(raw) > MAX_POST_INPUT:
                raise ValueError("result too large to check")
            payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            if not isinstance(payload, dict):
                raise ValueError("payload is not an object")
            loaded = packs if packs is not None else packmod.load_default(os.getcwd())
            body = web.post(harness, payload, loaded.tables)
    except BaseException:
        body = web.withheld() if harness == "claude" else None
    return Outcome(0, json.dumps(body) if body else "")


def main(argv: list[str]) -> None:
    """``shapa hook pretool|posttool --harness NAME``; any other shape of the command is itself a deny."""
    harness = None
    try:
        args = list(argv)
        if args[:1] == ["posttool"]:
            rest = args[1:]
            harness = rest[1] if len(rest) == 2 and rest[0] == "--harness" else rest[0].split("=", 1)[1] if (
                len(rest) == 1 and rest[0].startswith("--harness=")) else None
            if harness not in ev.HARNESSES:
                raise ValueError(f"unknown harness {harness!r}; use one of {', '.join(ev.HARNESSES)}")
            outcome = run_post(harness, sys.stdin.buffer.read(MAX_POST_INPUT + 1))
        else:
            if args[:1] != ["pretool"]:
                raise ValueError("usage: shapa hook pretool|posttool --harness claude|codex|gemini|opencode")
            rest = args[1:]
            if len(rest) == 2 and rest[0] == "--harness":
                harness = rest[1]
            elif len(rest) == 1 and rest[0].startswith("--harness="):
                harness = rest[0].split("=", 1)[1]
            if harness not in ev.HARNESSES:
                raise ValueError(f"unknown harness {harness!r}; use one of {', '.join(ev.HARNESSES)}")
            raw = sys.stdin.buffer.read(MAX_INPUT + 1)
            outcome = run(harness, raw)
    except BaseException as error:
        outcome = Outcome(2, "", _clean(f"shapa guard: {error}" if isinstance(error, ValueError)
                                        else f"shapa guard: the hook failed ({type(error).__name__})"))
    if outcome.stdout:
        sys.stdout.write(outcome.stdout)
    if outcome.stderr:
        sys.stderr.write(outcome.stderr + "\n")
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(outcome.code)
