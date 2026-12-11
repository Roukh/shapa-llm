"""``shapa tool rea``: a binary-analysis MCP server (an npm package the tool pack pins) run inside a
bubblewrap sandbox on one workspace.

The tool never reads a repo. Agents put what it should analyze (an app, archive, APK, binary, HAR capture,
...) in ``<workspace>/targets``; the tool writes what it finds to ``<workspace>/reports``, where agents in any
session read it and build in their own worktrees. The workspace is ``~/rea`` unless the pack names another.
Every harness starts this over stdio; its working directory does not matter.

Inside the sandbox the tool sees targets read-only and reports read-write (its working directory), /usr, /etc
and /opt read-only (and /bin, /lib, /lib64, /sbin where present: a symlink is recreated as the same symlink, a
directory bound read-only), fresh /proc, /dev and /tmp, its install prefix, node's install dir and this file
read-only, and a private writable HOME. Nothing else from the real home directory, and no repo. Every secret
file (``envsecrets.is_secret_name``) in the two workspace folders at launch is covered by a read-only /dev/null
bind (nodev, so opening it fails), and a nested ``.git`` is read-only. The environment is cleared down to PATH, HOME,
LANG, TERM, the caller's REA_* variables and the proxy variables below.

PID, IPC, UTS, cgroup and network namespaces are private: the tool has only its own loopback, where socat
relays listen, each through a Unix socket in a fresh 0700 directory under the tool's run state, bound read-only
into the sandbox:
- browser DevTools: 127.0.0.1:9222, and each port in SHAPA_REA_CDP_PORTS (comma-separated), leads to the same
  port on the host's 127.0.0.1;
- the internet: 127.0.0.1:3128 leads to ``toolproxy.py``, an HTTP forward proxy that reaches public addresses
  only. HTTP_PROXY and HTTPS_PROXY (both cases) point at it, NO_PROXY keeps 127.0.0.1 and localhost direct, and
  NODE_USE_ENV_PROXY=1 makes Node's fetch and http/https use it.
So this launcher does not exec bwrap: it starts the outside ends (socat per DevTools port, the proxy), runs
bwrap as a child on its own stdio (SIGTERM and SIGINT forwarded), then stops them, removes the directory and
exits with bwrap's status. bwrap runs this file's ``--inner`` stage with /usr/bin/python3, which starts the
inside relays and then execs node. Standard library at the top of this file only: the inner stage imports nothing
else.

Known gaps: the mask list is built once at launch, so a secret file copied into the workspace while the tool
runs is visible to it until it restarts; a DevTools connection can steer that browser (its tabs, cookies and logged-in sessions), so give the
tool a separate browser profile with no logged-in sessions; and a launcher killed outright (SIGKILL) leaves its
socat relays and socket directory behind (the proxy exits with it).
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from functools import partial
from pathlib import Path

MODULE = Path(__file__).resolve()
PROXY = MODULE.with_name("toolproxy.py")
WORKSPACE = "~/rea"
SYSTEM_DIRS = ("/usr", "/etc", "/opt", "/bin", "/lib", "/lib64", "/sbin")  # /opt: installed apps are targets too.
NAMESPACE_FLAGS = ("--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc",
                   "--unshare-uts", "--unshare-cgroup-try", "--unshare-net")  # bwrap brings up lo.
WALK_SKIP = {".git", "node_modules"}
SYSTEM_PATH = ("/usr/local/bin", "/usr/bin", "/bin")
INNER_PYTHON = "/usr/bin/python3"  # Under /usr, so the same file inside the sandbox.
RELAY_START_SECONDS = 5.0
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT)
LOOPBACK_HEX = "0100007F" if sys.byteorder == "little" else "7F000001"  # 127.0.0.1 in /proc/net/tcp.
TCP_LISTEN = "0A"
CDP_PORTS_VAR = "SHAPA_REA_CDP_PORTS"
PREFIX_VAR = "SHAPA_REA_PREFIX"
DEFAULT_CDP_PORT = 9222
PROXY_PORT = 3128  # Inside the sandbox only.
PROXY_URL = f"http://127.0.0.1:{PROXY_PORT}"
NO_PROXY = "127.0.0.1,localhost"


def workspace(spec=None):
    return Path(os.path.expanduser((spec or {}).get("workspace") or WORKSPACE))


def targets_dir(spec=None):
    """What the tool analyzes: writable by every agent session, read-only to the tool."""
    return workspace(spec) / "targets"


def reports_dir(spec=None):
    """What the tool writes: read-only to agents."""
    return workspace(spec) / "reports"


def ensure_workspace(spec=None):
    """Create targets and reports where missing; their real paths."""
    folders = (targets_dir(spec), reports_dir(spec))
    for folder in folders:
        folder.mkdir(parents=True, exist_ok=True)
    return tuple(Path(os.path.realpath(folder)) for folder in folders)


def state_home(environ=None):
    """The tool's private, writable HOME."""
    from shapa import toolpack
    return toolpack.tool_home("rea", environ) / "home"


def run_root(environ=None):
    from shapa import toolpack
    return toolpack.tool_home("rea", environ) / "run"


def rea_prefix(environ):
    """SHAPA_REA_PREFIX (tests, a scratch install) or the tool's own prefix."""
    from shapa import toolpack
    value = environ.get(PREFIX_VAR)
    return Path(value).expanduser() if value else toolpack.prefix("rea", environ)


def new_run_dir(environ=None):
    """A fresh private (0700) directory for this launch's relay sockets."""
    root = run_root(environ)
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{os.getpid()}.", dir=root)).resolve()


def within(path, parent):
    return path == parent or parent in path.parents


def cdp_ports(environ):
    """The DevTools ports the tool may reach: 9222 plus SHAPA_REA_CDP_PORTS' comma-separated ones, and an
    (entry, reason) pair per skipped entry."""
    ports, skipped = [DEFAULT_CDP_PORT], []
    for entry in (part.strip() for part in environ.get(CDP_PORTS_VAR, "").split(",")):
        if not entry:
            continue
        port = int(entry) if entry.isascii() and entry.isdigit() else 0
        if not 1 <= port <= 65535:
            skipped.append((entry, "not a port number, 1-65535"))
        elif port == PROXY_PORT:
            skipped.append((entry, f"{PROXY_PORT} is the proxy port"))
        elif port not in ports:
            ports.append(port)
    return ports, skipped


def masks(folders):
    """What the workspace folders hide from the tool: (secret files, nested .git entries). A secret-named
    link is masked at its target, unless that target is outside every folder (already invisible: the link
    dangles)."""
    from shapa import envsecrets  # Here, not at the top: the --inner stage imports nothing from the package.
    secrets, gits = [], []
    for folder in folders:
        for current, dirs, files in os.walk(folder):
            here = Path(current)
            if ".git" in dirs or ".git" in files:
                gits.append(here / ".git")
            dirs[:] = sorted(name for name in dirs if name not in WALK_SKIP)
            for name in sorted(files):
                if envsecrets.is_secret_name(name):
                    target = Path(os.path.realpath(here / name))
                    if any(within(target, granted) for granted in folders):
                        secrets.append(target)
    return list(dict.fromkeys(secrets)), gits


def find_node(environ):
    found = shutil.which("node", path=environ.get("PATH", os.defpath))
    return Path(os.path.realpath(found)) if found else None


def find_bwrap(environ):
    return shutil.which("bwrap", path=environ.get("PATH", os.defpath))


def find_socat():
    """socat from the system dirs only, so both relay ends run the same binary."""
    return shutil.which("socat", path=os.pathsep.join(SYSTEM_PATH))


def node_install_dir(node, system=SYSTEM_DIRS):
    """The tree to bind for node (`<dir>/bin/node` -> `<dir>`), or None when a system bind already shows it.
    Never a tree holding the real home: then only the binary itself."""
    if any(within(node, Path(os.path.realpath(entry))) for entry in system):
        return None
    install = node.parent.parent if node.parent.name == "bin" else node.parent
    if install == Path("/") or within(Path.home().resolve(), install):
        return node
    return install


def proxy_env():
    """What points the tool's HTTP clients (Node's included) at the proxy relay."""
    env = {}
    for name in ("HTTP_PROXY", "HTTPS_PROXY"):
        env[name] = env[name.lower()] = PROXY_URL
    env["NO_PROXY"] = env["no_proxy"] = NO_PROXY
    env["NODE_USE_ENV_PROXY"] = "1"
    return env


def sandbox_env(environ, home, node):
    env = {"PATH": ":".join(dict.fromkeys([str(node.parent), *SYSTEM_PATH])),
           "HOME": str(home),
           "LANG": environ.get("LANG") or "C.UTF-8",
           "TERM": environ.get("TERM") or "dumb"}
    env.update((name, value) for name, value in sorted(environ.items()) if name.startswith("REA_"))
    env.update(proxy_env())  # Last: a caller's own HTTP_PROXY never reaches the sandbox.
    return env


def relay_socket(run_dir, port):
    return Path(run_dir) / f"{port}.sock"


def outside_relay(socat, run_dir, port):
    """The host end of a DevTools port: the port's socket to the host's 127.0.0.1:<port>."""
    return [str(socat), f"UNIX-LISTEN:{relay_socket(run_dir, port)},fork", f"TCP:127.0.0.1:{port}"]


def proxy_command(run_dir):
    """The host end of the internet: toolproxy.py listening on the proxy port's socket."""
    return [sys.executable or INNER_PYTHON, "-I", str(PROXY), str(relay_socket(run_dir, PROXY_PORT))]


def inside_relay(socat, run_dir, port):
    """The sandbox end: 127.0.0.1:<port> in the tool's network namespace to the port's socket."""
    return [str(socat), f"TCP-LISTEN:{port},bind=127.0.0.1,fork,reuseaddr",
            f"UNIX-CONNECT:{relay_socket(run_dir, port)}"]


def sandbox_argv(targets, reports, prefix, home, node, environ, entry, args=("mcp",), ports=(), run_dir=None,
                 system=SYSTEM_DIRS):
    """The full bwrap command line: the tool's node command, or with `ports` the `--inner` stage that first
    relays them through the sockets in `run_dir`. Reads the filesystem (system dirs, the secret walk) but
    changes nothing, so tests can inspect it."""
    argv = ["bwrap", *NAMESPACE_FLAGS]
    for name in system:
        path = Path(name)
        if path.is_symlink():
            argv += ["--symlink", os.readlink(path), name]
        elif path.is_dir():
            argv += ["--ro-bind", name, name]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]  # Before any bind under /tmp.
    for path in (prefix, node_install_dir(node, system), MODULE if ports else None):
        if path is not None:
            argv += ["--ro-bind", str(path), str(path)]
    argv += ["--bind", str(home), str(home)]
    if ports:
        argv += ["--ro-bind", str(run_dir), str(run_dir)]  # Connecting to a socket needs no write access.
    argv += ["--ro-bind", str(targets), str(targets), "--bind", str(reports), str(reports)]
    secrets, gits = masks((targets, reports))  # After both folder binds, so neither covers a mask.
    for git in gits:
        argv += ["--ro-bind", str(git), str(git)]
    for secret in secrets:
        argv += ["--ro-bind", "/dev/null", str(secret)]
    argv += ["--chdir", str(reports), "--clearenv"]
    for name, value in sandbox_env(environ, home, node).items():
        argv += ["--setenv", name, value]
    command = [str(node), str(prefix / entry), *args]
    if ports:
        command = [INNER_PYTHON, "-I", str(MODULE), "--inner", str(run_dir), *map(str, ports), "--", *command]
    return argv + ["--", *command]


def fail(message):
    print(message, file=sys.stderr)
    return 1


def listening(port, table="/proc/net/tcp"):
    """Whether something listens on 127.0.0.1:<port> in this network namespace."""
    address = f"{LOOPBACK_HEX}:{port:04X}"
    try:
        with open(table) as rows:
            return any(fields[1:2] == [address] and fields[3:4] == [TCP_LISTEN] for fields in map(str.split, rows))
    except OSError:
        return False


def wait_started(process, ready, timeout=RELAY_START_SECONDS):
    """Poll `ready()` until it holds (True), or `process` exits or time runs out (False)."""
    deadline = time.monotonic() + timeout
    while not ready():
        if process.poll() is not None or time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def start_relay(port, command, ready, where):
    """A started relay process, or None after reporting why it didn't start."""
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    except OSError as error:
        fail(f"the relay for port {port} could not start {where} ({error}); the tool was not started")
        return None
    if not wait_started(process, ready):
        fail(f"the relay for port {port} did not start {where}; the tool was not started")
        stop([process])
        return None
    return process


def stop(processes):
    for process in processes:
        if process.poll() is None:
            process.terminate()
    for process in processes:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run_sandbox(argv, run_dir=None, relays=()):
    """Start each (port, command) outside end, then bwrap as a child on this process's stdio, forwarding
    SIGTERM and SIGINT to it; stop the outside ends once it exits. Returns bwrap's exit status (128 + N
    after signal N)."""
    started, sandbox = [], None

    def forward(signum, frame):
        if sandbox is None:
            raise SystemExit(128 + signum)  # Before bwrap: stop what started, then leave.
        sandbox.send_signal(signum)

    previous = {signum: signal.signal(signum, forward) for signum in FORWARDED_SIGNALS}
    try:
        for port, command in relays:
            process = start_relay(port, command, relay_socket(run_dir, port).is_socket, "outside the sandbox")
            if process is None:
                return 1
            started.append(process)
        try:
            sandbox = subprocess.Popen(argv)
        except OSError as error:
            return fail(f"could not start bwrap ({error}): install bubblewrap")
        code = sandbox.wait()
        return code if code >= 0 else 128 - code
    finally:
        stop(started)  # Still forwarding: a late signal doesn't cut the cleanup short.
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def inner(args, execv=os.execv):
    """The sandbox's first process, `--inner <socket-dir> <port>... -- <command>...`: starts the inside
    relays, then execs the command (node). Standard library only, nothing else from this package."""
    split = args.index("--") if "--" in args else -1
    if split < 1 or split == len(args) - 1:
        return fail("usage: toolrea.py --inner <socket-dir> <port>... -- <command>...")
    run_dir, ports, command = args[0], args[1:split], args[split + 1:]
    socat = find_socat()
    if socat is None:
        return fail(f"the relays need socat in {', '.join(SYSTEM_PATH)} inside the sandbox")
    for port in map(int, ports):
        relay = inside_relay(socat, run_dir, port)
        if start_relay(port, relay, partial(listening, port), "inside the sandbox") is None:
            return 1
    try:
        execv(command[0], command)
    except OSError as error:
        return fail(f"could not start {command[0]} in the sandbox ({error})")
    return 0  # Reached only when a test passes its own execv.


def main(argv=None, environ=None, run=run_sandbox):
    environ = os.environ if environ is None else environ
    from shapa import toolpack
    try:
        spec = toolpack.tool("rea", environ)
    except toolpack.PackError as error:
        return fail(f"shapa tool rea: {error}")
    entry = spec.get("entry")
    if not entry:
        return fail("shapa tool rea: the tool pack names no entry file for rea")
    prefix = Path(os.path.realpath(rea_prefix(environ)))
    if not (prefix / entry).is_file():
        return fail(f"rea is not installed in {prefix}: run `shapa tool install rea`")
    node = find_node(environ)
    if node is None:
        return fail("rea needs node on PATH")
    if find_bwrap(environ) is None:
        return fail("rea needs bwrap on PATH: install bubblewrap")
    socat = find_socat()
    if socat is None:
        return fail(f"rea's relays need socat in {', '.join(SYSTEM_PATH)}: install socat")
    if not Path(INNER_PYTHON).is_file():
        return fail(f"rea's relays need {INNER_PYTHON}")
    ports, skipped = cdp_ports(environ)
    for item, reason in skipped:
        print(f"rea: skipping {item!r} in {CDP_PORTS_VAR}: {reason}", file=sys.stderr)
    try:
        targets, reports = ensure_workspace(spec)
    except OSError as error:
        return fail(f"rea could not create its workspace in {workspace(spec)}: {error}")
    home = state_home(environ)
    home.mkdir(parents=True, exist_ok=True)
    run_dir = new_run_dir(environ)
    try:
        argv_ = sandbox_argv(targets, reports, prefix, home.resolve(), node, environ, entry,
                             spec.get("args", ["mcp"]), [*ports, PROXY_PORT], run_dir)
        relays = [(port, outside_relay(socat, run_dir, port)) for port in ports]
        return run(argv_, run_dir, relays + [(PROXY_PORT, proxy_command(run_dir))])
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(inner(sys.argv[2:]) if sys.argv[1:2] == ["--inner"] else main())
