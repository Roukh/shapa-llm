"""``shapa tool browser -- ARGS...``: the browser tool (an npm package the tool pack pins, installed under its
own prefix) behind a launcher that an agent can use.

The browser runs outside any agent sandbox: its daemon binds a Unix socket and must reach dev servers on the
host's localhost. So the launcher does what the sandbox cannot:

- it runs the pinned binary with ``--config`` pointing at a config it writes itself (no project or user config
  file is read: either could name another browser binary or Chrome flags), and refuses a ``--config`` of the
  caller's;
- it drops every environment variable the policy does not name safe (code-injection variables such as
  ``LD_PRELOAD`` and ``NODE_OPTIONS``, the browser's own ``AGENT_BROWSER_*`` settings except the display and
  session ones, Chrome and proxy variables), names only on stderr;
- it checks the command line against ``assets/tools/browser-policy.json``: verbs and options that attach to
  the operator's own browser, store credentials or run another binary are refused (the operator runs the
  binary itself), an unlisted verb is refused until someone checks it, ``file:`` URLs are refused, a profile is
  a directory path and never a name, and every path the command reads or writes is inside the current
  repository or the downloads folder of the tool and is no secret file.

``check`` is the same decision as a function, for a guard to call; the policy file is the data it reads.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import sys
import tempfile
from pathlib import Path

from shapa import envsecrets, toolpack

POLICY_FILE = Path(__file__).resolve().parent / "assets" / "tools" / "browser-policy.json"
FILE_URL = re.compile(r"(^|[^a-z0-9+.-])file:", re.I)
MAX_BATCH_DEPTH = 2


def load_policy(path: Path | None = None) -> dict:
    data = json.loads((path or POLICY_FILE).read_text(encoding="utf-8"))
    return {
        "verbs": set(data["verbs"]),
        "operator_verbs": dict(data["operator_verbs"]),
        "operator_options": dict(data["operator_options"]),
        "value_options": set(data["value_options"]),
        "read_options": set(data["read_options"]),
        "write_options": set(data["write_options"]),
        "safe_env": set(data["safe_env"]),
        "pass_env": set(data["pass_env"]),
        "pass_prefixes": tuple(data["pass_env_prefixes"]),
        "drop_prefixes": tuple(data["drop_env_prefixes"]),
        "drop_names": set(data["drop_env_names"]),
    }


def option_values(args, names) -> list[str]:
    """Values of the named options, in ``--opt value`` and ``--opt=value`` form."""
    values = []
    for index, arg in enumerate(args):
        option, has_value, value = arg.partition("=")
        if option in names:
            if has_value:
                values.append(value)
            elif index + 1 < len(args):
                values.append(args[index + 1])
    return values


def positionals(args, value_options) -> list[str]:
    """The words that are not options or option values. A boolean flag may carry a ``true``/``false`` value
    (``--headed false``), which is skipped too."""
    words, skip, after_flag = [], False, False
    for arg in args:
        if skip:
            skip = False
        elif after_flag and arg.lower() in {"true", "false"}:
            after_flag = False
        elif arg.startswith("-") and arg != "-":
            skip = "=" not in arg and arg in value_options
            after_flag = not skip and "=" not in arg
        else:
            after_flag = False
            words.append(arg)
    return words


def path_arguments(words) -> tuple[list[str], list[str]]:
    """(read paths, write paths) among the positional words of one command."""
    verb, rest = words[0], words[1:]
    sub = rest[0] if rest else None
    if verb == "upload":
        return rest[1:], []
    if verb in {"screenshot", "pdf"}:
        return [], rest
    if verb == "download":
        return [], rest[1:]
    if verb == "state":
        return (rest[1:], []) if sub == "load" else ([], rest[1:]) if sub == "save" else ([], [])
    if verb in {"trace", "profiler", "record"} and sub in {"start", "stop"}:
        return [], rest[1:2]
    if verb == "network" and sub == "har":
        return [], rest[2:]
    return [], []


def check(args, policy=None, path_problem=None, depth=0) -> str | None:
    """Why this command line may not run through the launcher, or None. ``path_problem(path, write)`` returns
    a reason for a path outside the allowed roots, or None."""
    policy = policy or load_policy()
    if depth > MAX_BATCH_DEPTH:
        return "a batch nests too deep to check."
    if any(FILE_URL.search(arg) for arg in args):
        return "file: URLs are refused (the browser runs outside the sandbox); serve the file over http instead."
    for arg in args:
        option = arg.split("=", 1)[0]
        if option in policy["operator_options"]:
            return f"{option} {policy['operator_options'][option]}; that stays an operator action."
    words = positionals(args, policy["value_options"])
    if not words:
        return None
    verb = words[0]
    if verb in policy["operator_verbs"]:
        return f"`{verb}` {policy['operator_verbs'][verb]}; that stays an operator action."
    if verb not in policy["verbs"]:
        return f"`{verb}` is not on the checked list of browser verbs; that stays an operator action until someone checks it."
    if verb == "set" and words[1:2] == ["credentials"]:
        return "`set credentials` puts a password in argv; that stays an operator action."
    if verb == "install" and "--with-deps" in args:
        return "`install --with-deps` installs system packages with sudo; that stays an operator action."
    for profile in option_values(args, {"--profile"}):
        if not profile.startswith(("/", ".", "~")):
            return (f"--profile {profile} reuses a named browser profile and its logins; "
                    "pass a directory path inside the workspace instead.")
    if verb == "batch":
        commands = words[1:]
        if not commands:
            return "a batch reading commands from stdin cannot be checked; pass each command as an argument."
        for command in commands:
            try:
                inner = shlex.split(command)
            except ValueError:
                return f"a batch command cannot be parsed: {command}"
            reason = check(inner, policy, path_problem, depth + 1)
            if reason:
                return reason
        return None
    reads, writes = path_arguments(words)
    reads = reads + option_values(args, policy["read_options"])
    writes = writes + option_values(args, policy["write_options"] | {"--profile"})
    for path, write in [(p, False) for p in reads] + [(p, True) for p in writes]:
        problem = path_problem(path, write) if path_problem else "no path policy available"
        if problem:
            return f"{'writes' if write else 'reads'} {path}: {problem}"
    return None


def path_policy(roots: list[Path], cwd: Path):
    """A ``path_problem`` function: a path must resolve inside one of ``roots`` and not be a secret file."""
    real_roots = [Path(os.path.realpath(r)) for r in roots]

    def problem(path: str, write: bool) -> str | None:
        if envsecrets.looks_like_secret(path) or envsecrets.resolves_to_secret(path, cwd):
            return "a secret file"
        text = os.path.expanduser(path)
        target = Path(os.path.realpath(text if os.path.isabs(text) else cwd / text))
        if any(target == root or root in target.parents for root in real_roots):
            return None
        return "outside the repository and the downloads folder"

    return problem


SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"


def launcher_env(environ, policy=None, home=None) -> tuple[dict[str, str], list[str]]:
    """(the environment the browser gets, the names of unsafe variables that were dropped). An allowlist:
    the policy's safe settings, the locale and the display; everything else is left out, since the browser
    runs outside any sandbox and finds what to execute and load through variables such as ``HOME``,
    ``XDG_*``, ``GCONV_PATH`` and ``SSLKEYLOGFILE``. ``HOME`` is the account's real home (``home``) and
    ``PATH`` the system directories: the caller's would let it name the browser."""
    policy = policy or load_policy()
    kept, dropped = {}, []
    for name, value in environ.items():
        if name in ("HOME", "PATH"):
            continue
        if name in policy["safe_env"] or name in policy["pass_env"] or name.startswith(policy["pass_prefixes"]):
            kept[name] = value
        elif name in policy["drop_names"] or name.startswith(policy["drop_prefixes"]):
            dropped.append(name)
    kept["HOME"] = str(home) if home else str(toolpack.trusted_home())
    kept["PATH"] = SAFE_PATH
    return dict(sorted(kept.items())), sorted(dropped)


def platform_key() -> str | None:
    system = {"linux": "linux", "darwin": "darwin"}.get(sys.platform)
    machine = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    return f"{system}-{machine}" if system and machine else None


def pinned_config(prefix: Path) -> str:
    """The pinned config: page-initiated downloads land in the prefix, not the default downloads folder."""
    return json.dumps({"downloadPath": str(prefix / "downloads")}, indent=2) + "\n"


def write_config(prefix: Path) -> Path:
    config = prefix / "config.json"
    text = pinned_config(prefix)
    (prefix / "downloads").mkdir(parents=True, exist_ok=True)
    if not config.is_file() or config.is_symlink() or config.read_text() != text:
        fd, tmp = tempfile.mkstemp(dir=prefix, prefix=".config.", suffix=".tmp")
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp, config)
    return config


def launch_argv(binary: Path, config: Path, args) -> list[str]:
    return [str(binary), "--config", str(config), *args]


def main(argv=None, environ=None, execve=os.execve) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # The binary runs outside any sandbox, so where it is found never comes from the environment of the
    # caller: the pack and the prefix are located from the user's real home. The caller's environment is still
    # what the browser gets, after launcher_env has dropped what could run other code.
    locate = toolpack.trusted_environ() if environ is None else environ
    environ = dict(os.environ if environ is None else environ)
    if argv[:1] == ["--"]:
        argv = argv[1:]
    try:
        spec = toolpack.tool("browser", locate)
    except toolpack.PackError as error:
        print(f"shapa tool browser: {error}", file=sys.stderr)
        return 1
    prefix = toolpack.prefix("browser", locate)
    key = platform_key()
    binary_rel = (spec.get("binaries") or {}).get(key or "")
    if not binary_rel:
        print(f"shapa tool browser: the tool pack has no browser binary for {key or sys.platform}", file=sys.stderr)
        return 1
    binary = prefix / binary_rel
    if not toolpack.installed("browser", locate) or not os.access(binary, os.X_OK):
        print(f"shapa tool browser: {spec['package']} {spec['version']} is not installed in {prefix}; "
              "run `shapa tool install browser`", file=sys.stderr)
        return 1
    cwd = Path.cwd()
    policy = load_policy()
    reason = check(argv, policy, path_policy([envsecrets.repo_root(cwd), prefix / "downloads"], cwd))
    if reason:
        print(f"shapa tool browser: {reason}", file=sys.stderr)
        return 2
    env, dropped = launcher_env(environ, policy, home=locate.get("HOME"))
    if dropped:
        print(f"shapa tool browser: dropped {len(dropped)} environment variable(s): {', '.join(dropped)}",
              file=sys.stderr)
    config = write_config(prefix)
    command = launch_argv(binary, config, argv)
    execve(command[0], command, env)
    return 0  # Reached only when a test passes its own execve.
