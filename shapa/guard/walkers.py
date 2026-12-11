"""Commands that read everything under a directory: recursive grep, find, archivers and copiers.

A command that names a directory reads every file below it, so a secret file below it ends up in the output, the
archive or the copy although no argument names it. These checks walk the directory the way the command would and
report a ``secret.walk`` fact when a secret is below it. The rule that holds all of them:

    A walk that cannot finish never answers "no secret".

A directory with more than ``MAX_ENTRIES`` entries, or a walk past the deadline, is reported as too large to
check (and denied), not as clean. The caller narrows the search or excludes the large directories, and an
exclusion the command itself makes (``--exclude-dir``, ``--exclude``, ``rg -g '!...'``, ``find -not -name``)
is honoured exactly: a secret is excluded only when one of the command's own filters would skip it.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import re
from pathlib import Path

from shapa.guard.args import (has_long, has_short, is_short, looks_remote, operands_of, parse_cp_args, parse_tar_args,
                              parse_zip_args, rsync_files_from)
from shapa.guard import globs
from shapa.guard.facts import Fact
from shapa.guard.secrets import expand_braces

MAX_ENTRIES = 60000   # files and directories visited in one walk; more is "too large to check", never "clean"
MAX_GLOB = 5000
SKIP_DIRS = frozenset({".git"})  # git's object store holds no working files

GZIP_FAMILY = {"gzip", "gunzip", "zcat", "pigz", "unpigz", "zstd", "unzstd", "zstdcat"}
SEVENZIP = {"7z", "7za", "7zr", "7zz"}
RCLONE_COPYING = {"copy", "sync", "move", "copyto", "moveto", "bisync"}
RCLONE_READING = RCLONE_COPYING | {"cat", "check", "cryptcheck", "md5sum", "sha1sum", "hashsum", "size"}
FIND_ACTIONS = {"-print", "-print0", "-printf", "-fprint", "-fprint0", "-fprintf", "-ls", "-fls",
                "-exec", "-execdir", "-ok", "-okdir", "-delete"}
EXEC_ACTIONS = ("-exec", "-execdir", "-ok", "-okdir")
NAME_TESTS = {"-name", "-iname", "-path", "-ipath"}


def glob_regex(pattern: str):
    """A path glob as a case-insensitive regular expression: ``*`` and ``?`` stay inside one path segment,
    ``**`` crosses them, ``**/`` may be empty, ``[...]`` is a class. Braces are expanded by the caller."""
    out, i = [], 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        i += 1
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(r"\[")
            else:
                body = pattern[i:end].replace("\\", r"\\")
                out.append("[" + ("^" if body.startswith("!") else "") + body.lstrip("!") + "]")
                i = end + 1
        else:
            out.append(re.escape(char))
    return re.compile("".join(out) + r"\Z", re.I | re.S)


def _dynamic(value) -> bool:
    return "$" in str(value) or "`" in str(value)


_ESCAPE_RE = re.compile(r"\\(?:x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{4})|0?([0-7]{1,3})|(.))", re.S)
_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "\\": "\\"}


def decode_escapes(text: str) -> str:
    """``text`` as ``printf`` and ``echo -e`` print it: octal, hex and unicode escapes and the simple ones decoded."""
    def one(match):
        hexadecimal, unicode_, octal, other = match.groups()
        if hexadecimal is not None:
            return chr(int(hexadecimal, 16))
        if unicode_ is not None:
            return chr(int(unicode_, 16))
        if octal is not None:
            return chr(int(octal, 8) & 0xFF)
        return _SIMPLE_ESCAPES.get(other, match.group(0))
    return _ESCAPE_RE.sub(one, text)


class Walkers:
    def __init__(self, scan):
        self.scan = scan
        self.S = scan.sec
        self.budget = scan.budget

    # -- facts -------------------------------------------------------------------------------------------------

    def report(self, via: str, root, found, unknown) -> bool:
        if found:
            self.scan.facts.append(Fact("secret.walk", {"via": via, "path": str(root),
                                                        "why": f"holds a secret file ({found})"}))
        elif unknown:
            self.scan.facts.append(Fact("secret.walk", {"via": via, "path": str(root),
                                                        "why": f"is too large to check for secret files ({unknown}); "
                                                               "exclude the large directories or search a narrower path"}))
        return bool(found or unknown)

    def dynamic(self, via: str, arg) -> None:
        self.scan.facts.append(Fact("secret.dynamic", {"via": via, "arg": str(arg)[:120]}))

    def resolve(self, value, cwd) -> Path:
        text = os.path.expanduser(str(value))
        return (Path(text) if os.path.isabs(text) else Path(cwd) / text).resolve()

    # -- the walk ----------------------------------------------------------------------------------------------

    def tree(self, root, *, follow=False, matches=None, token=True, exclude_names=(), exclude_dirs=(),
             include_names=None, known=True, matches_rel=None, visible=False):
        """(a secret file below root, or None; why the walk could not finish, or None). ``known``: the
        credential files and directories under the home directory count when root is or holds one. ``visible``: the
        walk of a tool that skips dot-files and dot-directories (rg and ag in their default mode)."""
        S = self.S
        try:
            real = Path(root).resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            real = Path(root)
        if S.proc_dir(real):
            return str(real), None
        if known:
            if S.is_secret_path(real) and os.path.lexists(real):
                return str(real), None
            for place in (*S.files, *S.dirs):
                if real in place.parents and os.path.lexists(place):
                    return str(place), None
        is_secret = matches or S.is_secret_name

        def secret_name(name, rel=""):
            if matches_rel is not None:
                return matches_rel(rel, name)
            return is_secret(name) or (token and S.is_token_name(name))

        def excluded(name):
            lowered = name.lower()
            if any(fnmatch.fnmatchcase(lowered, p) for p in exclude_names):
                return True
            return include_names is not None and not any(fnmatch.fnmatchcase(lowered, p) for p in include_names)

        if not real.is_dir():
            return (str(real), None) if secret_name(real.name) and not excluded(real.name) else (None, None)
        seen, visited = 0, set()
        for current, dirs, files in os.walk(real, followlinks=follow):
            self.budget.check()
            if S.proc_dir(current):
                return current, None
            if follow:
                resolved = os.path.realpath(current)
                if resolved in visited:
                    dirs[:] = []
                    continue
                visited.add(resolved)
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not (visible and d.startswith("."))
                       and not any(fnmatch.fnmatchcase(d.lower(), p) for p in exclude_dirs)]
            seen += len(files) + len(dirs)
            if seen > MAX_ENTRIES:
                return None, f"more than {MAX_ENTRIES} entries"
            for name in files:
                if visible and name.startswith("."):
                    continue
                full = os.path.join(current, name)
                if secret_name(name, os.path.relpath(full, real) if matches_rel else "") and not excluded(name):
                    return full, None
                if follow and os.path.islink(full):
                    target = os.path.realpath(full)
                    if (secret_name(os.path.basename(target)) or (token and S.is_secret_path(target))) and not excluded(name):
                        return full, None
        return None, None

    def secret_files(self, root, limit: int = 2000) -> list:
        """Every file below ``root`` whose name is a secret one (at most ``limit``), the way :meth:`tree` walks."""
        S, found = self.S, []
        for current, dirs, files in os.walk(root):
            self.budget.check()
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in files:
                if S.is_secret_name(name) or S.is_token_name(name):
                    found.append(os.path.join(current, name))
                    if len(found) >= limit:
                        return found
        return found

    # -- archivers and copiers ---------------------------------------------------------------------------------

    def sources(self, via: str, sources, cwd, follow: bool = False, hidden: bool = False) -> None:
        """A directory source is read whole; a pattern is expanded and each match is a source. An argument built by
        shell expansion cannot be checked and is refused. ``hidden``: the tool expands wildcards itself (zip, 7z), and
        its ``*`` matches a leading dot."""
        hidden = hidden or self.S.hidden_globs
        for source in sources:
            self.budget.check()
            if _dynamic(source):
                self.dynamic(via, source)
                continue
            if cwd is None and not os.path.isabs(os.path.expanduser(str(source))):
                self.dynamic(via, source)
                continue
            try:
                target = self.resolve(source, cwd)
                matches = (sorted(Path(m).resolve() for m in globs.expand(target, hidden=hidden, limit=MAX_GLOB))
                           if glob.has_magic(str(target)) else [target])
            except (OSError, ValueError, RuntimeError):
                continue
            for match in matches:
                for variant in self.scan.aliased(match):
                    if variant.is_dir():
                        found, unknown = self.tree(variant, follow=follow)
                        self.report(via, variant, found, unknown)
                    elif hidden and (self.S.is_secret_name(variant.name) or self.S.is_token_name(variant.name)):
                        self.report(via, variant, str(variant), None)

    def list_file(self, via: str, why: str | None = None) -> None:
        self.scan.facts.append(Fact("secret.names_unknown", {
            "via": via, "why": why or "reads the names of its files from a list file, whose content cannot be seen "
                                      "here; name the files on the command line, or pipe a `find` this check can read"}))

    def archive_and_copy(self, name: str, args: list, cwd) -> None:
        if name in ("tar", "bsdtar"):
            mode, _, members, info = parse_tar_args(args, bsd=name == "bsdtar")
            if mode in ("create", "append"):
                if any(listing != "-" for listing in info["files_from"]):
                    self.list_file(name)
                self.sources(name, members, cwd, follow=info["deref"])
        elif name == "zip":
            recursive, patterns, follows, operands = parse_zip_args(args)
            if operands:
                self.sources("zip", operands[1:] if recursive else [o for o in operands[1:] if glob.has_magic(o)], cwd,
                             follow=follows, hidden=True)
            if operands and recursive:
                if patterns and cwd is not None and any(self.could_match(Path(p).name, True, kind)
                                                       for p in operands[1:] for kind in ("env", "token")):
                    found, unknown = self.tree(cwd, follow=follows)
                    self.report("zip -R", cwd, found, unknown)
        elif name == "cp":
            operands, into_directory, _, dereferences = parse_cp_args(args)
            self.sources("cp", operands if into_directory or len(operands) < 2 else operands[:-1], cwd, follow=dereferences)
        elif name == "rsync":
            if any(listing != "-" for listing in rsync_files_from(args)):
                self.list_file("rsync")
            positional = [a for a in args if not a.startswith("-")]
            follows = (has_short(args, "Lk", "e") or any(has_long(args, o, 6) for o in
                                                         ("copy-links", "copy-dirlinks", "copy-unsafe-links")))
            self.sources("rsync", positional[:-1] if len(positional) > 1 else [], cwd, follow=follows)
        else:
            self.readers(name, args, cwd)

    def readers(self, name: str, args: list, cwd) -> None:
        """gzip and zstd -r, diff -r, scp -r, 7z a, pax -w and rclone: each reads the directory operands it is given."""
        if name in GZIP_FAMILY:
            if has_long(args, "recursive") or has_short(args, "r", "SoTBM"):
                self.sources(name, operands_of(args, "SoTBM"), cwd, follow=True)
        elif name == "diff":
            values = "xXIFDLWSCU"
            if has_long(args, "recursive") or has_short(args, "r", values):
                self.sources(name, operands_of(args, values), cwd, follow=True)
        elif name == "scp":
            values = "PioFJlSc"
            if has_short(args, "r", values):
                self.sources(name, [a for a in operands_of(args, values)[:-1] if not looks_remote(a)], cwd, follow=True)
        elif name in ("7z", "7za", "7zr", "7zz"):
            words = operands_of(args)
            if any(a.startswith(("-i@", "-ir@")) for a in args) or any(w.startswith("@") for w in words[1:]):
                self.list_file(name)
            if words[:1] in (["a"], ["u"]):
                self.sources(name, words[2:], cwd, follow="-snl" not in args, hidden=True)
        elif name == "pax":
            values = "bfoxspEGTU"
            if has_short(args, "w", values):
                operands = operands_of(args, values)
                if has_short(args, "r", values):
                    operands = operands[:-1]
                self.sources(name, operands, cwd, follow=has_short(args, "L", values))
        elif name == "rclone":
            if any(a.startswith(("--files-from", "--include-from")) for a in args):
                self.list_file(name)
            words = operands_of(args)
            if words[:1] and words[0] in RCLONE_READING:
                sources = words[1:-1] if words[0] in RCLONE_COPYING and len(words) > 2 else words[1:]
                self.sources(name, [s for s in sources if not looks_remote(s)], cwd,
                             follow="-L" in args or "--copy-links" in args)

    def reads_names_from_stdin(self, name: str, args: list) -> bool:
        """The command takes the names of the files it reads from its standard input: cpio -o/-p, zip -@,
        tar -T -, pax -w with no operand, rsync --files-from=-."""
        if name == "cpio":
            return has_short(args, "op", "CDEFHIMOR") or has_long(args, "create") or has_long(args, "pass-through")
        if name == "zip":
            return has_short(args, "@", "bntPOZsix") or has_long(args, "names-stdin")
        if name in ("tar", "bsdtar"):
            return "-" in parse_tar_args(args, bsd=name == "bsdtar")[3]["files_from"]
        if name == "pax":
            return has_short(args, "w", "bfoxspEGTU") and not operands_of(args, "bfoxspEGTU")
        if name == "rsync":
            return "-" in rsync_files_from(args)
        return False

    # -- grep --------------------------------------------------------------------------------------------------

    @staticmethod
    def grep_recurses(name: str, flags: list) -> bool:
        if name in ("grep", "egrep", "fgrep"):
            if has_long(flags, "recursive") or has_long(flags, "dereference-recursive"):
                return True
            if any(f in ("--directories=recurse",) or (f.startswith("--dir") and f.endswith("=recurse")) for f in flags):
                return True
            if any(f == "-d" and flags[i + 1:i + 2] == ["recurse"] or f == "-drecurse" for i, f in enumerate(flags)):
                return True
            if any(f == "--directories" and flags[i + 1:i + 2] == ["recurse"] for i, f in enumerate(flags)):
                return True
            return any(f.startswith("-") and not f.startswith("--") and any(c in "rR" for c in f[1:]) for f in flags)
        if name == "rg":
            return any(f in {"--hidden", "--no-ignore", "--no-ignore-vcs", "--no-ignore-dot", "--no-ignore-parent",
                             "--no-ignore-global", "--follow", "-L"} or re.fullmatch(r"-u+", f) for f in flags)
        if name == "ag":
            return any(f in {"-u", "--unrestricted", "--skip-vcs-ignores", "--hidden", "--follow"} for f in flags)
        return False

    @staticmethod
    def grep_follows(name: str, flags: list) -> bool:
        if name in ("grep", "egrep", "fgrep"):
            return has_long(flags, "dereference-recursive") or any(
                f.startswith("-") and not f.startswith("--") and "R" in f[1:] for f in flags)
        if name == "rg":
            return any(f in {"--follow", "-L"} for f in flags)
        return name == "ag" and "--follow" in flags

    @staticmethod
    def grep_filters(args: list):
        """(exclude file globs, exclude directory globs, include globs or None) the command's own options give."""
        files, dirs, includes = [], [], None
        index = 0
        while index < len(args):
            arg = args[index]
            index += 1
            option, equals, value = arg.partition("=")
            if option in ("--exclude", "--exclude-dir", "--include", "--glob", "-g", "--iglob", "--ignore") and not equals:
                value = args[index] if index < len(args) else ""
                index += 1
            elif arg.startswith("-g") and not arg.startswith("--") and len(arg) > 2:
                option, value = "-g", arg[2:]
            elif not (arg.startswith("--") and equals):
                continue
            value = value.lower()
            if option == "--exclude":
                files.append(value)
            elif option == "--exclude-dir":
                dirs.append(value)
            elif option == "--ignore":
                files.append(value)
                dirs.append(value)
            elif option == "--include":
                includes = (includes or []) + [value]
            elif option in ("--glob", "-g", "--iglob"):
                if value.startswith("!"):
                    files.append(value[1:])
                    dirs.append(value[1:])
                else:
                    includes = (includes or []) + [value]
        return files, dirs, includes

    def grep(self, name: str, args: list, cwd) -> None:
        recursive = self.grep_recurses(name, args)
        if not recursive and name not in ("rg", "ag"):
            return
        # rg and ag read the whole tree below their path by default, except what is hidden or ignored
        visible = not recursive
        paths = self.scan.file_operands(name, args)
        files, dirs, includes = self.grep_filters(args)
        follow = self.grep_follows(name, args)
        targets = [self.resolve(p, cwd) for p in paths if not _dynamic(p)] if paths else ([Path(cwd)] if cwd is not None else [])
        if cwd is None and not paths:
            self.dynamic(name, "the working directory")
        for target in targets:
            found, unknown = self.tree(target, follow=follow, exclude_names=files, exclude_dirs=dirs, include_names=includes,
                                       visible=visible)
            self.report(name, target, found, unknown)

    # -- find --------------------------------------------------------------------------------------------------

    def could_match(self, value: str, case_insensitive: bool, kind: str = "env") -> bool:
        """The glob could match at least one secret name of this kind: a bare ``*`` too. Used to decide whether
        a filter excludes secrets, not whether it targets them."""
        S = self.S
        tokens = [*S.token, *(t + ".0.tmp" for t in S.token)]
        names = tokens if kind == "token" else [n for n in S.representative if n.lower() not in S.token]
        value = str(value)
        for secret in names:
            if fnmatch.fnmatchcase(*((secret.lower(), value.lower()) if case_insensitive else (secret, value))):
                return True
        if kind == "token" and "/" in value:  # a -path pattern sees the directory the token sits in
            samples = (f"/home/user/.shapa/{S.token[0]}", f"./.shapa/{S.token[0]}", f"./{S.token[0]}")
            return any(fnmatch.fnmatchcase(sample, value.lower() if case_insensitive else value) for sample in samples)
        return False

    @staticmethod
    def negations(args: list, index: int) -> int:
        count = 0
        while index - count - 1 >= 0 and args[index - count - 1] in ("-not", "!"):
            count += 1
        return count

    def excluded_kinds(self, args: list) -> frozenset:
        """The kinds of secret (env, token) this find's own name filters are guaranteed to exclude. Only a filter
        before the first action counts, and an ``-o``, a comma or a parenthesis ends the guarantee."""
        if any(a in ("-o", "-or", ",", "(", ")") for a in args):
            return frozenset()
        first_action = next((i for i, a in enumerate(args) if a in FIND_ACTIONS), len(args))
        excluded = set()
        for i, arg in enumerate(args[:first_action]):
            if arg in NAME_TESTS and i + 1 < first_action:
                value, ci = args[i + 1], arg in ("-iname", "-ipath")
                negations = self.negations(args, i)
                for kind in ("env", "token"):
                    could = self.could_match(value, ci, kind)
                    if negations % 2 and could:
                        excluded.add(kind)
                    elif not negations and not could:
                        excluded.add(kind)
        return frozenset(excluded)

    def find_exposure(self, args: list, cwd):
        """(search roots, excluded kinds, name targets a secret, follows links) of a find command line."""
        positional, index, follows = [], 0, "-follow" in args
        while index < len(args):
            if args[index] in ("-H", "-L", "-P"):
                follows = follows or args[index] == "-L"
            elif args[index] == "-D":
                index += 1
            elif not (args[index].startswith("-O") and args[index][2:].isdigit()):
                break
            index += 1
        while index < len(args) and not args[index].startswith("-") and args[index] not in ("!", "(", ")"):
            positional.append(args[index])
            index += 1
        roots = []
        for p in positional or ["."]:
            if _dynamic(p) or (cwd is None and not os.path.isabs(os.path.expanduser(p))):
                self.dynamic("find", p)
            else:
                roots.append(self.resolve(p, cwd))
        targets = False
        for i, arg in enumerate(args):
            if arg in NAME_TESTS and i + 1 < len(args) and self.S.looks_like_secret(args[i + 1]):
                if self.negations(args, i) % 2 == 0:
                    targets = True
        return roots, self.excluded_kinds(args), targets, follows

    def find_walk(self, via: str, exposure) -> bool:
        """The roots hold a secret of a kind the filters did not exclude. True when something was reported."""
        roots, excluded, _, follows = exposure
        if excluded >= {"env", "token"}:
            return False
        matches = (lambda name: False) if "env" in excluded else None
        reported = False
        for root in roots:
            found, unknown = self.tree(root, follow=follows, matches=matches, token="token" not in excluded)
            reported = self.report(via, root, found, unknown) or reported
        return reported

    def find(self, args: list, cwd):
        """Checks for a find command line; returns its exposure so a reader after a pipe can use it."""
        if any(a.startswith("-files0-from") for a in args):
            self.list_file("find")
        exposure = self.find_exposure(args, cwd)
        acting = "-delete" in args or any(a in EXEC_ACTIONS for a in args)
        if acting:
            if exposure[2]:
                self.scan.facts.append(Fact("secret.access", {
                    "via": "find", "arg": "a name filter", "why": "the find explicitly targets a secret-file pattern"}))
            self.find_walk("find", exposure)
        return exposure, acting

    # -- the reader after a pipe -------------------------------------------------------------------------------

    def reader_after_find(self, name: str, feeding, fed_by, preceding, stdin_redirected: bool, via_xargs: bool) -> None:
        """A command that reads file names from standard input is allowed behind a find this check can read, whose
        roots hold no secret; xargs alone also keeps reading anything else."""
        if feeding is not None and preceding == "|" and not stdin_redirected:
            _, _, targets, _ = feeding
            if targets:
                self.scan.facts.append(Fact("secret.access", {
                    "via": f"find | {name}", "arg": "a name filter", "why": "the find explicitly targets a secret-file pattern"}))
            self.find_walk(f"find | {name}", feeding)
        elif via_xargs:
            self.fed_names(fed_by)
        else:
            self.scan.facts.append(Fact("secret.names_unknown", {
                "via": name, "why": "reads the names of its files from standard input, which cannot be seen here; "
                                    "name the files on the command line, or pipe a `find` this check can read"}))

    # -- the Grep and Glob tools -------------------------------------------------------------------------------

    def search_tool(self, tool: str, directory: str, patterns, *, contents: bool) -> None:
        """A search or glob call walks ``directory`` (and every directory below it); it is denied when a secret
        file the call's own name patterns would also match is below. ``contents``: the call opens files (Grep),
        so the credential locations count; a glob only lists names."""
        S = self.S
        base = os.path.realpath(directory)
        shapes = []  # (matches the file name alone, expression)
        for pattern in patterns:
            for text in expand_braces(pattern):
                if os.path.isabs(text):  # relative to the directory searched; one outside it matches nothing here
                    relative = os.path.relpath(text, base)
                    if relative.startswith(".."):
                        continue
                    text = relative
                text = text[2:] if text.startswith("./") else text
                shapes.append(("/" not in text, glob_regex(text)))

        def matches(rel, name):
            if not (S.is_secret_name(name) or S.is_token_name(name)):
                return False
            return not patterns or any(expression.match(name if bare else rel) for bare, expression in shapes)

        found, unknown = self.tree(directory, matches_rel=matches, known=contents)
        self.report(tool, directory, found, unknown)

    def fed_names(self, fed_by) -> None:
        """xargs behind something other than a find: what that command names (``echo .env``, ``ls ~/.ssh``) or
        lists (``ls -a`` shows the dotfiles) is what xargs hands to the reader."""
        if not fed_by:
            return
        name, args, cwd = fed_by
        if name == "find" and any(a in ("-printf", "-fprintf") for a in args):
            self.scan.facts.append(Fact("secret.names_unknown", {
                "via": "find -printf | xargs", "why": "reads names that the find's format spells, which can name a secret file"}))
        if name in ("echo", "printf"):
            # a backslash escape can spell any name (printf '\056env'); each word of the decoded text is a name
            for arg in args:
                for word in decode_escapes(arg).split():
                    if word != arg:
                        self.scan.secret(word, cwd, f"{name} | xargs")
                        self.scan.path_secrets(word, cwd, f"{name} | xargs", directories=True)
        if name in ("ls", "dir", "vdir") and (has_short(args, "aA") or has_long(args, "all") or has_long(args, "almost-all")):
            self.scan.facts.append(Fact("secret.names_unknown", {
                "via": f"{name} | xargs", "why": "reads the hidden files that the listing shows, which can name a secret file"}))
        for arg in args:
            if not arg.startswith("-"):
                self.scan.secret(arg, cwd, f"{name} | xargs")
                self.scan.path_secrets(arg, cwd, f"{name} | xargs", directories=True)
