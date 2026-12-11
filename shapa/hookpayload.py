"""What a hook payload says about who sent it, for the hooks that must stay out of a subagent's turn.

Claude Code runs the hooks of the settings inside a subagent too, and a hook that answers there is read by the
subagent: a notice at its stop continues it, and the notice replaces its final report. The hooks that belong to the
main thread (the learn and reply gates, capture, the housekeeping of a stop) ask this before they act.
"""

from __future__ import annotations


def is_subagent(payload) -> bool:
    """True when *payload* is a subagent's: it carries an ``agent_id`` (every hook payload sent from inside a subagent
    does) or is the ``SubagentStop`` event itself. ``agent_type`` alone is not enough: a main thread started with
    ``--agent`` carries it too."""
    if not isinstance(payload, dict):
        return False
    agent = payload.get("agent_id")
    return (isinstance(agent, str) and bool(agent)) or payload.get("hook_event_name") == "SubagentStop"
