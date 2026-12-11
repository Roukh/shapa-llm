"""Command-line tools that act outside the agent's sandbox or touch secrets: rules from ``cli_*`` pack tables.

A policy pack can describe any command line tool in a ``[tables.cli_NAME]`` table, so the rules for a tool are
data, not code, and the operator's own tools live in a private pack beside the global wiki (see
:mod:`shapa.policypacks` and ``shapa/assets/policy/private-example/``). The analyzer here reads every ``cli_*``
table, matches the command (by name, by a name pattern, through a symlink, or as a script an interpreter runs),
applies the table, and reports ``cli.refused`` facts; the one rule in ``cli.toml`` denies them.

A table can name::

    names / names_regex   the command (a basename); names_regex is fullmatch, either may be given
    resolve               also match the real file a path or a PATH name resolves to (a symlink with another name)
    real_path_contains    ... or a real path holding one of these pieces
    strict                the checks run even for --help and --version (default: those two are allowed first)
    exact_command         refuse the tool behind builtin, noglob or nocorrect (a harness exclusion would not see it)
    lock_command          refuse it in a command line that also redefines what it runs (alias, a function, PATH ...)
    value_options         options that take a value (so the value is not read as a verb)
    bool_values           an option may carry a literal true or false word, which is not a verb
    env_allow             the only variables that may be set for it; any other assignment is refused
    deny_args             [{regex, why}] any argument matching
    deny_options          {option = why}: the option, alone or as option=value
    path_only_options     options whose value must be a path (starts with / . or ~)
    operator_verbs        {verb = why}: the first verb, refused
    allow / unlisted_why  an allowlist of first verbs; any other is refused with unlisted_why ({verb})
    deny                  [{words, why, has_option, next_in, next_not_in}] a verb path with conditions
    forms / help_flags / subcommand_re / only_why   a tool that is an operator action except exact forms
    paths                 [{words, read_after, write_after, count}] positional words that are files read or written
    read_options / write_options   options whose value is a file read or written
    read_scope            a file it reads must be inside the allowed roots too (it runs outside the sandbox)
    nested                verbs whose positional words are each a command line of the same tool (checked inside)
    upload_walk           [{words, why, gitignore, no_ignore_option}] verbs that upload a directory: refused when it
                          holds a secret file; with gitignore = true (the tool skips what git ignores) a secret file the
                          ignore files surely cover is let through, unless the command line has no_ignore_option
    deny_words            any argument equal to one of these (a script that routes to an operator-only task)
    refuse_expansion      the first verb, and the second of a verb path that `deny` names, are refused when built by
                          a shell expansion ($VAR, $(...), a backtick), since the check reads the text it is given

Anything a table does not say is allowed: a table can only restrict. A table with an unknown key, or a regex
that does not compile, raises :class:`PackError` and the engine then denies everything.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
from pathlib import Path

from shapa.guard import gitstate, ignore
from shapa.guard.args import has_long, is_short
from shapa.guard.facts import Fact, inside
from shapa.policypacks import PackError

KEYS = {"names", "names_regex", "resolve", "real_path_contains", "strict", "exact_command", "lock_command",
        "value_options", "bool_values", "env_allow", "deny_args", "deny_options", "path_only_options", "operator_verbs",
        "allow", "unlisted_why", "deny", "forms", "help_flags", "subcommand_re", "only_why", "paths", "read_options",
        "write_options", "read_scope", "nested", "upload_walk", "deny_words", "refuse_expansion", "why"}
DENY_KEYS = {"words", "why", "has_option", "next_in", "next_not_in"}
PATH_KEYS = {"words", "read_after", "write_after", "count"}
UPLOAD_KEYS = {"words", "why", "gitignore", "no_ignore_option"}
REDEFINING = {"alias", "unalias", "source", ".", "hash", "enable", "export", "declare", "typeset", "readonly", "eval",
              "function", "set", "shopt"}
REDEFINING_ENV = {"PATH", "BASH_ENV", "ENV", "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "CDPATH", "PROMPT_COMMAND",
                  "SHELLOPTS", "BASHOPTS", "IFS"}
FUNCTION_DEF_RE = re.compile(r"(^|[;&|\s{(])(function\s+[\w.:+-]+|[\w.:+-]+\s*\(\s*\)\s*[{(])")
EXACT_PREFIXES = {"builtin", "noglob", "nocorrect"}
PYTHON_RE = re.compile(r"python(?:\d+(?:\.\d+)?)?")
MAX_NESTING = 2
WALK_LIMIT = 20000


def _dynamic(value) -> bool:
    return "$" in str(value) or "`" in str(value)


def _strings(value, where: str) -> tuple:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise PackError(f"{where} must be a list of text")
    return tuple(value)


class Spec:
    def __init__(self, key: str, raw: dict):
        where = f"table {key}"
        unknown = set(raw) - KEYS
        if unknown:
            raise PackError(f"{where}: unknown key {sorted(unknown)[0]!r}")
        self.key = key
        self.label = key[len("cli_"):].replace("_", "-")
        self.names = set(_strings(raw.get("names", []), f"{where}: names"))
        self.names_regex = []
        for pattern in _strings(raw.get("names_regex", []), f"{where}: names_regex"):
            try:
                self.names_regex.append(re.compile(pattern, re.I))
            except re.error as error:
                raise PackError(f"{where}: names_regex {pattern!r} does not compile ({error})") from None
        if not self.names and not self.names_regex:
            raise PackError(f"{where}: names or names_regex is required")
        self.resolve = bool(raw.get("resolve", False))
        self.real_path_contains = _strings(raw.get("real_path_contains", []), f"{where}: real_path_contains")
        self.strict = bool(raw.get("strict", False))
        self.exact_command = bool(raw.get("exact_command", False))
        self.lock_command = bool(raw.get("lock_command", False))
        self.value_options = set(_strings(raw.get("value_options", []), f"{where}: value_options"))
        self.bool_values = bool(raw.get("bool_values", False))
        self.env_allow = set(_strings(raw["env_allow"], f"{where}: env_allow")) if "env_allow" in raw else None
        self.deny_args = []
        for item in raw.get("deny_args", []):
            if not isinstance(item, dict) or set(item) != {"regex", "why"}:
                raise PackError(f"{where}: deny_args holds {{regex, why}} tables")
            try:
                self.deny_args.append((re.compile(item["regex"], re.I), str(item["why"])))
            except re.error as error:
                raise PackError(f"{where}: deny_args regex {item['regex']!r} does not compile ({error})") from None
        self.deny_options = self._table(raw, "deny_options")
        self.path_only_options = set(_strings(raw.get("path_only_options", []), f"{where}: path_only_options"))
        self.operator_verbs = self._table(raw, "operator_verbs")
        self.allow = set(_strings(raw["allow"], f"{where}: allow")) if "allow" in raw else None
        self.unlisted_why = str(raw.get("unlisted_why", "{verb} is not on the checked list of verbs for this tool"))
        self.deny = self._entries(raw, "deny", DENY_KEYS)
        self.refuse_expansion = bool(raw.get("refuse_expansion", False))
        self.forms = [list(_strings(form, f"{where}: forms")) for form in raw.get("forms", [])]
        self.help_flags = set(_strings(raw.get("help_flags", ["--help", "-h"]), f"{where}: help_flags"))
        self.subcommand_re = re.compile(str(raw.get("subcommand_re", r"[a-z][a-z0-9-]*")))
        self.only_why = str(raw["only_why"]) if "only_why" in raw else None
        self.paths = self._entries(raw, "paths", PATH_KEYS)
        self.read_options = set(_strings(raw.get("read_options", []), f"{where}: read_options"))
        self.write_options = set(_strings(raw.get("write_options", []), f"{where}: write_options"))
        self.read_scope = bool(raw.get("read_scope", False))
        self.nested = set(_strings(raw.get("nested", []), f"{where}: nested"))
        self.upload_walk = self._entries(raw, "upload_walk", UPLOAD_KEYS)
        self.deny_words = set(_strings(raw.get("deny_words", []), f"{where}: deny_words"))
        self.why = str(raw.get("why", "that stays an operator action"))

    def _table(self, raw: dict, name: str) -> dict:
        table = raw.get(name, {})
        if not isinstance(table, dict) or not all(isinstance(v, str) for v in table.values()):
            raise PackError(f"table {self.key if hasattr(self, 'key') else '?'}: {name} must map names to text")
        return table

    def _entries(self, raw: dict, name: str, allowed: set) -> list:
        entries = raw.get(name, [])
        if not isinstance(entries, list):
            raise PackError(f"table {self.key}: {name} must be a list of tables")
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) - allowed or not isinstance(entry.get("words", []), list):
                raise PackError(f"table {self.key}: a {name} entry holds only {sorted(allowed)}")
        return entries


def load_specs(tables: dict) -> list:
    return [Spec(key, value) for key, value in sorted(tables.items())
            if key.startswith("cli_") and isinstance(value, dict)]


def _positional(args: list, spec: Spec) -> list:
    """The words of ``args`` that are neither options nor an option's value."""
    words, skip, after_flag = [], False, False
    for arg in args:
        if skip:
            skip = False
        elif arg == "--":
            break
        elif after_flag and spec.bool_values and arg.lower() in ("true", "false"):
            after_flag = False
        elif arg.startswith("-") and arg != "-":
            skip = "=" not in arg and arg in spec.value_options
            after_flag = not skip and "=" not in arg
        else:
            after_flag = False
            words.append(arg)
    return words


def _names_option(arg: str, wanted: list, value_options) -> bool:
    """``arg`` is one of the ``wanted`` options, alone, as ``--long=value`` or inside a cluster of short flags
    (``-at`` is ``-a -t``); in a cluster a letter that takes a value ends it (``-hgithub.com``: the rest is the host)."""
    if arg in wanted or arg.split("=", 1)[0] in wanted:
        return True
    if not is_short(arg) or len(arg) < 3:
        return False
    for letter in arg[1:]:
        if f"-{letter}" in wanted:
            return True
        if f"-{letter}" in value_options:
            return False
    return False


def _option_values(args: list, names: set) -> list:
    values = []
    for index, arg in enumerate(args):
        option, has_value, value = arg.partition("=")
        if option in names:
            if has_value:
                values.append(value)
            elif index + 1 < len(args):
                values.append(args[index + 1])
    return values


class Cli:
    def __init__(self, scan):
        self.scan = scan
        self.specs = load_specs(scan.budget.tables)

    def refuse(self, spec: Spec, why: str) -> None:
        self.scan.facts.append(Fact("cli.refused", {"cli": spec.label, "why": why}))

    # -- which tool is this -----------------------------------------------------------------------------------------

    def candidates(self, words: list, cwd) -> list:
        """(command names, the arguments after it) for the ways these words can run a tool: the command itself, or
        a script or module an interpreter runs."""
        base = Path(words[0]).name
        found = [([base], words[1:], words[0])]
        if PYTHON_RE.fullmatch(base) or base in ("node", "bash", "sh", "zsh", "dash"):
            rest = list(words[1:])
            if rest[:1] == ["-m"] and len(rest) > 1:
                found.append(([rest[1], rest[1].rpartition(".")[2]], rest[2:], None))
            else:
                while rest and rest[0].startswith("-"):
                    rest.pop(0)
                if rest:
                    script = rest[0]
                    names = [Path(script).name]
                    try:
                        located = Path(os.path.expanduser(script))
                        located = located if located.is_absolute() else Path(cwd) / located
                        names.append(Path(os.path.realpath(located)).name)
                    except (OSError, ValueError):
                        pass
                    found.append((names, rest[1:], script))
        return found

    def real_names(self, word: str, cwd) -> tuple:
        text = str(word)
        try:
            if "/" in text:
                found = Path(os.path.expanduser(text))
                found = found if found.is_absolute() else Path(cwd) / found
            else:
                located = shutil.which(text)
                found = Path(located) if located else None
            real = os.path.realpath(found) if found else ""
        except (OSError, ValueError):
            return "", ""
        return Path(real).name if real else "", real

    def matches(self, spec: Spec, names: list, word, cwd) -> bool:
        for name in names:
            if name in spec.names or any(pattern.fullmatch(name) for pattern in spec.names_regex):
                return True
        if (spec.resolve or spec.real_path_contains) and word is not None:
            real_name, real = self.real_names(word, cwd)
            if real_name and (real_name in spec.names or any(p.fullmatch(real_name) for p in spec.names_regex)):
                return True
            if real and any(piece in real for piece in spec.real_path_contains):
                return True
        return False

    # -- the check --------------------------------------------------------------------------------------------------

    def check(self, words: list, cwd, original_first: str, env_keys: list, depth: int = 0) -> None:
        if not words or not self.specs:
            return
        for names, args, word in self.candidates(words, cwd):
            for spec in self.specs:
                if self.matches(spec, names, word, cwd):
                    self.apply(spec, args, cwd, original_first, env_keys, depth)

    def apply(self, spec: Spec, args: list, cwd, original_first: str, env_keys: list, depth: int) -> None:
        before = len(self.scan.facts)
        self.scan.lock_runs = self.scan.lock_runs or (spec.label if spec.lock_command else None)
        if spec.exact_command and Path(original_first).name in EXACT_PREFIXES:
            return self.refuse(spec, f"run it as the command itself, without `{Path(original_first).name}`: a harness "
                                     "exclusion for it would not see it")
        options = args[:args.index("--")] if "--" in args else args
        if not spec.strict and any(a in ("--help", "--version") for a in options):
            return
        if spec.env_allow is not None:
            unsafe = sorted(key for key in env_keys if key not in spec.env_allow)
            if unsafe:
                return self.refuse(spec, f"it runs outside the sandbox, so {', '.join(unsafe)} cannot be set for it")
        for pattern, why in spec.deny_args:
            if any(pattern.search(arg) for arg in args):
                return self.refuse(spec, why)
        for arg in args:
            option = arg.split("=", 1)[0]
            if option in spec.deny_options:
                return self.refuse(spec, f"{option} {spec.deny_options[option]}; {spec.why}")
        for value in _option_values(args, spec.path_only_options):
            if not value.startswith(("/", ".", "~")):
                return self.refuse(spec, f"a value that is not a path ({value}) reaches something outside the workspace; "
                                         "pass a directory path inside the workspace instead")
        if spec.deny_words and any(arg in spec.deny_words for arg in args):
            word = next(arg for arg in args if arg in spec.deny_words)
            return self.refuse(spec, f"the task {word!r} is an operator-only route; {spec.why}")
        if spec.forms:
            return self.only_forms(spec, args)
        words = _positional(args, spec)
        if words:
            verb = words[0]
            if spec.refuse_expansion and self.built_verb(spec, words):
                return self.refuse(spec, f"`{spec.label}` is given a verb built by an expansion ({' '.join(words[:2])[:60]}); "
                                         f"the check reads the text it is given, so write the verb out; {spec.why}")
            if verb in spec.operator_verbs:
                return self.refuse(spec, f"`{spec.label} {verb}` {spec.operator_verbs[verb]}; {spec.why}")
            if spec.allow is not None and verb not in spec.allow:
                return self.refuse(spec, spec.unlisted_why.replace("{verb}", verb) + f"; {spec.why} until someone checks it")
            for entry in spec.deny:
                if self.deny_matches(entry, words, args, spec.value_options):
                    return self.refuse(spec, f"`{spec.label} {' '.join(entry.get('words', []))}` {entry['why']}; {spec.why}")
            if verb in spec.nested and depth < MAX_NESTING:
                return self.nested_commands(spec, words[1:], cwd, depth)
            if verb in spec.nested:
                return self.refuse(spec, f"`{spec.label} {verb}` nests too deep to check")
            for entry in spec.upload_walk:
                if words[:len(entry.get("words", []))] == entry.get("words", []):
                    self.upload(spec, entry, words, cwd, args)
        self.paths(spec, words, args, cwd)
        return None

    @staticmethod
    def built_verb(spec: Spec, words: list) -> bool:
        if _dynamic(words[0]):
            return True
        return len(words) > 1 and _dynamic(words[1]) and any(e.get("words", [""])[0] == words[0] for e in spec.deny)

    @staticmethod
    def deny_matches(entry: dict, words: list, args: list, value_options=frozenset()) -> bool:
        prefix = entry.get("words", [])
        if words[:len(prefix)] != prefix:
            return False
        following = words[len(prefix):len(prefix) + 2]
        if "next_in" in entry and not any(word in entry["next_in"] for word in following):
            return False
        if "next_not_in" in entry and words[len(prefix):len(prefix) + 1] and words[len(prefix)] in entry["next_not_in"]:
            return False
        if "has_option" in entry and not any(_names_option(arg, entry["has_option"], value_options) for arg in args):
            return False
        return True

    def only_forms(self, spec: Spec, args: list) -> None:
        if args in spec.forms:
            return
        if any(a in spec.help_flags for a in args) and all(a in spec.help_flags or spec.subcommand_re.fullmatch(a) for a in args):
            return
        self.refuse(spec, spec.only_why or f"it is an operator action; an agent may run only {', '.join(' '.join(f) for f in spec.forms)} and --help")

    def nested_commands(self, spec: Spec, commands: list, cwd, depth: int) -> None:
        if not commands:
            return self.refuse(spec, "a batch read from standard input cannot be checked; pass each command as an argument")
        for command in commands:
            try:
                inner = shlex.split(command)
            except ValueError:
                return self.refuse(spec, f"a nested command cannot be parsed: {command[:60]}")
            self.apply(spec, inner, cwd, spec.label, [], depth + 1)

    def paths(self, spec: Spec, words: list, args: list, cwd) -> None:
        scan = self.scan
        reads, writes = [], []
        for entry in spec.paths:
            prefix = entry.get("words", [])
            if words[:len(prefix)] != prefix:
                continue
            rest = words[len(prefix):]
            count = entry.get("count")
            for field, bucket in (("read_after", reads), ("write_after", writes)):
                if field in entry:
                    chosen = rest[entry[field]:]
                    bucket.extend(chosen[:count] if count else chosen)
        reads += _option_values(args, spec.read_options)
        writes += _option_values(args, spec.write_options)
        roots = scan.event.roots
        for path in reads:
            scan.secret(path, cwd, spec.label, forbid_dynamic=True)
            if spec.read_scope and cwd is not None and not _dynamic(path):
                where = Path(os.path.expanduser(path))
                where = str((where if where.is_absolute() else Path(cwd) / where).resolve())
                if not inside(where, roots):
                    self.refuse(spec, f"it reads {path} outside the workspace, and it runs outside the sandbox")
        for path in writes:
            scan.secret(path, cwd, spec.label, forbid_dynamic=True)
            scan.write(path, cwd, spec.label, create=True)

    def upload(self, spec: Spec, entry: dict, words: list, cwd, args: list) -> None:
        targets = [w for w in words[len(entry.get("words", [])):]]
        target = Path(targets[0]) if targets else Path(cwd)
        target = (target if target.is_absolute() else Path(cwd) / target).resolve()
        if not target.is_dir():
            return
        found, unknown = self.scan.walk.tree(target)
        why = entry.get("why", "it uploads the directory, which holds a secret file")
        if found and entry.get("gitignore") and not unknown:
            # a secret by name that an ignore file surely covers is not uploaded; one by place never is let through
            named = self.scan.walk.secret_files(target)
            if found in named and entry.get("no_ignore_option") not in args:
                found = next((path for path in named if not ignore.is_ignored(path)), None)
        if found or unknown:
            self.refuse(spec, f"{why} ({found or unknown}); name a service directory without secret files")


# -- the commands that need more than a table: the installer and uv tool ------------------------------------------------

def _special(tables: dict) -> dict:
    table = tables.get("guard_cli")
    if not isinstance(table, dict):
        raise PackError("guard_cli table is missing from the policy packs")
    return table


def env_problem(scan) -> str | None:
    """The installer and ``uv tool`` run outside the sandbox with the environment the command line gives them, so a
    variable that decides which code they load or where they fetch from (a library search path, a package index,
    ``PATH``, a startup file, a proxy or certificate bundle) is refused, set in front of the command, with ``env``
    or earlier in the same command line."""
    table = _special(scan.budget.tables)
    exact = {name.upper() for name in table["installer_denied_env"]}
    prefixes = tuple(prefix.upper() for prefix in table["installer_denied_env_prefixes"])
    named = sorted({name for name in (*scan.segment_env, *scan.assigned)
                    if name.upper() in exact or name.upper().startswith(prefixes)})
    if named:
        return f"{', '.join(named[:4])} changes what code it loads or where it fetches from, so it cannot be set for it"
    return None


def uv_problem(scan, args: list, cwd) -> str | None:
    """``uv tool install|upgrade`` writes ~/.local/bin outside the sandbox, so it may only (re)install a local
    shapa checkout: no other package, index, URL or extra requirement."""
    table = _special(scan.budget.tables)
    denied, valued = set(table["uv_denied_options"]), set(table["uv_value_options"])
    for arg in args:
        option = arg.split("=", 1)[0]
        if option in denied:
            return f"`uv tool` with {option} could install something other than shapa; that stays an operator action"
    positional, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg.startswith("-"):
            skip = arg in valued and "=" not in arg
        else:
            positional.append(arg)
    verb, targets = (positional[0], positional[1:]) if positional else (None, [])
    if verb == "upgrade" and targets == ["shapa"] and "--all" not in args:
        return None
    if verb == "install" and len(targets) == 1 and cwd is not None:
        spec = targets[0].split("[", 1)[0]
        path = Path(os.path.expanduser(spec)) if spec else Path(".")
        path = (path if path.is_absolute() else Path(cwd) / path).resolve()
        if spec and path.is_dir() and (path / table["checkout_marker"]).is_file() and (path / "pyproject.toml").is_file():
            return None
    return ("`uv tool %s` may only (re)install a local shapa checkout or run `uv tool upgrade shapa`; anything else "
            "stays an operator action" % " ".join(positional))


def installer_script(words: list, cwd) -> Path | None:
    """The resolved script when these words run an install.sh or install.py (not with --check), else None."""
    if cwd is None:
        return None
    name, args = Path(words[0]).name, words[1:]
    script = None
    if name in ("sh", "bash", "python3", "python") and args:
        script, args = args[0], args[1:]
    elif words[0].endswith(("install.sh", "install.py")):
        script = words[0]
    if not script or not script.endswith(("install.sh", "install.py")) or "--check" in args:
        return None
    return (Path(script) if Path(script).is_absolute() else Path(cwd) / script).resolve()


def _ref(checkout, name: str) -> str | None:
    """The text of a ref: HEAD is per worktree, every other ref is in the main repository (loose, else packed)."""
    text = gitstate._read((checkout.gitdir if name == "HEAD" else checkout.common) / name)
    if text:
        return text
    packed = gitstate._read(checkout.common / "packed-refs", 1 << 20) or ""
    for line in packed.split("\n"):
        if line.endswith(" " + name):
            return line.split(" ", 1)[0]
    return None


def _resolve(checkout, name: str, depth: int = 0) -> str | None:
    value = _ref(checkout, name)
    if value is None or depth > 4:
        return None
    if value.startswith("ref: "):
        return _resolve(checkout, value[5:].strip(), depth + 1)
    return value if re.fullmatch(r"[0-9a-f]{40,64}", value) else None


def installer_problem(scan, script: Path) -> str | None:
    """Why the installer may not run outside the sandbox now, or None. Only the installer of a shapa checkout is
    gated; it runs only when its files are the ones origin's default branch holds: the checkout is at origin's tip
    and nothing under the installer paths is modified or untracked. Stricter than a file comparison, by design:
    git is never run here, so the commits are compared, not the trees."""
    table = _special(scan.budget.tables)
    checkout = gitstate.find(script.parent)
    if checkout is None or checkout.worktree is None:
        return None
    top = checkout.worktree
    relative = os.path.relpath(script, top)
    if relative not in table["installer_scripts"] or not (top / table["checkout_marker"]).is_file():
        return None
    prefixes = tuple(table["installer_paths"])
    state = gitstate.dirty(checkout, scan.budget, prefixes=prefixes)
    if state == "unknown":
        return "the installer checkout's index cannot be read"
    if state == "dirty" or gitstate.untracked(checkout, scan.budget, prefixes):
        return "the installer has uncommitted changes; merge them through a pull request first"
    head = _resolve(checkout, "HEAD")
    default = _resolve(checkout, "refs/remotes/origin/HEAD") or _resolve(checkout, "refs/remotes/origin/main")
    if default is None:
        return "there is no origin default branch to compare the installer with"
    if head != default:
        return "the checkout is not at origin's default branch tip; merge through a pull request and pull, or fetch if it already merged"
    return None
