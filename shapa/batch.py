"""``shapa batch FILE``: run a file of shapa commands, one per line, in this process.

A sandboxed helper cannot write to another repo's wiki, so it writes the changes it wants as a file of shapa
commands and the orchestrator, whose sandbox lets a command that starts with ``shapa`` through, runs the file. That
makes this command the one door from an untrusted file to the operator's tools, so it is a whitelist of shape, not a
filter of bad input:

- a line is ``shapa`` followed by arguments, parsed by ``shlex`` and run through ``cli.main`` in this process: no
  shell, no expansion and no other program;
- the file must mean the same to a shell as to this parser, so an operator (``; & | < > ( )``), a command
  substitution or variable (``$``, a backtick) outside single quotes, a ``#`` that starts a word, or a control
  character is refused;
- the commands the operator keeps to themselves are refused (``OPERATOR_ONLY``, ``ALLOW_ONLY``, ``DENY_ANYWHERE``),
  and ``batch`` itself, so a file cannot nest;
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
import shlex
import stat
import sys
from dataclasses import dataclass, field

from shapa import redact

MAX_FILE_BYTES = 2 * 1024 * 1024
COMMAND_SHOWN = 120
OUTPUT_SHOWN = 2000
PUNCTUATION = set("();<>|&")

#: Commands refused whole: they change the install, the harnesses, the machine or a repo's git history, or serve
#: forever (the operator's own `shapa connect`, `shapa update`, a hook, a daemon).
OPERATOR_ONLY = {
    "batch": "a batch file cannot run another batch",
    "connect": "wires the hooks, sandbox and guard of every harness, which only the operator does",
    "update": "reinstalls shapa and deploys the Worker, which only the operator does",
    "hook": "is a harness hook, not a command to run from a file",
    "lifecycle": "moves and stops things outside the wiki, which only the operator does",
    "tool": "installs pinned third-party tools, which only the operator does",
    "commit": "commits to git, which only the operator asks for",
    "serve": "runs a daemon",
    "mcp": "runs a server",
}

#: Commands that may run only the listed first word: everything else under them is the operator's (`harness install`,
#: `remote devices`, `remote totp`, `remote wikis --delete`, `policy set`, `env run`, `stage set`).
ALLOW_ONLY = {
    "harness": {"status"},
    "remote": {"status", "wikis"},
    "policy": {"show", "check"},
    "env": {"keys"},
    "stage": {"list", "pending"},
}

#: Words that make a command the operator's, wherever they sit among the arguments (a global option before the verb
#: must not hide it, as in the guard's own `shapa_policy` pack).
DENY_WORDS = {
    "skill": {"activate": "activates a skill version, which only the operator does",
              "mirror": "mirrors skill files and activates them, which only the operator does",
              "uproot": "moves a skill to the global wiki, which only the operator does"},
    "learn": {"import": "imports a curated file into a wiki, which only the operator does",
              "unchurn": "clears a churn mark, which only the operator does"},
    "hierarchy": {"store": "sets where the global wiki lives, which only the operator does"},
    "repo": {"stage": "sets what a repo may read, which only the operator does",
             "access": "sets what a repo may read, which only the operator does"},
}

#: Options that are the operator's on any command. argparse accepts an unambiguous prefix of a long option, so a
#: prefix of three or more characters counts (`--pru` is `--prune`).
DENY_ANYWHERE = {
    "--prune": "prunes a wiki, which only the operator runs",
    "--resolve": "calls a model to resolve notes, which only the operator runs",
}
#: Options refused on one command.
DENY_OPTION_ON = {
    "init": {"--global": "records the global wiki pointer, which only the operator does"},
    "remote": {"--delete": "removes a hosted wiki, which only the operator does"},
    "wikis": {"--delete": "removes a hosted wiki, which only the operator does"},
}
#: A word that is the operator's on any command.
DENY_TOKEN = {"totp": "is the second factor, which only the operator handles"}
#: Commands that change a live wiki and must be told `--dry-run`.
DRY_RUN_ONLY = {"heartbeat": "prunes notes, so a batch may only dry-run it"}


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


def _scan(line: str) -> None:
    """Refuse what a shell would read differently from shlex: it tracks quotes the way shlex's POSIX mode does."""
    state = None
    word_start = True
    index = 0
    while index < len(line):
        char = line[index]
        if state == "'":
            if char == "'":
                state = None
        elif state == '"':
            if char == "\\" and line[index + 1:index + 2] in ('"', "\\"):
                index += 1
            elif char == '"':
                state = None
            elif char in "$`":
                raise Refused("a `$` or backtick outside single quotes (no expansion happens here; quote it with '...')")
        else:
            if char == "\\":
                index += 2
                word_start = False
                continue
            if char in "'\"":
                state = char
            elif char in "$`":
                raise Refused("a `$` or backtick outside single quotes (no expansion happens here; quote it with '...')")
            elif char in PUNCTUATION:
                raise Refused(f"the shell operator `{char}` (one shapa command per line, no chaining or redirects)")
            elif char == "#" and word_start:
                raise Refused("a `#` that starts a word (a comment line starts with # alone)")
        word_start = state is None and char in " \t"
        index += 1
    if state is not None:
        raise Refused("an unterminated quote")


def _is_prefix_of(token: str, option: str) -> bool:
    name = token.split("=", 1)[0]
    return name.startswith("--") and len(name) >= 3 and option.startswith(name)


def policy(argv: list[str]) -> None:
    """Raise Refused when *argv* (after the leading ``shapa``) is the operator's or not a plain command."""
    if not argv:
        return
    command, rest = argv[0], argv[1:]
    if command in OPERATOR_ONLY:
        raise Refused(f"`shapa {command}` {OPERATOR_ONLY[command]}")
    positionals = [token for token in rest if not token.startswith("-")]
    if command in ALLOW_ONLY:
        first = positionals[0] if positionals else None
        if first not in ALLOW_ONLY[command]:
            allowed = ", ".join(sorted(ALLOW_ONLY[command]))
            raise Refused(f"`shapa {command}` is the operator's except `{command} {allowed}` "
                          f"(`{first or ''}` is not one of them)")
    for word, why in DENY_WORDS.get(command, {}).items():
        if word in rest:
            raise Refused(f"`shapa {command} {word}` {why}")
    for token in rest:
        if token in DENY_TOKEN:
            raise Refused(f"`{token}` {DENY_TOKEN[token]}")
        for option, why in DENY_ANYWHERE.items():
            if _is_prefix_of(token, option):
                raise Refused(f"`{option}` {why}")
        for scope in (command, *positionals[:1]):
            for option, why in DENY_OPTION_ON.get(scope, {}).items():
                if _is_prefix_of(token, option):
                    raise Refused(f"`{option}` {why}")
    if command in DRY_RUN_ONLY and "--dry-run" not in rest:
        raise Refused(f"`shapa {command}` {DRY_RUN_ONLY[command]}: add --dry-run")


def parse_line(line: str) -> list[str]:
    """The arguments after ``shapa`` in one line, or Refused."""
    if any(ord(char) < 32 and char != "\t" or ord(char) == 127 for char in line):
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
    policy(argv)
    return argv


def shown(text: str) -> str:
    text = redact.redact(text)
    return text if len(text) <= COMMAND_SHOWN else text[:COMMAND_SHOWN]


def parse_file(text: str, report: Report) -> None:
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw[:-1] if raw.endswith("\r") else raw
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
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
