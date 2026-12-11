"""``shapa tool``: pinned third-party tools an agent runs through shapa alone.

  shapa tool install NAME [--check]   install the pinned package of NAME (rea or browser) from the tool pack
  shapa tool status                   the pack, each tool, its pin and whether it is installed
  shapa tool rea                      the binary-analysis MCP server in a bubblewrap sandbox (stdio)
  shapa tool browser -- ARGS...       the browser behind the launcher (policy, pinned config, safe environment)
  shapa tool browser-check -- ARGS... would the launcher accept this command line? (exit 1 and the reason if not)

The engine carries no pin: ``$SHAPA_TOOL_PACK`` (default ``~/.shapa/tool-pack``) holds them; see ``toolpack``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from shapa import toolpack

USAGE = __doc__


def _status() -> int:
    try:
        tools = toolpack.load()
    except toolpack.PackError as error:
        print(f"shapa tool: {error}", file=sys.stderr)
        return 1
    print(f"tool pack: {toolpack.pack_dir()}")
    for name, spec in sorted(tools.items()):
        have = toolpack.installed_version(toolpack.prefix(name), spec["package"])
        state = "installed" if have == spec["version"] else f"not installed (found {have})" if have else "not installed"
        print(f"  {name}: {spec['package']} {spec['version']}: {state}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 2
    sub, rest = argv[0], argv[1:]
    if sub == "install":
        names = [a for a in rest if not a.startswith("-")]
        if len(names) != 1 or names[0] not in toolpack.KNOWN_TOOLS or set(rest) - {names[0], "--check"}:
            print(f"usage: shapa tool install ({'|'.join(toolpack.KNOWN_TOOLS)}) [--check]", file=sys.stderr)
            return 2
        problems = toolpack.install(names[0], os.environ, check="--check" in rest)
        for problem in problems:
            print(f"shapa tool install: {problem}", file=sys.stderr)
        if not problems:
            print(f"{names[0]} is installed in {toolpack.prefix(names[0])}")
        return 1 if problems else 0
    if sub == "status":
        return _status()
    if sub == "rea":
        from shapa import toolrea

        return toolrea.main(rest)
    if sub == "browser":
        from shapa import toolbrowser

        return toolbrowser.main(rest)
    if sub == "browser-check":
        from shapa import envsecrets, toolbrowser

        args = rest[1:] if rest[:1] == ["--"] else rest
        cwd = Path.cwd()
        reason = toolbrowser.check(args, path_problem=toolbrowser.path_policy(
            [envsecrets.repo_root(cwd), toolpack.prefix("browser") / "downloads"], cwd))
        if reason:
            print(reason, file=sys.stderr)
            return 1
        return 0
    print(f"shapa tool: unknown subcommand '{sub}'\n\n{USAGE}", file=sys.stderr)
    return 2
