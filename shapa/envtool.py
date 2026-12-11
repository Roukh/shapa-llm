"""``shapa env``: programs that need the repo's secrets, without an agent ever reading them.

  shapa env run [--env-file PATH] -- CMD ARGS...   run CMD with the secrets, output redacted
  shapa env keys [--dir PATH | --env-file PATH]    list the variable NAMES, never values
  shapa env ignore [--dir PATH] [--check]          keep secret files out of git (managed .gitignore block)
  shapa env scrub [--dry-run] ...                  operator only: redact secret values from session transcripts

``envrun`` and ``envkeys`` are kept as console scripts that call the same code, so a hook or
a rule that names them keeps working.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from shapa import envsecrets

USAGE = __doc__


def keys_main(argv: list[str] | None = None, prog: str = "shapa env keys") -> int:
    parser = argparse.ArgumentParser(prog=prog, description=(
        "Print the variable NAMES defined in the repo's secret files, never values or comments."))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dir", help="Directory to scan (default: the repo root, or the main checkout "
                                     "for a linked worktree with no secret files of its own)")
    group.add_argument("--env-file", help="Read this one file")
    args = parser.parse_args(argv)
    if args.env_file:
        path = Path(args.env_file).expanduser()
        if not path.is_file():
            print(f"{prog}: --env-file is not a file: {path}", file=sys.stderr)
            return 2
        if not envsecrets.in_repo(path, Path.cwd()):
            print(f"{prog}: --env-file {path} is outside the repository.", file=sys.stderr)
            return 2
        files = [path]
    else:
        directory = Path(args.dir).expanduser().resolve() if args.dir else envsecrets.secret_dir(Path.cwd())
        if args.dir and not envsecrets.in_repo(directory, Path.cwd()):
            print(f"{prog}: --dir {directory} is outside the repository.", file=sys.stderr)
            return 2
        files = envsecrets.secret_files_in(directory)
    seen: set[str] = set()
    for path in files:
        for name in envsecrets.names_in(path):
            if name not in seen:
                seen.add(name)
                print(name)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 2
    sub, rest = argv[0], argv[1:]
    if sub == "run":
        from shapa import envrun

        return envrun.main(rest)
    if sub == "keys":
        return keys_main(rest)
    if sub == "ignore":
        from shapa import envignore

        return envignore.main(rest)
    if sub == "scrub":
        from shapa import envscrub

        return envscrub.main(rest)
    print(f"shapa env: unknown subcommand '{sub}'\n\n{USAGE}", file=sys.stderr)
    return 2


def envrun_alias() -> None:
    """Console script ``envrun``: the old command line, same code as ``shapa env run``."""
    from shapa import envrun

    sys.exit(envrun.main(sys.argv[1:]))


def envkeys_alias() -> None:
    """Console script ``envkeys``."""
    sys.exit(keys_main(sys.argv[1:], prog="envkeys"))
