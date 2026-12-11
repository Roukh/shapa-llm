"""Shell analysis: read a command line the way a shell would, and report what it can write or run unseen.

``analyze`` returns facts (see ``facts.KNOWN``); the rules in ``assets/policy/shell.toml`` decide. It models
the wrapper forms (``env``, ``command``, ``sudo``, ``timeout``, ``nohup``, ``busybox``, package runners,
``xargs``, ``find -exec``, ``bash -c``, ``eval``), inline interpreter code (``python -c``, ``node -e``,
``perl -e`` ...), heredocs and here-strings, scripts piped into a shell or interpreter, and the forms that
write a file (redirects, ``tee``, ``sed -i``, ``awk``, ``curl -o``, ``sort -o``, ``dd of=``, ``cp``, ``mv``,
``rm`` ...). The wrapper, interpreter and writer tables are data in ``shell.toml``.

It is a static check of the text, not a sandbox: a program the agent wrote to a file and then runs opens its
own files unseen. What it cannot determine it reports (``shell.dynamic_write``, ``shell.parse_error``,
``shell.too_deep``) and the rules deny, so an unknown is never an allow. Every loop polls the budget, and the
sizes of what it will expand (braces, globs, targets, nesting) are capped.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import re
import shlex
from pathlib import Path
from urllib.parse import unquote, urlparse

from shapa.guard.args import (TAR_VALUE_OPTIONS, has_long, has_short, is_short, operands_of, option_values,
                              parse_tar_args, parse_zip_args)
from shapa.guard.cli import (Cli, FUNCTION_DEF_RE, REDEFINING, REDEFINING_ENV, env_problem, installer_problem,
                             installer_script, uv_problem)
from shapa.guard.event import PATCH_START, Event
from shapa.guard import globs
from shapa.guard.facts import Budget, Fact, inside
from shapa.guard.git import GITHUB_HTTP_TOOLS, Git, check_gh, check_github_http
from shapa.guard.files import analyze as _analyze_files, archive_names, diff_paths
from shapa.policypacks import PackError
from shapa.guard.scope import is_protected
from shapa.guard.secrets import ARG_PIECE_RE, EXTGLOB_RE, GLOB_OPTION_RE, Secrets, expand_braces as expand_secret_braces, target_fact
from shapa.guard.walkers import Walkers

QUOTED_RE = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
MAX_DEPTH = 6          # nested shell -c, eval, $( ) and find -exec levels
MAX_SEGMENTS = 20000   # commands read in one call
MAX_TARGETS = 2000     # write targets reported in one call
MAX_GLOB = 5000        # matches of one glob
#: find words that leave -delete unfiltered: depth limits and output, not a test on the file
UNFILTERED_FIND = {"-delete", "-depth", "-xdev", "-mount", "-print", "-maxdepth", "-mindepth", "-noleaf", "-ignore_readdir_race"}
MAX_BRACE = 64
MAX_TARGET_LEN = 4096
MAX_CANDIDATES = 4000  # arguments and pieces of arguments checked for a secret in one command
MAX_PROGRAM = 8000     # characters of a sed or awk program that are read
KEPT_BACKSLASH = "\x00"  # a backslash the shell keeps inside double quotes, read without it by the name checks
SEGMENT_SPLIT = {";", "&&", "||", "\n", "|", "&", "(", ")", "`"}
TWO_CHAR_OPERATORS = {"&&", "||", ">>", "<<", ">|", "&>", ">&", "<&", "<>"}
REDIRECTS = {">", ">>", ">|", "&>", "&>>", ">&", "<", "<&", "<<", "<<-", "<<<", "<>"}
WRITING = {">", ">>", ">|", "&>", "&>>", "<>"}
NO_FILE = {"-", "/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
STDIN_PATHS = ("/dev/stdin", "/dev/fd/", "/proc/self/fd/", "/proc/thread-self/fd/")  # a script read from a pipe, unseen
TRACERS = {"strace", "ltrace", "gdb", "lldb", "gcore", "pstack", "pmap", "perf", "bpftrace", "ptrace"}
ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z_0-9]*\+?=")
PATCH_ENVELOPE_RE = re.compile(r"\*\*\* Begin Patch\b.*", re.S)
WRITE_GROUP = {"rm", "rmdir", "mkdir", "touch", "tee", "truncate", "mv", "cp", "ln", "install"}
OWNERSHIP = {"chmod", "chown", "chgrp"}
COMPRESSORS = {"gzip", "gunzip", "bzip2", "bunzip2", "xz", "unxz", "zstd", "unzstd", "pigz", "unpigz"}
SEVENZIP = {"7z", "7za", "7zr", "7zz"}
EDITORS = {"ex", "vi", "vim", "nvim", "view"}
XXD_VALUE_OPTIONS = {"-c", "-g", "-l", "-s", "-o", "-n", "-cols", "-groupsize", "-seek", "-len", "-offset", "-name"}
REMOTE_SPEC_RE = re.compile(r"^(?:[\w.-]+@)?[\w.-]+::|^rsync://|^(?:[\w.-]+@)[\w.-]+:")
HELP_ONLY = (["--help"], ["--version"], ["-h"])
XARGS_VALUE_OPTIONS = {"-n", "-P", "-L", "-d", "-E", "-a", "-s", "--delimiter", "--max-args", "--max-procs",
                       "--max-lines", "--max-chars", "--eof", "--arg-file"}


class Word(str):
    """A command word as every check reads it (``"a\\.b"`` is ``a.b``), with ``raw``, the text the shell hands
    the program: sed's script needs its backslashes, since ``s/a\\/b/c/`` has an escaped delimiter."""
    raw = ""

    @classmethod
    def of(cls, chars):
        text = "".join(chars)
        word = cls(text.replace(KEPT_BACKSLASH, ""))
        word.raw = text.replace(KEPT_BACKSLASH, "\\")
        return word


class _Stop(Exception):
    def __init__(self, fact: Fact):
        self.fact = fact


def _stop(kind: str, detail: str) -> _Stop:
    return _Stop(Fact(kind, {"detail": detail}))


# --- tokenizer ---------------------------------------------------------------------------------------------------

def tokenize(command: str, budget: Budget) -> list:
    """``(value, operator)`` pairs. ``operator`` is False for a word, True for a shell operator, and "heredoc"
    for the body of a heredoc (placed before the newline that ends the line holding its ``<<``). A quoted
    ``;`` or newline is data. ``$'...'`` and ``$"..."`` fold into plain quoting so ``$'cat'`` is ``cat``. Backticks
    count as separators, so a substitution becomes its own segment."""
    out = []
    word, started, quote, ansi = [], False, None, False
    pending = []      # heredocs opened on this line: (delimiter, strip_tabs)
    expect = None     # a heredoc operator was just read: strip_tabs flag, the next word is its delimiter
    i, n = 0, len(command)

    def emit():
        nonlocal word, started, expect
        value = Word.of(word)
        if expect is not None:
            pending.append((str(value), expect))
            expect = None
        out.append((value, False))
        word, started = [], False

    while i < n:
        if not i & 255:
            budget.check()
        char = command[i]
        if quote:
            if char == quote:
                quote, ansi = None, False
            elif ansi and char == "\\":
                text, i = _ansi_escape(command, i)
                word.append(text)
                continue
            elif char == "\\" and quote == '"' and i + 1 < n:
                i += 1
                if command[i] in "$`\"\\":
                    word.append(command[i])
                elif command[i] != "\n":
                    word.extend((KEPT_BACKSLASH, command[i]))
            else:
                word.append(char)
        elif char == "$" and i + 1 < n and command[i + 1] in "'\"":
            i += 1
            quote, started, ansi = command[i], True, command[i] == "'"
        elif char in "'\"":
            quote, started = char, True
        elif char == "\\" and i + 1 < n:
            i += 1
            if command[i] != "\n":
                word.append(command[i])
                started = True
        elif char == "#" and not started:
            end = command.find("\n", i)
            i = n if end == -1 else end - 1
        elif char.isspace() or char in ";&|()<>`":
            if started:
                emit()
            if char == "\n" or char in ";&|()<>`":
                operator = char
                three = command[i:i + 3]
                if three in ("&>>", "<<<", "<<-"):
                    operator = three
                    i += 2
                elif i + 1 < n and command[i:i + 2] in TWO_CHAR_OPERATORS:
                    operator = command[i:i + 2]
                    i += 1
                if operator == "\n" and pending:
                    i = _read_heredocs(command, i + 1, pending, out, budget)
                    out.append(("\n", True))
                    pending = []
                    continue
                out.append((operator, True))
                if operator in ("<<", "<<-"):
                    expect = operator == "<<-"
        else:
            word.append(char)
            started = True
        i += 1
    if quote:
        raise _stop("shell.parse_error", "an unterminated quote")
    if started:
        emit()
    return out


ANSI_SIMPLE = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
               "\\": "\\", "'": "'", '"': '"', "?": "?"}


def _ansi_escape(text: str, i: int):
    """Decode one backslash escape of a ``$'...'`` string at ``text[i]``: (characters, index after it). Without
    this ``$'\\x2fetc'`` would read as a relative name while the shell makes it ``/etc``. A NUL ends the string
    in bash and cannot be followed faithfully, so it stops the analysis."""
    n, j = len(text), i + 1
    if j >= n:
        return "\\", j
    c = text[j]
    if c in ANSI_SIMPLE:
        return ANSI_SIMPLE[c], j + 1
    if c in "xuU" or c in "01234567":
        if c in "01234567":
            digits, base, start = "01234567", 8, j
            limit = 3
        else:
            digits, base, start = "0123456789abcdefABCDEF", 16, j + 1
            limit = {"x": 2, "u": 4, "U": 8}[c]
        end = start
        while end < n and end - start < limit and text[end] in digits:
            end += 1
        if end == start:
            return "\\" + c, j + 1
        code = int(text[start:end], base)
        if code == 0:
            raise _stop("shell.parse_error", "a NUL character inside $'...'")
        return (chr(code & 0xFF) if c not in "uU" else chr(code if code <= 0x10FFFF else 0xFFFD)), end
    if c == "c" and j + 1 < n:
        return chr(ord(text[j + 1]) & 0x1F), j + 2
    return "\\" + c, j + 1


def _read_heredocs(command: str, pos: int, pending: list, out: list, budget: Budget) -> int:
    """Consume the bodies of the heredocs opened on the line that just ended, from ``pos``; return where the
    text goes on. A body runs to its delimiter line (leading tabs ignored for ``<<-``), or to the end."""
    n = len(command)
    for delimiter, strip_tabs in pending:
        budget.check()
        body = []
        while pos < n:
            end = command.find("\n", pos)
            end = n if end == -1 else end
            line = command[pos:end]
            pos = end + 1
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
            body.append(line)
        out.append(("\n".join(body), "heredoc"))
    return pos


def extract_substitutions(command: str):
    """Replace every ``$(...)`` (balanced) and backtick span with the word ``$SUBSHELL`` (which still holds a
    ``$``, so a write target built from it is refused as dynamic) and return the inner texts, each checked as
    a command of its own. This sees through a substitution used as an argument (``cat $(echo x)``)."""
    out, inner = [], []
    i, n = 0, len(command)
    while i < n:
        char = command[i]
        if char == "`":
            end = command.find("`", i + 1)
            if end == -1:
                out.append(command[i:])
                break
            inner.append(command[i + 1:end])
            out.append("$SUBSHELL")
            i = end + 1
        elif char == "$" and i + 1 < n and command[i + 1] == "(":
            depth, cursor = 1, i + 2
            while cursor < n and depth:
                if command[cursor] == "(":
                    depth += 1
                elif command[cursor] == ")":
                    depth -= 1
                cursor += 1
            inner.append(command[i + 2:cursor - 1])
            out.append("$SUBSHELL")
            i = cursor
        else:
            out.append(char)
            i += 1
    return "".join(out), inner


BRACE_RE = re.compile(r"\{([^{}]*,[^{}]*)\}")


def expand_braces(text: str, limit: int = MAX_BRACE) -> list[str]:
    """A bare ``{a,b,c}`` expander, bounded: more than ``limit`` results is cut (the caller treats a full list as
    too large to trust)."""
    match = BRACE_RE.search(text)
    if not match:
        return [text]
    results = []
    for option in match.group(1).split(","):
        results.extend(expand_braces(text[:match.start()] + option + text[match.end():], limit))
        if len(results) >= limit:
            break
    return results[:limit]


# --- sed and awk programs ----------------------------------------------------------------------------------------

def _sed_skip(script: str, i: int, delim: str) -> int:
    """Index just past the next unescaped ``delim`` (GNU: brackets are not special)."""
    while i < len(script) and script[i] != delim:
        i += 2 if script[i] == "\\" else 1
    return i + 1


def sed_script_writes(script: str) -> bool:
    """True when a sed script has a w/W/e/r/R command or an s command with a w or e flag. Reads command
    positions only, skipping addresses, s/y operands and a/i/c text, so ``s/a/b/;s/c/end/`` or ``/end/q`` are
    not mistaken for commands. A script it cannot read to the end counts as writing."""
    if len(script) > MAX_PROGRAM:
        return True
    i, n = 0, len(script)
    while i < n:
        c = script[i]
        if c in " \t\n;{}!,+~$IM" or c.isdigit():
            i += 1
        elif c == "/":
            i = _sed_skip(script, i + 1, "/")
        elif c == "\\" and i + 1 < n:
            i = _sed_skip(script, i + 2, script[i + 1])
        elif c in "wWeRr":
            return True
        elif c in "sy":
            if i + 1 >= n or script[i + 1] in "\\\n":
                return True
            delim = script[i + 1]
            i = _sed_skip(script, _sed_skip(script, i + 2, delim), delim)
            while c == "s" and i < n and script[i] not in ";\n}":
                if script[i] in "we":
                    return True
                i += 1
        elif c in "aic":
            while i < n and script[i] != "\n":
                i += 2 if script[i] == "\\" else 1
        else:
            while i < n and script[i] not in ";\n}":
                i += 1
    return False


AWK_LITERAL = re.compile(r'"(?:\\.|[^"\\\n])*"|(^|[(,~!{;&|\n])([ \t]*)/(?:\\.|[^/\\\n])*/')
AWK_WRITE_OR_EXEC = re.compile(r"\bprintf?\b[^;{}\n]*>|(?<!\|)\|(?!\|)|\bsystem\s*\(|\bgetline\b[^;{}\n]*<")


def awk_program_writes(program: str) -> bool:
    """True when an awk program redirects output, pipes, reads with ``getline <`` or calls ``system()``. String
    and regex literals are blanked first, so ``/foo|bar/`` and ``"a>b"`` do not count. A program over
    ``MAX_PROGRAM`` characters counts as writing: the patterns are not linear on it."""
    if len(program) > MAX_PROGRAM:
        return True
    stripped = AWK_LITERAL.sub(lambda m: '""' if m.group(1) is None else m.group(1) + m.group(2) + '""', program)
    return bool(AWK_WRITE_OR_EXEC.search(stripped))


SED_LONG_OPTIONS = ("--binary", "--debug", "--expression", "--file", "--follow-symlinks", "--help", "--in-place",
                    "--line-length", "--null-data", "--posix", "--quiet", "--regexp-extended", "--sandbox", "--separate",
                    "--silent", "--unbuffered", "--version", "--zero-terminated")


def sed_parse(args):
    """GNU sed argv -> (inplace, inline scripts, files)."""
    inplace, scripts, script_file, files, i, end = False, [], False, [], 0, False
    while i < len(args):
        a = args[i]
        if end or a == "-" or not a.startswith("-"):
            files.append(a)
        elif a == "--":
            end = True
        elif a.startswith("--"):
            opt, eq, val = a.partition("=")
            matches = [o for o in SED_LONG_OPTIONS if o.startswith(opt)]
            opt = opt if opt in SED_LONG_OPTIONS else matches[0] if len(matches) == 1 else opt
            if opt == "--in-place":
                inplace = True
            elif opt in ("--expression", "--file", "--line-length"):
                if not eq:
                    i += 1
                    val = args[i] if i < len(args) else ""
                if opt == "--expression":
                    scripts.append(val)
                elif opt == "--file":
                    script_file = True
        else:
            for j in range(1, len(a)):
                c = a[j]
                if c == "i":
                    inplace = True
                    break
                if c in "efl":
                    val = a[j + 1:]
                    if not val:
                        i += 1
                        val = args[i] if i < len(args) else ""
                    if c == "e":
                        scripts.append(val)
                    elif c == "f":
                        script_file = True
                    break
        i += 1
    if not scripts and not script_file and files:
        scripts.append(files.pop(0))
    return inplace, scripts, files


AWK_ARG_SHORT = set("fvFilEe")
AWK_ARG_LONG = {"--file", "--assign", "--field-separator", "--include", "--load", "--exec", "--source"}
AWK_OPTIONAL_FILE = {"-o": "--pretty-print", "-p": "--profile", "-d": "--dump-variables"}


def awk_parse(args):
    """awk/gawk argv -> (inplace, inline programs, written files, files, loads_code)."""
    inplace, programs, writes, files, have_prog, loads, i, end = False, [], [], [], False, False, 0, False
    while i < len(args):
        a = args[i]
        if end or a == "-" or not a.startswith("-"):
            if not have_prog:
                programs.append(a)
                have_prog = True
            else:
                files.append(a)
        elif a == "--":
            end = True
        elif a.startswith("--"):
            opt, eq, val = a.partition("=")
            if opt in AWK_OPTIONAL_FILE.values():
                if eq:
                    writes.append(val)
            elif opt in AWK_ARG_LONG:
                if not eq:
                    i += 1
                    val = args[i] if i < len(args) else ""
                if opt == "--include":
                    inplace = inplace or val.startswith("inplace")
                    loads = loads or not val.startswith("inplace")
                loads = loads or opt == "--load"
                if opt in ("--file", "--exec"):
                    have_prog = True
                if opt == "--source":
                    programs.append(val)
                    have_prog = True
        else:
            c, val = a[1:2], a[2:]
            if "-" + c in AWK_OPTIONAL_FILE:
                if val:
                    writes.append(val)
            elif c in AWK_ARG_SHORT:
                if not val:
                    i += 1
                    val = args[i] if i < len(args) else ""
                if c == "i":
                    inplace = inplace or val.startswith("inplace")
                    loads = loads or not val.startswith("inplace")
                loads = loads or c == "l"
                if c in "fE":
                    have_prog = True
                if c == "e":
                    programs.append(val)
                    have_prog = True
        i += 1
    return inplace, programs, writes, [f for f in files if "=" not in f], loads


# --- the analyzer ------------------------------------------------------------------------------------------------

def _table(tables: dict, name: str):
    if name not in tables:
        raise PackError(f"shell table {name!r} is missing from the policy packs")
    return tables[name]


def _dynamic(value: str) -> bool:
    return "$" in value or "`" in value


class SecretRunners:
    """Commands that run another command with the operator's secrets in its environment, outside the sandbox
    (``shapa env run``, and whatever tools the operator names in a ``secret_runners_*`` table of a private pack). The
    command they launch gets every check it would get typed on its own, plus the list of commands that stay
    operator actions because they act on live services or the machine."""
    KEYS = {"commands", "scripts", "dir_options", "cwd_options", "operator_only", "package_managers", "publish_verbs"}

    def __init__(self, tables: dict):
        self.commands, self.scripts, self.dir_options, self.cwd_options = [], set(), set(), set()
        self.operator_only, self.package_managers, self.publish_verbs = set(), set(), set()
        for key, table in sorted(tables.items()):
            if not (key == "secret_runners" or key.startswith("secret_runners_")):
                continue
            unknown = set(table) - self.KEYS
            if unknown:
                raise PackError(f"table {key}: unknown key {sorted(unknown)[0]!r}")
            for command in table.get("commands", []):
                if not (isinstance(command, list) and command and all(isinstance(w, str) and w for w in command)):
                    raise PackError(f"table {key}: commands holds lists of words")
                self.commands.append(command)
            self.scripts |= set(table.get("scripts", []))
            self.dir_options |= set(table.get("dir_options", []))
            self.cwd_options |= set(table.get("cwd_options", []))
            self.operator_only |= set(table.get("operator_only", []))
            self.package_managers |= set(table.get("package_managers", []))
            self.publish_verbs |= set(table.get("publish_verbs", []))

    def rest(self, words: list):
        """The words after the runner's own name, or None when ``words`` is not a runner."""
        if not words:
            return None
        for command in self.commands:
            if Path(words[0]).name == command[0] and words[1:len(command)] == command[1:]:
                return words[len(command):]
        name = Path(words[0]).name
        if name in self.scripts:
            return words[1:]
        if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", name):
            rest = words[1:]
            while rest and rest[0].startswith("-") and rest[0] != "-m":
                rest = rest[1:]
            if rest and Path(rest[0]).name in self.scripts:
                return rest[1:]
        return None


class _Tables:
    def __init__(self, tables: dict):
        self.shells = set(_table(tables, "shells")["names"])
        self.keywords = set(_table(tables, "keywords")["names"])
        self.multicall = set(_table(tables, "multicall")["names"])
        self.aliases = dict(_table(tables, "aliases"))
        self.inline = {k: list(v) for k, v in _table(tables, "inline_flags").items()}
        self.interpreters = set(self.inline) | set(_table(tables, "interpreters")["names"])
        self.runners = {k: list(v) for k, v in _table(tables, "package_runners").items()}
        self.wrappers = _table(tables, "process_wrappers")
        self.data_consumers = set(_table(tables, "heredoc_data")["names"])
        self.writers = _table(tables, "writers")
        self.containers = set(_table(tables, "container_clis")["names"])
        self.secret_runners = SecretRunners(tables)

    def tool(self, word: str) -> str:
        name = Path(word).name
        return self.aliases.get(name, name)


def takes_value(option: str, value_options) -> bool:
    """The option's value is the next word: ``-u``, ``--user``, or a short cluster that ends in a value letter
    (``-nu`` for sudo: ``-u`` takes the next word, so it is not the command)."""
    if option in value_options:
        return True
    if is_short(option):
        for position, letter in enumerate(option[1:], 1):
            if "-" + letter in value_options:
                return position == len(option) - 1
    return False


def normalize_interpreter(name: str) -> str:
    match = re.fullmatch(r"(python|perl)(\d[\w.]*)?", name)
    return match.group(1) if match else name


class _Scan:
    def __init__(self, event: Event, budget: Budget):
        self.event = event
        self.budget = budget
        self.t = _Tables(budget.tables)
        self.facts: list[Fact] = []
        self.roots = event.roots
        self.home = str(Path.home().resolve())
        self.segments = 0
        self.targets = 0
        self.sec = Secrets(budget.tables)
        self.assigned: dict[str, list[str]] = {}  # every value the command gives a variable, for the secret checks
        self.candidates = 0
        self.walk = Walkers(self)
        self._git = None
        self._cli = None
        self.segment_env: list[str] = []   # variables assigned in front of the command being read
        self.lock_runs = None              # a tool that must be the whole command ran in this command line
        self.lock_redefines = None         # ... and something in it redefines what a command runs
        self.aliases: dict = {}   # a path this command line makes (a link, a moved directory) -> what it stands for
        self.pending_find = None  # the find whose names the next command in a pipeline reads
        self.pending_feed = None  # (name, args, cwd) of the command whose output the next one reads
        self.indirect_defs = False  # a function, alias, eval or source is in the command line: what a later word runs is unknown
        self.stdin_given = False  # the command being read has a redirect, here-document or process substitution on stdin

    # -- facts -------------------------------------------------------------------------------------------------

    def dynamic(self, raw: str, via: str, why: str) -> None:
        self.facts.append(Fact("shell.dynamic_write", {"raw": raw, "via": via, "why": why}))

    def writer_program(self, tool: str, detail: str) -> None:
        self.facts.append(Fact("shell.writer_program", {"tool": tool, "detail": detail}))

    def repo_write(self, key: str, args: list) -> bool:
        """A command that rewrites files of the checkout without naming them (``git apply``, a formatter's write flag): one
        ``shell.repo_write`` fact when the pack's ``orchestrator_writers`` row for *key* says these arguments write. True when
        *key* has a row."""
        spec = (self.budget.tables.get("orchestrator_writers") or {}).get(key)
        if not isinstance(spec, dict):
            return False
        flags = [str(getattr(a, "raw", a)) for a in args if str(getattr(a, "raw", a)).startswith("-")]
        has = lambda wanted: any(f == w or f.startswith(w + "=") for f in flags for w in wanted)  # noqa: E731
        if has(spec["write"]) if "write" in spec else not has(spec.get("read", ())):
            self.facts.append(Fact("shell.repo_write", {"tool": key, "detail": f"{key} rewrites files of the checkout"}))
        return True

    def repo_writers(self, name: str, args: list) -> None:
        raw = [str(getattr(a, "raw", a)) for a in args]
        if normalize_interpreter(name) == "python" and raw[:1] == ["-m"] and len(raw) > 1:
            name, raw = raw[1], raw[2:]
        sub = next((a for a in raw if not a.startswith("-")), "")
        for key in (f"{name} {sub}", name):
            if self.repo_write(key, raw):
                return

    def write(self, raw, cwd, via: str, *, create: bool = True, recursive: bool = False, removal: bool = False,
              extract: bool = False) -> None:
        raw = str(raw)
        self.budget.check()
        self.targets += 1
        if self.targets > MAX_TARGETS:
            raise _stop("shell.too_deep", f"more than {MAX_TARGETS} write targets")
        if not raw:
            return self.dynamic(raw, via, "an empty path")
        if len(raw) > MAX_TARGET_LEN or "\0" in raw:
            return self.dynamic(raw[:80], via, "an unusable path")
        variants = [raw]
        if "{" in raw and "," in raw:
            expanded = expand_braces(raw)
            if len(expanded) >= MAX_BRACE:
                return self.dynamic(raw[:80], via, "a brace expansion that is too large")
            variants += [v for v in expanded if v != raw]
        for variant in variants:
            self._write_one(variant, cwd, via, create, recursive, removal, extract)

    def _write_one(self, raw: str, cwd, via: str, create: bool, recursive: bool, removal: bool = False,
                   extract: bool = False) -> None:
        if _dynamic(raw):
            return self.dynamic(raw, via, "shell expansion")
        if cwd is None and not raw.startswith(("/", "~")):
            return self.dynamic(raw, via, "the working directory is not known here")
        found = target_fact(self.sec, raw, cwd, via)
        if found:
            self.facts.append(found)
        expanded = os.path.expanduser(raw)
        path = str((Path(expanded) if os.path.isabs(expanded) else Path(cwd) / expanded).resolve())
        root_delete = recursive and (path in ("/", self.home) or path in self.roots)
        candidates = [path]
        if glob.has_magic(path) and inside(path, self.roots):
            if len(path) > MAX_TARGET_LEN // 2:
                return self.dynamic(raw[:80], via, "a glob that is too long")
            matches = globs.expand(path, limit=MAX_GLOB)
            if len(matches) >= MAX_GLOB:
                return self.dynamic(raw[:80], via, "a glob with too many matches")
            candidates += [str(Path(m).resolve()) for m in matches]
        if self.aliases:
            candidates += [str(v) for v in self.aliased(Path(path))[1:]]
        for candidate in candidates:
            self.budget.check()
            if removal:
                self.facts.append(Fact("delete.target", {"path": candidate, "whole": recursive, "via": via}))
            self.facts.append(Fact("shell.write", {
                "path": candidate, "raw": raw, "via": via, "create": create, "recursive": recursive,
                "root_delete": bool(root_delete and candidate == path),
                # an extraction directory counts as holding every member the archive may write into it
                "protected": is_protected(candidate, self.event.protected, ancestors=recursive or not create or extract)}))

    # -- command lines -----------------------------------------------------------------------------------------

    def command(self, text: str, cwd, depth: int):
        """Read one command line; return the working directory it leaves (None when it cannot be known)."""
        if depth > MAX_DEPTH:
            raise _stop("shell.too_deep", f"nested more than {MAX_DEPTH} levels")
        self.budget.check()
        bare = QUOTED_OR_ARITHMETIC_RE.sub(" ", text)
        extglob = EXTGLOB_RE.search(bare)
        if extglob:  # the tokenizer reads the parentheses as syntax, so an extended glob is looked for here, in each text
            self.facts.append(Fact("secret.dynamic", {"via": "shell", "arg": bare[max(0, extglob.start() - 20):extglob.end() + 20]}))
        if INDIRECT_RE.search(text) or FUNCTION_DEF_RE.search(bare):
            self.indirect_defs = True
        text, inner = extract_substitutions(text)
        for body in inner:
            self.command(body, cwd, depth + 1)
        segments, separators = [[]], []
        for value, operator in tokenize(text, self.budget):
            if operator is True and value in SEGMENT_SPLIT:
                segments.append([])
                separators.append(value)
            else:
                segments[-1].append((value, operator))
        cdpath = "CDPATH" in text
        saved = (self.lock_runs, self.lock_redefines)
        unquoted = QUOTED_RE.sub("", text)  # a function written inside a quoted argument defines nothing here
        self.lock_runs, self.lock_redefines = None, ("a function definition" if FUNCTION_DEF_RE.search(unquoted) else None)
        for index, segment in enumerate(segments):
            if not segment:
                continue
            self.segments += 1
            if self.segments > MAX_SEGMENTS:
                raise _stop("shell.too_deep", f"more than {MAX_SEGMENTS} commands")
            self.budget.check()
            cwd = self.segment(segment, separators[index - 1] if index else None,
                               separators[index] if index < len(separators) else None, cwd, depth, cdpath)
        if self.lock_runs and self.lock_redefines:
            self.facts.append(Fact("cli.refused", {
                "cli": self.lock_runs, "why": f"it runs outside the sandbox, so it cannot share a command line with "
                                              f"{self.lock_redefines}, which could change what it runs; make it the whole command"}))
        self.lock_runs, self.lock_redefines = saved
        return cwd

    def prefixes(self, words: list, cwd):
        """Strip assignments, ``command``/``env``/``builtin``, keywords, ``xargs`` and process wrappers. Returns
        (words, effective cwd, xargs replace strings or None when not via xargs)."""
        t = self.t
        effective, replace, via_xargs = cwd, set(), False
        while words:
            self.budget.check()
            name = Path(words[0]).name
            if ASSIGNMENT_RE.match(words[0]):
                count = 1  # a run of assignments is dropped in one slice, not one pop(0) each
                while count < len(words) and ASSIGNMENT_RE.match(words[count]):
                    count += 1
                for word in words[:count]:
                    self.assign(word)
                    self.segment_env.append(word.partition("=")[0].rstrip("+"))
                del words[:count]
            elif name in ("command", "env", "builtin"):
                words.pop(0)
                while words and words[0].startswith("-"):
                    option = words.pop(0)
                    if option.startswith("--"):
                        key, equals, value = option.partition("=")
                        if key in ("--unset", "--chdir", "--split-string") and not equals and words:
                            value = words.pop(0)
                        if key == "--chdir":
                            effective = self.chdir(value, effective)
                        elif key == "--split-string":
                            words[:0] = self.split(value)
                        continue
                    for position, letter in enumerate(option[1:], 1):  # a cluster such as -iu NAME or -iS 'bash -c'
                        if letter in "uCS":
                            value = option[position + 1:] or (words.pop(0) if words else "")
                            if letter == "C":
                                effective = self.chdir(value, effective)
                            elif letter == "S":
                                words[:0] = self.split(value)
                            break
            elif words[0] == "function" and len(words) > 1:
                del words[:2]  # ``function NAME { body }``: the body is read as the commands it holds
            elif words[0] in t.keywords:
                words.pop(0)
            elif name == "parallel":
                via_xargs = True
                words.pop(0)
                while words and words[0].startswith("-") and words[0] != "--":
                    option = words.pop(0)
                    if option in ("-j", "-n", "-N", "-S", "-a", "--jobs", "--max-args", "--sshlogin", "--arg-file") and words:
                        words.pop(0)
                for marker in (":::", "::::"):
                    if marker in words:
                        del words[words.index(marker):]
                replace.add("{}")
            elif name == "xargs":
                via_xargs = True
                words.pop(0)
                while words and words[0].startswith("-") and words[0] != "--":
                    option = words.pop(0)
                    if option in XARGS_VALUE_OPTIONS and words:
                        value = words.pop(0)
                        if option in ("-a", "--arg-file"):  # the file whose lines become the arguments is read
                            self.secret(value, effective, "xargs", forbid_dynamic=True)
                    elif option.startswith("--arg-file="):
                        self.secret(option.partition("=")[2], effective, "xargs", forbid_dynamic=True)
                    elif option == "-I" and words:
                        replace.add(words.pop(0))
                    elif option.startswith("-I") and len(option) > 2:
                        replace.add(option[2:])
                    elif option.startswith("-i"):
                        replace.add(option[2:] or "{}")
                    elif option.startswith("--replace"):
                        replace.add(option.partition("=")[2] or "{}")
                if words and words[0] == "--":
                    words.pop(0)
            else:
                stripped = self.strip_wrappers(words)
                if stripped == words:
                    break
                words = stripped
        return self.strip_wrappers(words), effective, (replace if via_xargs else None)

    def assign(self, word: str) -> None:
        key, _, value = word.partition("=")
        self.assigned.setdefault(key.rstrip("+"), []).append(value)

    def split(self, text: str) -> list:
        try:
            return shlex.split(text)
        except ValueError:
            raise _stop("shell.parse_error", "an env -S argument that cannot be parsed")

    def chdir(self, target: str, cwd):
        if cwd is None or _dynamic(target):
            return None
        joined = (Path(os.path.expanduser(target)) if os.path.isabs(os.path.expanduser(target))
                  else Path(cwd) / os.path.expanduser(target))
        if self.sec.proc_chain(joined, links=True):
            # /proc/<pid>/root and fd/N are links: resolved, the directory is somewhere the path no longer says, so
            # the spelled path is kept (names below it are then read as /proc names) or, when even that is gone, unknown
            plain = os.path.normpath(str(joined))
            return plain if plain.startswith("/proc/") else None
        return str(joined.resolve())

    def strip_wrappers(self, words: list) -> list:
        """A multicall-binary or package-runner or process-wrapper prefix reduced to the command it launches."""
        t = self.t
        words = list(words)
        changed = True
        while words and changed:
            changed = False
            name = Path(words[0]).name
            if name in t.multicall and len(words) > 1 and not words[1].startswith("-"):
                words, changed = words[1:], True
                continue
            if name in t.wrappers:
                spec = t.wrappers[name]
                rest = list(words[1:])
                while rest and rest[0].startswith("-") and rest[0] != "--":
                    option = rest.pop(0)
                    if takes_value(option, spec["value_options"]) and rest:
                        rest.pop(0)
                if rest and rest[0] == "--":
                    rest.pop(0)
                words, changed = rest[spec["positionals"]:], True
                continue
            if name in t.runners:
                required = t.runners[name]
                rest = words[1:]
                if not required:
                    while rest and rest[0].startswith("-"):
                        rest.pop(0)
                    words, changed = rest, True
                else:
                    skip = 0
                    while skip < len(rest) and rest[skip].startswith("-"):
                        skip += 1
                    if skip < len(rest) and rest[skip] in required:
                        words, changed = rest[skip + 1:], True
        return words

    def inline_flag(self, name: str, args: list):
        """The flag that hands this interpreter its program on the command line, or None."""
        normalized = normalize_interpreter(name)
        flags = self.t.inline.get(normalized, [])
        singles = {f[1] for f in flags if len(f) == 2 and f.startswith("-")}
        for arg in args:
            for flag in flags:
                if arg == flag or (flag.startswith("--") and arg.startswith(flag + "=")):
                    return flag
            if normalized == "perl":
                singles = set("epn")
            if singles and is_short(arg):
                for char in arg[1:]:
                    if not char.isalpha():
                        break
                    if char in singles:
                        return "-" + char
        if name == "deno" and args[:1] == ["eval"]:
            return "eval"
        if normalized in ("sqlite3", "duckdb"):  # the SQL is a positional word; what reads or writes files or runs a shell is looked for
            for arg in args:
                if arg in ("-cmd", "-init", "-c"):
                    return arg
                if SQL_FILE_ACCESS_RE.search(arg):
                    return "SQL"
        return None

    def segment(self, segment: list, preceding, following, cwd, depth: int, cdpath: bool):
        words, bodies = [], []
        heredoc = herestring = procsub = stdin_redirected = False
        stdin_file = None
        feeding, self.pending_find = self.pending_find, None
        fed_by, self.pending_feed = self.pending_feed, None
        index = 0
        while index < len(segment):
            value, operator = segment[index]
            index += 1
            if operator == "heredoc":
                bodies.append(value)
            elif operator is True and value in REDIRECTS:
                if words and words[-1].isdigit():
                    words.pop()
                target = None
                if index < len(segment) and segment[index][1] is False:
                    target = segment[index][0]
                    index += 1
                heredoc = heredoc or value in ("<<", "<<-")
                herestring = herestring or value == "<<<"
                stdin_redirected = stdin_redirected or value in ("<", "<<", "<<-", "<<<", "<&", "<>")
                if value == "<" and target is not None:
                    stdin_file = target
                if target is None:
                    procsub = procsub or (value == "<" and index >= len(segment) and following == "(")
                    continue
                writes = value in WRITING or (value == ">&" and not target.isdigit() and target != "-")
                if writes and target not in NO_FILE:
                    self.write(target, cwd, "a redirect")
                elif value in ("<", "<&", "<>") and not target.isdigit() and target != "-":
                    self.secret(target, cwd, "a redirect", forbid_dynamic=True)
            elif operator is False:
                words.append(value)
        original_first = next((w for w in words if not ASSIGNMENT_RE.match(w)), "")
        for position, word in enumerate(words):  # a tracer is also a wrapper: look before the wrappers are stripped
            if Path(word).name in TRACERS:
                why = self.process_reader(Path(word).name, words[position + 1:])
                if why:
                    self.facts.append(Fact("secret.access", {"via": Path(word).name, "arg": " ".join(words[position + 1:])[:120], "why": why}))
        self.segment_env = []
        self.stdin_given = bool(stdin_redirected or procsub or heredoc or herestring)
        words, effective, replace = self.prefixes(words, cwd)
        t = self.t
        if any(key in REDEFINING_ENV for key in self.segment_env):
            self.lock_redefines = self.lock_redefines or "a change to PATH or another variable that decides what runs"
        if not words:
            for body in bodies:
                self.command(body, effective, depth + 1)
            return cwd
        name, args = t.tool(words[0]), words[1:]
        if t.secret_runners.commands or t.secret_runners.scripts:
            handled = self.secret_runner(words, effective, depth)
            if handled is not None:
                return cwd
        if following == "|":
            self.pending_feed = (name, args, effective)
        base = Path(words[0]).name
        if _dynamic(base) or (glob.has_magic(base) and base not in ("[", "[[")):
            self.facts.append(Fact("shell.dynamic_command", {"raw": words[0][:80]}))
            return cwd
        if name == "alias" and any("=" in a and ALIAS_SENSITIVE_RE.search(a) for a in args):
            # a later word of this command line may stand for git push or another command this check refuses
            self.facts.append(Fact("shell.dynamic_command", {"raw": f"alias {args[0][:60]}"}))
        if words[0] in REDEFINING or name in REDEFINING:
            self.lock_redefines = self.lock_redefines or f"`{words[0]}`"
        self.cli.check(words, effective, original_first, self.segment_env)
        self.system_commands(words, args, effective)
        if name in ("export", "declare", "local", "readonly", "typeset"):
            for arg in args:
                if ASSIGNMENT_RE.match(arg):
                    self.assign(arg)
        self.secret_args(name, words[0], args, effective)
        self.walkers(name, args, effective, (feeding, fed_by if preceding == "|" else None), preceding,
                     stdin_redirected, replace is not None)
        sourcing = words[0] in (".", "source")
        shellish = name in t.shells or normalize_interpreter(name) in t.interpreters
        if (shellish or sourcing) and (heredoc or herestring):
            self.facts.append(Fact("shell.heredoc_interpreter", {"interpreter": name or words[0]}))
        elif bodies and name not in t.data_consumers:
            for body in bodies:
                self.command(body, effective, depth + 1)
        if (shellish or sourcing) and (procsub or any(a.startswith(STDIN_PATHS) for a in args)):
            self.facts.append(Fact("shell.piped_script", {"interpreter": name or words[0]}))
        if name == "eval":
            return self.command(" ".join(args), effective, depth + 1)
        if name in ("cd", "pushd", "popd"):
            return self.change_dir(name, args, effective, cdpath)
        if name in t.shells:
            self.shell_command(name, args, effective, depth, preceding)
            return cwd
        if args in HELP_ONLY:
            return cwd
        self.repo_writers(name, args)
        if shellish:
            self.installers(name, args, effective, replace)  # python -m pip install --user
            self.python_archive(name, args, effective)
            flag = self.inline_flag(name, args)
            if flag:
                self.facts.append(Fact("shell.inline_code", {"interpreter": name, "flag": flag}))
            elif self.interactive(args, preceding):
                self.facts.append(Fact("shell.interactive", {"interpreter": name}))
            if preceding == "|" and not any(not a.startswith("-") for a in args):
                self.facts.append(Fact("shell.piped_script", {"interpreter": name}))
            if normalize_interpreter(name) == "perl" and has_short(args, "i", "IMmCDdFVxE"):
                self.targets_of(operands_of(args, "IMmCDdFVxE")[1:], effective, "perl -i", replace, True)
            if normalize_interpreter(name) == "ruby" and has_short(args, "i", "IrCEeFKWxl0"):
                self.targets_of(operands_of(args, "IrCEeFKWxl0")[1:], effective, "ruby -i", replace, True)
            return cwd
        if name == "find":
            self.find(args, effective, depth, following)
            return cwd
        if name in t.containers:
            self.installers(name, args, effective, replace)
            self.container(args, effective)
            return cwd
        if name == "git":
            self.git.check(args, effective, fed=replace is not None)
        elif name == "gh":
            if replace is not None:
                self.git.op("gh", "unknown_ref", "xargs or parallel adds arguments from its input, so the call is not known")
            check_gh(self.git, args)
        elif name in GITHUB_HTTP_TOOLS:
            check_github_http(self.git, name, args)
        elif name == "patch":
            self.patch_command(args, effective, stdin_file, bodies)
        self.writers(name, args, effective, replace)
        return cwd

    def secret_runner(self, words: list, cwd, depth: int):
        """A command that runs another with the operator's secrets: its directory options must stay in scope, the
        command it launches is read like any other (from the directory ``--cwd`` names), and the ones that act on live
        services or the machine are refused. True when handled, None when ``words`` is not a runner."""
        rules = self.t.secret_runners
        rest = rules.rest(words)
        if rest is None:
            return None
        rest, index, run_cwd, label = list(rest), 0, cwd, "env run"
        while index < len(rest):
            arg = rest[index]
            if arg == "--":
                break
            option, equals, value = arg.partition("=")
            if option in rules.dir_options:
                used = 1 if equals else 2
                if not equals:
                    value = rest[index + 1] if index + 1 < len(rest) else ""
                self.write(value, cwd, f"{label} {option}", create=False)
                if option in rules.cwd_options:
                    run_cwd = self.chdir(value, cwd)
                del rest[index:index + used]
                continue
            index += 1
        if rest[:1] == ["--"]:
            rest = rest[1:]
        final = self.strip_wrappers(list(rest))
        layers = {Path(word).name for word in rest[:len(rest) - len(final) + (1 if final else 0)]}
        refused = sorted(layers & rules.operator_only)
        if not refused and final and Path(final[0]).name in rules.package_managers and final[1:2] and final[1] in rules.publish_verbs:
            refused = [Path(final[0]).name]
        if refused:
            self.facts.append(Fact("cli.refused", {
                "cli": label, "why": f"it runs {', '.join(refused)} outside the sandbox with the operator's secrets; deploy, "
                                     "publish, database, git and host-admin commands are operator actions (stop a dev server "
                                     "with the harness's task tool, not kill)"}))
        if rest:
            self.command(shlex.join(rest), run_cwd, depth + 1)
        return True

    def walkers(self, name: str, args: list, cwd, feeders, preceding, stdin_redirected: bool, via_xargs: bool) -> None:
        """The commands that read a whole directory, or take the names of what they read from standard input."""
        walk = self.walk
        if name in ("fd", "fdfind") and any(a in ("-x", "-X", "--exec", "--exec-batch") or a.startswith(("--exec=", "--exec-batch=", "-x", "-X"))
                                            for a in args):
            walk.list_file(name, "runs a command on the files it finds, which cannot be seen here; use `find -exec`, "
                                 "which this check reads")
        if name in self.sec.grep_family:
            walk.grep(name, args, cwd)
        else:
            walk.archive_and_copy(name, args, cwd)
        if via_xargs or walk.reads_names_from_stdin(name, args):
            walk.reader_after_find(name, *feeders, preceding, stdin_redirected, via_xargs)

    def system_commands(self, words: list, args: list, cwd) -> None:
        """The installer of a shapa checkout and ``uv tool`` run outside the sandbox: only reviewed code, only shapa."""
        options = args[:args.index("--")] if "--" in args else args
        if any(a in ("--help", "--version") for a in options):
            return
        script = installer_script(words, cwd)
        if script is not None:
            problem = env_problem(self) or installer_problem(self, script)
            if problem:
                self.facts.append(Fact("cli.refused", {
                    "cli": "installer", "why": f"the installer runs outside the sandbox, so it only runs reviewed code: {problem}"}))
        if Path(words[0]).name == "uv" and args[:1] == ["tool"]:
            rest = [a for a in args[1:] if not a.startswith("-")]
            if rest[:1] in (["install"], ["upgrade"]):
                problem = env_problem(self) or uv_problem(self, args[1:], cwd)
                if problem:
                    self.facts.append(Fact("cli.refused", {"cli": "uv tool", "why": problem}))

    @property
    def cli(self) -> Cli:
        if self._cli is None:
            self._cli = Cli(self)
        return self._cli

    @property
    def git(self) -> Git:
        if self._git is None:
            self._git = Git(self)
        return self._git

    def container(self, args: list, cwd) -> None:
        """A bind mount (-v SRC:DST, --volume, --mount type=bind,source=SRC) gives the container the same reach
        as the agent has on SRC, so a host SRC is written like any other path."""
        index = 0
        while index < len(args):
            arg = args[index]
            index += 1
            volume = mount = None
            if arg == "--env-file" or arg.startswith("--env-file="):
                value = arg.split("=", 1)[1] if "=" in arg else (args[index] if index < len(args) else "")
                index += 0 if "=" in arg else 1
                self.secret(value, cwd, "a docker env file", forbid_dynamic=True)
            elif arg in ("-v", "--volume"):
                volume = args[index] if index < len(args) else None
                index += 1
            elif arg.startswith("--volume="):
                volume = arg.split("=", 1)[1]
            elif arg == "--mount":
                mount = args[index] if index < len(args) else None
                index += 1
            elif arg.startswith("--mount="):
                mount = arg.split("=", 1)[1]
            elif arg.startswith("-v") and len(arg) > 2 and arg[2] != "=":
                volume = arg[2:]
            elif is_short(arg) and arg[1:].isalpha() and arg.endswith("v"):  # a cluster such as -itv SRC:DST
                volume = args[index] if index < len(args) else None
                index += 1
            if volume is not None:
                self.bind_source(volume.split(":")[0] if ":" in volume else None, volume, cwd)
            if mount is not None:
                fields = {}
                for part in mount.split(","):
                    key, _, value = part.partition("=")
                    fields[key.strip()] = value
                if _dynamic(mount):
                    self.dynamic(mount[:80], "a docker mount", "shell expansion")
                elif fields.get("type", "volume") == "bind":
                    self.bind_source(fields.get("source") or fields.get("src"), mount, cwd)

    def bind_source(self, source, whole: str, cwd) -> None:
        if _dynamic(whole):
            return self.dynamic(whole[:80], "a docker mount", "shell expansion")
        if source and (source.startswith(("/", "./", "../", "~")) or re.match(r"^[A-Za-z]:[\\/]", source)):
            self.write(source, cwd, "a docker bind mount", create=True)

    # -- secrets -----------------------------------------------------------------------------------------------

    def secret(self, arg, cwd, via: str, *, forbid_dynamic: bool = False) -> None:
        found = target_fact(self.sec, arg, cwd, via, forbid_dynamic=forbid_dynamic)
        if found:
            self.facts.append(found)

    def count(self, n: int = 1) -> None:
        self.candidates += n
        if self.candidates > MAX_CANDIDATES:
            raise _stop("shell.too_deep", f"more than {MAX_CANDIDATES} arguments to check for secret files")
        self.budget.check()

    def secret_args(self, name: str, command: str, args: list, cwd) -> None:
        """The arguments of a command, as the files it reads or sends, and as paths of any kind."""
        sec = self.sec
        if len(args) > MAX_CANDIDATES:
            raise _stop("shell.too_deep", f"more than {MAX_CANDIDATES} arguments to check for secret files")
        if name in sec.file_touching or command in (".", "source"):
            for arg in self.file_operands(name, args):
                self.count()
                self.secret(arg, cwd, name, forbid_dynamic=True)
        if name in sec.upload:
            for arg in args:
                self.count()
                for candidate in (arg, arg.rpartition("@")[2], arg.partition("=")[2]):
                    if candidate is not arg and _dynamic(candidate) and "@" in arg:
                        self.facts.append(Fact("secret.dynamic", {"via": name, "arg": arg[:120]}))
                    else:
                        self.secret(candidate, cwd, name)
        for arg in args:
            self.path_secrets(arg, cwd, name, directories=name not in sec.dir_exempt)
        if name == "dd":
            for arg in args:
                if arg.startswith("if="):
                    self.secret(arg[3:], cwd, "dd", forbid_dynamic=True)
        reason = self.process_reader(name, args)
        if reason:
            self.facts.append(Fact("secret.access", {"via": name, "arg": " ".join(args)[:120], "why": reason}))

    def process_reader(self, name: str, args: list):
        """A command that shows what another process holds: ``ps`` with BSD's ``e`` (the environment after each
        command), and a debugger or tracer attached to a running process."""
        if name == "ps":
            skip = False
            for arg in args:
                if skip:
                    skip = False
                elif arg.startswith("-"):
                    skip = arg in ("-p", "-o", "-C", "-u", "-U", "-G", "-g", "-t", "-s", "-q", "--pid", "--sort", "--format")
                elif arg.isalpha() and "e" in arg and set(arg) <= set("aAcCeEfFhHjlLmMnNOopqrSsTuUvVwWxXyZ"):
                    return "prints the environment of the processes it lists"
        if name in ("strace", "ltrace", "gdb", "lldb", "gcore", "pstack", "pmap", "perf", "bpftrace", "ptrace"):
            if (any(a == "-p" or a.startswith("--pid") or (a.startswith("-p") and a[2:3].isdigit()) or a == "attach"
                    for a in args)
                    or name in ("gcore", "pstack")):
                return "attaches to a running process, whose memory and environment it can read"
        return None

    def file_operands(self, name: str, args: list) -> list:
        """The files a file-touching command names. The program of sed and awk and the pattern of grep are text,
        not files (``awk '{print $1}'`` holds a ``$`` that is no expansion); a script or pattern file is."""
        raw = [getattr(a, "raw", a) for a in args]
        if name in ("sed", "gsed"):
            inplace, scripts, files = sed_parse(raw)
            return files + option_values(args, "f", ("file",), "efl")
        if name in ("awk", "gawk", "mawk", "nawk"):
            inplace, programs, writes, files, loads = awk_parse(raw)
            return files + writes + option_values(args, "f", ("file",), "fvFilEe")
        grep = name in self.sec.grep_family
        operands, pattern_given, index = [], False, 0
        while index < len(args):
            arg = args[index]
            index += 1
            if arg == "--":
                operands.extend(args[index:])
                break
            if arg.startswith("-") and len(arg) > 1:
                if not grep:
                    continue
                if arg in ("-f", "--file"):  # a file of patterns: read like any file
                    pattern_given = True
                    if index < len(args):
                        operands.append(args[index])
                        index += 1
                elif arg.startswith("--file="):
                    pattern_given = True
                    operands.append(arg.split("=", 1)[1])
                elif arg in ("-e", "--regexp"):
                    pattern_given = True
                    index += 1
                elif arg.startswith("--regexp="):
                    pattern_given = True
                elif arg in self.sec.grep_value_flags:  # --glob, --exclude and the like: a filter, not a file
                    index += 1
                continue
            operands.append(arg)
        if grep and not pattern_given and operands:
            operands = operands[1:]  # the first operand is the pattern
        return operands

    def path_secrets(self, arg: str, cwd, via: str, *, directories: bool) -> None:
        """Any argument that is, or holds a path-shaped piece that is, a secret file by location: the home
        credential files, the device token, the harness credential files; and, for a command that might open
        everything under it, a directory holding them or above them. A piece is an option's value, a quoted path,
        an ``@file``, a ``file:`` URI."""
        sec = self.sec
        for text in expand_secret_braces(arg):
            pieces = {piece for piece in ARG_PIECE_RE.split(text) if piece}
            if re.match(r"-[A-Za-z].", text):
                pieces.add(text[2:])
            for candidate, whole in [(text, True), *[(piece, False) for piece in pieces - {text}]]:
                self.count()
                if candidate.lower().startswith("file:"):
                    candidate = unquote(urlparse(candidate).path)
                options = sec.expand_vars(candidate, self.assigned) if _dynamic(candidate) else [candidate]
                for option in options:
                    if _dynamic(option):
                        tail = option.rstrip("/").rpartition("/")[2]
                        lowered = option.rstrip("/").lower()
                        if (sec.is_token_name(tail) or sec.is_secret_name(tail) or sec.proc_dynamic(option)
                                or tail.lower() in sec.dynamic_names or lowered.endswith(sec.dynamic_suffixes)):
                            self.facts.append(Fact("secret.dynamic", {"via": via, "arg": arg[:120]}))
                        continue
                    tail_name = option.rstrip("/").rpartition("/")[2]
                    if directories and via not in sec.file_touching and via not in sec.upload and (
                            sec.is_secret_name(tail_name) or sec.is_token_name(tail_name)):
                        # a command the checks do not model, handed a secret file's name: it may open it
                        self.facts.append(Fact("secret.access", {"via": via, "arg": arg[:120], "why": "by name"}))
                        return
                    if cwd is None and not os.path.isabs(os.path.expanduser(option)):
                        # the directory it is read from is unknown: a name that is a secret by itself is refused
                        tail = option.rstrip("/").rpartition("/")[2]
                        if sec.is_token_name(tail) or sec.is_secret_name(tail) or tail.lower() in sec.dynamic_names:
                            self.facts.append(Fact("secret.dynamic", {"via": via, "arg": arg[:120]}))
                        continue
                    if sec.reference_hits(option, cwd, directories=directories, match_glob=whole):
                        self.facts.append(Fact("secret.access", {"via": via, "arg": arg[:120], "why": "by where it points"}))
                        return

    def change_dir(self, name: str, args: list, cwd, cdpath: bool):
        if name == "popd" or "-" in args:
            return None
        target = next((a for a in args if not a.startswith(("-", "+"))), "~" if name == "cd" else None)
        if target is None or (cdpath and not os.path.isabs(os.path.expanduser(target))):
            return None
        return self.chdir(target, cwd)

    def shell_command(self, name: str, args: list, cwd, depth: int, preceding) -> None:
        for index, arg in enumerate(args[:-1]):
            if arg.startswith("-") and not arg.startswith("--") and "c" in arg:
                self.command(args[index + 1], cwd, depth + 1)
                return
        if preceding == "|" and not any(not a.startswith("-") for a in args):
            self.facts.append(Fact("shell.piped_script", {"interpreter": name}))
        elif self.interactive(args, preceding):
            self.facts.append(Fact("shell.interactive", {"interpreter": name}))

    def interactive(self, args: list, preceding) -> bool:
        """A shell or interpreter given no script, no inline program and no input reads its commands from the terminal:
        in a harness that gives the agent one, everything typed after this call bypasses the guard."""
        return preceding != "|" and not self.stdin_given and not any(not a.startswith("-") for a in args)

    # -- writers -----------------------------------------------------------------------------------------------

    def targets_of(self, targets, cwd, via: str, replace, inplace: bool = False, **kw) -> None:
        """Report write targets; when the command runs under xargs, names it reads from stdin make them unknown."""
        targets = [t for t in targets if t and t not in NO_FILE]
        if replace is not None and inplace and (not replace or any(r in a for r in replace for a in targets)):
            self.dynamic(via, via, "the names come from xargs")
        for target in targets:
            self.write(target, cwd, via, **kw)

    INSTALL_TARGET_OPTIONS = {"--target", "-t", "--prefix", "--root", "--install-dir", "--global-folder", "--cache-dir",
                              "--root-user-action"}

    def installers(self, name: str, args: list, cwd, replace) -> bool:
        """Package installers, remote copies and persistence the shell tables do not cover: the directories an install
        writes into (``--target``, ``--prefix``, ``--user``, ``-g``), the local end of ``scp`` and ``docker cp``, a crontab,
        a user service. True when ``name`` was one of them."""
        base = Path(name).name
        words = list(args)
        if re.fullmatch(r"python[\d.]*", base) and words[:2] == ["-m", "pip"]:
            base, words = "pip", words[2:]
        if base in ("pip", "pip3", "pipx", "uv", "npm", "pnpm", "yarn", "bun", "cargo", "gem", "composer", "go"):
            for index, word in enumerate(words):
                option, equals, value = word.partition("=")
                if option in self.INSTALL_TARGET_OPTIONS:
                    value = value or (words[index + 1] if index + 1 < len(words) else "")
                    if value:
                        self.write(value, cwd, f"{base} {option}", create=True)
                elif len(word) > 2 and word.startswith("-t") and not word.startswith("--"):
                    self.write(word[2:], cwd, f"{base} -t", create=True)
                elif word in ("--user", "--user-install"):
                    self.write("~/.local/lib", cwd, f"{base} {word}", create=True)
                elif word in ("-g", "--global") and base in ("npm", "pnpm", "yarn", "bun"):
                    self.write("~/.local/lib/node_modules", cwd, f"{base} {word}", create=True)
            return True
        if base == "scp" or (base in ("docker", "podman", "nerdctl") and words[:1] == ["cp"]):
            operands = [a for a in (words[1:] if base != "scp" else words) if not a.startswith("-")]
            local = operands[-1] if len(operands) >= 2 else None
            if local and not (base == "scp" and REMOTE_SPEC_RE.match(local)) and not (base != "scp" and ":" in local.split("/")[0]):
                self.write(local, cwd, base, create=True)
            return True
        if base == "crontab":
            if not any(a in ("-l", "-V", "--help") for a in words):
                self.writer_program("crontab", "a crontab runs commands later, outside the sandbox and this check; the operator edits it.")
            return True
        if base == "systemctl" and "--user" in words:
            verbs = {"enable", "disable", "start", "restart", "reload", "edit", "link", "mask", "unmask", "daemon-reload", "reenable",
                     "set-environment", "import-environment", "preset", "revert", "add-wants", "add-requires", "reload-or-restart"}
            if any(a in verbs for a in words):
                self.writer_program("systemctl", "a user service runs outside the sandbox and this check; the operator manages it.")
            return True
        return False

    def writers(self, name: str, args: list, cwd, replace) -> None:
        raw = [getattr(a, "raw", a) for a in args]
        t = self.t
        if self.installers(name, raw, cwd, replace):
            return
        if name in ("sed", "gsed"):
            inplace, scripts, files = sed_parse(raw)
            if any(sed_script_writes(s) for s in scripts):
                self.writer_program("sed", "its w, W, e, r and R commands and s///w and s///e write, read or run "
                                           "outside the checked targets; use a redirect or cp instead.")
            if inplace:
                self.targets_of(files, cwd, "sed -i", replace, True)
            return
        if name in ("awk", "gawk", "mawk", "nawk"):
            inplace, programs, writes, files, loads = awk_parse(raw)
            if loads or any(awk_program_writes(p) for p in programs):
                self.writer_program("awk", "output redirection, pipes, getline < file, system() and loaded "
                                           "libraries cannot be checked; write the output with a shell redirect instead.")
            self.targets_of(writes + (files if inplace else []), cwd, "awk", replace, inplace)
            return
        if name == "dd":
            for arg in args:
                if arg.startswith("of="):
                    self.targets_of([arg[3:]], cwd, "dd", replace, True)
            return
        if name in t.writers:
            self.table_writer(name, t.writers[name], args, cwd, replace)
            return
        if self.archive_writers(name, raw, cwd, replace):
            return
        if name in ("shred", "unlink"):
            self.targets_of([a for a in args if not a.startswith("-")], cwd, name, replace, True, create=False, removal=True)
            return
        if name in OWNERSHIP:
            self.targets_of([a for a in args if not a.startswith("-")], cwd, name, replace, True, create=False)
            return
        if name in WRITE_GROUP:
            self.write_group(name, args, cwd, replace)

    def archive_writers(self, name: str, args: list, cwd, replace) -> bool:
        """Compressors, archivers, an extraction directory, ``xxd -r``, an editor in batch mode and ``rsync``: the files
        and directories they create or change when they are given no output option. True when ``name`` is one of them."""
        found, inplace, extract = [], False, False
        if name in COMPRESSORS:
            values, inplace = "SoTBM", True
            output = option_values(args, "o", ("output",), values) if name.startswith(("zstd", "unzstd")) else []
            if output:
                found = output
            elif not (has_short(args, "ctl", values) or any(has_long(args, o, 3) for o in ("stdout", "to-stdout", "test", "list"))):
                found = operands_of(args, values)
        elif name in ("tar", "bsdtar"):
            mode, archive_file, members, info = parse_tar_args(args, bsd=name == "bsdtar")
            if mode == "extract":
                if has_short(args, "P", TAR_VALUE_OPTIONS) or has_long(args, "absolute-names"):
                    self.writer_program(name, f"{name} -P writes the absolute file names stored in the archive, which this check "
                                              "cannot see; extract without -P into a directory inside the workspace.")
                elif not info["stdout"]:
                    found = [info["directory"] or "."] + option_values(args, "", ("one-top-level",), TAR_VALUE_OPTIONS)
                    extract = True
                    self.extraction(name, archive_file, members, info["directory"], cwd)
            elif mode in ("create", "append"):
                found = [archive_file]
        elif name == "zip":
            found = parse_zip_args(args)[3][:1]
        elif name == "unzip":
            letters, directory, index, positional = "", None, 0, []
            while index < len(args):
                arg = args[index]
                index += 1
                if arg == "--":
                    break
                if not arg.startswith("-"):
                    positional.append(arg)
                if is_short(arg):
                    for position, char in enumerate(arg[1:], 1):
                        if char == "d":
                            directory = arg[position + 1:] or (args[index] if index < len(args) else "")
                            index += 0 if arg[position + 1:] else 1
                            break
                        letters += char
            found = [] if any(c in letters for c in "lpctvzZ") else [directory or "."]
            extract = bool(found)
            if extract:
                self.extraction(name, positional[0] if positional else None, positional[1:], directory, cwd)
        elif name in SEVENZIP:
            words = operands_of(args)
            if words[:1] in (["a"], ["u"]) and len(words) > 1:
                found = [words[1]]
            elif words[:1] in (["x"], ["e"]) and "-so" not in args:
                found = [a[2:] for a in args if a.startswith("-o") and len(a) > 2] or ["."]
                extract = True
                self.extraction(name, None, words[2:], found[0] if found != ["."] else None, cwd)
        elif name == "cpio":
            values = "CDEFHIMOR"
            if has_short(args, "o", values) or has_long(args, "create"):
                found += option_values(args, "OF", ("file",), values)
            if has_short(args, "p", values) or has_long(args, "pass-through"):
                found += operands_of(args, values)[-1:]
            if has_short(args, "i", values) or has_long(args, "extract"):
                found += option_values(args, "D", ("directory",), values) or ["."]
                extract = True
                self.extraction(name, None, [], (option_values(args, "D", ("directory",), values) or [None])[0], cwd)
        elif name == "jar":
            cluster = (args[0] if args else "").lstrip("-")
            if "x" in cluster and not any(c in cluster for c in "ctu"):
                archive = args[1] if "f" in cluster and len(args) > 1 else None
                self.extraction(name, archive, args[2:] if archive else [], None, cwd)
        elif name == "xxd":  # its options are not getopt's (`-ps` is `-p`), so only the exact ones take a value
            operands, index = [], 0
            while index < len(args):
                arg = args[index]
                index += 1
                if arg in XXD_VALUE_OPTIONS:
                    index += 1
                elif arg == "-" or not arg.startswith("-"):
                    operands.append(arg)
            found = operands[1:2]
        elif name in EDITORS:
            values = "cSuUiwWtT"
            if any(a in ("-e", "-E", "-es", "-Es", "-s", "--headless") for a in args) or has_short(args, "eE", values) or name == "ex":
                found = [a for a in operands_of(args, values) if not a.startswith("+")]
        elif name == "rsync":
            positional = [a for a in args if not a.startswith("-")]
            found = [positional[-1]] if positional and not REMOTE_SPEC_RE.match(positional[-1]) else []
            if found and any(a.startswith(("--delete", "--remove-source", "--del")) for a in args):
                self.write(found[0], cwd, "rsync --delete", create=False, recursive=True, removal=True)
            if found:
                trees = any(a in ("--archive", "--recursive") or (is_short(a) and any(c in a[1:] for c in "ar")) for a in args) or any(
                    p.endswith("/") for p in positional[:-1])
                self.landing_in_directory(name, [p for p in positional[:-1] if not REMOTE_SPEC_RE.match(p)] + positional[-1:], None, cwd,
                                          recursive=trees)
        else:
            return False
        self.targets_of(found, cwd, name, replace, inplace, create=True, extract=extract)
        return True

    def table_writer(self, name: str, spec: dict, args: list, cwd, replace) -> None:
        letters = spec.get("value_letters", "")
        found = option_values(args, spec.get("short", ""), spec.get("long", []), letters) \
            if "short" in spec or "long" in spec else []
        flagged = ("flag_targets" in spec and has_short(args, spec["flag_targets"], letters)) or any(
            has_long(args, full, 8) for full in spec.get("flag_long", []))
        if flagged and not has_long(args, "output-dir", 8):
            found.append(".")
        if "operand" in spec:
            operands = operands_of(args, letters)
            if spec["operand"] == "last":
                if len(operands) >= spec.get("min_operands", 1):
                    found.append(operands[-1])
            else:
                found += operands[spec["operand"]:spec["operand"] + 1]
        if not found and "default" in spec:
            found = [spec["default"]]
        self.targets_of(found, cwd, name, replace, name in ("tee", "sponge"))

    def write_group(self, name: str, args: list, cwd, replace) -> None:
        """cp, mv, ln, install, rm, rmdir, mkdir, touch, truncate, tee: the paths they create, change or remove."""
        paths, options, end_options, destination, skip = [], [], False, None, False
        for arg in args:
            if skip:
                skip = False
                if options[-1] in ("-t", "--target-directory"):
                    destination = arg
            elif arg == "--" and not end_options:
                end_options = True
            elif arg.startswith("-") and not end_options:
                options.append(arg)
                if arg in ("-t", "--target-directory", "-s", "--size", "-r", "--reference", "-d", "--date", "-m", "--mode"):
                    skip = (name in ("cp", "mv", "ln", "install") and arg in ("-t", "--target-directory")
                            or name == "truncate" and arg in ("-s", "--size", "-r", "--reference")
                            or name == "touch" and arg in ("-r", "--reference", "-d", "--date")
                            or name == "mkdir" and arg in ("-m", "--mode"))
                if name in ("cp", "mv", "ln", "install") and (
                        arg.startswith("--target-directory=") or arg.startswith("-t") and len(arg) > 2):
                    destination = arg.split("=", 1)[1] if arg.startswith("--") else arg[2:]
            else:
                paths.append(arg)
        install_dirs = name == "install" and any(o == "--directory" or (is_short(o) and "d" in o[1:]) for o in options)
        if name == "ln":
            symbolic = any(o == "--symbolic" or (is_short(o) and "s" in o[1:]) for o in options)
            self.link_sources(paths if destination else paths[:-1], destination or (paths[-1] if paths else ""), cwd, symbolic)
            if symbolic and len(paths) >= 2 and not destination:
                self.alias(paths[0], paths[-1], cwd, symbolic=True)
        if name == "mv" and len(paths) >= 2 and not destination:
            self.alias(paths[0], paths[-1], cwd)
        if name in ("cp", "mv", "ln", "install") and not install_dirs:
            copies_trees = any(o in ("--recursive", "--archive", "--no-target-directory") or (is_short(o) and any(c in o[1:] for c in "rRaT"))
                               for o in options) or any(p.endswith(("/.", "/")) for p in (paths if destination else paths[:-1]))
            self.landing_in_directory(name, paths, destination, cwd, recursive=copies_trees and name in ("cp", "mv"))
        if name == "cp":
            paths = [destination] if destination else paths[-1:]
        elif name in ("ln", "install") and len(paths) > 1 and not install_dirs:
            paths = [destination] if destination else paths[-1:]
        elif destination:
            paths.append(destination)
        recursive = name == "rm" and any(
            o == "--recursive" or not o.startswith("--") and any(c in o[1:] for c in "rR") for o in options)
        if replace is not None:
            self.stdin_names(name, paths, destination, replace)
        for position, path in enumerate(paths):
            create = name not in ("rm", "rmdir") and (name != "mv" or position == len(paths) - 1)
            self.write(path, cwd, name, create=create, recursive=recursive, removal=name in ("rm", "truncate"))

    def python_archive(self, name: str, args: list, cwd) -> None:
        """``python -m zipfile -e A DIR`` and ``python -m tarfile -e A DIR`` extract; ``-c A FILES`` writes A."""
        if not re.fullmatch(r"python[\d.]*", Path(name).name) or args[:1] != ["-m"] or args[1:2] not in (["zipfile"], ["tarfile"]):
            return
        rest = args[2:]
        operands = [a for a in rest if not a.startswith("-")]
        if any(a in ("-e", "--extract") for a in rest) and operands:
            self.extraction(f"{name} -m {args[1]}", operands[0], [], operands[1] if len(operands) > 1 else None, cwd)
        elif any(a in ("-c", "--create") for a in rest) and operands:
            self.write(operands[0], cwd, f"{name} -m {args[1]}", create=True)

    def written_here(self, path: str) -> bool:
        """This command line writes ``path`` (a redirect, a download, a copy): a file that is missing now may exist when a
        later word of the same line reads it."""
        return any(f.kind == "shell.write" and f.attrs.get("path") == path for f in self.facts)

    #: Names probed under the destination of a recursive copy: the source's content is not read, so any member could be one
    #: of these files; a protected directory (a harness config dir, git hooks, refs) holds a class for at least one.
    LANDING_PROBES = ("settings.json", "settings.local.json", "hooks/x", "hooks.json", "config.toml", "config", "mcp.json",
                      "tasks.json", "pre-commit", "HEAD", "x")

    def landing_in_directory(self, name: str, paths: list, destination, cwd, recursive: bool = False) -> None:
        """``cp a .claude/``, ``mv a .claude``, ``install -t .claude a``: when the destination is a directory (named with
        ``-t``, ending in a slash, or one that exists) each source lands in it under its own name, and that name is
        what a protected-path rule must see."""
        sources = paths if destination else paths[:-1]
        target = destination or (paths[-1] if len(paths) > 1 else None)
        if not target or not sources or _dynamic(target) or cwd is None:
            return
        if recursive:
            for probe in self.LANDING_PROBES:
                self.write(os.path.join(target, probe), cwd, name, create=True)
        expanded = os.path.expanduser(target)
        absolute = Path(expanded) if os.path.isabs(expanded) else Path(cwd) / expanded
        if not (destination or target.endswith("/") or absolute.is_dir()):
            return
        for source in sources:
            base = os.path.basename(source.rstrip("/"))
            if base and not _dynamic(base) and base not in (".", ".."):
                self.write(os.path.join(target, base), cwd, name, create=True)

    def extraction(self, name: str, archive, members: list, directory, cwd) -> None:
        """What an extraction writes: the member names when the command line lists them, else the archive's own list
        when this check can read it. When it cannot, an extraction into a directory that holds the launch root could
        create any file there (a hook configuration, a git hook), so it is refused."""
        base = directory or "."
        if members:
            for member in members:
                if not _dynamic(member):
                    self.write(os.path.join(base, member), cwd, name, create=True)
                else:
                    self.dynamic(name, member, "an extraction member built by shell expansion")
            return
        names = None
        if archive and not _dynamic(archive) and cwd is not None:
            path = os.path.expanduser(archive)
            path = path if os.path.isabs(path) else os.path.join(cwd, path)
            names = archive_names(path)
            if names is None and not os.path.lexists(path) and not self.written_here(path):
                return  # an archive that is not there is not extracted: the tool fails and writes nothing
        if names is not None:
            for member in names:
                self.write(os.path.join(base, member), cwd, name, create=True)
            return
        if cwd is None or _dynamic(base):
            return self.dynamic(name, name, "the extraction directory is not known here")
        expanded = os.path.expanduser(base)
        target = (Path(expanded) if os.path.isabs(expanded) else Path(cwd) / expanded).resolve()
        if any(Path(root) == target or target in Path(root).parents for root in self.roots):
            self.dynamic(name, name, "the archive's file list cannot be read here, and it is extracted into the workspace root")

    def patch_command(self, args: list, cwd, stdin_file, bodies: list) -> None:
        """``patch``: the files its diff names, from ``-i FILE``, the redirected file or a here-document; a diff this
        check cannot read is refused."""
        strip, files_named = 0, []
        index, operands = 0, []
        while index < len(args):
            arg = args[index]
            index += 1
            if arg in ("-i", "--input") and index < len(args):
                files_named.append(args[index])
                index += 1
            elif arg.startswith("--input="):
                files_named.append(arg.partition("=")[2])
            elif arg.startswith("-i") and len(arg) > 2 and not arg.startswith("--"):
                files_named.append(arg[2:])
            elif arg.startswith("-p") and arg[2:].isdigit():
                strip = int(arg[2:])
            elif arg in ("-p", "--strip") and index < len(args) and args[index].isdigit():
                strip = int(args[index])
                index += 1
            elif arg.startswith("--strip=") and arg[8:].isdigit():
                strip = int(arg[8:])
            elif arg in ("-d", "-o", "-r", "--directory", "--output", "--reject-file") and index < len(args):
                self.write(args[index], cwd, f"patch {arg}", create=True)
                index += 1
            elif not arg.startswith("-"):
                operands.append(arg)
        if stdin_file:
            files_named.append(stdin_file)
        texts = list(bodies)
        for item in files_named:
            if _dynamic(item) or cwd is None:
                return self.dynamic("patch", item, "the diff is named by shell expansion")
            path = os.path.expanduser(item)
            full = path if os.path.isabs(path) else os.path.join(cwd, path)
            try:
                with open(full, encoding="utf-8", errors="replace") as handle:
                    texts.append(handle.read(1024 * 1024))
            except FileNotFoundError:
                if self.written_here(full):
                    return self.dynamic("patch", item, "the diff is written in this command line, so it cannot be read here")
            except OSError:
                return self.dynamic("patch", item, "the diff cannot be read here")
        if not texts and not files_named:
            return self.dynamic("patch", "patch", "no diff is named, so what it changes cannot be read")
        for text in texts:
            for name in diff_paths(text, strip):
                self.write(name, cwd, "patch (a file the diff names)", create=True)
        for operand in operands[:1]:
            self.write(operand, cwd, "patch", create=True)

    def alias(self, source: str, destination: str, cwd, symbolic: bool = False) -> None:
        """``ln -s SOURCE DESTINATION`` or ``mv SOURCE DESTINATION``: later in the same command line DESTINATION stands for
        SOURCE, which is read though it does not exist under that name yet."""
        if cwd is None or _dynamic(source) or _dynamic(destination) or len(self.aliases) > 200:
            return
        try:
            target = Path(os.path.expanduser(destination))
            target = (target if target.is_absolute() else Path(cwd) / target).resolve()
            origin = Path(os.path.expanduser(source))
            base = target.parent if symbolic else Path(cwd)
            origin = (origin if origin.is_absolute() else base / origin).resolve()
        except (OSError, ValueError, RuntimeError):
            return
        if target.is_dir():
            target = target / origin.name
        self.aliases[target] = origin

    def aliased(self, path: Path) -> list:
        """``path`` and what it stands for through the aliases made so far."""
        found = [path]
        for key, origin in self.aliases.items():
            if path == key or key in path.parents:
                found.append(origin / path.relative_to(key))
        return found

    def link_sources(self, sources: list, destination: str, cwd, symbolic: bool) -> None:
        """What a link points at counts as written: a link to a place outside the workspace lets a later write
        in the same command (``ln -s /etc x; cp f x/y``) land there, and a hard link IS the other file. A
        symbolic link's target is read from the link's own directory, so both readings are checked."""
        via = "ln (the target of the link)"
        for source in sources:
            if symbolic and destination and not os.path.isabs(source) and not _dynamic(source):
                for base in (os.path.dirname(destination) or ".", destination):
                    self.write(os.path.join(base, source), cwd, via, create=False)
            else:
                self.write(source, cwd, via, create=False)

    def stdin_names(self, name: str, paths: list, destination, replace: set) -> None:
        """Under ``xargs`` the names on stdin are appended to the command (or fill a placeholder), so what they
        name is unknown. cp, ln and install only read them when a target directory is fixed."""
        used = not replace or any(r in p for r in replace for p in paths)
        if not used:
            return
        if name in ("cp", "ln", "install"):
            last = paths[-1] if paths else ""
            if replace and not any(r in last for r in replace):
                return
            if not replace and destination:
                return
        self.dynamic(name, name, "the names come from xargs")

    # -- find --------------------------------------------------------------------------------------------------

    def find_exec_removes(self, args: list) -> bool:
        """An ``-exec``, ``-execdir``, ``-ok`` or ``-okdir`` that runs a command that removes files."""
        for position, arg in enumerate(args):
            if arg in ("-exec", "-execdir", "-ok", "-okdir") and position + 1 < len(args):
                if Path(args[position + 1]).name in REMOVING_COMMANDS:
                    return True
        return False

    def find_matches(self, tests: list, roots: list, cwd) -> list:
        """The files a deleting ``find`` reaches, by walking the start points and applying the name, path, type and depth
        tests this check reads (the rest of the expression only narrows it further). Directories that are rebuilt on demand
        are skipped here as the deletion count skips them. At most ``MAX_FIND_MATCHES`` are returned."""
        if cwd is None:
            return []
        filters = _find_filters(tests)
        exempt = set((self.budget.tables.get("protect") or {}).get("exempt_dirs", []))
        found, seen = [], 0
        for root in roots:
            if _dynamic(root):
                continue
            expanded = os.path.expanduser(root)
            top = Path(expanded) if os.path.isabs(expanded) else Path(cwd) / expanded
            base_depth = len(top.parts)
            for directory, dirs, names in os.walk(top, followlinks=False):
                self.budget.check()
                dirs[:] = [d for d in dirs if d not in exempt]
                level = len(Path(directory).parts) - base_depth
                if filters["maxdepth"] is not None and level >= filters["maxdepth"]:
                    dirs[:] = []
                entries = [(n, False) for n in names] + ([(d, True) for d in dirs] if "d" in filters["types"] else [])
                for name, is_dir in entries:
                    seen += 1
                    if seen > MAX_FIND_ENTRIES:
                        return found
                    if filters["types"] and ("d" if is_dir else "f") not in filters["types"] and not (
                            not is_dir and "l" in filters["types"]):
                        continue
                    if level + 1 < filters["mindepth"]:
                        continue
                    full = os.path.join(directory, name)
                    if not filters["all"]:
                        if any(not fnmatch.fnmatchcase(name, p) for p in filters["names"]):
                            continue
                        if any(not fnmatch.fnmatchcase(name.lower(), p) for p in filters["inames"]):
                            continue
                        if any(not fnmatch.fnmatchcase(full, p) for p in filters["paths"]):
                            continue
                    found.append(full)
                    if len(found) >= MAX_FIND_MATCHES:
                        return found
        return found

    def find(self, args: list, cwd, depth: int, following=None) -> None:
        exposure, acting = self.walk.find(args, cwd)
        # -printf prints whatever its format says (an escape can spell any name), not the names the find walks
        if following == "|" and not acting and not any(a in ("-printf", "-fprintf") for a in args):
            self.pending_find = exposure
        i = 0
        while i < len(args) and (args[i] in ("-H", "-L", "-P") or args[i].startswith("-O")):
            i += 1
        if args[i:i + 1] == ["-D"]:
            i += 2
        roots = []
        while i < len(args) and not args[i].startswith("-") and args[i] not in ("(", "!", ")"):
            roots.append(args[i])
            i += 1
        roots = roots or ["."]
        actions = ("-exec", "-execdir", "-ok", "-okdir", "-delete")
        mutates = any(a in actions for a in args)
        if any(a.startswith("-files0-from") for a in args):
            if mutates:
                self.dynamic("find", "find", "its starting points come from a file")
        for position, arg in enumerate(args):
            if arg in ("-fprint", "-fprint0", "-fls", "-fprintf") and position + 1 < len(args):
                self.write(args[position + 1], cwd, arg)
        if mutates:
            # no test before -delete: it removes every file below the start points
            everything = "-delete" in args and all(a in UNFILTERED_FIND or a.isdigit() for a in args[i:])
            for root in roots:
                self.write(root, cwd, "find", create=False, recursive="-delete" in args,
                           removal=everything)
            if "-delete" in args or self.find_exec_removes(args):
                for match in self.find_matches(args[i:], roots, cwd):
                    self.facts.append(Fact("delete.target", {"path": match, "whole": False, "via": "find"}))
        position = 0
        while position < len(args):
            if args[position] in ("-exec", "-execdir", "-ok", "-okdir"):
                end = position + 1
                while end < len(args) and args[end] not in (";", "+"):
                    end += 1
                inner = ["__FOUND__" if a == "{}" else a for a in args[position + 1:end]]
                if inner:
                    self.command(shlex.join(inner), cwd, depth + 1)
                position = end
            position += 1


# The gap after a separator excludes a newline: a newline is itself a separator, so the last one before the word starts
# the same match, and `\s*` from every newline of a long blank run re-reads the rest of it (quadratic, and a running regex
# cannot be stopped by the deadline).
INDIRECT_RE = re.compile(r"(?:^|[;&|\n({`])[^\S\n]*(?:(?:builtin|command|exec)\s+)?(?:alias|unalias|eval|source|function)\b|(?:^|[;&|\n({`])[^\S\n]*\.\s+\S")
ALIAS_SENSITIVE_RE = re.compile(r"\b(git|gh|hub|push|merge|rm|curl|wget|sudo|shapa|docker|kubectl|ssh|scp|rsync|npm|pip)\b", re.I)
REMOVING_COMMANDS = {"rm", "unlink", "shred", "rmdir", "truncate"}
MAX_FIND_MATCHES = 1000
MAX_FIND_ENTRIES = 60000


def _find_filters(tests: list) -> dict:
    """The name, path, type and depth tests of a find expression this check can apply. Anything else (an ``-o``, a
    parenthesis, a time or size test) is left out, so the count is the larger one: a find that deletes is counted as
    deleting at least what the filters it can read let through."""
    filters = {"names": [], "inames": [], "paths": [], "types": set(), "maxdepth": None, "mindepth": 0, "all": False}
    if any(a in ("-o", "-or", "(", "\\(", "!", "-not") for a in tests):
        filters["all"] = True
    k = 0
    while k < len(tests):
        test = tests[k]
        value = tests[k + 1] if k + 1 < len(tests) else ""
        if test == "-name":
            filters["names"].append(value)
        elif test == "-iname":
            filters["inames"].append(value.lower())
        elif test in ("-path", "-wholename", "-ipath"):
            filters["paths"].append(value)
        elif test == "-type":
            filters["types"] |= set(value.split(","))
        elif test == "-maxdepth" and value.isdigit():
            filters["maxdepth"] = int(value)
        elif test == "-mindepth" and value.isdigit():
            filters["mindepth"] = int(value)
        else:
            k += 1
            continue
        k += 2
    return filters


#: SQL for sqlite3 and duckdb that reads or writes files, loads code or runs a shell.
SQL_FILE_ACCESS_RE = re.compile(
    r"readfile|writefile|load_extension|fts3_tokenizer|(?:^|[\s;])\.(?:shell|system|read|import|output|once|load|open|backup|restore|save|dump)\b|"
    r"read_(?:csv|text|blob|parquet|json|ndjson|xlsx)|\b(?:copy|attach|install|load|export)\b", re.I)
#: Quoted text and arithmetic expansions: parentheses in them are no glob.
QUOTED_OR_ARITHMETIC_RE = re.compile(r"\$\(\(.*?\)\)|'[^']*'|\"(?:[^\"\\]|\\.)*\"", re.S)


def analyze(event: Event, budget: Budget) -> list[Fact]:
    scan = _Scan(event, budget)
    scan.sec.hidden_globs = bool(GLOB_OPTION_RE.search(event.command or ""))
    try:
        scan.command(event.command or "", event.cwd, 0)
    except _Stop as stop:
        scan.facts.append(stop.fact)
    if PATCH_START in (event.command or ""):
        for envelope in PATCH_ENVELOPE_RE.findall(event.command):
            scan.facts.extend(_analyze_files(_patch_event(event, envelope), budget))
    return scan.facts


def _patch_event(event: Event, patch: str) -> Event:
    return Event(event.harness, event.tool, "write", event.cwd, event.roots, patch=patch, session=event.session)
