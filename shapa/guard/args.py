"""Argument readers for the commands the analyzers model: GNU option conventions, clusters, abbreviations.

Each reader answers one question about a command line (which operands are sources, whether the command
recurses, whether it follows links) the way the real program reads it, so the check sees what the program
would. Pure functions over a list of words.
"""

from __future__ import annotations

import os
import re


def is_short(arg: str) -> bool:
    return arg.startswith("-") and not arg.startswith("--") and len(arg) > 1


def has_short(args, wanted: str, value_letters: str = "") -> bool:
    """Some short-option cluster holds one of ``wanted``, before any letter that takes a value."""
    for arg in args:
        if arg == "--":
            break
        if is_short(arg):
            for char in arg[1:]:
                if char in value_letters:
                    break
                if char in wanted:
                    return True
    return False


def has_long(args, full: str, minimum: int = 3) -> bool:
    """Some ``--option[=value]`` abbreviates ``full`` (``--recurs`` for ``--recursive``)."""
    for arg in args:
        if arg == "--":
            break
        if arg.startswith("--"):
            option = arg[2:].partition("=")[0]
            if len(option) >= minimum and full.startswith(option):
                return True
    return False


def operands_of(args, value_letters: str = "") -> list:
    """What is neither an option nor an option's value; ``--`` ends the options."""
    operands, index, done = [], 0, False
    while index < len(args):
        arg = args[index]
        index += 1
        if done or arg == "-" or not arg.startswith("-"):
            operands.append(arg)
        elif arg == "--":
            done = True
        elif is_short(arg):
            for position, char in enumerate(arg[1:], 1):
                if char in value_letters:
                    index += 1 if position == len(arg) - 1 else 0
                    break
    return operands


def option_values(args, wanted_short: str, wanted_long, value_letters: str) -> list:
    """The values of ``-oVALUE``, ``-o VALUE``, ``--output=VALUE``, ``--output VALUE`` for the named options (a
    long name by any unique prefix of three letters or more). A short cluster is read up to the first letter
    that takes a value."""
    values, index = [], 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            break
        if arg.startswith("--"):
            option, equals, value = arg[2:].partition("=")
            if option in wanted_long or (len(option) >= 3 and any(full.startswith(option) for full in wanted_long)):
                if not equals:
                    value = args[index] if index < len(args) else ""
                    index += 1
                values.append(value)
        elif is_short(arg):
            for position, char in enumerate(arg[1:], 1):
                if char in value_letters:
                    value = arg[position + 1:]
                    if not value:
                        value = args[index] if index < len(args) else ""
                        index += 1
                    if char in wanted_short:
                        values.append(value)
                    break
    return values


def looks_remote(value) -> bool:
    """An scp or rclone ``host:path`` or ``remote:path`` operand, not a local path."""
    return bool(re.match(r"^(?:[\w.-]+@)?[\w.\[\]-]+:", str(value))) and not str(value).startswith(("/", ".", "~"))


TAR_OLD_STYLE_RE = re.compile(r"[A-Za-z]+")
TAR_VALUE_OPTIONS = "bCfFgHIKLNTVX"  # short tar options that take a value


def parse_tar_args(args, bsd: bool = False):
    """(mode, archive_file, member_paths, info) of a tar command line. mode is create or append (tar reads files
    from disk) or extract. ``info`` holds whether it dereferences symlinks, the ``-T`` list files, the last ``-C``
    directory and whether it extracts to standard output. Long options match by unique prefix; the legacy
    no-dash cluster (``tar cf out dir``) is read when it is the first word."""
    mode, archive_file, members, base = None, None, [], None
    info = {"deref": False, "files_from": [], "directory": None, "stdout": False}
    index = 0

    def apply(option, value):
        nonlocal archive_file, base
        if option == "f":
            archive_file = value
        elif option == "C":
            base = value if base is None or os.path.isabs(value) else os.path.join(base, value)
        elif option == "T":
            info["files_from"].append(value)

    def long_is(option, full, minimum=2):
        return len(option) >= minimum and full.startswith(option)

    while index < len(args):
        arg = args[index]
        index += 1
        if arg.startswith("--"):
            option, has_value, value = arg[2:].partition("=")
            if long_is(option, "create"):
                mode = mode or "create"
            elif option == "get" or long_is(option, "extract", 3):
                mode = mode or "extract"
            elif long_is(option, "append") or long_is(option, "update"):
                mode = mode or "append"
            elif long_is(option, "dereference", 3):
                info["deref"] = True
            elif option in {"to-stdout"} or long_is(option, "to-stdout", 4):
                info["stdout"] = True
            elif (option == "file" or long_is(option, "directory", 3) or option == "cd"
                  or long_is(option, "files-from", 5) or long_is(option, "files0-from", 5)):
                if not has_value and index < len(args):
                    value = args[index]
                    index += 1
                apply("f" if option == "file" else "T" if option.startswith("files") else "C", value)
            continue
        is_dash_cluster = arg.startswith("-") and len(arg) > 1
        is_legacy_cluster = index == 1 and bool(TAR_OLD_STYLE_RE.fullmatch(arg))
        if is_dash_cluster or is_legacy_cluster:
            letters = arg[1:] if is_dash_cluster else arg
            waiting = []
            for position, ch in enumerate(letters):
                if ch == "c":
                    mode = mode or "create"
                elif ch == "x":
                    mode = mode or "extract"
                elif ch in "ru":
                    mode = mode or "append"
                elif ch == "h" or (bsd and ch == "L"):
                    info["deref"] = True
                elif ch == "O":
                    info["stdout"] = True
                elif ch in TAR_VALUE_OPTIONS:
                    if is_dash_cluster and letters[position + 1:]:
                        apply(ch, letters[position + 1:])
                        break
                    waiting.append(ch)
            for ch in waiting:
                if index < len(args):
                    apply(ch, args[index])
                    index += 1
            continue
        members.append(arg if base is None or os.path.isabs(arg) else os.path.join(base, arg))
    info["directory"] = base
    return mode, archive_file, members, info


def parse_cp_args(args):
    """(operands, into_directory, recursive, dereferences) of a ``cp`` command line, read as GNU cp reads it: a
    short cluster left to right (``-t`` and ``-S`` take a value), ``-r`` ``-R`` ``-a`` recurse, ``-L``
    follows links, only ``-t`` makes every operand a source."""
    operands, into_directory, recursive, dereferences = [], False, False, False
    index, options_done = 0, False
    while index < len(args):
        arg = args[index]
        index += 1
        if options_done or arg == "-" or not arg.startswith("-"):
            operands.append(arg)
        elif arg == "--":
            options_done = True
        elif arg.startswith("--"):
            option, has_value, _ = arg[2:].partition("=")
            if option and "target-directory".startswith(option):
                into_directory = True
                index += 0 if has_value else 1
            elif option and ("recursive".startswith(option) or "archive".startswith(option)):
                recursive = True
            elif len(option) >= 3 and "dereference".startswith(option):
                dereferences = True
            elif option in {"suffix", "no-preserve", "sparse"} and not has_value:
                index += 1
        else:
            for position, char in enumerate(arg[1:], 1):
                if char in "rRa":
                    recursive = True
                elif char == "L":
                    dereferences = True
                elif char in "tS":
                    into_directory = into_directory or char == "t"
                    index += 1 if position == len(arg) - 1 else 0
                    break
    return operands, into_directory, recursive, dereferences


def parse_zip_args(args):
    """(recursive, pattern_mode, follows_links, operands) for Info-ZIP's ``zip``: ``-r``, ``-R`` and their long
    forms turn recursion on, alone or in a cluster; it follows symlinks unless ``-y``/``--symlinks``."""
    recursive, patterns, follows, operands, index, done = False, False, True, [], 0, False
    while index < len(args):
        arg = args[index]
        index += 1
        if done or arg == "-" or not arg.startswith("-"):
            operands.append(arg)
        elif arg == "--":
            done = True
        elif arg.startswith("--"):
            option = arg[2:].partition("=")[0]
            if len(option) >= 3 and "recurse-paths".startswith(option):
                recursive = True
            if len(option) >= 3 and "recurse-patterns".startswith(option):
                recursive = True
                patterns = patterns or not "recurse-paths".startswith(option)
            if len(option) >= 3 and "symlinks".startswith(option):
                follows = False
        else:
            for char in arg[1:]:
                if char in "bntPOZsix":
                    break
                if char == "r":
                    recursive = True
                elif char == "R":
                    recursive = patterns = True
                elif char == "y":
                    follows = False
    return recursive, patterns, follows, operands


def rsync_files_from(args) -> list:
    """The ``--files-from`` values of an rsync command line (``-`` is standard input)."""
    values, index = [], 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            break
        option = arg[2:].partition("=")[0]
        if arg.startswith("--") and len(option) >= 6 and "files-from".startswith(option):
            if "=" in arg:
                values.append(arg.partition("=")[2])
            elif index < len(args):
                values.append(args[index])
                index += 1
    return values
