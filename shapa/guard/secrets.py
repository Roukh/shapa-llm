"""Secret files: which names and paths are secret, read from the ``secrets.toml`` tables.

A secret is a file the agent must not read, write, copy, list the contents of or upload: ``.env`` and its
siblings (not the ``.env.example`` family of templates), the device token, the credential files and directories
under the home directory (ssh, aws, kube, gnupg, netrc, npmrc, ...), the harness credential files and
``/proc/<pid>/environ``. Two kinds of test:

* by text (:meth:`Secrets.looks_like_secret`): the name appears in a path, a pathspec such as ``HEAD:.env`` or a
  glob that could match one (``.e*``, ``*env``, ``.{e,}nv``), no filesystem needed;
* by where it lands (:meth:`Secrets.resolves_to_secret`): the path resolved on disk, a symlink followed and a
  glob matched, is a secret by name or by location.

A directory that holds secrets is a *reference* (:meth:`Secrets.is_secret_dir_reference`): the directory itself
and every directory above it down to the home directory. Commands that only list or test (``ls``, ``cd``,
``stat``) may name one; anything else might open every file under it.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import re
from pathlib import Path

from shapa.guard import globs
from shapa.policypacks import PackError

# What another process (or this one) holds that the agent must not read: its environment, its memory, what its open
# descriptors point at and the root directory it sees, for any pid, `self` and `thread-self`, and for each task.
PROC_PID = r"(?:\d+|self|thread-self)"
PROC_MEMBER = r"(?:environ|mem|fd/.+|root/.+)"
PROC_RE = re.compile(rf"^/proc/{PROC_PID}/(?:{PROC_MEMBER}|task/[^/]+/{PROC_MEMBER})$")
PROC_DIR_RE = re.compile(rf"^/proc(?:/{PROC_PID}(?:/(?:fd|root)|/task(?:/[^/]+(?:/(?:fd|root))?)?)?)?$")
PROC_LINKDIR_RE = re.compile(rf"^/proc/{PROC_PID}(?:/task/[^/]+)?/(?:root|fd)(?:/|$)")  # directories that are links
PROC_SAMPLES = tuple(
    f"/proc/{pid}/{tail}" if not task else f"/proc/{pid}/task/{tid}/{tail}"
    for pid in ("1", "12", "123", "1234", "12345", "self", "thread-self")
    for task, tid in ((False, ""), (True, "1"), (True, "1234"))
    for tail in ("environ", "mem", "fd/0", "fd/3", "root/etc/passwd", "root/x"))
PROC_UNSAFE_MEMBERS = {"environ", "mem", "fd", "root", "task"}
MAX_LINK_HOPS = 40
BRACE_RE = re.compile(r"\{([^{}]*,[^{}]*)\}")
SHELL_VAR_RE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
ARG_PIECE_RE = re.compile(r"[\s'\"`,;()=@<>|&\\]+")
MAX_BRACE = 64
MAX_TEXT = 4096
MAX_GLOB = 5000
MAX_COMBINATIONS = 32


def _table(tables: dict, name: str):
    if name not in tables:
        raise PackError(f"secret table {name!r} is missing from the policy packs")
    return tables[name]


def expand_braces(text: str, limit: int = MAX_BRACE) -> list[str]:
    """``{a,b}`` expanded, bounded: text longer than ``MAX_TEXT`` is left alone, and the list is cut at ``limit``."""
    if len(text) > MAX_TEXT:
        return [text]
    match = BRACE_RE.search(text)
    if not match:
        return [text]
    results = []
    for option in match.group(1).split(","):
        results.extend(expand_braces(text[:match.start()] + option + text[match.end():], limit))
        if len(results) >= limit:
            break
    return results[:limit]


class Secrets:
    def __init__(self, tables: dict):
        names = _table(tables, "secret_names")
        self.exact = {n.lower() for n in names["exact"]}
        self.prefixes = tuple(p.lower() for p in names["prefixes"])
        self.exempt = {n.lower() for n in names["exempt"]}
        self.token = tuple(t.lower() for t in names["token"])
        self.representative = tuple(names["exact"]) + tuple(names["token"]) + tuple(names["representative"])
        self.nonsecret = tuple(names["nonsecret"])
        alternatives = sorted({re.escape(n) for n in (*names["exact"], *names["token"])}, key=len, reverse=True)
        self.name_re = re.compile(r"(?<![\w.-])((?:%s)(?:\.[\w.-]*)?)(?![\w.-])" % "|".join(alternatives))
        commands = _table(tables, "secret_commands")
        self.file_touching = set(commands["file_touching"])
        self.upload = set(commands["upload"])
        self.dir_exempt = set(commands["dir_exempt"])
        self.grep_family = set(commands["grep_family"])
        self.grep_value_flags = set(commands["grep_value_flags"])
        self.listing_tools = {t.lower() for t in commands["listing_tools"]}
        locations = _table(tables, "secret_paths")
        here = Path(os.path.expanduser("~"))
        self.home = self._resolved(here)
        # a command that changes how the shell matches globs (shopt, GLOBIGNORE, set -o): every glob then reaches dot files
        self.hidden_globs = False
        self.files: set[Path] = set()
        self.dirs: set[Path] = set()
        for entry in locations["home"]:
            (self.dirs if entry.endswith("/") else self.files).add(self._resolved(here / entry.rstrip("/")))
        # the default places and, when set, the ones the XDG variables name: a program that ignores the variable
        # still finds the file at the default
        configs = [here / ".config"] + ([Path(os.environ["XDG_CONFIG_HOME"]).expanduser()] if os.environ.get("XDG_CONFIG_HOME") else [])
        datas = [here / ".local" / "share"] + ([Path(os.environ["XDG_DATA_HOME"]).expanduser()] if os.environ.get("XDG_DATA_HOME") else [])
        for bases, key in ((configs, "config"), (datas, "data")):
            for base in bases:
                for entry in locations[key]:
                    self.files.add(self._resolved(base / entry))
        # an argument built by shell expansion that ends like one of these is refused: its directory is unknown
        self.dynamic_suffixes = tuple(entry.lower() for key in ("config", "data") for entry in locations[key])
        self.dynamic_names = frozenset(name.lower() for name in locations.get("dynamic_names", []))
        self.token_dirs: set[Path] = set()
        for base in (here / locations["token_dir"], *( [Path(os.environ["SHAPA_REMOTE_DIR"]).expanduser()]
                                                       if os.environ.get("SHAPA_REMOTE_DIR") else [])):
            resolved = self._resolved(base)
            self.token_dirs.add(resolved)
            for name in self.token:
                self.files.add(resolved / name)
        self.ancestors: set[Path] = set()
        for entry in (*self.files, *self.dirs, *self.token_dirs):
            for parent in entry.parents:
                if parent == self.home or (self.home in parent.parents) or (len(parent.parts) >= 3 and parent not in self.home.parents):
                    self.ancestors.add(parent)
        # a file system that ignores case reaches ~/.SSH through ~/.ssh: compare folded as well
        self.files_folded = {str(p).lower() for p in self.files}
        self.dirs_folded = tuple(str(p).lower() for p in self.dirs)
        self.dir_refs_folded = {str(p).lower() for p in (*self.dirs, *self.token_dirs, *self.ancestors)}

    @staticmethod
    def _resolved(path: Path) -> Path:
        try:
            return path.resolve(strict=False)
        except (OSError, RuntimeError):
            return Path(os.path.abspath(path))

    # -- names -------------------------------------------------------------------------------------------------

    def is_secret_name(self, name: str) -> bool:
        lowered = name.lower()
        if lowered in self.exempt:
            return False
        return lowered in self.exact or lowered.startswith(self.prefixes)

    def is_token_name(self, name: str) -> bool:
        lowered = str(name).lower()
        return any(lowered == t or lowered.startswith(t + ".") for t in self.token)

    def looks_like_secret(self, value) -> bool:
        """Text only: the value names a secret, or is a glob that could match one without also matching
        ordinary names (a bare ``*`` is left to the walkers, which look at what is on disk)."""
        if not value:
            return False
        text = str(value)
        candidates = {text}
        if "{" in text and "}" in text:
            candidates.update(expand_braces(text))
        for candidate in candidates:
            probe = candidate.lower()
            stripped = probe.strip("'\"")
            if self.proc_text(stripped):
                return True
            for match in self.name_re.finditer(probe):
                if match.group(1) not in self.exempt:
                    return True
            name = Path(os.path.expanduser(stripped)).name
            if name and glob.has_magic(name):
                if (any(fnmatch.fnmatchcase(secret.lower(), name) for secret in self.representative)
                        and not any(fnmatch.fnmatchcase(other, name) for other in self.nonsecret)):
                    return True
        return False

    # -- locations ---------------------------------------------------------------------------------------------

    @staticmethod
    def proc_text(text: str) -> bool:
        """The text names a process's environment, memory, descriptors or root: spelled out (``..``, ``//`` and
        ``/./`` folded) or as a glob that could expand to one."""
        text = os.path.expanduser(text)
        if not text.startswith("/") or len(text) > MAX_TEXT:
            return False
        plain = os.path.normpath(text)
        if plain.startswith("//"):
            plain = plain[1:]
        if PROC_RE.match(plain):
            return True
        if glob.has_magic(plain) and plain.startswith("/proc"):
            parts = plain.split("/")
            return any(len(sample.split("/")) == len(parts)
                       and all(fnmatch.fnmatchcase(a, b) for a, b in zip(sample.split("/"), parts))
                       for sample in PROC_SAMPLES)
        return False

    @staticmethod
    def proc_dir(path) -> bool:
        """/proc, a process directory, or one of its task, fd or root directories: all of them hold secrets below."""
        return bool(PROC_DIR_RE.match(str(path)))

    @staticmethod
    def proc_dynamic(text: str) -> bool:
        """A path under /proc built by expansion whose process member is unknown or is one of the unsafe ones
        (``/proc/$$/environ``, ``/proc/self/$F``); a dynamic pid beside a harmless member (``status``) is not."""
        text = os.path.expanduser(text)
        if not text.startswith("/proc/") or not ("$" in text or "`" in text):
            return False
        parts = [p for p in text.split("/")[2:] if p]
        member = parts[1] if len(parts) > 1 else ""
        if "$" in member or "`" in member or "$" in "".join(parts[2:]):
            return True
        if member in ("fd", "root", "task"):
            return len(parts) > 2      # the directory itself may be listed; a name below it may be anything
        return member in PROC_UNSAFE_MEMBERS

    @staticmethod
    def proc_chain(path, links: bool = False) -> bool:
        """Follow the path one link at a time (a link to a link, a link to a directory): true when any spelling on
        the way is a process secret, since the final target of ``/proc/self/fd/3`` is whatever the descriptor
        holds and no longer says where it came from."""
        try:
            parts = [p for p in os.path.normpath(str(path)).split("/") if p]
            if not str(path).startswith("/"):
                return False
            resolved, hops = "/", 0
            while parts:
                part = parts.pop(0)
                candidate = os.path.join(resolved, part)
                tail = ("/" + "/".join(parts)) if parts else ""
                if PROC_RE.match(candidate + tail) or (links and PROC_LINKDIR_RE.match(candidate + tail)):
                    return True
                if os.path.islink(candidate):
                    hops += 1
                    if hops > MAX_LINK_HOPS:
                        return True  # a link loop that deep is no ordinary path
                    target = os.readlink(candidate)
                    full = target if os.path.isabs(target) else os.path.join(resolved, target)
                    parts = [p for p in os.path.normpath(full).split("/") if p] + parts
                    resolved = "/"
                else:
                    resolved = candidate
        except (OSError, ValueError):
            return False
        return False

    def is_secret_path(self, path) -> bool:
        """A resolved path that is a secret file, inside a secret directory, or token-named."""
        try:
            real = Path(path).resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return False
        if PROC_RE.match(str(real)):
            return True
        if real in self.files or self.is_token_name(real.name):
            return True
        if any(directory in real.parents for directory in self.dirs):
            return True
        folded = str(real).lower()
        return folded in self.files_folded or any(folded.startswith(d + "/") for d in self.dirs_folded)

    def is_secret_dir_reference(self, path) -> bool:
        """A resolved path that is a directory holding secrets, or one above it (down to the home directory)."""
        try:
            real = Path(path).resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return False
        return (real in self.dirs or real in self.token_dirs or real in self.ancestors
                or str(real).lower() in self.dir_refs_folded or bool(PROC_DIR_RE.match(str(real))))

    def resolves_to_secret(self, value, cwd) -> bool:
        """The value, resolved on disk (a symlink followed, a glob matched), is a secret by name or by location."""
        if not value:
            return False
        text = str(value).strip("'\"")
        if "$" in text or "`" in text or len(text) > MAX_TEXT or "\0" in text:
            return False
        expanded = os.path.expanduser(text)
        if cwd is None and not os.path.isabs(expanded):
            return False
        try:
            target = Path(expanded) if os.path.isabs(expanded) else Path(cwd) / expanded
            if self.proc_text(str(target)) or self.proc_chain(target):
                return True
            real = target.resolve(strict=False)
            matches = []
            if glob.has_magic(str(target)):
                if self.hidden_globs and self.glob_dir_holds_secret(str(target)):
                    return True
                matches = [Path(m) for m in globs.expand(target, hidden=self.hidden_globs, limit=MAX_GLOB)]
        except (OSError, ValueError, RuntimeError):
            return False
        if any(self.is_secret_path(m) or self.is_secret_name(Path(m).resolve().name) for m in matches):
            return True
        return (cwd is not None and self.is_secret_name(real.name)) or self.is_secret_path(real)

    def glob_dir_holds_secret(self, pattern: str) -> bool:
        """With the shell's glob options changed, a glob may match anything: a glob whose fixed directory (the part before
        the first wildcard) holds an entry with a secret name is refused, whatever the rest of the pattern says."""
        parts = pattern.split("/")
        fixed = []
        for part in parts:
            if glob.has_magic(part):
                break
            fixed.append(part)
        directory = "/".join(fixed) or "/"
        try:
            names = os.listdir(directory if directory else ".")
        except OSError:
            return False
        return any(self.is_secret_name(n) or self.is_token_name(n) for n in names[:5000])

    def reference_hits(self, value, cwd, *, directories: bool, match_glob: bool = True) -> bool:
        """Path test for any command's argument: a secret file or, with ``directories``, a secret directory
        reference. Globs are matched on disk; a piece of a larger argument is matched literally (a ``*`` quoted in
        SQL is no glob)."""
        text = str(value).strip("'\"")
        if not text or "$" in text or "`" in text or len(text) > MAX_TEXT or "\0" in text:
            return False
        expanded = os.path.expanduser(text)
        if cwd is None and not os.path.isabs(expanded):
            return False
        try:
            target = Path(expanded) if os.path.isabs(expanded) else Path(cwd) / expanded
            if self.proc_text(str(target)) or self.proc_chain(target):
                return True
            if match_glob and self.hidden_globs and glob.has_magic(str(target)) and self.glob_dir_holds_secret(str(target)):
                return True
            matches = [Path(m).resolve() for m in globs.expand(target, hidden=self.hidden_globs, limit=MAX_GLOB)] \
                if match_glob and glob.has_magic(str(target)) else []
            real = target.resolve(strict=False)
        except (OSError, ValueError, RuntimeError):
            return False
        for candidate in (*matches, real):
            if self.is_secret_path(candidate) or (directories and self.is_secret_dir_reference(candidate)):
                return True
        return False

    # -- shell variables ---------------------------------------------------------------------------------------

    def expand_vars(self, text: str, assigned: dict) -> list[str]:
        """``$NAME`` and ``${NAME}`` from the environment and every value the command assigned to that name
        (a branch may have set any of them); an unknown name stays as it is. At most ``MAX_COMBINATIONS`` results."""
        names = {m.group(1) or m.group(2) for m in SHELL_VAR_RE.finditer(text)} - {"SUBSHELL"}
        if not names or len(names) > 4:
            return [text]
        options = {}
        for name in names:
            values = list(assigned.get(name, ()))
            if name in os.environ:
                values.append(os.environ[name])
            options[name] = values or [None]
        results = [text]
        for name, values in options.items():
            nxt = []
            for current in results:
                for value in values:
                    pattern = re.compile(r"\$(?:\{%s\}|%s(?!\w))" % (name, name))
                    nxt.append(current if value is None else pattern.sub(lambda _m, v=value: v, current))
            results = list(dict.fromkeys(nxt))[:MAX_COMBINATIONS]
        return results


def dynamic(value: str) -> bool:
    return "$" in value or "`" in value


#: An extended glob (``@(e)nv``, ``!(a)``, ``+(x)``, ``?(x)``, ``*(x)``): bash reads it as a pattern when extglob is on,
#: and the matches cannot be listed here, so what it names cannot be checked. ``$(`` is a substitution, not this.
EXTGLOB_RE = re.compile(r"(?<![$\\])[?*+@!]\(")
#: Text that changes how the shell matches globs: with it a ``*`` reaches dot files and a pattern can be an extglob.
GLOB_OPTION_RE = re.compile(
    r"\bshopt\b|\bGLOBIGNORE\b|\bBASHOPTS\b|\bsetopt\b|\bunsetopt\b|\bemulate\b|\bset\s+[-+][a-z]*[fo]\b|"
    r"\b(?:bash|sh|zsh|dash|ksh|mksh)\b[^;|&\n]*\s[-+]O\b|"
    r"\b(?:dot_?glob|globdots|ext_?glob|globstar|no_?glob|null_?glob|fail_?glob|nocaseglob|glob_?subst|rc_?expand_?param|"
    r"extended_?glob|bare_?glob_?qual|csh_?null_?glob)\b|"
    r"\*\([A-Za-z^.:/@*#]+\)", re.I)

def target_fact(S: Secrets, raw, cwd, via: str, *, forbid_dynamic: bool = False, directories: bool = False):
    """The fact for one file the call names, or None when it is not a secret. With ``forbid_dynamic`` an
    argument built by shell expansion is refused too: what it names cannot be checked."""
    from shapa.guard.facts import Fact
    raw = str(raw)
    if (forbid_dynamic and dynamic(raw)) or EXTGLOB_RE.search(raw):
        return Fact("secret.dynamic", {"via": via, "arg": raw[:120]})
    for text in expand_braces(raw):
        if S.looks_like_secret(text):
            return Fact("secret.access", {"via": via, "arg": raw[:120], "why": "by name"})
        if S.resolves_to_secret(text, cwd) or (directories and S.reference_hits(text, cwd, directories=True)):
            return Fact("secret.access", {"via": via, "arg": raw[:120], "why": "by where it points"})
    return None
