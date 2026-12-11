"""File-tool analysis: the paths a write names, from its fields or from an apply_patch envelope."""

from __future__ import annotations

import re

from shapa.guard.event import Event
from shapa.guard.facts import Budget, Fact, resolve
from shapa.guard.scope import is_protected

PATCH_HEADER_RE = re.compile(r"\*\*\* (?:Add File|Update File|Delete File|Move to):(.*)")
PATCH_MARKERS = ("*** Begin Patch", "*** End Patch", "*** End of File", "*** Environment ID:")


def js_trim(text: str) -> str:
    """JavaScript's ``String.trim()``, which OpenCode's patch parser applies: Python's whitespace plus the BOM."""
    previous = None
    while previous != text:
        previous, text = text, text.strip().strip("﻿")
    return text


def patch_paths(patch: str) -> tuple[list[str], str | None]:
    """The paths a patch's headers name, read the way the appliers read them (lines split on a newline, each
    trimmed, a trailing CR included). Any other trimmed line that starts with ``*** `` is not skipped: the
    applier may read it as a header this check does not know, so it is returned as the unreadable one."""
    paths = []
    for raw in patch.split("\n"):
        line = js_trim(raw)
        if not line.startswith("*** ") or line.startswith(PATCH_MARKERS):
            continue
        match = PATCH_HEADER_RE.fullmatch(line)
        path = js_trim(match.group(1)) if match else ""
        if not path:
            return paths, line[:80]
        paths.append(path)
    return paths, None


def _write(event: Event, raw: str) -> Fact:
    path = resolve(raw, event.cwd)
    return Fact("file.write", {"path": path, "raw": raw, "via": event.tool,
                               "protected": is_protected(path, event.protected)})


def analyze(event: Event, budget: Budget) -> list[Fact]:
    facts = []
    for raw in event.paths:
        budget.check()
        facts.append(_write(event, raw))
    if event.patch is not None:
        paths, bad = patch_paths(event.patch)
        if bad is not None:
            facts.append(Fact("file.patch_unreadable", {"detail": f"line {bad!r} is not a header this check can read"}))
        elif not paths:
            facts.append(Fact("file.patch_unreadable", {"detail": "the patch names no file"}))
        for raw in paths:
            budget.check()
            facts.append(_write(event, raw))
    return facts
