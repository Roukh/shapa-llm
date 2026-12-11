"""``shapa hook subagent-start|subagent-stop|stop --harness claude``: the session gates.

These hooks decide whether a stop may go through (a subagent's, or the whole turn's), so they are not the
guard: a pre-tool guard that fails answers *deny*, a stop gate that fails answers nothing. Any error here
(a payload that is not read, a crash, a lock not taken, a policy that cannot be loaded) is exit 0 with no
output, and a block is spent in the gates' state before it is printed, so no failure can trap a session.
"""

from __future__ import annotations

import json
import sys

EVENTS = ("subagent-start", "subagent-stop", "stop", "subagent-notice", "subagent-load", "subagent-end", "orchestrator-load")
#: The segment starts (``gates/subagentload.py``): context a subagent or the orchestrator is given, not a gate; each takes ``--part K``.
LOAD_EVENTS = ("subagent-load", "subagent-end", "orchestrator-load")
PARTED = ("subagent-load", "orchestrator-load")
HARNESSES = ("claude",)
MAX_INPUT = 1024 * 1024


def gate_values(cwd) -> dict:
    """The policy's ``gates.*`` values for *cwd*; every gate off when the policy cannot be read."""
    from shapa import policy
    try:
        loaded = policy.load(cwd)
        return {k: v for k, v in loaded.values.items() if k.startswith("gates.")}
    except Exception:  # noqa: BLE001
        return {}


def respond(event: str, payload: dict, part: int = 1) -> dict:
    from shapa import hookpayload
    if event in LOAD_EVENTS:
        from shapa.gates import subagentload

        return subagentload.respond(event, payload, part)
    if event == "subagent-notice":  # PostToolUse of the Agent tool: the parent is told what a finished subagent left for it
        from shapa.gates import subagent
        return subagent.on_notice(payload)
    if event == "stop" and hookpayload.is_subagent(payload):
        return {}  # the turn's gates are the parent's: whatever is said here is read by the subagent and replaces its report
    cwd = payload.get("cwd")
    values = gate_values(cwd if isinstance(cwd, str) and cwd else None)
    if event in ("subagent-start", "subagent-stop"):
        if values.get("gates.skills") != "on":
            return {}
        from shapa.gates import subagent
        return (subagent.on_start if event == "subagent-start" else subagent.on_stop)(payload, values)
    from shapa.gates import stop
    return stop.on_stop(payload, values) if stop.wanted(values) else {}


def main(argv: list[str]) -> None:
    try:
        event = argv[0] if argv else ""
        part = 1
        if event in PARTED and "--part" in argv:   # `--part K` stands anywhere after the event; a bad K leaves the command unreadable
            i = argv.index("--part")
            if i + 1 < len(argv) and argv[i + 1].isdigit() and 1 <= int(argv[i + 1]) <= 9:
                part, argv = int(argv[i + 1]), argv[:i] + argv[i + 2:]
        if event not in EVENTS or len(argv) != 3 or argv[1] != "--harness" or argv[2] not in HARNESSES:
            sys.exit(0)
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            sys.exit(0)
        payload = json.loads(raw.decode("utf-8"))
        out = respond(event, payload, part) if isinstance(payload, dict) else {}
        if out:
            sys.stdout.write(json.dumps(out))
            sys.stdout.flush()
    except SystemExit:
        raise
    except BaseException:  # noqa: BLE001 - see the module text
        pass
    sys.exit(0)
