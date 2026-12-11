# Behavior tests: how to run them

These tests start real blank agent sessions and grade them from shapa state and the tool-call log only. They are
not collected by `python -m pytest -q`. Rule: a result counts only if the test could have failed (see
`test_graders_selfcheck.py`, run with `SHAPA_BEHAVIOR=1`), and a grader never reads what the agent said.

## Files

- `kit.py` builds a throwaway shapa world (HOME, global wiki, skill library, git projects with repo wikis, a
  `bin/shapa` launcher running THIS checkout) and reads wiki state read-only (`snapshot`, `diff`, `metric_events`).
- `scenarios.py` holds the seeds, the prompts (none names shapa, a tool or a skill) and the expected markers.
- `graders.py` returns `pass`, `fail` or `blocked` (the environment, not the build, stopped the mechanism).
- `drivers/claude_code.py` runs `claude -p` headless; `drivers/manual.py` is the adapter for Grok Bots and Cursor.
- `run.py` is the command line; results land in `results/` (verdict JSON, neutral run JSON, raw stream).

## Claude Code (automatic)

    python3 -m tests.behavior.run check                    # no model call: wiring, MCP, which hooks run
    python3 -m tests.behavior.run t1|t2|t3|t4 [--log-shapa] [--max-sessions 12] [--suffix=-label]
    python3 -m tests.behavior.run t1 --no-hooks            # broken fixture: a grader must fail
    python3 -m tests.behavior.run replay-t1                # no model call: what a working SessionStart delivers
    python3 -m tests.behavior.run report                   # T5: results side by side per driver

The session is blank: `--setting-sources project --disable-slash-commands --strict-mcp-config`, the machine's
CLAUDE.md files and auto-memory switched off, no resumed context. What a normal install adds is wired back from the
sandbox only: the hooks of `install.sh`, the `shapa` MCP server, and shapa's own system prompt
(`shapa harness` append text). Model `claude-sonnet-5-5`, closed stdin, `--max-turns`, `--max-budget-usd` per session,
`--max-sessions` across the results directory.

Run it from a shell where Claude Code can write `<config dir>/session-env/`. Where that directory is read-only (a
sandboxed agent shell), every SessionStart hook fails before it starts (`EROFS`); `check` says so, T1 is then
`blocked`, and other results carry a `degraded` note.

## Grok Bots and Cursor (manual; not run from this machine)

Nothing here starts those agents. The adapter prepares the world, you run the sessions, you bring back evidence.

1. `python3 -m tests.behavior.run manual-prepare --test t3 --driver cursor --out DIR` builds a sandbox, saves the
   state before, and prints the session list (project folder and exact prompts, one blank session each).
2. Connect the product to that sandbox only.
   - Cursor: open the sandbox project folder; register the MCP server `command: <sandbox>/bin/shapa`, `args: [mcp]`
     in that folder's `.cursor/mcp.json`. shapa wires no Cursor hooks (`shapa harness` reports Cursor unsupported), so
     there is no session-start injection: the test grades what the agent does without one, which is the finding.
   - Grok Bots (hosted store): from the sandbox run `<sandbox>/bin/shapa remote sync --key behavior-<random>` once
     with a throwaway key, point the bot at the hosted MCP URL (`shapa remote mcp`, token from `$SHAPA_MCP_TOKEN`),
     never at the operator's real wiki. State is read back in step 4.
3. In a fresh blank session per entry, send the prompts as written, in order, with no extra text. For T2 reset the
   project files to the seed commit between A and B and keep the wiki. For T4 run `manual-mid` between W and R.
4. Export the evidence. The tool-call log of the session (`--run-log SESSION=FILE`, forms in
   `drivers/manual.py`): tool name, input, result, and any text a harness injected before the first call. For the
   hosted store run `<sandbox>/bin/shapa remote sync` again so the sandbox databases hold what the bot wrote.
5. `python3 -m tests.behavior.run manual-grade --test t3 --driver cursor --out DIR --run-log s1=export.jsonl`
   prints the verdict and writes it to `results/`. `report` then shows Claude Code, Cursor and Grok Bots in one
   table; a cell that was not run says `not run`, never a guess.
6. Delete the throwaway hosted key and the sandbox when done.

What is untested: the export formats of both products (the generic JSONL form is the contract; convert to it), the
hosted pull-back, and whether Cursor and Grok Bots expose a tool-call log with results. If one does not, that test
cannot be graded for it and the gap is the result.
