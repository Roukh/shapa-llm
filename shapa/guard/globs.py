"""Glob expansion that cannot be made slow. ``glob.glob`` walks every directory a pattern such as ``/*/*/*/*/x`` can
reach and answers only when it is done (the standard library offers no way to stop it), so a command could hold the
guard far past its deadline. This walks the same way, counts the entries it looks at and the time it takes, and
gives up with a refusal when either passes a limit: a glob that broad cannot be checked, so the call is not allowed.

``*`` does not cross a slash and ``**`` reads as ``*`` (as ``glob.glob`` without ``recursive``). A name starting with
a dot is matched only by a component that starts with a dot, unless ``hidden``.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import time

from shapa.guard.facts import DeadlineExceeded

MAX_SCANNED = 200_000   # directory entries one expansion may look at
MAX_SECONDS = 0.8


class TooBroad(DeadlineExceeded):
    """The pattern walks more of the disk than a check can afford."""

    def __init__(self, pattern: str):
        super().__init__(f"A glob in the command walks too much of the disk to check ({pattern[:60]}), so the call is "
                         "refused; name the files instead.")


def expand(pattern, *, hidden: bool = False, limit: int = 5000) -> list[str]:
    pattern = str(pattern)
    parts = [part for part in pattern.split("/") if part != ""]
    start = "/" if pattern.startswith("/") else ""
    results: list[str] = []
    scanned = 0
    end = time.monotonic() + MAX_SECONDS

    def walk(base: str, rest: list[str]) -> None:
        nonlocal scanned
        if len(results) >= limit:
            return
        if not rest:
            if os.path.lexists(base or "."):
                results.append(base)
            return
        head, tail = rest[0], rest[1:]
        if not glob.has_magic(head):
            walk(os.path.join(base, head) if base else head, tail)
            return
        try:
            entries = os.scandir(base or ".")
        except OSError:
            return
        with entries:
            for entry in entries:
                scanned += 1
                if scanned > MAX_SCANNED or (scanned % 256 == 0 and time.monotonic() > end):
                    raise TooBroad(pattern)
                name = entry.name
                if name.startswith(".") and not head.startswith(".") and not hidden:
                    continue
                if not fnmatch.fnmatchcase(name, head):
                    continue
                if tail:
                    try:
                        if not entry.is_dir():
                            continue
                    except OSError:
                        continue
                walk(os.path.join(base, name) if base else name, tail)
                if len(results) >= limit:
                    return

    walk(start, parts)
    return results
