"""Codex, OpenCode and Gemini CLI.

Each gets the guard from the compiled policy and, where the harness documents a Claude-compatible hook envelope, the
session hooks that read and write shapa's memory. What each one does NOT get is listed in the report notes, so the
operator reads the gap where the run says it, not in a document.

* Codex: ``$CODEX_HOME/hooks.json`` (the PreToolUse guard with ``onFailure: block`` when the policy fails closed, the
  session start with the sync before it, the prompt hooks, ``capture`` at Stop). Codex runs a hook only after it is
  reviewed in ``/hooks`` and binds the review to the command's hash, so a changed hook waits for review again: the run
  says so. ``config.toml`` is the operator's and is touched only by the MCP block (``connectmcp``).
* OpenCode: the guard plugin ``plugin/shapa-guard.js`` (``policycompile.opencode``) and the ``permission`` entries of
  ``opencode.json`` that deny the edit tools on the policy and harness files, merged after the operator's own. OpenCode
  has no hook events shapa can use for the memory loop: the prompt and the MCP server carry it.
* Gemini CLI: ``settings.json`` (the BeforeTool guard, the SessionStart hook, SessionEnd commit). Gemini hooks fail open
  (a crash lets the call run), which the policy's ``hooks.fail = closed`` cannot change: the run says so.

Every file of the three that holds a Markdown instruction (Codex and OpenCode ``AGENTS.md``, ``GEMINI.md``) also gets
the operator's response style as its own managed block, when the global wiki has a ``response-style.md``.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

from shapa import connect, connectmcp, harness, policycompile
from shapa.connect import ConnectError, Ctx, Report, Wirer
from shapa.connectclaude import HooksFileWirer, SYNC, SYNC_IF_CHANGED, START, _copy
from shapa.connecthooks import Spec, chain

PLUGIN_NAME = "shapa-guard.js"
COMMAND_LINE = 'const COMMAND = "shapa";'
ARGS_LINE = 'const ARGS = ["hook", "pretool", "--harness", "opencode"];'


def style_block(ctx: Ctx, path: Path) -> None:
    """The response style as a managed block of the Markdown file at *path*: set when the global wiki has a style
    note, taken out when it has none any more."""
    text = ctx.fs.read_text(path)
    style = connect.response_style()
    if style is not None:
        new = connect.md_set(text, connect.STYLE_BEGIN, connect.STYLE_END, style)
    elif text and connect.STYLE_BEGIN in text:
        new = connect.md_clear(text, connect.STYLE_BEGIN, connect.STYLE_END)
    else:
        return
    if new != (text or ""):
        ctx.stage(path, new)


def style_unblock(ctx: Ctx, path: Path) -> None:
    text = ctx.fs.read_text(path)
    if text and connect.STYLE_BEGIN in text:
        new = connect.md_clear(text, connect.STYLE_BEGIN, connect.STYLE_END)
        ctx.stage(path, None if not new.strip() else new)


# --- Codex ----------------------------------------------------------------------------------------------------------

class CodexWirer(HooksFileWirer):
    id = "codex"
    omit_empty_matcher = True

    def root(self) -> Path:
        return harness.config_root("codex")

    def file(self) -> Path:
        return self.root() / "hooks.json"

    def paths(self, ctx: Ctx) -> list[Path]:
        return [self.file(), self.root() / "AGENTS.md", *connectmcp.paths(ctx, "codex")]

    def compile(self, ctx: Ctx, base: dict) -> tuple[dict, list[str]]:
        return policycompile.codex(ctx.policy(), base)

    def specs(self, ctx: Ctx, guard: bool) -> list[Spec]:
        specs = [Spec("SessionStart", chain(SYNC, START), timeout=60)]
        if not ctx.opts.no_auto_commit:
            specs += [Spec("SessionStart", "shapa commit --hook", timeout=60)]
        specs += [Spec("UserPromptSubmit", "shapa fetch", timeout=60), Spec("UserPromptSubmit", "shapa correction", timeout=60),
                  Spec("UserPromptSubmit", "shapa serial --hook", timeout=60), Spec("UserPromptSubmit", "shapa reload --hook", timeout=60),
                  Spec("SubagentStart", "shapa reload --hook", timeout=60),
                  Spec("Stop", chain("shapa capture", SYNC_IF_CHANGED), timeout=60)]
        return specs

    def extra(self, ctx: Ctx, settings: dict, report: Report) -> None:
        report.notes.append("Codex: the sandbox is the operator's config.toml (see `shapa policy compile codex --toml`); "
                            "its hook output envelope is Claude-compatible by its documentation and was not run live here")

    def wire(self, ctx: Ctx, report: Report) -> None:
        super().wire(ctx, report)
        style_block(ctx, self.root() / "AGENTS.md")
        connectmcp.wire(ctx, self.id, report)

    def unwire(self, ctx: Ctx, report: Report) -> None:
        super().unwire(ctx, report)
        style_unblock(ctx, self.root() / "AGENTS.md")
        connectmcp.unwire(ctx, self.id, report)


# --- Gemini CLI -----------------------------------------------------------------------------------------------------

class GeminiWirer(HooksFileWirer):
    id = "gemini"
    omit_empty_matcher = True

    def root(self) -> Path:
        return harness.config_root("gemini")

    def file(self) -> Path:
        return self.root() / "settings.json"

    def paths(self, ctx: Ctx) -> list[Path]:
        return [self.file(), self.root() / "GEMINI.md"]

    def compile(self, ctx: Ctx, base: dict) -> tuple[dict, list[str]]:
        return policycompile.gemini(ctx.policy(), base)

    def specs(self, ctx: Ctx, guard: bool) -> list[Spec]:
        # Gemini counts a hook's timeout in milliseconds
        specs = [Spec("SessionStart", chain(SYNC, START), timeout=60_000, extra=(("name", "shapa-session-start"),))]
        if not ctx.opts.no_auto_commit:
            specs.append(Spec("SessionEnd", "shapa commit --hook", timeout=30_000, extra=(("name", "shapa-session-end"),)))
        return specs

    def extra(self, ctx: Ctx, settings: dict, report: Report) -> None:
        report.notes.append("Gemini: no prompt, stop or subagent hooks are wired (their payloads are not Claude's); the "
                            "memory loop there is the prompt and the MCP server")

    def wire(self, ctx: Ctx, report: Report) -> None:
        super().wire(ctx, report)
        style_block(ctx, self.root() / "GEMINI.md")
        connectmcp.wire(ctx, self.id, report)

    def unwire(self, ctx: Ctx, report: Report) -> None:
        super().unwire(ctx, report)
        style_unblock(ctx, self.root() / "GEMINI.md")
        connectmcp.unwire(ctx, self.id, report)


# --- OpenCode -------------------------------------------------------------------------------------------------------

def retarget_plugin(source: str, invocation: str) -> str:
    """The plugin source with the command it spawns. The default is ``shapa`` on the PATH."""
    if invocation == "shapa":
        return source
    words = shlex.split(invocation)
    if COMMAND_LINE not in source or ARGS_LINE not in source or not words:
        raise ConnectError("the compiled OpenCode plugin has an unexpected shape", "update shapa; nothing was changed")
    args = json.dumps([*words[1:], "hook", "pretool", "--harness", "opencode"])
    return source.replace(COMMAND_LINE, f"const COMMAND = {json.dumps(words[0])};").replace(ARGS_LINE, f"const ARGS = {args};")


class OpenCodeWirer(Wirer):
    id = "opencode"

    def root(self) -> Path:
        return harness.config_root("opencode")

    def config(self) -> Path:
        return harness.opencode_file(self.root())

    def plugin(self) -> Path:
        return self.root() / "plugin" / PLUGIN_NAME

    def paths(self, ctx: Ctx) -> list[Path]:
        return [self.config(), self.plugin(), self.root() / "AGENTS.md"]

    def permissions(self, ctx: Ctx) -> dict:
        try:
            text, _ = policycompile.opencode_permissions(ctx.policy())
        except policycompile.CompileError:
            return {}
        return json.loads(text)["permission"]

    def wire(self, ctx: Ctx, report: Report) -> None:
        guard = bool(ctx.policy().get("hooks.pretool")) and ctx.policy().get("guard.mode") != "off"
        cfg = self.config()
        data, indent, newline = connect.load_json(ctx, cfg, "opencode.json")
        settings = _copy(data)
        plugin_text = None
        if guard:
            try:
                source, notes = policycompile.opencode(ctx.policy())
            except policycompile.CompileError as exc:
                raise ConnectError(f"the policy cannot be compiled for OpenCode: {exc}", "run `shapa policy check`; nothing was changed") from None
            plugin_text = retarget_plugin(source, ctx.invocation)
            report.notes += notes[:1] + ["OpenCode: no memory hooks are wired (it has no hook events shapa can use); the prompt and the MCP server carry the loop"]
        perms = self.permissions(ctx) if guard else {}
        if perms:
            self._merge_permissions(settings, perms, report)
        if settings != data:
            ctx.stage(cfg, connect.dump_json(settings, indent, newline))
        plugin = self.plugin()
        current = ctx.fs.read_text(plugin)
        if plugin_text is not None and current != plugin_text:
            ctx.stage(plugin, plugin_text)
        elif plugin_text is None and current is not None and "Generated by `shapa policy compile opencode`" in current:
            ctx.stage(plugin, None)  # the guard is off now: its plugin goes
        style_block(ctx, self.root() / "AGENTS.md")
        connectmcp.wire(ctx, self.id, report)

    @staticmethod
    def _merge_permissions(settings: dict, perms: dict, report: Report) -> None:
        """Our deny entries after the operator's own (OpenCode: the last matching entry wins). An operator value that is
        not a table of patterns (``"permission": "ask"``, ``"edit": "allow"``) cannot take entries: said, not replaced."""
        current = settings.get("permission")
        if current is None:
            settings["permission"] = {k: dict(v) for k, v in perms.items()}
            return
        if not isinstance(current, dict):
            report.notes.append("opencode.json sets permission to a single value: the shapa deny entries were not added "
                                "(`shapa policy compile opencode --permissions` prints them)")
            return
        for tool, entries in perms.items():
            have = current.get(tool)
            if have is None:
                current[tool] = dict(entries)
            elif isinstance(have, dict):
                for pattern, action in entries.items():
                    have.setdefault(pattern, action)
            else:
                report.notes.append(f"opencode.json sets permission.{tool} to a single value: the shapa deny entries for "
                                    f"{tool} were not added")

    def unwire(self, ctx: Ctx, report: Report) -> None:
        plugin = self.plugin()
        current = ctx.fs.read_text(plugin)
        if current is not None and "Generated by `shapa policy compile opencode`" in current:
            ctx.stage(plugin, None)
        cfg = self.config()
        if ctx.fs.read(cfg) is not None:
            data, indent, newline = connect.load_json(ctx, cfg, "opencode.json")
            before = _copy(data)
            perm = data.get("permission")
            for tool, entries in self.permissions(ctx).items():
                table = perm.get(tool) if isinstance(perm, dict) else None
                if isinstance(table, dict):
                    for pattern, action in entries.items():
                        if table.get(pattern) == action:
                            del table[pattern]
                    if not table:
                        del perm[tool]
            if isinstance(perm, dict) and not perm:
                del data["permission"]
            if data != before:
                ctx.stage(cfg, connect.dump_json(data, indent, newline))
        style_unblock(ctx, self.root() / "AGENTS.md")
        connectmcp.unwire(ctx, self.id, report)


connect.register(CodexWirer())
connect.register(GeminiWirer())
connect.register(OpenCodeWirer())
