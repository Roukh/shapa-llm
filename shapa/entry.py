"""The ``shapa`` script: the guard hook is routed before the CLI is imported (see ``shapa/guard/main.py``)."""

import sys


def main() -> None:
    if sys.argv[1:2] == ["hook"]:
        from shapa.guard.main import run
        run(sys.argv[2:])
    from shapa.cli import main as cli_main
    cli_main()
