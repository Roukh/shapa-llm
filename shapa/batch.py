"""``shapa batch FILE``: run a file of shapa commands, one per line, in this process.

A sandboxed helper cannot write to another repo's wiki, so it writes the changes it wants as a file of shapa
commands and the orchestrator, whose sandbox lets a command that starts with ``shapa`` through, runs the file. That
makes this command the one door from an untrusted file to the operator's tools, so the file is untrusted input and
the policy is an ALLOWLIST of exact command shapes, not a filter of bad input:

- a command is a line, and runs on while a quote is still open (a quoted body may span lines, as in a shell; a
  backslash before a line break is refused, the command is numbered by its first line, a quote open at the end of
  the file refuses it, and one command is at most 64 KB); it is ``shapa`` followed by arguments, parsed by ``shlex``
  and run through ``cli.main`` in this process: no shell, no expansion and no other program;
- the file must mean the same to a shell as to this parser, so an operator (``; & | < > ( )``), a command
  substitution or variable (``$``, a backtick) outside single quotes, a ``#`` that starts a word, or a control
  character is refused;
- a line must be one of the shapes in ``ALLOWED`` (``row add|edit|rm|link|tag``, ``ledger add|edit|close|release``,
  ``scope add|drop`` of a rule or memory, ``classify`` with ``--no-model`` or ``--dry-run``, ``learn dismiss``,
  ``save`` of a note type): the options of each
  are listed in full and compared as exact tokens, so no abbreviation, ``--opt=value`` spelling or option placed
  before the verb reaches a command the table did not name; ``--cwd`` and ``--root`` must lie inside a registered
  wiki's checkout; a reserved tag (stage, skill, workflow, serial, rank, repo, the learning loop's) is refused
  wherever it sits; ``--verify``, ``--supersedes`` and every option that reads a path are in no shape; a
  ``ledger close`` runs with ``--no-verify`` added, so a stored verify command (a shell) never runs;
- a line that names a stored record (``row edit|rm|tag|link``, ``scope add|drop``, ``ledger edit|close|release``,
  ``learn dismiss``) is refused when that record, looked up by id in the wikis the line can reach, holds ``stage:0``
  or ``stage-proposed:0``: the baseline is the operator's to change;
- the whole file is read and checked before any line runs, and one refused line refuses the file.

A failing line is reported and the run goes on unless ``--stop-on-error``. Exit 0 when every line ran clean, 1 when a
line failed, 2 when the file or a line was refused.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shlex
import sqlite3
import stat
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from shapa import config, db, redact, registry

MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_COMMAND_BYTES = 64 * 1024
COMMAND_SHOWN = 120
OUTPUT_SHOWN = 2000
PUNCTUATION = set("();<>|&")

#: Commands the operator keeps to themselves. The allowlist below already refuses them (and every other command
#: it does not name); this set only gives the refusal its clearer message.
OPERATOR_NAMES = frozenset((
    "stage skill workflow doc policy connect harness remote env tool maintain update upgrade init hierarchy repo "
    "batch hook lifecycle commit serve mcp serial heartbeat").split())


class Refused(Exception):
    """A line (or the file) that may not run, with the reason."""


@dataclass
class Command:
    number: int
    text: str
    argv: list[str]


@dataclass
class Result:
    command: Command
    code: int
    output: str = ""


@dataclass
class Report:
    file: str
    dry_run: bool
    commands: list[Command] = field(default_factory=list)
    results: list[Result] = field(default_factory=list)
    refused: list[tuple[int, str, str]] = field(default_factory=list)  # (line, shown text, reason)
    skipped: int = 0


def read_file(path: str) -> str:
    """The text of *path*: a regular file, never a symlink, under the size limit, UTF-8."""
    try:
        before = os.lstat(path)
    except OSError as error:
        raise Refused(f"cannot read {path}: {error.strerror or error}")
    if stat.S_ISLNK(before.st_mode):
        raise Refused(f"{path} is a symlink")
    if not stat.S_ISREG(before.st_mode):
        raise Refused(f"{path} is not a regular file")
    try:
        # O_NOFOLLOW closes the gap between the check and the open; O_NONBLOCK keeps a FIFO swapped in from
        # blocking the open, and the fstat below then refuses it.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise Refused(f"cannot read {path}: {error.strerror or error}")
    with os.fdopen(fd, "rb") as handle:
        after = os.fstat(handle.fileno())
        if not stat.S_ISREG(after.st_mode):
            raise Refused(f"{path} is not a regular file")
        if after.st_size >= MAX_FILE_BYTES:
            raise Refused(f"{path} is {after.st_size} bytes; the limit is {MAX_FILE_BYTES - 1}")
        data = handle.read(MAX_FILE_BYTES)
    if len(data) >= MAX_FILE_BYTES:
        raise Refused(f"{path} is larger than {MAX_FILE_BYTES - 1} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused(f"{path} is not UTF-8 text")


def _walk(text: str, state: str | None = None, strict: bool = True) -> str | None:
    """Walk *text* the way a shell tracks quotes (shlex's POSIX mode does the same) from quote *state* (None, ``'`` or
    ``"``) and return the quote still open at its end. With *strict*, refuse what a shell would read differently from
    shlex; without it, only follow the quotes, so the file reader and the check can never disagree about where a
    quoted string ends."""
    word_start = state is None
    index = 0
    while index < len(text):
        char = text[index]
        if state == "'":
            if char == "'":
                state = None
        elif state == '"':
            if char == "\\" and text[index + 1:index + 2] in ('"', "\\"):
                index += 1
            elif char == "\\" and strict and text[index + 1:index + 2] == "\n":
                raise Refused("a backslash before a line break inside double quotes (a shell drops both; write the "
                              "break itself, or use single quotes)")
            elif char == '"':
                state = None
            elif char in "$`" and strict:
                raise Refused("a `$` or backtick outside single quotes (no expansion happens here; quote it with '...')")
        else:
            if char == "\\":
                if strict and text[index + 1:index + 2] == "\n":
                    raise Refused("a backslash at the end of a line (a line continuation; a command ends at its line "
                                  "break unless a quote is open)")
                index += 2
                word_start = False
                continue
            if char in "'\"":
                state = char
            elif not strict:
                pass
            elif char == "\n":
                raise Refused("a line break outside quotes (one shapa command per line; only a quoted string may span lines)")
            elif char in "$`":
                raise Refused("a `$` or backtick outside single quotes (no expansion happens here; quote it with '...')")
            elif char in PUNCTUATION:
                raise Refused(f"the shell operator `{char}` (one shapa command per line, no chaining or redirects)")
            elif char == "#" and word_start:
                raise Refused("a `#` that starts a word (a comment line starts with # alone)")
        word_start = state is None and char in " \t"
        index += 1
    if strict and state is not None:
        raise Refused("an unterminated quote")
    return state


def _scan(line: str) -> None:
    _walk(line)


@dataclass(frozen=True)
class Shape:
    """One command shape the batch allows: its positionals and the exact options it takes.

    An option is accepted only when its whole name is listed, so argparse's habit of completing a prefix never
    sees a token this table did not name, and an option before the verb cannot change which verb is checked.
    """

    positionals: tuple[int, int | None] = (0, 0)
    choices: dict = field(default_factory=dict)  # positional index -> allowed words
    values: dict = field(default_factory=dict)  # option -> allowed words, or None for any text
    repeat: frozenset = frozenset()  # options that may be given more than once
    flags: frozenset = frozenset()
    tags: frozenset = frozenset()  # options whose value is a tag (or a comma list of them)
    tag_positionals_from: int | None = None
    path_option: str = "--cwd"  # the option that names the directory the command works from
    required: frozenset = frozenset()  # options the command cannot run without (argparse says so too)
    one_of: frozenset = frozenset()  # at least one of these flags must be given
    append: tuple = ()  # arguments the batch adds after the file's own
    targets: tuple = ()  # positional indexes that name a stored record
    targets_from: int | None = None  # ... and every positional from this index on
    target_pattern: str | None = None  # a record id must match this, for a shape meant for some kinds only
    scope_option: str = "--scope"  # the option that picks the wiki
    default_scope: str | None = None  # the wiki the command uses when that option is absent (None: any in scope)
    scope_family: bool = False  # positionals 1 and 2 are a scope family and its value


SCOPES = ("repo", "global")
ROW_KINDS = ("M", "R", "I", "m", "r", "i")
LEDGER_KINDS = ("F", "J", "T", "f", "j", "t", "human_task", "agent_task")
LINK_RELATIONS = tuple(rel for rel in db.LINK_RELS if rel != "supersedes")
SAVE_TYPES = ("memory", "rule", "issue", "decision", "idea", "human_task", "agent_task")
SCOPE_FAMILIES = {"action": db.ACTION_PREFIX, "service": db.SERVICE_PREFIX, "folder": db.FOLDER_PREFIX}
ROW_ID = re.compile(r"[RrMm][0-9]+")

#: The command shapes wiki cleanup needs, and nothing else: a (command, verb) pair, or (command, None) for a
#: command with no verb. Everything not here is refused.
ALLOWED: dict[tuple[str, str | None], Shape] = {
    ("row", "add"): Shape(
        (2, 2), {0: ROW_KINDS},
        {"--body": None, "--scope": SCOPES, "--tag": None, "--about": None, "--alias": None},
        repeat=frozenset({"--tag", "--about"}), tags=frozenset({"--tag"}), required=frozenset({"--scope"})),
    ("row", "edit"): Shape(
        (1, 1), values={"--summary": None, "--body": None, "--alias": None, "--scope": SCOPES}, targets=(0,)),
    ("row", "rm"): Shape((1, None), values={"--scope": SCOPES}, targets_from=0),
    ("row", "link"): Shape((3, 3), {1: LINK_RELATIONS}, {"--scope": SCOPES}, targets=(0, 2)),
    ("row", "tag"): Shape((2, None), values={"--scope": SCOPES}, tag_positionals_from=1, targets=(0,)),
    # Scope tags are classification, so these two verbs of `scope` run, on a rule or memory named by its id (a skill
    # version or workflow keeps the scopes the operator gave it). `scope` without --scope works on the global wiki.
    ("scope", "add"): Shape(
        (3, 3), {1: tuple(SCOPE_FAMILIES)}, {"--scope": SCOPES}, targets=(0,), target_pattern=ROW_ID,
        default_scope="global", scope_family=True),
    ("scope", "drop"): Shape(
        (3, 3), {1: tuple(SCOPE_FAMILIES)}, {"--scope": SCOPES}, targets=(0,), target_pattern=ROW_ID,
        default_scope="global", scope_family=True),
    ("ledger", "add"): Shape(
        (2, 2), {0: LEDGER_KINDS},
        {"--parent": None, "--body": None, "--scope": SCOPES, "--project": None}, tags=frozenset({"--project"})),
    ("ledger", "edit"): Shape(
        (1, 1), values={"--title": None, "--body": None, "--parent": None, "--scope": SCOPES}, targets=(0,)),
    # `ledger close` runs the item's stored verify command (a shell) unless told not to. A batch never runs one.
    ("ledger", "close"): Shape(
        (1, 1), values={"--reason": db.CLOSE_REASONS, "--ref": None, "--scope": SCOPES}, append=("--no-verify",),
        targets=(0,)),
    ("ledger", "release"): Shape((1, None), values={"--scope": SCOPES}, targets_from=0),
    ("learn", "dismiss"): Shape((1, 1), values={"--wiki": SCOPES}, targets=(0,), scope_option="--wiki"),
    ("classify", None): Shape(
        values={"--scope": ("global", "repo", "all")}, flags=frozenset({"--dry-run", "--no-model", "--json"}),
        one_of=frozenset({"--dry-run", "--no-model"})),
    ("save", None): Shape(
        values={"--summary": None, "--body": None, "--type": SAVE_TYPES, "--scope": ("global", "repo", "external"),
                "--applies-to": None, "--project": None, "--tags": None, "--root": None, "--distinct-from": None},
        repeat=frozenset({"--distinct-from"}), tags=frozenset({"--project", "--tags"}), path_option="--root",
        required=frozenset({"--summary"})),
}
VERBS: dict[str, tuple[str, ...]] = {}
for _command, _verb in ALLOWED:
    if _verb:
        VERBS[_command] = (*VERBS.get(_command, ()), _verb)

#: Why a refused option is refused, matched by its whole name or a prefix of it, so the message is as clear for
#: `--verif` as for `--verify`. The refusal itself never depends on this table: an option is allowed only when a
#: shape names it.
OPTION_REASONS = {
    "--verify": "is a shell command that runs when the item closes",
    "--no-verify": "skips a check the batch has already taken out",
    "--supersedes": "deletes the rules it names",
    "--file": "reads a path the orchestrator can read",
    "--body-file": "reads a path the orchestrator can read",
    "--import-memri": "reads a path the orchestrator can read",
    "--transcript": "reads a path the orchestrator can read",
    "--wiki": "names a directory to work on",
    "--global": "records the global wiki pointer",
    "--prune": "prunes a wiki",
    "--resolve": "calls a model to resolve notes",
    "--delete": "removes a hosted wiki",
    "--repo": "addresses a task to a repo's session start",
    "--serial": "allocates the code that starts a session",
    "--id": "chooses a record's id",
}

#: A tag a batch may not set: the privileged CLI accepts every one of these, so the file must not carry them.
#: Compared after NFKC, with spaces and invisible characters dropped and case folded, as `db.check_row_tags` does.
FORBIDDEN_TAGS = frozenset({*db.LEARNING_TAGS, *db.RESERVED_DOC_TAGS, "skill", "workflow"})
FORBIDDEN_TAG_PREFIXES = ("stage:", "stage-proposed:", "skill:", "workflow:", "serial:", "rank:", "repo:", "v:",
                          "status:", *db.LEARNING_TAG_PREFIXES)


def _canonical(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    return "".join(char for char in text if not char.isspace()
                   and unicodedata.category(char) not in ("Cf", "Cc")).casefold()


def _check_tag(value: str, where: str) -> None:
    """Refuse a reserved tag, whole or as one piece of a comma list."""
    for piece in (value, *value.split(",")):
        canonical = _canonical(piece)
        if canonical in FORBIDDEN_TAGS or canonical.startswith(FORBIDDEN_TAG_PREFIXES):
            raise Refused(f"the tag `{piece.strip()}` (on {where}) is the operator's: stage, skill, workflow, "
                          "serial, rank, repo and the learning loop's tags are never set from a batch")


def _checkouts() -> list[str]:
    """The real paths of the registered wikis and of the checkouts holding them (never the home directory)."""
    home = os.path.realpath(os.path.expanduser("~"))
    roots = []
    for key in registry.load():
        path = os.path.realpath(key)
        candidates = [path]
        if os.path.basename(path) in (".shapa", "shapa"):
            candidates.append(os.path.dirname(path))
        for root in candidates:
            if root == os.sep or home == root or home.startswith(root.rstrip(os.sep) + os.sep):
                continue  # a wiki sitting in the home folder makes no checkout of the whole home
            roots.append(root)
    return roots


def _check_cwd(value: str, option: str) -> None:
    path = os.path.realpath(value)
    for root in _checkouts():
        if path == root or path.startswith(root.rstrip(os.sep) + os.sep):
            return
    raise Refused(f"`{option} {value}` is not inside a registered wiki's checkout")


def _why_option(name: str) -> str:
    for option, why in OPTION_REASONS.items():
        if name == option or (len(name) >= 3 and option.startswith(name)):
            return f"`{name}` ({option}) {why}; it is not allowed in a batch"
    return f"`{name}` is not an option this command takes in a batch (spell it in full: no abbreviations)"


def _split(token: str) -> tuple[str, bool, str]:
    name, eq, inline = token.partition("=")
    return name, bool(eq), inline


def _read_option(tokens: list[str], index: int, name: str, has_value: bool, inline: str) -> tuple[str, int]:
    """The value of option *name* (``--opt=value`` or the next word) and the index after it."""
    if has_value:
        return inline, index
    if index >= len(tokens):
        raise Refused(f"`{name}` needs a value")
    value = tokens[index]
    if value.startswith("-"):
        raise Refused(f"the value of `{name}` starts with `-` (write {name}=VALUE)")
    return value, index + 1


def _check_shape(command: str, verb: str | None, tokens: list[str], shape: Shape,
                 early_cwd: list[str]) -> tuple[list[str], dict[str, str], list[str]]:
    """Check *tokens* against *shape*; the positionals, the value of each option given and the directories named."""
    given: set[str] = set()
    chosen: dict[str, str] = {}
    positionals: list[str] = []
    cwds = list(early_cwd)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token.startswith("-"):
            positionals.append(token)
            continue
        name, has_value, inline = _split(token)
        if name in shape.flags:
            if has_value:
                raise Refused(f"`{name}` takes no value")
            continue
        if name not in shape.values and name != shape.path_option:
            raise Refused(_why_option(name))
        if name in given and name not in shape.repeat:
            raise Refused(f"`{name}` is given twice")
        given.add(name)
        value, index = _read_option(tokens, index, name, has_value, inline)
        if name == shape.path_option:
            cwds.append(value)
            continue
        chosen[name] = value
        allowed = shape.values[name]
        if allowed is not None and value not in allowed:
            raise Refused(f"`{name} {value}` is not one of {', '.join(allowed)}")
        if name in shape.tags:
            _check_tag(value, name)
    low, high = shape.positionals
    if len(positionals) < low or (high is not None and len(positionals) > high):
        raise Refused(f"`shapa {command}{' ' + verb if verb else ''}` takes {low}"
                      f"{'' if high == low else ' or more' if high is None else f' to {high}'} argument(s), "
                      f"not {len(positionals)}")
    for position, allowed in shape.choices.items():
        if positionals[position] not in allowed:
            word = positionals[position]
            if word == "supersedes":
                raise Refused("`supersedes` deletes the rule it points at; it is not allowed in a batch")
            raise Refused(f"`{word}` is not one of {', '.join(allowed)}")
    if shape.tag_positionals_from is not None:
        for word in positionals[shape.tag_positionals_from:]:
            _check_tag(word, "a tag argument")
    for name in sorted(shape.required - given):
        raise Refused(f"`shapa {command}{' ' + verb if verb else ''}` needs {name}")
    if shape.one_of and not shape.one_of & {_split(token)[0] for token in tokens}:
        raise Refused(f"`shapa {command}` in a batch needs {' or '.join(sorted(shape.one_of))}")
    for path in cwds:
        _check_cwd(path, shape.path_option)
    return positionals, chosen, cwds


def _check_scope_value(family: str, value: str) -> None:
    """The scope tag a ``scope add|drop`` line would write is well formed, as the command itself checks it."""
    try:
        db.check_scope_tags([SCOPE_FAMILIES[family] + value.strip()], "R")
    except db.LedgerError as error:
        raise Refused(str(error))


def _reachable_wikis(scope: str | None, cwds: list[str]) -> list[Path]:
    """The wikis a command with this ``--scope`` (None: no scope given) may read or write from these directories."""
    roots: list[Path] = []
    if scope == "global":
        roots.append(config.global_root())
    else:
        for cwd in cwds or [None]:
            for wiki in config.wiki_roots(cwd):
                if scope is None or wiki.kind == scope:
                    roots.append(Path(wiki.path))
        if scope is None:
            roots.append(config.global_root())
    seen: set[Path] = set()
    return [root for root in roots if not (root in seen or seen.add(root))]


def _baseline_hold(root: Path, ident: str) -> bool:
    """Whether the record named *ident* (an id, or the alias of a row or document) in *root*'s database carries
    ``stage:0`` or ``stage-proposed:0``. Read-only: the file is opened with ``mode=ro`` and never created or upgraded."""
    path = db.db_path(root)
    if not path.is_file():
        return False
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as error:
        raise Refused(f"cannot check {ident} against the baseline: {error}")
    try:
        ids = {ident}
        for table in ("mri", "docs"):
            ids.update(row[0] for row in conn.execute(f"SELECT id FROM {table} WHERE id = ? COLLATE NOCASE "
                                                      "OR alias = ?", (ident, ident)))
        for record in ids:
            for (tag,) in conn.execute("SELECT tag FROM tags WHERE id = ? COLLATE NOCASE", (record,)):
                if _canonical(tag) in ("stage:0", "stage-proposed:0"):
                    return True
    except sqlite3.Error as error:
        raise Refused(f"cannot check {ident} against the baseline: {error}")
    finally:
        conn.close()
    return False


def _check_targets(command: str, verb: str | None, shape: Shape, positionals: list[str], chosen: dict[str, str],
                   cwds: list[str]) -> None:
    """Refuse a line that names a record of the baseline: a batch never edits, retags, links, deletes or re-scopes
    stage 0, whichever wiki the line reaches. Ids repeat from wiki to wiki, so only the wikis the line can reach
    are looked in."""
    named = [positionals[i] for i in shape.targets if i < len(positionals)]
    if shape.targets_from is not None:
        named += positionals[shape.targets_from:]
    if not named:
        return
    if shape.target_pattern is not None:
        for ident in named:
            if not shape.target_pattern.fullmatch(ident):
                raise Refused(f"`{ident}` is not a rule or memory id (R12, M3): `shapa {command} {verb}` takes ids only")
    scope = chosen.get(shape.scope_option, shape.default_scope)
    roots = _reachable_wikis(scope, cwds)
    for ident in named:
        for root in roots:
            if _baseline_hold(root, ident):
                raise Refused(f"{ident} is baseline (stage 0) in {root}: a batch never edits, retags, links or "
                              "deletes the operator's baseline")


def policy(argv: list[str]) -> list[str]:
    """Check *argv* (after the leading ``shapa``) against the allowlist; the arguments to run, or Refused."""
    if not argv:
        raise Refused("no command (a batch runs only the commands on its allowlist)")
    command, rest = argv[0], argv[1:]
    if command in OPERATOR_NAMES:
        raise Refused(f"`shapa {command}` is the operator's; a batch runs only {allowlist_text()}")
    verbs = VERBS.get(command)
    if verbs is None and (command, None) not in ALLOWED:
        raise Refused(f"`shapa {command}` is not on the batch allowlist ({allowlist_text()})")
    early_cwd: list[str] = []
    verb = None
    if verbs is not None:
        # Only --cwd may come before the verb, and the verb is the first word after it, so no option value can
        # be read as the verb.
        index = 0
        while index < len(rest) and rest[index].startswith("-"):
            name, has_value, inline = _split(rest[index])
            if name != "--cwd":
                raise Refused(f"`{name}` before the subcommand is not allowed in a batch (only --cwd)")
            value, index = _read_option(rest, index + 1, name, has_value, inline)
            early_cwd.append(value)
        if index >= len(rest) or rest[index] not in verbs:
            word = rest[index] if index < len(rest) else ""
            raise Refused(f"`shapa {command} {word}` is not on the batch allowlist ({allowlist_text()})")
        verb, rest = rest[index], rest[index + 1:]
    shape = ALLOWED[(command, verb)]
    positionals, chosen, cwds = _check_shape(command, verb, rest, shape, early_cwd)
    if shape.scope_family:
        _check_scope_value(positionals[1], positionals[2])
    _check_targets(command, verb, shape, positionals, chosen, cwds)
    return [*argv, *shape.append]


def allowlist_text() -> str:
    parts = [f"{command} {'|'.join(VERBS[command])}" for command in VERBS]
    parts += [command for command, verb in ALLOWED if verb is None]
    return ", ".join(parts)


def parse_line(line: str) -> list[str]:
    """The arguments after ``shapa`` in one line, or Refused."""
    if any(ord(char) < 32 and char not in "\t\n" or ord(char) == 127 for char in line):
        raise Refused("a control character")
    _scan(line)
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError as error:
        raise Refused(f"cannot be parsed: {error}")
    if any(token and set(token) <= PUNCTUATION for token in tokens):
        raise Refused("a shell operator (one shapa command per line, no chaining or redirects)")
    if not tokens or tokens[0] != "shapa":
        raise Refused("not a shapa command (the first word must be exactly `shapa`)")
    argv = tokens[1:]
    return policy(argv)


def shown(text: str) -> str:
    text = redact.redact(text).replace("\n", "\\n")  # one report line per command, whatever its quoted body holds
    return text if len(text) <= COMMAND_SHOWN else text[:COMMAND_SHOWN]


def parse_file(text: str, report: Report) -> None:
    """Split *text* into commands. A command is a line, and runs on while a quote is still open (the shell's own rule
    for a quoted string); it is numbered by the line it starts on."""
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    index = 0
    while index < len(lines):
        number = index + 1
        first = lines[index].lstrip()
        index += 1
        if not first.strip() or first.startswith("#"):
            continue
        parts, size, state, why = [first], len(first.encode()), _walk(first, None, strict=False), None
        while state is not None:
            if index >= len(lines):
                why = "an unterminated quote (the quote opened here is still open at the end of the file)"
                break
            piece = "\n" + lines[index]
            index += 1
            size += len(piece.encode())
            state = _walk(piece, state, strict=False)
            if size > MAX_COMMAND_BYTES:
                parts = parts[:1]
                why = f"a command over {MAX_COMMAND_BYTES // 1024} KB (a quoted string may not run that long)"
            elif why is None:
                parts.append(piece)  # past the cap only the quote state is followed, so the next command starts where the file says
        stripped = "".join(parts).rstrip()
        if why is not None:
            report.refused.append((number, shown(stripped), why))
            continue
        try:
            argv = parse_line(stripped)
        except Refused as error:
            report.refused.append((number, shown(stripped), str(error)))
            continue
        report.commands.append(Command(number, stripped, argv))


def run_one(command: Command) -> Result:
    """Run one command through the CLI's own main, with its output captured and no input to read."""
    from shapa import cli

    out = io.StringIO()
    cwd = os.getcwd()
    saved_stdin = sys.stdin
    devnull = os.open(os.devnull, os.O_RDONLY)
    try:
        saved_fd0 = os.dup(0)
    except OSError:  # no standard input at all: nothing to take away from the command
        saved_fd0 = None
    code = 0
    try:
        if saved_fd0 is not None:
            os.dup2(devnull, 0)
        sys.stdin = io.StringIO("")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                cli.main(command.argv)
            except SystemExit as stop:
                if stop.code is None:
                    code = 0
                elif isinstance(stop.code, int):
                    code = stop.code
                else:
                    print(stop.code, file=out)
                    code = 1
            except Exception as error:
                print(f"shapa: error: {type(error).__name__}: {error}", file=out)
                code = 1
    finally:
        sys.stdin = saved_stdin
        if saved_fd0 is not None:
            os.dup2(saved_fd0, 0)
            os.close(saved_fd0)
        os.close(devnull)
        try:
            os.chdir(cwd)
        except OSError:
            pass
    output = redact.redact(out.getvalue()).rstrip()
    if len(output) > OUTPUT_SHOWN:
        output = output[:OUTPUT_SHOWN] + " ... (cut)"
    return Result(command, code, output)


def execute(report: Report, stop_on_error: bool) -> None:
    for index, command in enumerate(report.commands):
        result = run_one(command)
        report.results.append(result)
        if result.code != 0 and stop_on_error:
            report.skipped = len(report.commands) - index - 1
            return


def totals(report: Report) -> dict:
    failed = sum(1 for result in report.results if result.code != 0)
    return {"commands": len(report.commands), "ran": len(report.results),
            "ok": len(report.results) - failed, "failed": failed, "skipped": report.skipped}


def as_dict(report: Report) -> dict:
    return {
        "file": report.file,
        "dry_run": report.dry_run,
        "refused": [{"line": n, "command": text, "reason": why} for n, text, why in report.refused],
        "lines": [{"line": r.command.number, "command": shown(r.command.text), "exit": r.code,
                   **({"output": r.output} if r.output else {})} for r in report.results],
        "totals": totals(report),
    }


def render(report: Report) -> str:
    lines: list[str] = []
    if report.refused:
        lines.append(f"shapa batch: refused {report.file}; nothing ran")
        lines += [f"  line {n}: {why}: {text}" if n else f"  {why}" for n, text, why in report.refused]
        return "\n".join(lines)
    if report.dry_run:
        lines.append(f"shapa batch: {len(report.commands)} command(s) in {report.file} are valid; nothing ran (--dry-run)")
        lines += [f"  line {c.number}: {shown(c.text)}" for c in report.commands]
        return "\n".join(lines)
    for result in report.results:
        lines.append(f"line {result.command.number}: {shown(result.command.text)} -> exit {result.code}")
        lines += [f"    {row}" for row in result.output.splitlines()]
    t = totals(report)
    lines.append(f"shapa batch: {t['commands']} command(s), {t['ran']} ran, {t['ok']} ok, {t['failed']} failed"
                 + (f", {t['skipped']} skipped after the first failure" if t["skipped"] else ""))
    return "\n".join(lines)


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="shapa batch", allow_abbrev=False,
                                     description="run a file of shapa commands, one per line")
    parser.add_argument("file", metavar="FILE", help="a regular file of `shapa ...` lines (blank lines and # comments are skipped)")
    parser.add_argument("--dry-run", action="store_true", help="parse and check every line, run none")
    parser.add_argument("--stop-on-error", action="store_true", help="stop at the first line that exits non-zero")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    report = Report(file=args.file, dry_run=args.dry_run)
    try:
        parse_file(read_file(args.file), report)
    except Refused as error:
        report.refused.append((0, "", str(error)))
    if not report.refused and not args.dry_run:
        execute(report, args.stop_on_error)
    # A refused file's report must not read as a clean run in JSON either.
    if args.json:
        print(json.dumps(as_dict(report), indent=2))
    else:
        text = render(report)
        print(text, file=sys.stderr if report.refused else sys.stdout)
    if report.refused:
        return 2
    return 1 if any(result.code != 0 for result in report.results) else 0


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(list(sys.argv[1:] if argv is None else argv)))
