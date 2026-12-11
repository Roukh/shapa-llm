"""MCP servers for every harness: one table, written the way each harness takes it.

The table (``builtin``): ``shapa`` (always; ``<shapa> mcp``) and, only when asked for (``--mcp-server NAME`` or
``mcp_servers`` in ``connect.toml``), ``chrome-devtools`` (pinned, ``--isolated --headless``, no usage statistics) and
``playwright`` (pinned, Codex and OpenCode). The operator adds servers in ``connect.toml``::

    [servers.rea]
    command = ["rea-mcp"]
    harnesses = ["claude-code", "codex"]   # optional
    requires = ["bwrap"]                   # optional: programs that must be on PATH, else the server is skipped and said

A browser server runs code downloaded at launch (``npx``): that is why only the pinned ones exist here and none is on
by default. The hosted server (``shapa-hosted``) is wired while ``shapa remote`` is logged in with ``global_store =
hosted``; its token is read by the harness from ``$SHAPA_MCP_TOKEN`` and is never in an argument or a file.

Where each harness takes them:

* Claude Code: its own CLI (``claude mcp get`` / ``add-json --scope user``, 5 s limits): ``~/.claude.json`` is a file
  Claude rewrites while it runs, so shapa does not edit it. A server that is there with the command wanted is left.
* Codex: a managed block of ``config.toml`` (``# BEGIN shapa-mcp``), parsed back before it is written.
* OpenCode: the ``mcp`` key of ``opencode.json``. Cursor: ``~/.cursor/mcp.json`` (``mcpServers``). Qwen Code:
  ``~/.qwen/settings.json`` (``mcpServers``). Copilot CLI: ``~/.copilot/mcp-config.json``. Factory Droid has no
  user-level file this module has verified: the run prints the command for ``droid mcp add``.

A server entry the operator wrote under the same name is never replaced: an entry is shapa's only when an earlier run
recorded it, or it is exactly what this run would write. The others are kept and said.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tomllib
from dataclasses import dataclass
from pathlib import Path

from shapa import connect, harness
from shapa.connect import Action, ConnectError, Ctx, Report, Wirer

TOML_BEGIN = "# BEGIN shapa-mcp"
TOML_END = "# END shapa-mcp"
HOSTED_NAME = "shapa-hosted"
HOSTED_ENV = "SHAPA_MCP_TOKEN"
CLI_TIMEOUT = 5
MAX_ARGS = 24
MAX_ARG = 400
CHROME_DEVTOOLS = ("npx", "-y", "chrome-devtools-mcp@1.12.0", "--isolated", "--headless", "--no-usage-statistics")
PLAYWRIGHT = ("npx", "-y", "@playwright/mcp@0.0.87")


@dataclass(frozen=True)
class Server:
    name: str
    argv: tuple[str, ...] = ()        # ``{shapa}`` as the first word stands for the shapa command
    url: str = ""                      # a remote server (no argv)
    harnesses: tuple[str, ...] | None = None
    default: bool = False
    requires: tuple[str, ...] = ()


def builtin() -> dict[str, Server]:
    return {
        "shapa": Server("shapa", ("{shapa}", "mcp"), default=True),
        "chrome-devtools": Server("chrome-devtools", CHROME_DEVTOOLS),
        "playwright": Server("playwright", PLAYWRIGHT, harnesses=("codex", "opencode")),
    }


def _valid_argv(name: str, argv) -> tuple[str, ...]:
    ok = isinstance(argv, list) and 1 <= len(argv) <= MAX_ARGS and all(
        isinstance(a, str) and a and len(a) <= MAX_ARG and not any(ord(c) < 32 for c in a) for a in argv)
    if not ok:
        raise ConnectError(f"{connect.conf_path()}: servers.{name}.command must be a list of 1 to {MAX_ARGS} strings",
                           "fix it; nothing was changed")
    return tuple(argv)


def table(ctx: Ctx) -> dict[str, Server]:
    servers = builtin()
    extra = ctx.conf.get("servers", {})
    if not isinstance(extra, dict):
        raise ConnectError(f"{connect.conf_path()}: servers must be a table", "fix it; nothing was changed")
    for name, spec in extra.items():
        if not connect.ENV_NAME.match(str(name)) or name in ("shapa", HOSTED_NAME) or not isinstance(spec, dict):
            raise ConnectError(f"{connect.conf_path()}: servers.{name} is not a usable server", "fix it; nothing was changed")
        harnesses = spec.get("harnesses")
        requires = spec.get("requires", [])
        if harnesses is not None and not (isinstance(harnesses, list) and all(h in connect.HARNESSES for h in harnesses)):
            raise ConnectError(f"{connect.conf_path()}: servers.{name}.harnesses names a harness this shapa does not know",
                               "fix it; nothing was changed")
        if not (isinstance(requires, list) and all(isinstance(r, str) for r in requires)):
            raise ConnectError(f"{connect.conf_path()}: servers.{name}.requires must be a list of program names", "fix it; nothing was changed")
        servers[name] = Server(name, _valid_argv(name, spec.get("command")), harnesses=tuple(harnesses) if harnesses else None,
                               default=bool(spec.get("default", False)), requires=tuple(requires))
    return servers


def selected(ctx: Ctx, hid: str, report: Report) -> list[Server]:
    """The servers wanted for harness *hid*, in table order: the default ones, those the operator enabled, the hosted one."""
    if ctx.opts.no_mcp:
        return []
    every = table(ctx)
    enabled = [*ctx.conf.get("mcp_servers", []), *ctx.opts.mcp_servers]
    unknown = [n for n in enabled if n not in every]
    if unknown:
        raise ConnectError(f"unknown MCP server {', '.join(map(str, unknown))}", f"one of: {', '.join(every)}")
    out = []
    for name, s in every.items():
        if not (s.default or name in enabled):
            continue
        if s.harnesses is not None and hid not in s.harnesses:
            if name in enabled:
                report.notes.append(f"MCP server {name} is not wired for {hid} (it is for {', '.join(s.harnesses)})")
            continue
        missing = [r for r in s.requires if not ctx.which(r)]
        if missing:
            report.notes.append(f"MCP server {name} skipped: {', '.join(missing)} not found on PATH")
            continue
        out.append(s)
    if hid in ("claude-code", "codex", "opencode"):
        from shapa import remote

        url = remote.hosted_mcp_url()
        if url:
            out.append(Server(HOSTED_NAME, url=url))
    return out


def command(ctx: Ctx, s: Server) -> list[str]:
    words = list(s.argv)
    if words and words[0] == "{shapa}":
        words = [*shlex.split(ctx.invocation), *words[1:]]
    return words


def _entry(ctx: Ctx, s: Server, hid: str) -> dict:
    """The server as the JSON harnesses write it."""
    if hid == "opencode":
        if s.url:
            return {"type": "remote", "url": s.url, "headers": {"Authorization": f"Bearer {{env:{HOSTED_ENV}}}"}}
        return {"type": "local", "command": command(ctx, s)}
    words = command(ctx, s)
    entry: dict = {"command": words[0], "args": words[1:]}
    if hid == "copilot-cli":
        entry = {"type": "local", **entry, "tools": ["*"]}
    return entry


# --- ownership --------------------------------------------------------------------------------------------------

def owned(ctx: Ctx, hid: str) -> set[str]:
    return set(((ctx.state or {}).get("mcp") or {}).get(hid, []))


def _record(ctx: Ctx, hid: str, names) -> None:
    ctx.mcp_owned.setdefault(hid, set()).update(names)


# --- Claude Code: the CLI ----------------------------------------------------------------------------------------

def _claude_add_argv(ctx: Ctx, s: Server) -> list[str]:
    if s.url:  # the harness expands ${VAR} itself: the token is never in an argument
        return ["claude", "mcp", "add", "--transport", "http", s.name, "--scope", "user", s.url,
                "--header", "Authorization: Bearer ${" + HOSTED_ENV + "}"]
    words = command(ctx, s)
    spec = json.dumps({"type": "stdio", "command": words[0], "args": words[1:]})
    return ["claude", "mcp", "add-json", s.name, spec, "--scope", "user"]


def claude_wire(ctx: Ctx, report: Report) -> None:
    servers = selected(ctx, "claude-code", report)
    if not servers:
        return
    if not ctx.which("claude"):
        report.notes.append("the claude CLI is not on PATH: MCP servers were not registered "
                            "(`claude mcp add-json shapa '{\"type\":\"stdio\",\"command\":\"shapa\",\"args\":[\"mcp\"]}' --scope user`)")
        return
    mine = owned(ctx, "claude-code")
    for s in servers:
        rc, out, _ = ctx.run(["claude", "mcp", "get", s.name], CLI_TIMEOUT)
        wanted = [s.url] if s.url else command(ctx, s)
        current = rc == 0 and all(w in out for w in wanted)
        if current:
            if s.name in mine:  # one registered before connect ran (by hand, or by the old installer) is the operator's: never recorded, never removed
                _record(ctx, "claude-code", [s.name])
            continue
        if rc == 0 and s.name not in mine:
            report.notes.append(f"MCP server {s.name} is already registered with a command of your own: kept")
            continue
        report.changes.append(f"register MCP server {s.name} with claude mcp")
        _record(ctx, "claude-code", [s.name])
        if not ctx.plan:
            ctx.actions.append(Action(f"claude mcp add {s.name}", lambda s=s, replace=(rc == 0): _claude_do(ctx, s, replace)))


def _claude_do(ctx: Ctx, s: Server, replace: bool) -> None:
    if replace:
        ctx.run(["claude", "mcp", "remove", s.name, "--scope", "user"], CLI_TIMEOUT)
    rc, _, err = ctx.run(_claude_add_argv(ctx, s), CLI_TIMEOUT)
    if rc != 0:
        raise RuntimeError(f"exit {rc}: {err.strip()[:120]}")


def claude_unwire(ctx: Ctx, report: Report) -> None:
    names = sorted(owned(ctx, "claude-code"))
    if not names or not ctx.which("claude"):
        return
    for name in names:
        rc, _, _ = ctx.run(["claude", "mcp", "get", name], CLI_TIMEOUT)
        if rc == 0:
            report.changes.append(f"remove MCP server {name} with claude mcp")
            if not ctx.plan:
                ctx.actions.append(Action(f"claude mcp remove {name}",
                                          lambda name=name: ctx.run(["claude", "mcp", "remove", name, "--scope", "user"], CLI_TIMEOUT)))


# --- Codex: a block of config.toml -----------------------------------------------------------------------------

_BLOCK = re.compile(rf"(?ms)\n?^{re.escape(TOML_BEGIN)}[^\n]*\n.*?^{re.escape(TOML_END)}\n")


def _toml(text: str, path: Path) -> dict:
    try:
        return tomllib.loads(text)
    except RecursionError:
        raise ConnectError(f"{path} is nested too deeply to read", "fix or remove it, then run `shapa connect` again; it was not changed") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConnectError(f"{path} is not valid TOML ({exc})", "fix or remove the broken line, then run `shapa connect` again; it was not changed") from None


def codex_block(ctx: Ctx, servers: list[Server]) -> str:
    lines = [TOML_BEGIN, "# managed by `shapa connect`: change it with `shapa connect`, not by hand"]
    for s in servers:
        lines.append(f"[mcp_servers.{s.name}]")
        if s.url:
            lines += [f"url = {harness.toml_string(s.url)}", f"bearer_token_env_var = {harness.toml_string(HOSTED_ENV)}"]
        else:
            words = command(ctx, s)
            lines += [f"command = {harness.toml_string(words[0])}", "args = [" + ", ".join(harness.toml_string(w) for w in words[1:]) + "]"]
    lines.append(TOML_END)
    return "\n".join(lines) + "\n"


def codex_wire(ctx: Ctx, path: Path, report: Report) -> None:
    servers = selected(ctx, "codex", report)
    text = ctx.fs.read_text(path)
    outside = _BLOCK.sub("", text or "")
    parsed = _toml(outside, path)
    theirs = set((parsed.get("mcp_servers") or {}))
    mine = [s for s in servers if s.name not in theirs]
    for s in servers:
        if s.name in theirs:
            report.notes.append(f"MCP server {s.name} is defined in your config.toml: kept, not written by shapa")
    if not mine:
        new = outside if _BLOCK.search(text or "") else (text or "")
    else:
        block = codex_block(ctx, mine)
        if _BLOCK.search(text or ""):
            new = _BLOCK.sub(lambda m: ("\n" if m.group(0).startswith("\n") else "") + block, text, count=1)
        else:
            new = (text or "") + ("" if not text else ("\n" if text.endswith("\n\n") else ("\n\n" if not text.endswith("\n") else "\n"))) + block
    _toml(new, path)  # what is written parses
    if new != (text or ""):
        ctx.stage(path, new if new or text else None)


def codex_unwire(ctx: Ctx, path: Path) -> None:
    text = ctx.fs.read_text(path)
    if text and _BLOCK.search(text):
        new = _BLOCK.sub("", text, count=1)
        ctx.stage(path, new)


# --- JSON harnesses -----------------------------------------------------------------------------------------------

def json_wire(ctx: Ctx, hid: str, path: Path, key: str, report: Report) -> None:
    servers = selected(ctx, hid, report)
    data, indent, newline = connect.load_json(ctx, path, f"{hid} MCP")
    table_ = data.get(key)
    if table_ is not None and not isinstance(table_, dict):
        raise ConnectError(f"{path}: {key} is not an object", "fix the file, then run `shapa connect` again; it was not changed")
    mine = owned(ctx, hid)
    had_key = key in data
    wrote = []
    for s in servers:
        entry = _entry(ctx, s, hid)
        have = (table_ or {}).get(s.name)
        if have is not None and have != entry and s.name not in mine:
            report.notes.append(f"MCP server {s.name} in {path.name} is your own entry: kept")
            continue
        if have == entry and s.name not in mine:
            continue  # there before connect ran: the operator's, so never recorded and never removed
        if have != entry:
            data.setdefault(key, {})[s.name] = entry
        wrote.append(s.name)
    _record(ctx, hid, wrote)
    # an earlier run's server that is no longer wanted (a pinned server dropped, a flag turned off) goes
    stale = [n for n in mine if n not in {s.name for s in servers} and isinstance(data.get(key), dict) and n in data[key]]
    for n in stale:
        del data[key][n]
    if not had_key and data.get(key) == {}:
        data.pop(key)
    _stage_json(ctx, path, data, indent, newline)


def _stage_json(ctx: Ctx, path: Path, data: dict, indent, newline) -> None:
    text = ctx.fs.read_text(path)
    new = connect.dump_json(data, indent, newline)
    try:
        same = text is not None and json.loads(text) == data
    except ValueError:
        same = False
    if (text is None and data) or (text is not None and not same):
        ctx.stage(path, new)


def json_unwire(ctx: Ctx, hid: str, path: Path, key: str) -> None:
    if ctx.fs.read(path) is None:
        return
    names = owned(ctx, hid)
    data, indent, newline = connect.load_json(ctx, path, f"{hid} MCP")
    table_ = data.get(key)
    if not names or not isinstance(table_, dict):
        return
    for n in names:
        table_.pop(n, None)
    if not table_:
        data.pop(key)
    _stage_json(ctx, path, data, indent, newline)


# --- where each harness keeps them ---------------------------------------------------------------------------------

def _copilot_home() -> Path:
    return Path(os.environ.get("COPILOT_HOME") or (Path.home() / ".copilot"))


#: Harnesses whose MCP servers are one JSON table of a file: (config folder, file name, key). Gemini's file is the
#: guard wirer's, so it is not a wirer of its own here.
JSON_MCP = {
    "gemini": (lambda: harness.config_root("gemini"), "settings.json", "mcpServers"),
    "cursor": (lambda: Path.home() / ".cursor", "mcp.json", "mcpServers"),
    "qwen-code": (lambda: Path.home() / ".qwen", "settings.json", "mcpServers"),
    "copilot-cli": (_copilot_home, "mcp-config.json", "mcpServers"),
}


TIER2 = {k: v for k, v in JSON_MCP.items() if k != "gemini"}


def paths(ctx: Ctx, hid: str) -> list[Path]:
    if hid == "codex":
        return [harness.config_root("codex") / "config.toml"]
    if hid in TIER2:
        root, name, _ = TIER2[hid]
        return [root() / name]
    return []  # opencode.json and gemini's settings.json are the guard wirers' files already


def wire(ctx: Ctx, hid: str, report: Report) -> None:
    """The MCP step of harness *hid*, called by its wirer after its own files."""
    if ctx.opts.no_mcp:
        return
    if hid == "claude-code":
        claude_wire(ctx, report)
    elif hid == "codex":
        codex_wire(ctx, harness.config_root("codex") / "config.toml", report)
    elif hid == "opencode":
        json_wire(ctx, hid, harness.opencode_file(harness.config_root("opencode")), "mcp", report)
    elif hid in JSON_MCP:
        root, name, key = JSON_MCP[hid]
        json_wire(ctx, hid, root() / name, key, report)


def unwire(ctx: Ctx, hid: str, report: Report) -> None:
    if hid == "claude-code":
        claude_unwire(ctx, report)
    elif hid == "codex":
        codex_unwire(ctx, harness.config_root("codex") / "config.toml")
    elif hid == "opencode":
        json_unwire(ctx, hid, harness.opencode_file(harness.config_root("opencode")), "mcp")
    elif hid in JSON_MCP:
        root, name, key = JSON_MCP[hid]
        json_unwire(ctx, hid, root() / name, key)


class Tier2Wirer(Wirer):
    """A harness shapa reaches through MCP only (their hooks are not wired: their payloads are each their own)."""

    def __init__(self, hid: str):
        self.id = hid

    def root(self) -> Path | None:
        if self.id in TIER2:
            return TIER2[self.id][0]()
        return Path.home() / ".factory"

    def paths(self, ctx: Ctx) -> list[Path]:
        return paths(ctx, self.id)

    def wire(self, ctx: Ctx, report: Report) -> None:
        if ctx.opts.no_mcp:
            report.action = "skipped"
            return
        if self.id == "factory-droid":
            report.notes.append("Factory Droid: no user-level MCP file is verified here; register it yourself: "
                                f"`droid mcp add shapa {' '.join(shlex.split(ctx.invocation))} mcp`")
            return
        wire(ctx, self.id, report)
        report.notes.append(f"{self.id}: only the MCP server is wired (no hooks); its file format follows the vendor's documentation and was not run live here")

    def unwire(self, ctx: Ctx, report: Report) -> None:
        if self.id != "factory-droid":
            unwire(ctx, self.id, report)


for _hid in ("cursor", "qwen-code", "factory-droid", "copilot-cli"):
    connect.register(Tier2Wirer(_hid))
