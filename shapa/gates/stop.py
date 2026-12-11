"""``shapa hook stop``: what the turn's own ``Stop`` may be asked before it goes through.

One block per stop at most, however many gates have something to say: each gate that applies adds its text to the
same block (and spends its own budget), so the agent is told everything once. A stop that is already the result of
a block (``stop_hook_active``) is never blocked again: every gate checks it for itself. The gates are the policy's:
``gates.reply`` (:mod:`shapa.gates.reply`) and ``gates.learn`` (:mod:`shapa.gates.learnhook`).
"""

from __future__ import annotations

from shapa.gates import learnhook, reply

REASON_CAP = 4000
KEYS = ("gates.learn", "gates.reply")


def wanted(values: dict) -> bool:
    return any(values.get(key) == "on" for key in KEYS)


def on_stop(payload: dict, values: dict) -> dict:
    parts: list[str] = []
    if values.get("gates.reply") == "on":
        text = reply.on_stop(payload, values)
        if text:
            parts.append(text)
    if values.get("gates.learn") == "on":
        text = learnhook.on_stop(payload)
        if text:
            parts.append(text)
    if not parts:
        return {}
    return {"decision": "block", "reason": "\n\n".join(parts)[:REASON_CAP]}
