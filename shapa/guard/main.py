"""The entry point of ``shapa hook``: it imports only the guard, and any failure to start is a deny.

``shapa.cli`` loads the configuration and registry modules at import, and an error there exits 1, which every
harness reads as "allow" for a hook that crashed. ``python -m shapa hook ...`` and the ``shapa`` script come here
first for the ``hook`` command, so nothing outside ``shapa.guard`` can make the guard fail open.
"""

import sys


#: The session gates (``shapa/gates``): stop-time hooks, which fail SOFT - the opposite of the guard - so
#: that no failure of theirs can trap a session. ``tests/test_gate_subagent.py`` holds this equal to ``gates.EVENTS``.
GATE_EVENTS = ("subagent-start", "subagent-stop", "stop", "subagent-notice", "subagent-load", "subagent-end", "orchestrator-load")


def run(argv: list[str]) -> None:
    if argv[:1] and argv[0] in GATE_EVENTS:
        try:
            from shapa import gates
        except BaseException:  # noqa: BLE001
            sys.exit(0)
        gates.main(argv)
    try:
        from shapa.guard import hook
    except BaseException as error:  # an import error, a syntax error in an installed file, anything
        print(f"shapa guard: unavailable ({type(error).__name__}); refusing the call", file=sys.stderr)
        sys.exit(2)
    hook.main(argv)


def main() -> None:
    """``python -m shapa.guard.main pretool|posttool --harness NAME``."""
    run(sys.argv[1:])


if __name__ == "__main__":
    main()
