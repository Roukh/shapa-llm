"""Tool packs: where the pins of the tools that ``shapa tool`` runs live.

The engine is public and carries no pin. A pack is a directory the operator owns (``$SHAPA_TOOL_PACK``,
else ``$SHAPA_HOME/tool-pack``, default ``~/.shapa/tool-pack``) holding ``pack.json`` and one npm lockfile
per tool::

    {"format": 1,
     "tools": {"rea":     {"package": "example-rea", "version": "1.0.0", "lockfile": "rea/package-lock.json",
                           "entry": "node_modules/example-rea/bin/rea.mjs", "args": ["mcp"],
                           "workspace": "~/rea", "cdp_ports": [9333]},
               "browser": {"package": "example-browser", "version": "1.0.0", "lockfile": "browser/package-lock.json",
                           "binaries": {"linux-x64": "node_modules/example-browser/bin/browser-linux-x64"}}}}

``shapa/assets/tool-pack.example/`` is a synthetic example of the shape. Everything in a pack is untrusted
until ``load`` has checked it: a package name that npm accepts, an exact version (no range, no tag), a
lockfile inside the pack that resolves that package at exactly that version with an integrity hash, and
paths that stay inside their prefix.

``install`` writes a package.json for the one pinned package, copies the lockfile beside it and runs
``npm ci --ignore-scripts`` under the tool's own prefix, so no install script of any dependency runs and the
tree is exactly what the lockfile says. It never uses ``npm -g``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

PACK_ENV = "SHAPA_TOOL_PACK"
FORMAT = 1
NAME_RE = re.compile(r"^(@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$")
TOOL_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
SYSTEM_PATH = ("/usr/local/bin", "/usr/bin", "/bin")
REGISTRY = "https://registry.npmjs.org/"
INTEGRITY_RE = re.compile(r"^sha(?:512|384|256)-[A-Za-z0-9+/]+={0,2}$")
MAX_LOCK_BYTES = 20 * 1024 * 1024
MAX_PACK_BYTES = 1024 * 1024
INSTALL_TIMEOUT = 600
KNOWN_TOOLS = ("rea", "browser")
PROXY_PORT = 3128  # the port of the proxy relay inside the rea sandbox (toolrea.PROXY_PORT)


class PackError(ValueError):
    """The pack is missing or does not pass the checks; the message says what and where."""


def trusted_home() -> Path:
    """The home directory of the user this process runs as, from the account database, never from $HOME."""
    try:
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, OSError):
        return Path.home()


def trusted_environ() -> dict[str, str]:
    """What the launchers locate the pack and the install from: the user's real home and no variable that
    names a pack, a home or a prefix. A launcher that runs a binary outside any sandbox, or binds a prefix
    into one, must not let the environment of whoever typed the command point it somewhere else. The REA_*
    variables pass through: they are the settings of the sandboxed tool, which sees nothing else."""
    source = os.environ
    env = {"PATH": source.get("PATH", os.defpath), "HOME": str(trusted_home())}
    for name in ("LANG", "TERM"):
        if source.get(name):
            env[name] = source[name]
    env.update((name, value) for name, value in source.items() if name.startswith("REA_"))
    return env


def shapa_home(environ=None) -> Path:
    environ = os.environ if environ is None else environ
    value = environ.get("SHAPA_HOME")
    return Path(value).expanduser() if value else trusted_home() / ".shapa"


def pack_dir(environ=None) -> Path:
    environ = os.environ if environ is None else environ
    value = environ.get(PACK_ENV)
    return Path(value).expanduser() if value else shapa_home(environ) / "tool-pack"


def tool_home(tool: str, environ=None) -> Path:
    """The tool's own directory: its prefix, private HOME and run state live under it."""
    return shapa_home(environ) / "tools" / tool


def prefix(tool: str, environ=None) -> Path:
    return tool_home(tool, environ) / "prefix"


def _inside(base: Path | None, relative: str, what: str) -> Path:
    """``relative`` joined to ``base``, refused when it is absolute, climbs out, or crosses a symlink.
    With no base (a path inside an install prefix that does not exist yet) only the first two apply."""
    if not isinstance(relative, str) or not relative or "\0" in relative:
        raise PackError(f"{what} must be a relative path")
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise PackError(f"{what} must stay inside its directory: {relative!r}")
    if base is None:
        return path
    current = base
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise PackError(f"{what} goes through a symlink: {relative!r}")
    return base / path


def _check_lock(lock: Path, package: str, version: str, what: str) -> None:
    try:
        if lock.stat().st_size > MAX_LOCK_BYTES:
            raise PackError(f"{what}: lockfile is over {MAX_LOCK_BYTES} bytes")
        data = json.loads(lock.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PackError(f"{what}: cannot read lockfile {lock}: {error}") from None
    if not isinstance(data, dict) or not isinstance(data.get("packages"), dict):
        raise PackError(f"{what}: {lock} is not an npm lockfile (lockfileVersion 2 or 3)")
    entry = data["packages"].get(f"node_modules/{package}")
    if not isinstance(entry, dict) or entry.get("version") != version:
        raise PackError(f"{what}: the lockfile does not resolve {package} at exactly {version}")
    if not isinstance(entry.get("integrity"), str) or not entry["integrity"].startswith("sha"):
        raise PackError(f"{what}: the lockfile has no integrity hash for {package}")
    for key, item in data["packages"].items():
        if key:  # "" is the root project, which holds no tarball
            _check_entry(key, item, what)


def _check_entry(key: str, item, what: str) -> None:
    """One locked package: a registry tarball of exactly its name and version, with an integrity hash. A
    lockfile that points ``resolved`` at another host, a git repository or a path installs whatever that
    serves under the pinned name, hash and all."""
    if not isinstance(item, dict):
        raise PackError(f"{what}: lockfile entry {key!r} is not an object")
    name = key.rsplit("node_modules/", 1)[-1] if "node_modules/" in key else ""
    name = item.get("name") if isinstance(item.get("name"), str) and NAME_RE.fullmatch(item["name"]) else name
    if item.get("link"):
        raise PackError(f"{what}: lockfile entry {key!r} is a link, not a registry package")
    if not NAME_RE.fullmatch(name or ""):
        raise PackError(f"{what}: lockfile entry {key!r} is not a package under node_modules")
    if item.get("inBundle"):
        return  # Inside its parent's tarball, which the parent's integrity covers.
    version = item.get("version")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise PackError(f"{what}: lockfile entry {name} has no exact version")
    if item.get("resolved") != f"{REGISTRY}{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz":
        raise PackError(f"{what}: lockfile entry {name} {version} does not resolve to its tarball on {REGISTRY} "
                        f"(resolved: {str(item.get('resolved'))[:120]!r})")
    if not isinstance(item.get("integrity"), str) or not INTEGRITY_RE.fullmatch(item["integrity"]):
        raise PackError(f"{what}: lockfile entry {name} {version} has no sha integrity hash")


def _check_tool(name: str, spec, base: Path) -> dict:
    what = f"tool {name!r}"
    if not isinstance(spec, dict):
        raise PackError(f"{what} must be an object")
    package, version = spec.get("package"), spec.get("version")
    if not isinstance(package, str) or not NAME_RE.fullmatch(package):
        raise PackError(f"{what}: package must be an npm package name")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise PackError(f"{what}: version must be one exact version such as 1.2.3, not a range or a tag")
    lock = _inside(base, spec.get("lockfile"), f"{what} lockfile")
    if not lock.is_file():
        raise PackError(f"{what}: lockfile {lock} does not exist")
    _check_lock(lock, package, version, what)
    clean = {"package": package, "version": version, "lockfile": lock}
    for key in ("entry",):
        if key in spec:
            clean[key] = _inside(None, spec[key], f"{what} {key}").as_posix()
    if "args" in spec:
        args = spec["args"]
        if not isinstance(args, list) or not all(isinstance(a, str) and "\0" not in a for a in args):
            raise PackError(f"{what}: args must be a list of strings")
        clean["args"] = list(args)
    if "cdp_ports" in spec:
        ports = spec["cdp_ports"]
        if (not isinstance(ports, list) or len(ports) > 16
                or not all(type(p) is int and 1 <= p <= 65535 and p != PROXY_PORT for p in ports)):
            raise PackError(f"{what}: cdp_ports must be a list of at most 16 port numbers (1-65535, not {PROXY_PORT})")
        clean["cdp_ports"] = list(dict.fromkeys(ports))
    if "workspace" in spec:
        if not isinstance(spec["workspace"], str) or not spec["workspace"] or "\0" in spec["workspace"]:
            raise PackError(f"{what}: workspace must be a path")
        clean["workspace"] = spec["workspace"]
    if "binaries" in spec:
        binaries = spec["binaries"]
        if not isinstance(binaries, dict):
            raise PackError(f"{what}: binaries must map a platform to a path")
        clean["binaries"] = {str(k): _inside(None, v, f"{what} binary {k}").as_posix()
                             for k, v in binaries.items()}
    return clean


def load(environ=None) -> dict[str, dict]:
    """The checked tools of the pack, ``{name: spec}``. Raises PackError, naming where to look."""
    directory = pack_dir(environ)
    path = directory / "pack.json"
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise PackError(f"no tool pack at {directory}: it must hold pack.json "
                        "(shapa/assets/tool-pack.example shows the shape)")
    try:
        if path.stat().st_size > MAX_PACK_BYTES:
            raise PackError(f"{path} is over {MAX_PACK_BYTES} bytes")
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PackError(f"cannot read {path}: {error}") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("tools"), dict):
        raise PackError(f"{path}: expected {{\"format\": {FORMAT}, \"tools\": {{...}}}}")
    return {name: _check_tool(name, spec, directory) for name, spec in data["tools"].items()
            if TOOL_RE.fullmatch(name)}


def tool(name: str, environ=None) -> dict:
    tools = load(environ)
    if name not in tools:
        raise PackError(f"the tool pack at {pack_dir(environ)} does not define {name!r}")
    return tools[name]


def installed_version(install_prefix: Path, package: str) -> str | None:
    try:
        data = json.loads((install_prefix / "node_modules" / package / "package.json").read_text())
        return data.get("version") if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def installed(name: str, environ=None) -> bool:
    """The pinned version is in the prefix AND the prefix was installed from the pack's own lockfile: a
    prefix written from another lockfile (a planted one) is not the install the pack pins."""
    spec = tool(name, environ)
    target = prefix(name, environ)
    if installed_version(target, spec["package"]) != spec["version"]:
        return False
    lock = target / "package-lock.json"
    try:
        return not lock.is_symlink() and lock.read_bytes() == spec["lockfile"].read_bytes()
    except OSError:
        return False


def find_npm() -> str | None:
    """npm from the system directories only: the caller's PATH may start with a directory the caller writes,
    and the program found runs outside any sandbox with the right to write the prefix the launchers run."""
    return shutil.which("npm", path=os.pathsep.join(SYSTEM_PATH))


def install_environ(environ) -> dict[str, str]:
    """What npm runs with: the system search path, the real home and the proxy settings, and none of the
    caller's ``npm_config_*`` (a registry or script shell of the caller's), ``NODE_OPTIONS`` or ``LD_*``."""
    env = {name: environ[name] for name in ("HOME", "LANG", "TERM") if environ.get(name)}
    env["PATH"] = os.pathsep.join(SYSTEM_PATH)  # npm's own `#!/usr/bin/env node` finds node here too
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"):
        if os.environ.get(name):  # A proxy is how some machines reach the registry; the hash covers the bytes.
            env[name] = os.environ[name]
    return env


def install(name: str, environ=None, check: bool = False, run=subprocess.run) -> list[str]:
    """Install the pinned package of tool ``name``; returns the problems (empty when installed).
    ``check`` reports what is wrong and changes nothing."""
    environ = os.environ if environ is None else environ
    try:
        spec = tool(name, environ)
    except PackError as error:
        return [str(error)]
    target = prefix(name, environ)
    package, version = spec["package"], spec["version"]
    problems: list[str] = []
    current = installed_version(target, package)
    lock_current = (target / "package-lock.json").is_file() and (
        (target / "package-lock.json").read_bytes() == spec["lockfile"].read_bytes())
    if current == version and lock_current:
        return problems
    if check:
        return [f"{package} {version} is not installed in {target}; run `shapa tool install {name}`"]
    npm = find_npm()
    if npm is None:
        return [f"npm was not found in {', '.join(SYSTEM_PATH)} (the caller's PATH is not searched), so the tool "
                "was not installed"]
    if target.is_symlink():
        return [f"{target} is a symlink; not installing through it"]
    target.mkdir(parents=True, exist_ok=True)
    (target / "package.json").write_text(json.dumps(
        {"name": f"shapa-tool-{name}", "private": True, "dependencies": {package: version}}, indent=2) + "\n")
    shutil.copyfile(spec["lockfile"], target / "package-lock.json")
    command = [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefix", str(target)]
    try:
        result = run(command, capture_output=True, text=True, timeout=INSTALL_TIMEOUT, check=False,
                     env=install_environ(environ))
    except (OSError, subprocess.TimeoutExpired) as error:
        return [f"npm ci failed for {package}@{version}: {error}"]
    if result.returncode:
        tail = (result.stderr or "").strip().splitlines()[-1:] or [f"exit {result.returncode}"]
        problems.append(f"npm ci failed for {package}@{version} in {target}: {tail[0]}")
    elif installed_version(target, package) != version:
        problems.append(f"{package} {version} is not what {target} holds after npm ci")
    return problems
