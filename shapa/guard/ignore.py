"""Whether git would ignore a file, read from the ignore files and never by running git (a checkout's own
configuration can name programs git runs).

This is deliberately less inclusive than git: it answers True only for the plain cases (a name or glob pattern in a
``.gitignore`` between the file and the top of the checkout, or in ``.git/info/exclude``), and False for anything it
cannot be sure of (a negation anywhere, ``**``, an unreadable file). A caller that lets an ignored file through
therefore never lets through one git would not ignore.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

MAX_FILE = 256 * 1024
MAX_LINES = 5000


def _regex(pattern: str) -> re.Pattern | None:
    """The pattern as git reads it (``*`` and ``?`` stop at a slash), or None when it is not a plain one."""
    if "**" in pattern or "\\" in pattern:
        return None
    out, index = [], 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = pattern.find("]", index + 2)
            if end == -1:
                return None
            body = pattern[index + 1:end]
            out.append("[" + ("^" if body.startswith("!") else "") + re.escape(body.lstrip("!")).replace("\\-", "-") + "]")
            index = end
        else:
            out.append(re.escape(char))
        index += 1
    return re.compile("".join(out))


def _rules(path: Path):
    """``(plain rules, sure)`` of one ignore file: ``(regex, anchored, dir_only)`` each; ``sure`` is False when the file
    holds a negation, a pattern this reader cannot place, or is unreadable."""
    try:
        if path.stat().st_size > MAX_FILE:
            return [], False
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:MAX_LINES]
    except FileNotFoundError:
        return [], True
    except OSError:
        return [], False
    rules, sure = [], True
    for raw in lines:
        line = raw.rstrip("\r")
        if not line.strip() or line.startswith("#"):
            continue
        line = line.rstrip(" ") if not line.endswith("\\ ") else line
        if line.startswith("!"):
            return rules, False
        dir_only = line.endswith("/")
        body = line.rstrip("/")
        anchored = "/" in body
        compiled = _regex(body.lstrip("/"))
        if compiled is None:
            sure = False
            continue
        rules.append((compiled, anchored, dir_only))
    return rules, sure


def _top(start: Path) -> tuple[Path | None, Path | None]:
    """The checkout's top directory and its ``.git`` directory, found by walking up (a ``.git`` file of a worktree is
    followed to its git directory)."""
    for directory in (start, *start.parents):
        marker = directory / ".git"
        if marker.is_dir():
            return directory, marker
        if marker.is_file():
            try:
                text = marker.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return directory, None
            if text.startswith("gitdir:"):
                git = Path(text[7:].strip())
                git = git if git.is_absolute() else directory / git
                common = git.parent.parent if git.parent.name == "worktrees" else git
                return directory, common
            return directory, None
    return None, None


def is_ignored(path) -> bool:
    """True when ``path`` (a file) is surely ignored by git; False when it is not, or when that is not certain."""
    target = Path(os.path.abspath(path))
    top, git = _top(target.parent)
    if top is None:
        return False
    files = [(top / ".gitignore", top)]
    for directory in target.parents:
        if directory == top or top not in directory.parents:
            continue
        files.append((directory / ".gitignore", directory))
    if git is not None:
        files.append((git / "info" / "exclude", top))
    ignored = False
    for file, base in files:
        rules, sure = _rules(file)
        if not sure:
            return False
        relative = target.relative_to(base).parts
        for regex, anchored, dir_only in rules:
            # a file matches by its own name; any directory above it matches too (everything inside is ignored)
            for depth in range(1, len(relative) + 1):
                is_file_part = depth == len(relative)
                if dir_only and is_file_part:
                    continue
                candidate = "/".join(relative[:depth]) if anchored else relative[depth - 1]
                if regex.fullmatch(candidate):
                    ignored = True
    return ignored
