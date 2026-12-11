---
id: cli-and-hooks
type: reference
created: "2026-10-05T20:22:00Z"
consequence: 7
locus: output-meta
scope: repo
summary: shapa.cli dispatches every subcommand; maintain/heartbeat/score/validate/upgrade are the self-healing and format tooling; mcp.py is the vendor-neutral surface.
---

# CLI and hooks

The unified `shapa` command, and the harness hook wiring that calls it
automatically instead of a human typing it.

## Owns

- `shapa/cli.py` - subcommand dispatch (`bootstrap`, `fetch`, `capture`, `save`, `maintain`, `heartbeat`, `score`, `validate`, `serve`, `mcp`, `upgrade`, `get`, `status`, plus `ledger`/`row`/`correction`/`doc`).
- `shapa/docs.py` - `shapa doc add|edit|rm|list|merge` (documents, kind D; `add` takes `--project` and `--merge`: one document per project); MCP `save` and `shapa save --type` take `document` and `idea`.
- `shapa/focus.py`, `shapa/skills.py` - `shapa focus ...` and `shapa skill ...`; MCP tools `focus`, `skill` and `skill_match` in `shapa/mcp.py`. `shapa skill match "TASK"` ranks at most 6 active skills; `shapa skill mirror [--scope global|repo] [--source DIR] [--dry-run] [--json]` (`shapa/skillmirror.py`) mirrors skill files (`SKILL.md`) into the wiki as versioned skills, and `shapa upgrade` and `shapa commit --hook` (the SessionStart catch-up, before the commit) run it quietly when a library changed. `shapa bootstrap` prints the focus by default and `--full` the old overview.
- `shapa/learn.py`, `shapa/metrics.py` - `shapa learn pending|apply|dismiss|merge|split|principles` and `shapa metrics [--snapshot|--all|--repo|--history]`, `shapa metrics record skill-use NAME --session ID` (for a skill-use hook). CLI only: no MCP tool applies a principle or activates a skill. The `fetch` and `bootstrap` hooks record their own latency after printing; `correction` records every operator message's frustration signal; the sweep archives closed work and prunes events.
- `shapa/partition.py` - `shapa map` and `shapa partition` (CLI), and the MCP tool `partition`; the engine is `codemap.py` (read-path box).
- `shapa/maintain.py` - prune orphans/stale, auto-merge near-duplicates, resolve contradicting rules (`claude -p`, on demand), lean-shape reporting, legacy-counter backfill.
- `shapa/heartbeat.py`, `shapa/score.py` - the maintenance walk and the value-ranking formula it and the read path both use.
- `shapa/validate.py`, `shapa/frontmatter.py`, `shapa/nodes.py` - frontmatter/lean-shape checks for the files that remain (`arch/`, `research/`).
- `shapa/upgrade.py` - brings a wiki to the current format; wraps `migrate4.step_database` as one of its mechanical steps.
- `shapa/status.py` - `shapa doctor`/`status`.
- `shapa/config.py`, `registry.py` - wiki resolution (`$SHAPA_MEMORY`, then the discovered wiki, then the global pointer, then the default) and the registry of known wikis.
- `shapa/githooks.py` - links a repo's git hooks at `shapa init`, never into a shared or hook-manager-owned directory it does not own.
- `shapa/reconfigure.py` - the session-start restructure directive (prompt `assets/prompts/reconfigure.md`); `shapa/upkeep.py` - the session-start upkeep directive (behind wiki, tasks tagged `repo:KEY`); `shapa/memri_import.py` - opt-in importer.
- `shapa/hierarchy.py` - `shapa hierarchy level|type|group|link|unlink|store|show|check` and `shapa repo type|stage|access`; the MCP tools `hierarchy` and `repo` (they never set the store, `read_stage` or `global_access`). Level names, repo types and the tree are data in `<global wiki>/shapa.toml` (limits enforced on write and by `check`); a repo's type, `global_access` and `read_stage` are in `<repo wiki>/shapa.toml`, written by `shapa init`. Reads use `tomllib`; the writer here is the only one and round-trips what it writes. `shapa remote mcp` prints the hosted MCP URL while logged in with `global_store = hosted`, which `install.sh` wires into Claude Code, Codex and OpenCode.
- `shapa/mcp.py` - the MCP stdio server.
- `shapa/remote.py`, `remotesync.py`, `remotehttp.py`, `sync.py`, `syncapply.py`, `syncrec.py`, `syncstate.py`, `dbsync.py` - `shapa remote` (login, sync, status, devices, logout), the opt-in client of the hosted store; contract in [[hosted]] and [[hosted-sync]].

## Interfaces in

- `python -m shapa <subcommand>` (or the installed `shapa` entry point).
- Hook stdin JSON from the harness: SessionStart, UserPromptSubmit, Stop, SubagentStop, PostToolUse.

## Interfaces out

- Stdout text or JSON per subcommand; `hookSpecificOutput` envelopes for the hook-facing subcommands.

## Invariants

- `shapa maintain` only ever prunes, merges or resolves on an explicit operator invocation only: no hook runs `--prune`, `install.sh` removes one it finds and `shapa doctor` flags one; an agent session never runs a non-dry-run heartbeat or `maintain --prune` directly against a live wiki.
- `shapa validate --all-roots` checks file frontmatter (`arch/`, `research/`) and the lean caps (40 live root notes, 12 `arch/` files, 250 KB); ledger items and MRI rows are validated by the database layer, not this path.
- `shapa upgrade [--all] [--check]` is idempotent; a wiki marked ahead of the installed shapa is never touched; exits 1 while any wiki in scope is behind.
- `shapa mcp` is the vendor-neutral surface non-Claude-Code harnesses reach for `search`/`get`/`save`; it falls back to a stdlib JSON-RPC shim without the `mcp` SDK extra.
- `shapa/node.py` - `shapa node sync|list`: each repo wiki's node in the global wiki, and the promotion candidates two repos' principles make ([[write-path]]). `shapa commit --hook` runs `node sync` first (2 s, errors swallowed, exit 0).
- `shapa remote sync --hook` (SessionStart/SessionEnd) is held to 8 seconds in a worker thread, swallows every error, always exits 0 and prints at most one line; not logged in, it does nothing.
- `capture` and `maintain`, run as hooks, never block a session (always exit 0) and never write inside this tool's own repo or installed package.
