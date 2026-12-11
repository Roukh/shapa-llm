"""Where a repo keeps its secret files, what counts as one, and how to read them.

Shared by ``shapa env run``, ``keys``, ``ignore`` and ``scrub``. A secret file is
``.env``, ``.env.*`` (except the ``.example``/``.sample``/``.template``/``.dist``
templates), ``.envrc`` or ``.dev.vars``; the match is case-insensitive because a
case-insensitive filesystem treats ``.ENV`` and ``.env`` as one path.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import re
import subprocess
from pathlib import Path

TEMPLATES = {".env.example", ".env.sample", ".env.template", ".env.dist"}
# Names a glob such as ``.e*`` or ``*env`` would have to match to be aiming at a secret.
_SECRET_SAMPLES = (".env", ".env.local", ".env.production", ".envrc", ".dev.vars", "remote.token")
# A glob that also matches these is indiscriminate (``*``, ``*.*``), not aimed at secrets.
_PLAIN_SAMPLES = ("readme.md", "index.ts", "package.json")
_TOKEN_RE = re.compile(r"(?<![\w.-])(\.env(?:\.[\w.-]+)?|\.envrc|\.dev\.vars)(?![\w.-])")
_DEVICE_TOKEN_RE = re.compile(r"(?<![\w.-])remote\.token(?:\.[\w.-]*)?(?![\w.-])")
_BRACE_RE = re.compile(r"\{([^{}]*,[^{}]*)\}")

#: A secret file larger than this is not parsed: no real one is, and it bounds the work.
MAX_ENV_FILE_BYTES = 1_000_000
GIT_TIMEOUT = 2


def is_secret_name(name: str) -> bool:
    lowered = name.lower()
    if lowered in TEMPLATES:
        return False
    if lowered in {".env", ".envrc", ".dev.vars"}:
        return True
    return lowered.startswith(".env.")


def _expand_braces(text: str, limit: int = 64) -> list[str]:
    """``{a,b}`` expansion, enough to see through ``.{e,b}nv``; bounded against blowup."""
    match = _BRACE_RE.search(text)
    if not match:
        return [text]
    results: list[str] = []
    for option in match.group(1).split(","):
        results.extend(_expand_braces(text[:match.start()] + option + text[match.end():], limit))
        if len(results) >= limit:
            break
    return results[:limit]


def looks_like_secret(value: str) -> bool:
    """True when the text names, or as a glob could match, a secret file or shapa's device token."""
    if not value:
        return False
    text = str(value)
    candidates = {text}
    if "{" in text and "}" in text:
        candidates.update(_expand_braces(text))
    for candidate in candidates:
        probe = candidate.lower()
        match = _TOKEN_RE.search(probe)
        if match and match.group(1) not in TEMPLATES:
            return True
        if _DEVICE_TOKEN_RE.search(probe):
            return True
        name = Path(os.path.expanduser(probe.strip("'\""))).name
        if name and glob.has_magic(name):
            hits_secret = any(fnmatch.fnmatchcase(s, name) for s in _SECRET_SAMPLES)
            hits_plain = any(fnmatch.fnmatchcase(p, name) for p in _PLAIN_SAMPLES)
            if hits_secret and not hits_plain:
                return True
    return False


def resolves_to_secret(value: str, cwd: Path) -> bool:
    """A path whose real target is a secret file even though its own name is innocent."""
    if not value:
        return False
    text = str(value).strip("'\"")
    if "$" in text or "`" in text:
        return False  # a shell expansion cannot be resolved here
    expanded = os.path.expanduser(text)
    path = Path(expanded) if os.path.isabs(expanded) else Path(cwd) / expanded
    try:
        targets = [Path(p) for p in glob.glob(str(path))] if glob.has_magic(str(path)) else [path]
        for target in targets:
            real = target.resolve(strict=False)
            if is_secret_name(real.name) or _DEVICE_TOKEN_RE.fullmatch(real.name.lower()):
                return True
    except (OSError, ValueError, RuntimeError):
        return False
    return False


def _git_env() -> dict[str, str]:
    # A calling git hook's GIT_DIR or GIT_INDEX_FILE would answer for another repo.
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def repo_root(start: Path) -> Path:
    try:
        result = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"],
                                capture_output=True, text=True, timeout=GIT_TIMEOUT, check=False,
                                env=_git_env())
        if result.returncode == 0 and result.stdout.strip():
            return Path(result.stdout.strip()).resolve()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return Path(start).resolve()


def main_checkout(root: Path) -> Path | None:
    """The main working tree when ``root`` is a linked worktree, else None."""
    try:
        result = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute",
                                 "--git-common-dir"],
                                capture_output=True, text=True, timeout=GIT_TIMEOUT, check=False,
                                env=_git_env())
    except (OSError, subprocess.TimeoutExpired):
        return None
    common = Path(result.stdout.strip()) if result.returncode == 0 and result.stdout.strip() else None
    if common is None or common.name != ".git":
        return None
    main = common.parent.resolve()
    return None if main == Path(root).resolve() else main


def in_repo(path: Path, start: Path) -> bool:
    """Whether the real location of ``path`` (symlinks followed) lies inside the repo that holds ``start``,
    or inside the main checkout when that is a linked worktree. An env file is read for its KEY=VALUE lines
    and any file with an equals sign in it has them, so a file outside the repo is not one to load."""
    root = repo_root(start)
    roots = [root.resolve()]
    main = main_checkout(root)
    if main is not None:
        roots.append(main.resolve())
    try:
        real = Path(os.path.realpath(path))
    except (OSError, ValueError):
        return False
    return any(real == r or r in real.parents for r in roots)


def secret_files_in(directory: Path) -> list[Path]:
    """The directory's own secret files (no recursion)."""
    if not directory.is_dir():
        return []
    return sorted(entry for entry in directory.iterdir()
                  if entry.is_file() and is_secret_name(entry.name))


def secret_dir(start: Path) -> Path:
    """Where the secret files for ``start`` live: its repo root or, for a linked worktree
    with none of its own (gitignored files are never checked out into one), the main checkout."""
    root = repo_root(start)
    if not secret_files_in(root):
        main = main_checkout(root)
        if main is not None:
            return main
    return root


_ASSIGNMENT_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_ENV_FILE_BYTES:
            return None
        return path.read_text(errors="replace")
    except OSError:
        return None


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    text = _read_text(path)
    if text is None:
        return values
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if "=" not in stripped:
            continue
        key, _, raw = stripped.partition("=")
        key = key.strip()
        if not key or (not key[0].isalpha() and key[0] != "_") or "\0" in key:
            continue
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            inner = value[1:-1]
            if value[0] == '"':
                inner = (inner.replace("\\n", "\n").replace("\\t", "\t")
                         .replace('\\"', '"').replace("\\\\", "\\"))
            value = inner
        else:
            value = value.split(" #", 1)[0].rstrip()
        if "\0" in value:
            continue  # an environment value cannot hold a NUL
        values[key] = value
    return values


def names_in(path: Path) -> list[str]:
    text = _read_text(path)
    if text is None:
        return []
    return [m.group(1) for m in map(_ASSIGNMENT_RE.match, text.splitlines()) if m]


def load_secrets(files: list[Path]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for path in files:
        merged.update(parse_env_file(path))
    return merged
