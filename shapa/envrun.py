"""``shapa env run [--env-file PATH] [--dir PATH] [--cwd PATH] -- CMD ARGS...``

The one way a program receives the repo's secret files (``.env`` and friends).
It loads them into CMD's environment (a linked worktree with none of its own uses
its main checkout's), runs CMD directly, never through a shell, and redacts every
secret value from CMD's stdout and stderr as CMD runs (``envredact.Redactor``:
URL, JSON, base64, hex and reversed forms, 8-character runs, split across writes
or lines). It passes stop signals on to CMD's whole process group, and exits with
CMD's own exit code (2 on refusal).

CMD runs in its own session with no controlling terminal and no terminal on its
stdin, so it cannot write around the pipes to ``/dev/tty``; and shapa itself is
made non-dumpable, so on Linux CMD cannot open ``/proc/<shapa>/fd/1``. After CMD
exits, an untracked text file that changed in the tree CMD ran in has each whole
value redacted; a tracked file is only named on stderr, and a secret file is left
alone.

It refuses an inline-code interpreter form (``python -c``, ``node -e``, ``sh -c``,
a bare interpreter reading its code from stdin, ...) and a CMD whose arguments
reference a secret file: neither can be redacted reliably.

Residual risk: a program that transforms a value before printing it (ciphers,
splitting it with filler characters, printing 7 characters per run) still gets
it past the redaction. This is a filter on the common paths, not a sandbox.
"""

from __future__ import annotations

import argparse
import codecs
import ctypes
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
from pathlib import Path

from shapa import envredact, envsecrets

REDACTED = envredact.REDACTED
USAGE = "usage: shapa env run [--env-file PATH | --dir PATH] [--cwd PATH] -- CMD ARGS..."

INTERPRETER_INLINE_FLAGS = {
    "python": {"-c"}, "node": {"-e", "--eval", "-p", "--print"}, "nodejs": {"-e", "--eval", "-p", "--print"},
    "ruby": {"-e"}, "irb": {"-e"}, "pry": {"-e"}, "php": {"-r"},
    "bun": {"-e", "--eval"}, "ts-node": {"-e", "--eval"}, "tsx": {"-e", "--eval"},
    "ipython": {"-c"}, "jupyter": {"-c"}, "Rscript": {"-e"}, "R": {"-e"}, "julia": {"-e", "--eval"},
    "lua": {"-e"}, "luajit": {"-e"}, "groovy": {"-e"}, "elixir": {"-e"}, "iex": {"-e"},
    "erl": {"-eval"}, "escript": {"-e"}, "ghci": {"-e"}, "guile": {"-c"}, "tclsh": {"-c"},
    "osascript": {"-e"},
    "pwsh": {"-c", "-C", "-command", "-Command", "--command", "--Command"},
    "powershell": {"-c", "-C", "-command", "-Command", "--command", "--Command"},
    "perl": set(), "deno": set(),
}
SHELL_NAMES = {"bash", "sh", "zsh", "dash", "ash", "ksh", "fish", "csh", "tcsh"}
MULTICALL_BINARIES = {"busybox", "toybox"}
PACKAGE_RUNNERS = {
    "uv": {"run"}, "uvx": None, "npx": None, "bunx": None, "bun": {"x"}, "npm": {"exec", "x"},
    "pnpm": {"dlx", "exec"}, "yarn": {"dlx", "exec"}, "poetry": {"run"}, "pipx": {"run"},
}
# name: (options that take a separate value, positionals before the command)
PROCESS_WRAPPERS = {
    "timeout": ({"-s", "--signal", "-k", "--kill-after"}, 1),
    "nice": ({"-n", "--adjustment"}, 0),
    "ionice": ({"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"}, 0),
    "stdbuf": ({"-i", "-o", "-e", "--input", "--output", "--error"}, 0),
    "setsid": (set(), 0), "nohup": (set(), 0), "exec": ({"-a"}, 0), "unbuffer": (set(), 0),
    "command": (set(), 0), "builtin": (set(), 0),
    "time": ({"-f", "--format", "-o", "--output"}, 0),
    "chrt": (set(), 1), "taskset": (set(), 1),
    "flock": ({"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"}, 1),
    "strace": ({"-o", "-e", "-p", "-s", "-u", "-E", "-I", "-a", "-b", "-O", "-P", "-S", "-X"}, 0),
    "ltrace": ({"-o", "-e", "-p", "-s", "-u", "-a", "-n"}, 0),
    "sudo": ({"-u", "--user", "-g", "--group", "-C", "-D", "--chdir", "-h", "--host", "-p", "--prompt",
              "-r", "--role", "-t", "--type", "-T", "--command-timeout", "-U", "--other-user"}, 0),
    "doas": ({"-u", "-C"}, 0),
}
XARGS_VALUE_OPTIONS = {"-a", "-d", "-E", "-e", "-I", "-i", "-J", "-L", "-l", "-n", "-P", "-R", "-S", "-s"}
FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
PYTHON_FAMILY = {"python", "ipython", "jupyter"}
PYTHON_CODE_MODULES = {"code", "codeop", "pdb", "timeit", "IPython", "ptpython", "bpython", "idlelib"}
HELP_FLAGS = {"--version", "-V", "-v", "--help", "-h"}
_MAX_UNWRAP = 12


def _normalize(name: str) -> str:
    match = re.fullmatch(r"(python|perl|ruby|php|node|lua)(\d[\w.]*)?", name)
    return match.group(1) if match else name


def _unwrap_env(words: list[str]) -> list[str]:
    rest = words[1:]
    while rest:
        word = rest[0]
        if word in ("-S", "--split-string") and len(rest) > 1:
            try:
                return shlex.split(rest[1]) + rest[2:]
            except ValueError:
                return rest[1:]
        if word.startswith("--split-string="):
            try:
                return shlex.split(word.split("=", 1)[1]) + rest[1:]
            except ValueError:
                return rest[1:]
        if word in ("-u", "--unset", "-C", "--chdir") and len(rest) > 1:
            rest = rest[2:]
        elif word == "--":
            rest = rest[1:]
            break
        elif word.startswith("-") or ("=" in word and not word.startswith("=")):
            rest = rest[1:]
        else:
            break
    return rest


def _unwrap_once(words: list[str]) -> list[str] | None:
    """``words`` minus one wrapper prefix (a launcher that runs its argument), else None."""
    name = Path(words[0]).name
    if name in MULTICALL_BINARIES and len(words) > 1 and not words[1].startswith("-"):
        return words[1:]
    if name == "env":
        return _unwrap_env(words)
    if name in PROCESS_WRAPPERS:
        takes_value, positionals = PROCESS_WRAPPERS[name]
        rest = list(words[1:])
        while rest and rest[0].startswith("-") and rest[0] != "--":
            option = rest.pop(0)
            if option in takes_value and rest:
                rest.pop(0)
        if rest and rest[0] == "--":
            rest.pop(0)
        return rest[positionals:]
    if name in PACKAGE_RUNNERS:
        required = PACKAGE_RUNNERS[name]
        rest = list(words[1:])
        skip = 0
        while skip < len(rest) and rest[skip].startswith("-"):
            skip += 1
        if required is None:
            return rest[skip:]
        if skip < len(rest) and rest[skip] in required:
            return rest[skip + 1:]
        return None
    if name == "xargs":
        rest = list(words[1:])
        while rest and rest[0].startswith("-"):
            option = rest.pop(0)
            if option in XARGS_VALUE_OPTIONS and rest:
                rest.pop(0)
        return rest
    if name == "find":
        for index, word in enumerate(words):
            if word in FIND_EXEC:
                return words[index + 1:]
    return None


def is_inline_code_form(cmd: list[str]) -> bool:
    """True when CMD (or a command a wrapper launches) is an interpreter handed its code inline,
    on stdin, or no code at all (a REPL), none of which can be redacted reliably."""
    words = list(cmd)
    for _ in range(_MAX_UNWRAP):
        if not words:
            return False
        if _runner_shell_string(words):
            return True
        inner = _unwrap_once(words)
        if inner is None:
            break
        words = inner
    else:
        return True  # nested deeper than any real command: refuse rather than guess
    if not words:
        return False
    name = _normalize(Path(words[0]).name)
    rest = words[1:]
    if name in SHELL_NAMES:
        if any(a.startswith("-") and not a.startswith("--") and "c" in a for a in rest) or "--command" in rest:
            return True
    flags = INTERPRETER_INLINE_FLAGS.get(name)
    if flags is not None:
        if any(a in flags or any(f.startswith("--") and a.startswith(f + "=") for f in flags) for a in rest):
            return True
        if name == "perl" and any(_perl_inline(a) for a in rest):
            return True
        if name in PYTHON_FAMILY and any(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a) for a in rest):
            return True  # a flag cluster such as -Sc
        if name in PYTHON_FAMILY and "-m" in rest[:-1] and \
                rest[rest.index("-m") + 1].split(".")[0] in PYTHON_CODE_MODULES:
            return True  # python -m timeit 'code', python -m code: modules whose job is to run typed code
        if name == "deno" and rest[:1] == ["eval"]:
            return True
    if name in SHELL_NAMES or name in INTERPRETER_INLINE_FLAGS:
        positional = [a for a in rest if not a.startswith("-") or a == "-"]
        if "-" in rest or (not positional and not any(a in HELP_FLAGS for a in rest)):
            return True  # code read from stdin, or a REPL
    return False


def _runner_shell_string(words: list[str]) -> bool:
    """`npx -c 'cmd'` and `npm exec --call=cmd` hand a shell string to a shell: inline code."""
    name = Path(words[0]).name
    if name not in PACKAGE_RUNNERS:
        return False
    required = PACKAGE_RUNNERS[name]
    rest = list(words[1:])
    if required is not None:
        skip = 0
        while skip < len(rest) and rest[skip].startswith("-"):
            skip += 1
        if skip >= len(rest) or rest[skip] not in required:
            return False
        rest = rest[skip + 1:]
    for arg in rest:
        if not arg.startswith("-") or arg == "--":
            return False  # the package name: what follows belongs to the package
        if arg in ("-c", "--call") or arg.startswith("--call="):
            return True
    return False


def _perl_inline(arg: str) -> bool:
    return re.fullmatch(r"-[A-Za-z]*[eE][A-Za-z]*", arg) is not None or arg in ("-n", "-p", "-ne", "-pe")


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

FORWARDED_SIGNALS = tuple(getattr(signal, n) for n in
                          ("SIGTERM", "SIGINT", "SIGHUP", "SIGQUIT", "SIGUSR1", "SIGUSR2") if hasattr(signal, n))


def forward_signals(process: subprocess.Popen) -> dict:
    """Pass a stop request to CMD's whole process group, so stopping shapa never orphans a
    server still holding its port. Returns the handlers to restore."""
    def forward(signum, _frame):
        if process.poll() is None:
            try:
                os.killpg(process.pid, signum)
            except (ProcessLookupError, PermissionError):
                try:
                    process.send_signal(signum)
                except ProcessLookupError:
                    pass
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for signum in FORWARDED_SIGNALS:
            previous[signum] = signal.signal(signum, forward)
    return previous


def _make_undumpable() -> None:
    """Linux: a non-dumpable process's /proc/<pid>/fd belongs to root, so CMD cannot reopen
    shapa's own stdout through it and print past the filter. The flag is reset by exec, so CMD
    itself is unaffected."""
    if not sys.platform.startswith("linux"):
        return
    try:
        ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE
    except (OSError, AttributeError):
        pass


def _stdin_for_child():
    try:
        return subprocess.DEVNULL if os.isatty(0) else None
    except OSError:
        return subprocess.DEVNULL


def _pump(stream, sink_name: str, redactor: envredact.Redactor, lock: threading.Lock) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    open_sink = [True]

    def emit(text: str) -> None:
        if not text:
            return
        redacted = redactor.feed(text)
        if not open_sink[0]:
            return  # the reader went away; keep draining so CMD never blocks on a full pipe
        with lock:
            try:
                sink = getattr(sys, sink_name)
                sink.write(redacted)
                sink.flush()
            except (OSError, ValueError):
                open_sink[0] = False

    try:
        while True:
            chunk = stream.read1(65536)
            if not chunk:
                break
            emit(decoder.decode(chunk))
        emit(decoder.decode(b"", final=True))
    finally:
        stream.close()


def run_command(cmd: list[str], workdir: Path, secrets: dict[str, str]) -> int:
    values = list(secrets.values())
    scan_root = envsecrets.repo_root(workdir)
    before = snapshot_mtimes(scan_root)
    env = {**os.environ, "PYTHONUNBUFFERED": "1", **secrets}
    _make_undumpable()
    try:
        process = subprocess.Popen(cmd, env=env, shell=False, cwd=workdir, stdin=_stdin_for_child(),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
    except FileNotFoundError as error:
        print(f"shapa env run: {error}", file=sys.stderr)
        return 127
    except OSError as error:
        print(f"shapa env run: cannot run {cmd[0]}: {error}", file=sys.stderr)
        return 126
    previous = forward_signals(process)
    lock = threading.Lock()
    pumps = [threading.Thread(target=_pump, args=(stream, name, envredact.Redactor(values), lock), daemon=True)
             for stream, name in ((process.stdout, "stdout"), (process.stderr, "stderr"))]
    try:
        for thread in pumps:
            thread.start()
        code = process.wait()
        for thread in pumps:
            thread.join()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    rescan_and_redact(scan_root, before, values)
    return 128 - code if code < 0 else code


# ---------------------------------------------------------------------------
# After the run: a secret the program wrote to a file instead of printing
# ---------------------------------------------------------------------------

RESCAN_SKIP_DIRS = {".git", "node_modules", ".worktrees", ".venv", "venv", "__pycache__"}
# Build output stays scanned (a bundler inlines env values into it) but does not count toward
# the cap, so a large .next cannot use the budget up before the source files are reached.
BUILD_OUTPUT_DIRS = {".next", ".turbo", ".svelte-kit", ".nuxt", ".output", ".vercel",
                     "dist", "build", "coverage"}
RESCAN_MAX_ENTRIES = 20000


def rescan_files(root: Path, max_entries: int = RESCAN_MAX_ENTRIES):
    count = 0
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in RESCAN_SKIP_DIRS]
        build_output = not BUILD_OUTPUT_DIRS.isdisjoint(Path(current).relative_to(root).parts)
        for name in files:
            if not build_output:
                count += 1
                if count > max_entries:
                    return
            yield Path(current) / name


def snapshot_mtimes(root: Path, max_entries: int = RESCAN_MAX_ENTRIES) -> dict[Path, int]:
    snapshot: dict[Path, int] = {}
    if not root.is_dir():
        return snapshot
    for path in rescan_files(root, max_entries):
        try:
            snapshot[path] = path.stat().st_mtime_ns
        except OSError:
            continue
    return snapshot


def git_tracked(path: Path) -> bool | None:
    """True when git tracks the path, False when it does not or no repository holds it, None when
    git cannot say (missing, a stub .git, a submodule)."""
    top = next((p for p in path.parents if os.path.lexists(p / ".git")), None)
    if top is None:
        return False
    try:
        result = subprocess.run(["git", "--literal-pathspecs", "-C", str(top), "ls-files",
                                 "--error-unmatch", "--", str(path.relative_to(top))],
                                capture_output=True, env=envsecrets._git_env(), timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {0: True, 1: False}.get(result.returncode)


def rescan_and_redact(root: Path, before: dict[Path, int], values, max_entries: int = RESCAN_MAX_ENTRIES) -> int:
    """Every regular text file under ``root`` that is new or changed since ``before`` has each whole
    value (and its encoded and reversed forms) redacted. A file git tracks, or whose status git cannot
    report, is never rewritten, only named on stderr; a secret file is skipped unread; a symlink is
    left alone; a file that is not UTF-8 is left alone."""
    touched = 0
    if not root.is_dir() or not values:
        return touched
    pieces = envredact.whole_pieces(values)
    for path in rescan_files(root, max_entries):
        if envsecrets.is_secret_name(path.name):
            continue
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            continue
        if before.get(path) == mtime or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        redacted = envredact.redact_whole(text, pieces)
        if redacted == text:
            continue
        tracked = git_tracked(path)
        if tracked is not False:
            reason = "git tracks it" if tracked else "git could not say whether it is tracked"
            shown = envredact.redact_whole(str(path), pieces)
            print(f"shapa env run: left {shown} as is although it changed during the run and holds a "
                  f"secret value ({reason}); check it before committing.", file=sys.stderr)
            continue
        try:
            path.write_text(redacted, encoding="utf-8")
            touched += 1
        except OSError:
            continue
    return touched


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def _secret_files(args, workdir: Path) -> list[Path] | None:
    """The files to load, or None after printing why there are none to be had."""
    if args.env_file:
        path = Path(args.env_file).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        if not path.is_file():
            print(f"shapa env run: --env-file is not a file: {path}", file=sys.stderr)
            return None
        if not envsecrets.in_repo(path, workdir):
            print(f"shapa env run: --env-file {path} is outside the repository; only the secret files of the "
                  "repo can be loaded.", file=sys.stderr)
            return None
        return [Path(os.path.realpath(path))]
    directory = Path(args.dir).expanduser().resolve() if args.dir else envsecrets.secret_dir(workdir)
    if args.dir and not envsecrets.in_repo(directory, workdir):
        print(f"shapa env run: --dir {directory} is outside the repository; only the secret files of the "
              "repo can be loaded.", file=sys.stderr)
        return None
    return envsecrets.secret_files_in(directory)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(prog="shapa env run", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", help="Load this one file instead of the repo's secret files")
    parser.add_argument("--dir", help="Directory holding the secret files (default: the repo root)")
    # A `cd app && shapa env run -- npm run dev` is two commands and may not be allowed as one;
    # --cwd makes it one.
    parser.add_argument("--cwd", help="Directory to run CMD in (default: the current one)")
    parser.add_argument("cmd", nargs=argparse.REMAINDER, help="-- CMD ARGS...")
    args = parser.parse_args(argv)
    cmd = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else args.cmd
    if not cmd:
        print(USAGE, file=sys.stderr)
        return 2
    if args.env_file and args.dir:
        print("shapa env run: give --env-file or --dir, not both.", file=sys.stderr)
        return 2
    workdir = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd()
    if not workdir.is_dir():
        print(f"shapa env run: --cwd is not a directory: {workdir}", file=sys.stderr)
        return 2
    if is_inline_code_form(cmd):
        print(f"shapa env run: refusing an inline-code interpreter form ({cmd[0]}); "
              "write the code to a file and pass that file instead.", file=sys.stderr)
        return 2
    for arg in cmd:
        # Names are checked as text and then as the real target, so a symlink named notes.txt that
        # points at a secret file is refused like the file itself.
        if envsecrets.looks_like_secret(arg) or envsecrets.resolves_to_secret(arg, workdir):
            print(f"shapa env run: refusing a command argument that references a secret file ({arg}).",
                  file=sys.stderr)
            return 2
    files = _secret_files(args, workdir)
    if files is None:
        return 2
    return run_command(cmd, workdir, envsecrets.load_secrets(files))
