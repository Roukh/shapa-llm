"""What a single call destroys or plants: mass deletion, files that make a harness or git run code, and the sources
of the hooks that guard.

Three checks, all read from the ``protect`` table of the policy packs (``shapa/assets/policy/protect.toml``):

* **mass deletion** - ``rm``, ``git rm`` and an unfiltered ``find -delete`` that together remove more than
  ``max_delete_files`` files in one command are refused (``delete.mass``). Directories that are rebuilt on demand
  (``node_modules``, ``dist``, caches) do not count. A bulk removal is the operator's, or goes in smaller named
  steps that each show up in the review.
* **harness project config and git execution files** - a write, move or delete of a file that makes a harness or
  git run a program outside the sandbox (``.mcp.json``, ``.claude/settings.json``, ``.codex/config.toml``,
  ``.codex/hooks.json``, ``.gemini/settings.json``, ``opencode.json``, ``.git/hooks/*``, ``.git/config`` ...) is
  refused (``file.sensitive``). A directory that holds one counts too (``rm -rf .claude``, ``mv .git x``).
* **hook sources** - the same for the files the configured hooks run: every file a hook command in a harness
  configuration names, and, when one of those commands runs shapa, the guard's own code and policy
  (``shapa/guard``, ``shapa/assets/policy``) of the package that is running.

The analyzers here wrap the shell and file analyzers and add facts; the packs hold the rules.
"""

from __future__ import annotations

import fnmatch
import json
import os
import shlex
import shutil
import tomllib
from pathlib import Path

from shapa.guard import files, shell, web
from shapa.guard.event import Event
from shapa.guard.facts import Budget, Fact
from shapa.guard.packs import PackError

KEYS = {"max_delete_files", "exempt_dirs", "walk_limit", "hook_config_files", "hook_guard_dirs", "classes"}
MAX_CONFIG = 1024 * 1024
MAX_TOKENS = 400
SCRIPT_SUFFIXES = (".py", ".sh", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".bash", ".zsh")
#: The verbs whose analyzer reports the checkout itself as a "write": git's own work, not an operand.
CHECKOUT_VIA = "(the checkout)"


class Rules:
    def __init__(self, tables: dict):
        table = tables.get("protect")
        if not isinstance(table, dict):
            raise PackError("the protect table is missing from the policy packs")
        unknown = set(table) - KEYS
        if unknown:
            raise PackError(f"table protect: unknown key {sorted(unknown)[0]!r}")
        self.limit = self._int(table, "max_delete_files")
        self.walk_limit = self._int(table, "walk_limit")
        self.exempt = set(self._strings(table, "exempt_dirs"))
        self.config_files = self._strings(table, "hook_config_files")
        self.guard_dirs = self._strings(table, "hook_guard_dirs")
        classes = table.get("classes")
        if not isinstance(classes, dict) or not classes:
            raise PackError("table protect: classes must name at least one class")
        self.classes = {name: tuple(p.casefold() for p in self._strings(classes, name)) for name in classes}
        # a private pack adds classes of its own in a `protect_NAME` table (checked after these, first match wins)
        for key, extra in sorted(tables.items()):
            if not key.startswith("protect_"):
                continue
            if not isinstance(extra, dict) or set(extra) - {"classes"} or not isinstance(extra.get("classes"), dict):
                raise PackError(f"table {key}: holds only classes")
            for name in extra["classes"]:
                if name in self.classes:
                    raise PackError(f"table {key}: the class {name!r} already exists")
                self.classes[name] = tuple(p.casefold() for p in self._strings(extra["classes"], name))

    @staticmethod
    def _int(table: dict, key: str) -> int:
        value = table.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise PackError(f"table protect: {key} must be a positive whole number")
        return value

    @staticmethod
    def _strings(table: dict, key: str) -> list:
        value = table.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise PackError(f"table protect: {key} must be a list of text")
        return value


# -- walking a directory, once ---------------------------------------------------------------------------------------


def tree(path: str, rules: Rules, budget: Budget, *, skip_exempt: bool) -> tuple[list, bool]:
    """The files below ``path`` (a symlink counts as one file and is never followed), and whether the walk stopped at
    the entry limit. Cached for the rest of this call."""
    key = ("tree", path, skip_exempt)
    if key not in budget.cache:
        found, entries, cut = [], 0, False
        for current, dirs, names in os.walk(path, followlinks=False):
            budget.check()
            if skip_exempt:
                dirs[:] = [d for d in dirs if d not in rules.exempt]
            entries += len(dirs) + len(names)
            for name in names:
                found.append(os.path.join(current, name))
            if entries > rules.walk_limit:
                cut = True
                break
            for name in list(dirs):
                if os.path.islink(os.path.join(current, name)):
                    found.append(os.path.join(current, name))
                    dirs.remove(name)
        budget.cache[key] = (found, cut)
    return budget.cache[key]


# -- hook sources ------------------------------------------------------------------------------------------------------


def _strings_of(node, key: str = ""):
    """Every command-like string of a harness configuration: values under a ``command``, ``args``, ``plugin`` or
    ``script`` key, whatever the nesting."""
    if isinstance(node, dict):
        for child_key, value in node.items():
            yield from _strings_of(value, str(child_key).lower())
    elif isinstance(node, list):
        for item in node:
            yield from _strings_of(item, key)
    elif isinstance(node, str) and key in ("command", "args", "plugin", "plugins", "script", "path", "file", "run"):
        yield node


def _load(path: Path):
    try:
        if not path.is_file() or path.stat().st_size > MAX_CONFIG:
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
        return tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return None


def _config_paths(event: Event, rules: Rules) -> list:
    bases = {*event.roots, event.cwd}
    for parent in Path(event.cwd).parents:
        if any(str(parent) == root or str(parent).startswith(root.rstrip(os.sep) + os.sep) for root in event.roots):
            bases.add(str(parent))
    paths = []
    for spec in rules.config_files:
        if spec.startswith("~"):
            paths.append(Path(spec).expanduser())
        else:
            paths += [Path(base) / spec for base in sorted(bases)]
    claude = os.environ.get("CLAUDE_CONFIG_DIR")
    if claude:
        paths.append(Path(claude).expanduser() / "settings.json")
    return paths


def hook_sources(event: Event, rules: Rules, budget: Budget) -> tuple[set, tuple]:
    """``(files, directories)`` the configured hooks run, resolved. A directory is kept with a trailing separator."""
    if "hook_sources" in budget.cache:
        return budget.cache["hook_sources"]
    found_files, found_dirs, wired = set(), set(), False
    for config in _config_paths(event, rules):
        budget.check()
        data = _load(config)
        if data is None:
            continue
        project = config.parent.parent if config.parent.name.startswith(".") else config.parent
        count = 0
        for command in _strings_of(data):
            try:
                words = shlex.split(command)
            except ValueError:
                words = command.split()
            for word in words:
                count += 1
                if count > MAX_TOKENS:
                    break
                word = word.replace("${CLAUDE_PROJECT_DIR}", str(project)).replace("$CLAUDE_PROJECT_DIR", str(project))
                word = os.path.expanduser(word)
                base = os.path.basename(word)
                if base == "shapa":
                    wired = True
                if "$" in word:
                    continue
                candidates = []
                if "/" in word or word.endswith(SCRIPT_SUFFIXES):
                    # a relative path is read from the project the config sits in, or from where the call runs
                    candidates += [word] if os.path.isabs(word) else [
                        str(base / word) for base in (project, Path(event.cwd), *map(Path, event.roots))]
                if word == words[0]:
                    located = shutil.which(word)
                    if located:
                        candidates.append(located)
                for candidate in candidates:
                    resolved = os.path.realpath(candidate)
                    if os.path.isfile(resolved):
                        found_files.add(resolved)
                        found_files.add(os.path.normpath(candidate))
    if wired:
        try:
            import shapa
            package = Path(shapa.__file__).resolve().parent
            for name in rules.guard_dirs:
                found_dirs.add(str(package / name) + os.sep)
        except (ImportError, OSError, AttributeError):
            pass
    budget.cache["hook_sources"] = (found_files, tuple(sorted(found_dirs)))
    return budget.cache["hook_sources"]


# -- classifying a path ------------------------------------------------------------------------------------------------


def _static_class(path: str, rules: Rules) -> str | None:
    lowered = path.casefold()
    for name, patterns in rules.classes.items():
        if any(fnmatch.fnmatchcase(lowered, pattern) for pattern in patterns):
            return name
    return None


def _dynamic_class(path: str, sources: tuple) -> bool:
    found_files, found_dirs = sources
    return path in found_files or any(path.startswith(d) or path == d.rstrip(os.sep) for d in found_dirs)


def classify(path: str, ancestors: bool, event: Event, rules: Rules, budget: Budget) -> str | None:
    """The class of file ``path`` is (``harness_config``, ``git_exec``, ``hook_source``), or, with ``ancestors``, of a
    file below it; ``too_large`` when a directory is too big to look through."""
    budget.check()
    own = _static_class(path, rules)
    if own:
        return own
    sources = hook_sources(event, rules, budget)
    if _dynamic_class(path, sources):
        return "hook_source"
    if not ancestors or not os.path.isdir(path) or os.path.islink(path):
        return None
    below = path.rstrip(os.sep) + os.sep
    if any(f.startswith(below) for f in sources[0]) or any(d.startswith(below) for d in sources[1]):
        return "hook_source"
    members, cut = tree(path, rules, budget, skip_exempt=True)
    for member in members:
        budget.check()
        found = _static_class(member, rules)
        if found:
            return found
    return "too_large" if cut else None


# -- the analyzers -----------------------------------------------------------------------------------------------------


def sensitive_facts(facts: list, event: Event, budget: Budget) -> list:
    rules = Rules(budget.tables)
    found, seen = [], set()
    for fact in facts:
        if fact.kind not in ("file.write", "shell.write"):
            continue
        attrs = fact.attrs
        if str(attrs["via"]).endswith(CHECKOUT_VIA):
            continue
        ancestors = fact.kind == "shell.write" and bool(attrs["recursive"] or not attrs["create"])
        key = (attrs["path"], ancestors)
        if key in seen:
            continue
        seen.add(key)
        cls = classify(attrs["path"], ancestors, event, rules, budget)
        if cls:
            found.append(Fact("file.sensitive", {"path": attrs["path"], "class": cls, "via": attrs["via"], "raw": attrs["raw"]}))
    return found


def mass_deletion(facts: list, budget: Budget) -> list:
    targets = [f for f in facts if f.kind == "delete.target"]
    if not targets:
        return []
    rules = Rules(budget.tables)
    total, first, seen = 0, None, set()
    for fact in targets:
        budget.check()
        path = fact.attrs["path"]
        if path in seen:
            continue
        seen.add(path)
        if any(part in rules.exempt for part in Path(path).parts):
            continue
        if fact.attrs["whole"] and os.path.isdir(path) and not os.path.islink(path):
            members, cut = tree(path, rules, budget, skip_exempt=True)
            count = len(members) + (rules.limit + 1 if cut else 0)
        else:
            count = 1 if os.path.lexists(path) and not os.path.isdir(path) else 0
        if count:
            first = first or (path, fact.attrs["via"])
            total += count
        if total > rules.limit:
            break
    if total > rules.limit:
        return [Fact("delete.mass", {"count": total, "limit": rules.limit, "path": first[0], "via": first[1]})]
    return []


def analyze_shell(event: Event, budget: Budget) -> list:
    facts = shell.analyze(event, budget)
    return facts + sensitive_facts(facts, event, budget) + mass_deletion(facts, budget)


def analyze_mcp(event: Event, budget: Budget) -> list:
    """An MCP or unknown tool's call: the web and write-scope facts, then the protect classes and the denied content for
    every path it writes, as for a file tool."""
    facts = web.analyze_mcp(event, budget)
    written = [f for f in facts if f.kind == "file.write"]
    if written:
        facts += files.content_facts(event, budget) + sensitive_facts(written, event, budget)
    return facts


def analyze_write(event: Event, budget: Budget) -> list:
    facts = files.analyze(event, budget)
    return facts + sensitive_facts(facts, event, budget)
