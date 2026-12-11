"""Claude Code: the user-level ``settings.json`` (``$CLAUDE_CONFIG_DIR`` or ``~/.claude``) from the compiled policy.

What goes in, in this order, so a second run writes the same bytes:

1. every shapa hook already there, in any spelling, any legacy marker the operator listed and every
   ``shapa maintain --prune`` hook come out (``connecthooks.strip``); the operator's own hooks and every other key stay;
2. ``policycompile.claude`` adds the guard's pre-tool hook (``onFailure: block`` when the policy fails closed), the
   scope hook, the sandbox switches, the permission denies (secret files, credential folders, the device token, the
   policy and harness settings) and the MCP rules, all of them additions to what the operator wrote;
3. the session hooks that read and write shapa's memory, below, then ``retarget`` for a shapa that is not on PATH.

Memory hooks fail soft (a failed one is a non-blocking error); only the guard blocks. The hook order inside one
event does not matter to Claude (the hooks of an event run side by side), so two calls that must run in order are
one command (``connecthooks.chain``).
"""

from __future__ import annotations

import shlex
from pathlib import Path

from shapa import connect, connecthooks, connectmcp, harness, policycompile, segment
from shapa.connect import ConnectError, Ctx, Report, Wirer
from shapa.connecthooks import Spec, chain

#: The sync says what it did on stdout, which would land ahead of the session start's JSON and make the whole output text
#: to Claude Code; the line reaches the session from ``last-hook.json`` through bootstrap (the ``SYNC:`` line).
QUIET = ">/dev/null 2>&1"
SYNC = f"shapa remote sync --hook {QUIET}"
SYNC_IF_CHANGED = f"shapa remote sync --hook --if-changed {QUIET}"
START = "SHAPA_SERVE_AUTOSTART=1 shapa bootstrap"
#: Hooks of the lifecycle housekeeping (F42): fail soft, local, bounded.
LIFECYCLE = (("SessionStart", "prune", "--session-start"), ("SessionStart", "reap", "--session-start"),
             ("SessionStart", "sweep", "--session-start"), ("Stop", "prune", "--stop"), ("Stop", "reap", "--stop"),
             ("SessionEnd", "prune", "--session-end"), ("SessionEnd", "reap", "--session-end"))
END_TIMEOUT = 30
LOAD_TIMEOUT = 15


def table(ctx: Ctx, guard: bool) -> list[Spec]:
    """The session hooks of a Claude Code install."""
    commit = not ctx.opts.no_auto_commit
    specs = [
        # one command: the sync runs before the session start that reports it, and both read the hook payload
        Spec("SessionStart", chain(SYNC, START), name="sync, then session start"),
        Spec("SessionStart", "shapa ledger hook-start"),
    ]
    if commit:
        specs.append(Spec("SessionStart", "shapa commit --hook"))  # the catch-up of a session that crashed
    specs += [Spec(event, f"shapa lifecycle {sub} {flag}") for event, sub, flag in LIFECYCLE if event == "SessionStart"]
    # The orchestrator's start: the service list and the repo's main set, several entries because Claude Code caps one hook's
    # context at 10,000 characters and counts each entry alone (shapa/gates/subagentload.py).
    specs += [Spec("SessionStart", f"shapa hook orchestrator-load --part {k} --harness claude", timeout=LOAD_TIMEOUT)
              for k in range(1, segment.ORCHESTRATOR_PARTS + 1)]
    specs += [
        Spec("UserPromptSubmit", "shapa fetch"),
        Spec("UserPromptSubmit", "shapa correction"),
        Spec("UserPromptSubmit", "shapa serial --hook"),
        Spec("UserPromptSubmit", "shapa reload --hook"),
        *(Spec("SubagentStart", f"shapa hook subagent-load --part {k} --harness claude", timeout=LOAD_TIMEOUT)
          for k in range(1, segment.SUBAGENT_PARTS + 1)),
        Spec("Stop", chain("shapa capture", SYNC_IF_CHANGED)),
        Spec("SubagentStop", "shapa capture"),
        Spec("SubagentStop", "shapa hook subagent-end --harness claude", timeout=LOAD_TIMEOUT),
        Spec("PostToolUse", "shapa ledger hook-posttool", matcher="Bash"),
    ]
    if guard:  # the tab state and the redacted output of an MCP call
        specs.append(Spec("PostToolUse", "shapa hook posttool --harness claude", matcher="mcp__.*"))
    specs += [Spec(event, f"shapa lifecycle {sub} {flag}") for event, sub, flag in LIFECYCLE if event == "Stop"]
    end = [chain("shapa commit --hook", SYNC)] if commit else [SYNC]
    specs += [Spec("SessionEnd", c, timeout=END_TIMEOUT) for c in end]
    specs += [Spec(event, f"shapa lifecycle {sub} {flag}", timeout=END_TIMEOUT) for event, sub, flag in LIFECYCLE
              if event == "SessionEnd"]
    return specs


class HooksFileWirer(Wirer):
    """A harness whose settings are one JSON file with a ``hooks`` table of ``{event: [{matcher, hooks: [...]}]}``
    (Claude Code, Codex's ``hooks.json``, Gemini CLI's ``settings.json``)."""

    omit_empty_matcher = False

    def file(self) -> Path:
        raise NotImplementedError

    def compile(self, ctx: Ctx, base: dict) -> tuple[dict, list[str]]:
        raise NotImplementedError

    def specs(self, ctx: Ctx, guard: bool) -> list[Spec]:
        raise NotImplementedError

    def paths(self, ctx: Ctx) -> list[Path]:
        return [self.file()]

    def extra(self, ctx: Ctx, settings: dict, report: Report) -> None:
        """A harness-specific step on the settings before they are written."""

    def replacements(self, ctx: Ctx, hooks: dict) -> frozenset[str]:
        """What the hooks of this run provide in place of the earlier runtime's scripts: every shapa hook command they
        hold, the session gates (``hook stop`` ...) only when the shapa they start answers that subcommand."""
        names = connecthooks.provided(c for groups in hooks.values() for g in groups for h in g.get("hooks", ())
                                      if isinstance(h, dict) and isinstance(c := h.get("command"), str))
        return frozenset(n for n in names if not n.startswith("hook ") or n.split()[1] in ("pretool", "posttool")
                         or self.has_subcommand(ctx, n))

    @staticmethod
    def has_subcommand(ctx: Ctx, name: str) -> bool:
        """Whether the shapa the hooks start has ``shapa NAME``, found by running it with no arguments after it: a shapa
        that has the gate answers exit 0 without reading anything or changing state, one that has not answers usage
        with a failing status (``hook``) or an unknown command. Read only, so a dry run asks too."""
        cached = ctx.probes.get(name)
        if cached is None:
            rc, _, _ = ctx.run([*shlex.split(ctx.invocation), *name.split()], 10)
            cached = ctx.probes[name] = rc == 0
        return cached

    def wire(self, ctx: Ctx, report: Report) -> None:
        path = self.file()
        data, indent, newline = connect.load_json(ctx, path)
        base = _copy(data)
        hooks = base.get("hooks")
        if hooks is not None and not isinstance(hooks, dict):
            raise ConnectError(f"{path}: hooks is not an object", "fix the file, then run `shapa connect` again; it was not changed")
        try:
            change = connecthooks.strip(hooks, connect.legacy_markers(ctx)) if hooks else connecthooks.Change()
            if hooks is not None and not hooks:
                base.pop("hooks")
            settings, notes = self.compile(ctx, base)
            guard = bool(ctx.policy().get("hooks.pretool")) and ctx.policy().get("guard.mode") != "off"
            connecthooks.add(settings.setdefault("hooks", {}), self.specs(ctx, guard), with_matcher=not self.omit_empty_matcher)
            connecthooks.retarget(settings["hooks"], ctx.invocation)
            # Last, once the hooks of this run are known: a script of the earlier runtime goes only where what replaces
            # it is written now and the shapa that the hooks start has it.
            change.merge(connecthooks.strip_scripts(settings["hooks"], self.replacements(ctx, settings["hooks"])))
        except (policycompile.CompileError, connecthooks.HooksError) as exc:
            raise ConnectError(f"{path}: {exc}", "fix the file or the policy (`shapa policy check`), then run `shapa connect` again; it was not changed") from None
        self.extra(ctx, settings, report)
        if settings != data:
            if change.removed_legacy:
                report.notes.append(f"removed {change.removed_legacy} legacy hook(s): a marker you listed, or a script of the earlier runtime that shapa now does itself")
            if change.removed_prune:
                report.notes.append(f"removed {change.removed_prune} prune hook(s): prune is operator-run only")
        report.notes += change.notes + notes
        if settings != data:
            ctx.stage(path, connect.dump_json(settings, indent, newline))

    def unwire(self, ctx: Ctx, report: Report) -> None:
        path = self.file()
        if ctx.fs.read(path) is None:
            return
        data, indent, newline = connect.load_json(ctx, path)
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return
        before = _copy(data)
        try:
            connecthooks.strip(hooks)
        except connecthooks.HooksError as exc:
            raise ConnectError(f"{path}: {exc}", "fix the file; it was not changed") from None
        if not hooks:
            data.pop("hooks")
        if data != before:
            ctx.stage(path, connect.dump_json(data, indent, newline))
            report.notes.append("permission rules and sandbox entries the policy added stay: remove them by hand if you "
                                "no longer want them")


class ClaudeWirer(HooksFileWirer):
    id = "claude-code"

    def root(self) -> Path:
        return harness.config_root("claude-code")

    def file(self) -> Path:
        return self.root() / "settings.json"

    def compile(self, ctx: Ctx, base: dict) -> tuple[dict, list[str]]:
        return policycompile.claude(ctx.policy(), base)

    def specs(self, ctx: Ctx, guard: bool) -> list[Spec]:
        return table(ctx, guard)

    def wire(self, ctx: Ctx, report: Report) -> None:
        super().wire(ctx, report)
        connectmcp.wire(ctx, self.id, report)

    def unwire(self, ctx: Ctx, report: Report) -> None:
        super().unwire(ctx, report)
        connectmcp.unwire(ctx, self.id, report)


def _copy(value):
    import copy

    return copy.deepcopy(value)


connect.register(ClaudeWirer())
