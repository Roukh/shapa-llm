"""``python -m shapa`` -> the unified CLI; the guard hook is routed first, without the CLI's imports."""
import sys

if sys.argv[1:2] == ["hook"]:
    from shapa.guard.main import run
    run(sys.argv[2:])

from shapa.cli import main

if __name__ == "__main__":
    main()
