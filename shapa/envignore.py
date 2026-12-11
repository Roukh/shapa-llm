"""``shapa env ignore [--dir PATH] [--check]``: keep secret files out of git.

Writes one managed block into the repo's ``.gitignore`` (between the BEGIN and END marker lines)
and nothing else; the rest of the file is left as it is. Running it again changes nothing, and a
stale block is rewritten in place. ``--check`` writes nothing and exits 1 when the block is missing
or stale. A block that is damaged (a marker without its partner, a second block) is an error: it
is never guessed at, because rewriting around it could swallow the operator's own lines.

``--session-start`` reads a SessionStart hook payload (JSON) from stdin instead and, when the
session's repo holds a secret file that git does not ignore, prints one line of hook JSON
telling the agent to run this command. It never fails the hook.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from shapa import envsecrets

MARKER_START = "# BEGIN shapa-secrets (managed by `shapa env ignore`; do not edit by hand)"
MARKER_END = "# END shapa-secrets"
_MARKER_START_PREFIX = "# BEGIN shapa-secrets"

BLOCK = (
    ".env",
    ".env.*",
    "!.env.example",
    "!.env.sample",
    "!.env.template",
    "!.env.dist",
    ".envrc",
    ".dev.vars",
    "remote.token*",
    "*.pem",
    "*.key",
)
SKIP_DIRS = {".git", "node_modules", ".worktrees"}
MAX_WALK = 20000


class BlockError(ValueError):
    """The managed block in an existing .gitignore is damaged."""


def _eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def desired_lines() -> list[str]:
    return [MARKER_START, *BLOCK, MARKER_END]


def _locate(lines: list[str]) -> tuple[int, int] | None:
    starts = [i for i, line in enumerate(lines) if line.startswith(_MARKER_START_PREFIX)]
    ends = [i for i, line in enumerate(lines) if line.strip() == MARKER_END]
    if not starts and not ends:
        return None
    if len(starts) != 1 or len(ends) != 1:
        raise BlockError(f"expected one managed block, found {len(starts)} BEGIN and {len(ends)} END marker lines")
    if ends[0] < starts[0]:
        raise BlockError("the END marker comes before the BEGIN marker")
    return starts[0], ends[0]


def apply(text: str) -> tuple[str, bool]:
    """The text with the managed block present and current, and whether that changed anything."""
    eol = _eol(text)
    lines = text.splitlines()
    wanted = desired_lines()
    found = _locate(lines)
    if found is not None:
        start, end = found
        if [line.rstrip("\r") for line in lines[start:end + 1]] == wanted:
            return text, False
        lines[start:end + 1] = wanted
        return eol.join(lines) + eol, True
    if lines and lines[-1].strip():
        lines.append("")
    return eol.join([*lines, *wanted]) + eol, True


def _write_atomic(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o7777 if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".gitignore.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run(root: Path, check: bool = False, out=None, err=None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    path = root / ".gitignore"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        print(f"shapa env ignore: {path} is a symlink or not a regular file; not touching it.", file=err)
        return 2
    try:
        text = path.read_bytes().decode("utf-8") if path.exists() else ""  # no newline translation
    except (OSError, UnicodeDecodeError) as error:
        print(f"shapa env ignore: cannot read {path}: {error}", file=err)
        return 2
    try:
        new_text, changed = apply(text)
    except BlockError as error:
        print(f"shapa env ignore: the managed block in {path} is damaged ({error}); fix or remove the "
              f"lines from '{_MARKER_START_PREFIX}' to '{MARKER_END}' by hand, then run it again.", file=err)
        return 2
    if check:
        if changed:
            print(f"shapa env ignore: {path} is missing the managed block or it is stale; "
                  "run `shapa env ignore`.", file=err)
            return 1
        print(f"{path} is up to date.", file=out)
        return 0
    if not changed:
        print(f"{path} already up to date.", file=out)
        return 0
    try:
        _write_atomic(path, new_text)
    except OSError as error:
        print(f"shapa env ignore: cannot write {path}: {error}", file=err)
        return 2
    print(f"Updated {path}.", file=out)
    return 0


def secret_files_under(root: Path, max_entries: int = MAX_WALK) -> list[Path]:
    found: list[Path] = []
    seen = 0
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            seen += 1
            if seen > max_entries:
                return found
            if envsecrets.is_secret_name(name):
                found.append(Path(current) / name)
    return found


def uncovered_secret_files(root: Path) -> list[Path]:
    """Secret files under ``root`` that git does not ignore. Empty when git cannot answer."""
    candidates = secret_files_under(root)
    if not candidates:
        return []
    names = [str(p.relative_to(root)) for p in candidates]
    try:
        result = subprocess.run(["git", "-C", str(root), "check-ignore", "-z", "--stdin"],
                                input="\0".join(names) + "\0", capture_output=True, text=True, timeout=5,
                                check=False, env=envsecrets._git_env())
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode not in (0, 1):  # 128: not a repository
        return []
    ignored = set(result.stdout.split("\0"))
    return [p for p, name in zip(candidates, names) if name not in ignored]


def session_start(payload: dict) -> dict:
    cwd = Path(payload.get("cwd") or Path.cwd())
    root = envsecrets.repo_root(cwd)
    uncovered = uncovered_secret_files(root)
    if not uncovered:
        return {}
    names = ", ".join(sorted({p.name for p in uncovered})[:5])
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": (
        f"This repo has secret file(s) that .gitignore does not cover ({names}); run `shapa env ignore` "
        "before committing or sharing anything from it.")}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shapa env ignore", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", help="Repo root to target (default: the git top level)")
    parser.add_argument("--check", action="store_true", help="Write nothing; exit 1 if the block is missing or stale")
    parser.add_argument("--session-start", action="store_true",
                        help="Read a SessionStart JSON payload on stdin and print a hint if a secret file is uncovered")
    args = parser.parse_args(argv)
    if args.session_start:
        try:
            output = session_start(json.load(sys.stdin))
            if output:
                print(json.dumps(output))
        except (ValueError, TypeError, OSError, AttributeError):
            pass
        return 0
    root = Path(args.dir).expanduser().resolve() if args.dir else envsecrets.repo_root(Path.cwd())
    return run(root, check=args.check)
