"""What the analyzers hand to the rules: facts, the time budget, and path helpers.

An analyzer reads an :class:`~shapa.guard.event.Event` and returns :class:`Fact` objects; a pack rule
names a fact by kind and may test its attributes. ``KNOWN`` is the closed list of fact kinds with the
attributes each carries, so a pack that names a fact or an attribute nobody emits is refused at load time
instead of silently never matching.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

#: fact kind -> its attributes. Paths are resolved (symlinks followed, ``..`` folded) before they get here.
KNOWN: dict[str, tuple[str, ...]] = {
    "file.write": ("path", "raw", "via", "protected"),
    "file.patch_unreadable": ("detail",),
    "file.content": ("path", "why"),
    "secret.access": ("via", "arg", "why"),
    "secret.dynamic": ("via", "arg"),
    "secret.walk": ("via", "path", "why"),
    "secret.names_unknown": ("via", "why"),
    "cli.refused": ("cli", "why"),
    "web.refused": ("tool", "why"),
    "git.op": ("verb", "kind", "detail"),
    "shell.write": ("path", "raw", "via", "create", "recursive", "root_delete", "protected"),
    "file.sensitive": ("path", "class", "via", "raw"),
    "delete.target": ("path", "whole", "via"),
    "delete.mass": ("count", "limit", "path", "via"),
    "shell.dynamic_write": ("raw", "via", "why"),
    "shell.dynamic_command": ("raw",),
    "shell.inline_code": ("interpreter", "flag"),
    "shell.heredoc_interpreter": ("interpreter",),
    "shell.piped_script": ("interpreter",),
    "shell.interactive": ("interpreter",),
    "shell.writer_program": ("tool", "detail"),
    "shell.parse_error": ("detail",),
    "shell.too_deep": ("detail",),
    "shell.repo_write": ("tool", "detail"),
    "agent.main_edit": ("path", "agents"),
}


class DeadlineExceeded(BaseException):
    """The check ran past its deadline. A BaseException so that no ``except Exception`` in an analyzer can
    swallow it and carry on towards an allow."""


class Budget:
    """A monotonic deadline that analyzers poll with :meth:`check`, and the data tables they read; the hook's
    alarm is the backstop for code that never polls (a single slow regular expression)."""

    def __init__(self, seconds: float, tables: dict | None = None):
        self.end = time.monotonic() + seconds
        self.tables = tables or {}  # the data tables of the loaded packs, for the analyzers
        self.cache: dict = {}       # what one analyzer works out once for the rest of this call

    def check(self) -> None:
        if time.monotonic() > self.end:
            raise DeadlineExceeded()


@dataclass(frozen=True)
class Fact:
    kind: str
    attrs: dict = field(default_factory=dict)


def resolve(value: str, cwd: str) -> str:
    """An absolute, symlink-free spelling of ``value`` as the tool would reach it from ``cwd``."""
    path = Path(os.path.expanduser(value))
    return str((path if path.is_absolute() else Path(cwd) / path).resolve())


def inside(path: str, roots) -> bool:
    return any(path == root or path.startswith(root.rstrip(os.sep) + os.sep) for root in roots)
