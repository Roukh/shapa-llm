"""File-tool analysis: the paths a write names, from its fields or from an apply_patch envelope."""

from __future__ import annotations

import re
from types import SimpleNamespace

from shapa.policypacks import PackError

from shapa.guard.event import Event
from shapa.guard.facts import Budget, Fact, resolve
from shapa.guard.scope import is_protected
from shapa.guard.secrets import Secrets, target_fact
from shapa.guard.walkers import Walkers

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


def analyze_reads(event: Event, budget: Budget) -> list[Fact]:
    """A read, search or list call: every path and glob it names is checked as a secret."""
    secrets = Secrets(budget.tables)
    names_only = event.tool.lower() in secrets.listing_tools  # a listing shows names, a read or a search opens files
    facts = []
    patterns = event.search[1] if event.search else ()
    for raw in event.paths:
        budget.check()
        if raw in patterns:
            # a search tool's glob narrows the directory it walks, so what it matches on disk is the walk's to
            # say below; only a pattern that names a secret outright is refused here
            if secrets.looks_like_secret(raw):
                facts.append(Fact("secret.access", {"via": event.tool, "arg": raw[:120], "why": "by name"}))
            continue
        found = target_fact(secrets, raw, event.cwd, event.tool, directories=not names_only)
        if found:
            facts.append(found)
    if event.search is not None:
        directory, patterns = event.search
        Walkers(SimpleNamespace(sec=secrets, budget=budget, facts=facts)).search_tool(
            event.tool, directory, patterns, contents=not names_only)
    return facts


def content_facts(event: Event, budget: Budget) -> list[Fact]:
    """The text a write puts in a file (or a patch carries) against the ``content_deny`` patterns of the packs: code that
    would undo a protection the guard keeps (for example redirect shapa's memory directory)."""
    table = budget.tables.get("content_deny")
    if table is None:
        raise PackError("the content_deny table is missing from the policy packs")
    if "patterns" not in budget.cache:
        compiled = []
        for entry in table.get("patterns", []):
            if not isinstance(entry, dict) or set(entry) != {"regex", "why"}:
                raise PackError("content_deny: patterns holds {regex, why} tables")
            try:
                compiled.append((re.compile(entry["regex"]), str(entry["why"])))
            except re.error as error:
                raise PackError(f"content_deny: {entry['regex']!r} does not compile ({error})") from None
        budget.cache["patterns"] = compiled
    found, path = [], (event.paths[0] if event.paths else "")
    for text in (*event.texts, *([event.patch] if event.patch else [])):
        budget.check()
        for pattern, why in budget.cache["patterns"]:
            if pattern.search(text):
                found.append(Fact("file.content", {"path": path, "why": why}))
    return found


def analyze(event: Event, budget: Budget) -> list[Fact]:
    secrets = Secrets(budget.tables)
    facts = content_facts(event, budget)
    for raw in event.paths:
        budget.check()
        facts.append(_write(event, raw))
        found = target_fact(secrets, raw, event.cwd, event.tool)
        if found:
            facts.append(found)
    if event.patch is not None:
        paths, bad = patch_paths(event.patch)
        if bad is not None:
            facts.append(Fact("file.patch_unreadable", {"detail": f"line {bad!r} is not a header this check can read"}))
        elif not paths:
            facts.append(Fact("file.patch_unreadable", {"detail": "the patch names no file"}))
        for raw in paths:
            budget.check()
            facts.append(_write(event, raw))
            found = target_fact(secrets, raw, event.cwd, event.tool)
            if found:
                facts.append(found)
    return facts


DIFF_NAME_RE = re.compile(r"^(?:\+\+\+|---)[ \t]+([^\t\n]+)|^diff --git a/(\S+) b/(\S+)|^(?:rename|copy) to (\S+)", re.M)
MAX_DIFF_NAMES = 2000


def diff_paths(text: str, strip: int = 1) -> list[str]:
    """The files a unified diff (or a git diff) writes, with ``strip`` leading components taken off as ``patch -pN``
    does, and also with none, since the strip count is not always known (the check reads both: a name with fewer
    components stripped only matches more of the protected classes)."""
    names: list[str] = []
    for match in DIFF_NAME_RE.finditer(text):
        for raw in match.groups():
            if not raw:
                continue
            raw = raw.strip().strip('"').split("\t")[0]
            if raw == "/dev/null":
                continue
            parts = [p for p in raw.split("/") if p]
            for count in sorted({0, strip}):
                name = "/".join(parts[count:]) if count < len(parts) else ""
                if name and name not in names:
                    names.append(name)
            if len(names) > MAX_DIFF_NAMES:
                return names
    return names


def archive_names(path: str, limit: int = 20000) -> list[str] | None:
    """The member names of a tar or zip archive this check can read (stdlib readers, headers only), or None when it
    cannot be read, is too large or too long a list: the caller then does not know what the extraction writes."""
    import os
    import tarfile
    import zipfile
    try:
        if os.path.getsize(path) > 256 * 1024 * 1024:
            return None
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
        elif tarfile.is_tarfile(path):
            with tarfile.open(path, "r:*") as archive:
                names = []
                for member in archive:
                    names.append(member.name)
                    if len(names) > limit:
                        return None
        else:
            return None
    except (OSError, tarfile.TarError, zipfile.BadZipFile, EOFError, ValueError):
        return None
    return names if len(names) <= limit else None
