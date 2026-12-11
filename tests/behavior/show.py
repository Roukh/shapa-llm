"""Print a recorded run's tool-call log (name, input excerpt, result excerpt) and hook events.

    python3 -m tests.behavior.show tests/behavior/results/<label>.run.json
"""

from __future__ import annotations

import json
import sys

from .drivers.neutral import load_run


def main(path: str, width: int = 140) -> None:
    run = load_run(path)
    print(f"{run.label} {run.driver} model={run.model} session={run.session_id} cost=${run.cost}")
    for h in run.hooks:
        if h["phase"] == "hook_response":
            print(f"  hook {h['event']} exit={h['exit_code']} {str(h['output'])[:width]!r}")
    for c in run.calls:
        inp = json.dumps(c.input)[:width]
        print(f"{c.seq:>3} {c.name} {inp}")
        if c.result:
            print(f"      -> {c.result[:width].replace(chr(10), ' ')!r}{' [error]' if c.is_error else ''}")


if __name__ == "__main__":
    main(sys.argv[1])
