"""The guard: one decision (allow, deny or ask) for every tool call on every harness.

``event.normalize`` reads a harness's pre-tool payload, ``engine.decide`` returns a ``Decision``, ``hook.run``
answers in the harness's own format (``shapa hook pretool --harness NAME``). Rules are TOML packs in
``shapa/assets/policy`` (format: ``packs.py``). Pure standard library; fails closed.
"""

from shapa.guard.engine import decide
from shapa.guard.event import ALLOW, ASK, DENY, Decision, Event, Malformed, normalize

__all__ = ["decide", "normalize", "Decision", "Event", "Malformed", "ALLOW", "ASK", "DENY"]
