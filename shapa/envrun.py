"""``shapa env run [--env-file PATH] [--dir PATH] [--cwd PATH] -- CMD ARGS...``

The one way a program receives the repo's secret files (``.env`` and friends).
It loads them into CMD's environment (a linked worktree with none of its own uses
its main checkout's), runs CMD directly, never through a shell, and redacts every
secret value from CMD's stdout and stderr as CMD runs (``envredact.Redactor``:
URL, JSON, base64, hex and reversed forms, 8-character runs, split across writes
or lines). It passes stop signals on to CMD's whole process group, and exits with
CMD's own exit code (2 on refusal).

It starts only programs on an allowlist (``ENV_RUN_ALLOWED``: dev and test runners such as npm, node,
pytest, uv, cargo, go, make; the operator extends it, until F39 reads ``[env] run`` from shapa.toml),
resolved to an absolute path outside the repository and its working directory, and never a wrapper
or indirection form (``env``, a shell, ``script``, ``setsid``, ``git``, ``cp``, ``cat``, ``dd``,
``base64``, ...), nor an allowed runner told to launch one (``npm exec -- sh``). A program that runs
the repo's own scripts (``npm run``, ``make``) runs whatever those scripts say: that is the threat
model below.

What it does to keep CMD from printing around the filter: CMD runs in its own session with
no controlling terminal; its stdin is empty (``--stdin`` pumps shapa's own stdin through a
pipe), its stdout and stderr are pipes the redactor owns, and it inherits no other
descriptor; shapa itself is non-dumpable, so CMD cannot open ``/proc/<shapa>/fd/1``; an
argument that names ``/proc/*/environ``, ``/proc/*/mem``, ``/proc/*/fd/*``, ``/dev/fd/*`` or
``/dev/std*`` is refused. Where bubblewrap or ``unshare`` can make one, CMD also runs in its
own PID namespace with a fresh ``/proc``: it then cannot see the shell that started shapa, or
the harness above it, so it cannot open their ``/proc/<pid>/fd/1`` either, and a process that
outlives CMD is killed with it. ``--strict`` refuses to run without that namespace; otherwise
shapa warns on stderr and runs. After CMD exits, an untracked text file that changed in the
tree CMD ran in has each whole value redacted; a tracked file is only named on stderr, and a
secret file is left alone.

It refuses an inline-code interpreter form (``python -c``, ``node -e``, ``sh -c``,
``awk 'prog'``, ``jq`` and ``sed`` programs given on the command line, a bare interpreter
reading its code from stdin, ...) and a CMD whose arguments reference a secret file.

THREAT MODEL. This is not a sandbox: it stops accidents and the listed paths. Code the agent
itself writes and runs under ``env run`` can read its own environment and print it in any form
it likes (a cipher, filler characters, 7 characters per run, the exit status). The same user
can read ``/proc/<pid>/environ`` of CMD from outside while CMD runs: a PID namespace does not
hide a process from the namespace above it, and only another user id, or a harness rule on
those reads (the guard engine's job, ``shapa hook pretool``), closes that. The filter is for
the ordinary program that logs a key it was given.
"""

from __future__ import annotations

import argparse
import codecs
import ctypes
import os
import posixpath
import re
import shlex
import shutil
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
PYTHON_CODE_MODULES = {"code", "codeop", "pdb", "pydoc", "timeit", "IPython", "ptpython", "bpython", "idlelib"}
HELP_FLAGS = {"--version", "-V", "-v", "--help", "-h"}
AWK_NAMES = {"awk", "gawk", "mawk", "nawk", "original-awk", "goawk"}
STDIN_PATH = re.compile(r"/dev/(?:stdin|fd/\d+)|/proc/(?:self|thread-self|\d+)/fd/\d+")

# Paths into a process's own memory and descriptors. Any of them reads an environment that holds the
# secrets (`/proc/self/environ`) or writes past the pipes the redactor owns (`/proc/<pid>/fd/1`).
PROCESS_PATH = re.compile(
    r"/proc/(?:self|thread-self|\d+)(?:/|$)"  # any per-process directory, so `-C /proc/self` and `cwd` too
    r"|/proc/[^/]+/(?:environ|mem|fd|fdinfo|task|root|map_files)(?:/|$)"
    r"|/dev/(?:fd|stdin|stdout|stderr)(?:/|$)")
_EMBEDDED_PATH = re.compile(r"/(?:proc|dev)/.*", re.S)
_MAX_LINK_HOPS = 40


def _link_reason(path: str) -> bool:
    """Whether a symlink on the way to ``path`` (a component or a hop of its chain) leads into a process's
    own memory or descriptors. ``realpath`` follows `/proc/<pid>/fd/1` on to whatever it holds, so the
    resolved path looks ordinary: each link's own target is read instead."""
    parts = Path(path).parts
    current = Path(parts[0]) if parts else Path("/")
    for part in parts[1:]:
        current = current / part
        hops = 0
        while hops < _MAX_LINK_HOPS:
            try:
                if not current.is_symlink():
                    break
                target = os.readlink(current)
            except (OSError, ValueError):
                break
            target = posixpath.normpath(target if os.path.isabs(target) else str(current.parent / target))
            if PROCESS_PATH.match(target):
                return True
            current = Path(target)
            hops += 1
    return False


def process_path_reason(arg: str, workdir: Path) -> str | None:
    """Why an argument names a process's memory or descriptors, else None: by its text (embedded in an
    option such as ``--output=/proc/self/environ`` or ``of=...``, ``..`` and ``//`` folded), by each
    symlink on the way (a link to `/proc/<pid>/fd/1` is refused though it resolves to a plain file), and
    by where the path resolves to."""
    candidates = {arg}
    for piece in re.split(r"[=:,]", arg):
        candidates.add(piece)
    for candidate in candidates:
        for found in _EMBEDDED_PATH.findall(candidate):
            if PROCESS_PATH.match(posixpath.normpath(found)):
                return f"{arg} reaches a process's own memory or descriptors"
        if not candidate:
            continue
        full = candidate if os.path.isabs(candidate) else str(workdir / candidate)
        try:
            resolved = os.path.realpath(full)
        except (OSError, ValueError):
            continue
        if PROCESS_PATH.match(resolved) or _link_reason(os.path.abspath(full)):
            return f"{arg} resolves to a process's own memory or descriptors"
    return None


# TODO(F39): read `[env] run = [...]` from the layered shapa.toml policy (operator-owned) instead of this
# constant. Until then it is the one place the operator extends the list.
ENV_RUN_ALLOWED = frozenset({
    "npm", "npx", "pnpm", "yarn", "bun", "bunx", "node", "deno", "next", "vite", "pytest", "uv", "uvx",
    "cargo", "go", "make", "wrangler", "python",
})
#: Programs that launch another program, run a shell string or copy bytes anywhere: never started, and
#: refused too when an allowed runner is told to launch one (`npm exec -- sh`).
WRAPPER_PROGRAMS = frozenset({
    "env", "sh", "bash", "zsh", "dash", "ash", "ksh", "fish", "csh", "tcsh", "script", "setsid", "nohup",
    "timeout", "xargs", "git", "busybox", "toybox", "perl", "ruby", "php", "lua", "awk", "gawk", "mawk", "nawk",
    "jq", "sed", "cp", "mv", "ln", "cat", "od", "xxd", "hexdump", "base32", "base64", "dd", "tee", "find", "sudo",
    "doas", "nice", "ionice", "stdbuf", "strace", "ltrace", "flock", "chrt", "taskset", "time", "exec", "command",
    "builtin", "unbuffer", "expect", "socat", "nc", "ncat", "gdb", "vim", "vi", "nvim", "emacs", "sqlite3",
})


def resolve_program(name: str, workdir: Path, path_env: str, root: Path | None = None) -> str | None:
    """The absolute path of the program ``name`` names, or None when none outside the repository's writable
    tree (the repo root and the working directory) can be found. A program inside the repo is whatever an
    agent put there; a PATH entry inside it is skipped for the next one."""
    guarded = [Path(os.path.realpath(p)) for p in (root or envsecrets.repo_root(workdir), workdir)]

    def outside(path: str) -> bool:
        return not any(g == Path(os.path.realpath(path)) or g in Path(os.path.realpath(path)).parents
                       or g in Path(os.path.abspath(path)).parents for g in guarded)

    def usable(path: str) -> bool:
        return os.path.isfile(path) and os.access(path, os.X_OK) and outside(path)

    if os.path.sep in name:
        candidate = os.path.abspath(name if os.path.isabs(name) else str(workdir / name))
        return candidate if usable(candidate) else None
    for entry in path_env.split(os.pathsep):
        if not os.path.isabs(entry):
            continue  # an empty or relative entry is the working directory
        candidate = os.path.join(entry, name)
        if usable(candidate):
            return candidate
    return None


def program_reason(cmd: list[str], workdir: Path, path_env: str) -> tuple[str | None, str | None]:
    """(the absolute path to start, None) or (None, why CMD is refused)."""
    name = Path(cmd[0]).name
    key = _normalize(name)
    if name in WRAPPER_PROGRAMS or key in WRAPPER_PROGRAMS:
        return None, f"{name} is a wrapper or indirection form"
    if key not in ENV_RUN_ALLOWED:
        return None, f"{name} is not on the allowlist"
    for arg in cmd[1:]:
        if not arg.startswith("-") and (Path(arg).name in WRAPPER_PROGRAMS or arg in WRAPPER_PROGRAMS):
            return None, f"{name} was told to launch {arg}, a wrapper or indirection form"
    if key == "make" and any(a == "--eval" or a.startswith("--eval=") for a in cmd[1:]):
        return None, "make --eval runs a makefile line given on the command line"
    resolved = resolve_program(cmd[0], workdir, path_env)
    if resolved is None:
        return None, f"{name} is not found outside the repository and its working directory"
    return resolved, None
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
        if any(STDIN_PATH.fullmatch(a) for a in rest):
            return True  # `python3 /dev/stdin`: the same, through a path
    if name in AWK_NAMES:
        return not any(a in ("-f", "--file") or a.startswith("--file=") or re.fullmatch(r"-f.+", a) for a in rest) \
            and not any(a in HELP_FLAGS or a == "--version" for a in rest)
    if name == "jq":
        return not any(a in ("-f", "--from-file") or a.startswith("--from-file=") for a in rest) \
            and not any(a in HELP_FLAGS for a in rest)
    if name == "sed":
        script_file = any(a in ("-f", "--file") or a.startswith("--file=") for a in rest)
        script_inline = any(a in ("-e", "--expression") or a.startswith("--expression=") for a in rest)
        return not ("--sandbox" in rest or (script_file and not script_inline)) \
            and not any(a in HELP_FLAGS for a in rest)  # `e` and `w` run commands and write files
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


def _pump_stdin(process: subprocess.Popen) -> None:
    """Copy shapa's own stdin into CMD's pipe, so CMD holds no descriptor of the caller's."""
    try:
        source = sys.stdin.buffer
        while True:
            chunk = source.read1(65536)
            if not chunk:
                break
            process.stdin.write(chunk)
            process.stdin.flush()
    except (OSError, ValueError, AttributeError):
        pass
    finally:
        try:
            process.stdin.close()
        except (OSError, ValueError):
            pass


_NAMESPACE_PROBES: dict[tuple, bool] = {}


def _probe_namespace(argv: list[str]) -> bool:
    """Whether ``argv`` (a namespace launcher) can run a command here: unprivileged user namespaces are
    off on some kernels and in most containers."""
    key = tuple(argv)
    if key not in _NAMESPACE_PROBES:
        try:
            result = subprocess.run([*argv, "true"], stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                                    check=False)
            _NAMESPACE_PROBES[key] = result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _NAMESPACE_PROBES[key] = False
    return _NAMESPACE_PROBES[key]


def namespace_prefix(which=shutil.which, probe=None, workdir: Path | None = None) -> list[str] | None:
    """The command words that put what follows in a new PID namespace with its own ``/proc``, or None when
    neither bubblewrap nor ``unshare`` can make one here. The tree is the same one (``--bind / /``): only
    the process table changes, so CMD cannot see, or open the descriptors of, its ancestors."""
    probe = probe or _probe_namespace
    bwrap = which("bwrap")
    if bwrap:
        argv = [bwrap, "--bind", "/", "/", "--dev-bind", "/dev", "/dev", "--proc", "/proc", "--unshare-pid",
                "--die-with-parent"]
        if workdir is not None:
            argv += ["--chdir", str(workdir)]
        if probe(argv):
            return argv
    unshare = which("unshare")
    if unshare:
        argv = [unshare, "--user", "--map-current-user", "--pid", "--fork", "--kill-child", "--mount-proc"]
        if probe(argv):
            return argv
    return None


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


def run_command(cmd: list[str], workdir: Path, secrets: dict[str, str], isolation: list[str] | None = None,
                pass_stdin: bool = False) -> int:
    values = list(secrets.values())
    scan_root = envsecrets.repo_root(workdir)
    before = snapshot_mtimes(scan_root)
    env = {**os.environ, "PYTHONUNBUFFERED": "1", **secrets}
    if isolation and shutil.which(cmd[0], path=env.get("PATH", os.defpath)) is None and os.path.sep not in cmd[0]:
        print(f"shapa env run: {cmd[0]}: command not found", file=sys.stderr)
        return 127  # The launcher would report its own failure for a missing command
    _make_undumpable()
    try:
        process = subprocess.Popen([*(isolation or []), *cmd], env=env, shell=False, cwd=workdir,
                                   stdin=subprocess.PIPE if pass_stdin else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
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
    if pass_stdin:
        threading.Thread(target=_pump_stdin, args=(process,), daemon=True).start()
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
    parser.add_argument("--stdin", action="store_true",
                        help="Pass this process's stdin to CMD (through a pipe; the default is an empty stdin)")
    parser.add_argument("--strict", action="store_true",
                        help="Refuse to run unless CMD can run in its own PID namespace")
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
    resolved, why = program_reason(cmd, workdir, os.environ.get("PATH", os.defpath))
    if why:
        print(f"shapa env run: refusing: {why}. It starts only the programs on its allowlist "
              f"({', '.join(sorted(ENV_RUN_ALLOWED))}), each from outside the repository; the operator extends "
              "ENV_RUN_ALLOWED in shapa/envrun.py (until the [env] run list of the shapa.toml policy exists).",
              file=sys.stderr)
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
        reason = process_path_reason(arg, workdir)
        if reason:
            print(f"shapa env run: refusing a command argument that names a process's memory or "
                  f"descriptors ({reason}).", file=sys.stderr)
            return 2
    cmd = [resolved, *cmd[1:]]
    isolation = namespace_prefix(workdir=workdir)
    if isolation is None:
        if args.strict:
            print("shapa env run: --strict needs a PID namespace (bubblewrap, or unshare with user "
                  "namespaces enabled), and none can be made here.", file=sys.stderr)
            return 2
        print("shapa env run: warning: no PID namespace is available here, so CMD can see the processes "
              "above it (use --strict to refuse).", file=sys.stderr)
    files = _secret_files(args, workdir)
    if files is None:
        return 2
    return run_command(cmd, workdir, envsecrets.load_secrets(files), isolation, args.stdin)
