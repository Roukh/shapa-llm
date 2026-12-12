"""Keep the SessionStart hook's output valid and under Claude Code's cap.

Claude Code caps a hook's ``additionalContext`` (and its other context strings and plain stdout) at 10,000 characters
(its hooks docs, checked 2026-12-10; each string is measured alone): over the cap it saves the output to a file and
shows the model only the path and a 2,000-character preview, so an over-cap session start is worse than a cut one.
Other harnesses' figures are unchecked. ``shapa bootstrap`` sizes its own
text under :data:`HOOK_CAP` (``bootstrap.build_focused``), so this wrapper is a guarantee, not a layout:

* the text over the cap is shortened by the mempm block's own trimming (memories first, then mistakes,
  principles last: ``bootstrap.mempm_block``); when no entry fits, the block goes whole (heading and JSON,
  never a cut string); when the rest alone is still over, whole lines go from the bottom up, keeping the
  first line through PRECEDENCE, the SKILL GATE and the write-back line;
* a cut is never silent: whatever this wrapper takes out of the block, a ``MEMPM CUT:`` line says how many
  principles, mistakes and memories are left out and the calls that load them (it adds to the line the build
  wrote, and no cut drops that line);
* a hook never blocks a session: whatever the session start raises, the wrapper prints a valid envelope
  and exits 0.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys

HOOK_CAP = 8000
#: The lines a cut never takes: from the start through PRECEDENCE, and these from the gate on.
KEEP_PREFIXES = ("PRECEDENCE:", "SKILL GATE:", "WRITE BACK:", "MEMPM CUT:", "MEMPM MORE:", "SYNC:", "</shapa-memory>")
_UNREADABLE = ("MEMPM CUT: left out the principles, mistakes and memories (the block could not be read); "
               "load them: `shapa row list R`, `shapa row list I`, `shapa row list M`, or `shapa bootstrap --full`.")
_FALLBACK = ("<shapa-memory>\nshapa session start could not be built; run `shapa bootstrap` by hand to see why.\n"
             "WRITE BACK: `shapa save --type decision|idea|memory|rule|issue --summary TEXT` (MCP: `save`).\n"
             "</shapa-memory>")


def _mempm_at(lines: list[str]) -> int:
    """Index of the heading line of the mempm block (the JSON is the next line), or -1."""
    for i, line in enumerate(lines[:-1]):
        if line.startswith("MEMPM (") and lines[i + 1].startswith('{"P":'):
            return i
    return -1


def _trim_mempm(lines: list[str], limit: int) -> list[str]:
    """Shorten the mempm block so the text fits *limit*, or take the block out whole when no entry fits."""
    from shapa import bootstrap

    i = _mempm_at(lines)
    if i < 0:
        return lines
    mem = json.loads(lines[i + 1])
    if not (isinstance(mem, dict) and all(isinstance(mem.get(k), list) for k in bootstrap.MEMPM_KEYS)):
        raise ValueError("not a mempm object")
    rest = [*lines[:i], *lines[i + 2:]]
    mem["cut"] = {k: 0 for k in bootstrap.MEMPM_KEYS}
    for j, line in enumerate(rest):                # the build's own note: its counts carry over, the line is rewritten
        if line.startswith(bootstrap.MEMPM_CUT):
            mem["cut"] = bootstrap.parse_cut(line)
            del rest[j]
            break
    others = len("\n".join(rest)) + 1              # the text without the block, one joint kept
    block, note, _ = bootstrap.mempm_section(mem, limit - others)
    return [*rest[:i], *(block.split("\n") if block else []), *([note] if note else []), *rest[i:]]


_MORE_COUNT = re.compile(r"^MEMPM MORE: (\d+) more stage-0 rule")


def _restate_more(lines: list[str], p_before: int | None, total: dict | None) -> list[str]:
    """Stage-0 rules the trim took out of the block are not lost: the hook pushes them (``shapa.baseline``). So when the text carries a
    ``MEMPM MORE`` line, its count and cursor are restated to include them, and they are not also counted as cut."""
    from shapa import bootstrap

    at = next((i for i, line in enumerate(lines) if _MORE_COUNT.match(line)), -1)
    i = _mempm_at(lines)
    if at < 0 or i < 0 or p_before is None:
        return lines
    entries = json.loads(lines[i + 1])["P"]
    gone = p_before - len(entries)
    if gone > 0:
        lines = list(lines)
        lines[at] = bootstrap.more_note(int(_MORE_COUNT.match(lines[at]).group(1)) + gone, entries[-1][0] if entries else "R0")
    if total is not None:
        total["P"] = len(entries)                 # the cut note never counts a rule that is pushed
    return lines


def _drop_lines(lines: list[str], limit: int) -> list[str]:
    """Whole lines from the bottom up until the text fits; the first line through PRECEDENCE and the gate,
    write-back and cut-note lines stay. The mempm heading goes with its JSON line, never alone."""
    last_head = next((i for i, line in enumerate(lines) if line.startswith("PRECEDENCE:")), 0)
    out = list(lines)
    i = len(out) - 1
    while i > last_head:
        if len("\n".join(out)) <= limit:
            break
        if not out[i].startswith(KEEP_PREFIXES):
            if out[i].startswith('{"P":') and out[i - 1].startswith("MEMPM ("):
                del out[i - 1:i + 1]
                i -= 1
            else:
                del out[i]
        i -= 1
    return out


def _totals(lines: list[str]) -> dict | None:
    """How many entries of each key the text stands for: those in its mempm block plus those its cut note says
    were already left out. None when the block cannot be read."""
    from shapa import bootstrap

    total = {k: 0 for k in bootstrap.MEMPM_KEYS}
    try:
        i = _mempm_at(lines)
        if i >= 0:
            mem = json.loads(lines[i + 1])
            for k in total:
                total[k] += len(mem[k])
        for line in lines:
            if line.startswith(bootstrap.MEMPM_CUT):
                for k, n in bootstrap.parse_cut(line).items():
                    total[k] += n
    except Exception:
        return None
    return total


def _reconcile(lines: list[str], total: dict) -> list[str]:
    """The text with one cut note that says exactly what is gone (total less what the block still holds), no
    heading without its JSON line, and the note straight after the block (or where the block was)."""
    from shapa import bootstrap

    out: list[str] = []
    at = None
    for j, line in enumerate(lines):
        if line.startswith(bootstrap.MEMPM_CUT):
            at = len(out) if at is None else at
            continue
        if line.startswith("MEMPM (") and not (j + 1 < len(lines) and lines[j + 1].startswith('{"P":')):
            at = len(out) if at is None else at
            continue
        out.append(line)
    i = _mempm_at(out)
    kept = {k: 0 for k in total}
    if i >= 0:
        mem = json.loads(out[i + 1])
        kept = {k: len(mem[k]) for k in total}
        at = i + 2
    note = bootstrap.cut_note({k: max(0, total[k] - kept[k]) for k in total})
    if note:
        if at is None:
            at = next((j for j, line in enumerate(out) if line.startswith(("Fetch on demand", "SKILL GATE:", "WRITE BACK:"))),
                      max(0, len(out) - 1))
        out.insert(at, note)
    return out


def cap(text: str, limit: int = HOOK_CAP) -> str:
    """*text* shortened to at most *limit* characters, never in the middle of a string, and never silently: the
    cut note always says exactly how many principles, mistakes and memories are gone."""
    if len(text) <= limit:
        return text
    lines = text.split("\n")
    total = _totals(lines)
    try:
        before = _mempm_at(lines)
        p_before = len(json.loads(lines[before + 1])["P"]) if before >= 0 else None
        lines = _trim_mempm(lines, limit)
        lines = _restate_more(lines, p_before, total)
    except Exception:
        total = None
        i = _mempm_at(lines)                       # a block that cannot be read goes whole, and says so
        if i >= 0:
            lines[i:i + 2] = [_UNREADABLE]
    for _ in range(4):                             # a dropped line can change the note, which can change the fit
        if total is not None:
            lines = _reconcile(lines, total)
        out = "\n".join(lines)
        if len(out) <= limit:
            return out
        lines = _drop_lines(lines, limit)
    return _FALLBACK                               # only the kept lines are left and they do not fit


def cap_envelope(raw: str, limit: int = HOOK_CAP) -> str:
    """The hook envelope *raw* (JSON text) with its context capped; anything else comes back unchanged."""
    try:
        env = json.loads(raw)
        ctx = env["hookSpecificOutput"]["additionalContext"]
    except (ValueError, KeyError, TypeError):
        return raw
    if not isinstance(ctx, str) or len(ctx) <= limit:
        return raw
    env["hookSpecificOutput"]["additionalContext"] = cap(ctx, limit)
    return json.dumps(env) + "\n"


def _envelope(context: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}) + "\n"


def run_bootstrap(argv: list[str]) -> None:
    """``shapa bootstrap`` with the hook envelope capped. Other formats pass through. Never raises: a session
    start that fails prints a valid envelope and exits 0, because a hook must not block a session."""
    agents_md = ("--format" in argv and argv[argv.index("--format") + 1:argv.index("--format") + 2] == ["agents-md"]
                 or any(a.startswith("--format=agents-md") for a in argv))
    buf = io.StringIO()
    code = 0
    try:
        from shapa import bootstrap

        if agents_md:
            bootstrap.main(argv)
            return
        with contextlib.redirect_stdout(buf):
            try:
                bootstrap.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 0
        raw = buf.getvalue()
        try:
            raw = cap_envelope(raw)
        except Exception:
            raw = _envelope(_FALLBACK)
    except SystemExit:
        raise
    except BaseException:
        raw = _envelope(_FALLBACK) if not agents_md else buf.getvalue()
        code = 0
    sys.stdout.write(raw)
    sys.stdout.flush()
    sys.exit(code)
