"""``shapa lifecycle``: file and process housekeeping that sessions leave behind.

Hook-driven and fail-soft: every command exits 0, deletes nothing outside its own root and never touches a
wiki's notes or ``shapa.db``. (``shapa maintain --prune`` is the operator's wiki prune and is unrelated.)

    shapa lifecycle prune --session-start|--stop|--session-end|--dry-run
    shapa lifecycle reap  --session-start|--stop|--session-end|--dry-run
    shapa lifecycle sweep --session-start|--now|--dry-run|--apply
"""

from __future__ import annotations

import importlib
import sys

COMMANDS = ("prune", "reap", "sweep")


def main(argv: list[str]) -> None:
    if not argv or argv[0] not in COMMANDS:
        print(__doc__, file=sys.stderr)
        sys.exit(0 if argv[:1] in ([], ["-h"], ["--help"]) else 2)
    sys.exit(importlib.import_module(f"shapa.lifecycle.{argv[0]}").main(argv[1:]))
