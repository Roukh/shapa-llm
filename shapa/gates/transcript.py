"""What a finished Claude Code subagent did, read from its own transcript.

The file is ``<session>/subagents/agent-<id>.jsonl``: one JSON object per line, an assistant entry holding
``tool_use`` blocks and the user entry after it the matching ``tool_result`` blocks. Two rules keep the reading
honest, both because the transcript is the thing under test:

* A skill counts as invoked only when the agent called the ``Skill`` tool with that name AND the tool's result
  came back without an error. A sentence in the agent's own text that says it used a skill is never read.
* The path of the transcript is never taken from the payload alone: :func:`trusted_path` derives where it must
  be from the session's transcript and the agent id, and a different path in the payload is refused.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

MAX_BYTES = 64 * 1024 * 1024
MAX_LINES = 200_000
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
NAME_RE = re.compile(r"agent-[A-Za-z0-9_-]{1,64}\.jsonl\Z")
#: A tool whose call can write files (every tool an agent has beside reading ones, and any MCP tool).
WRITING_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash"})
SKILL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,63}\Z")
ERROR_START = re.compile(r"\s*(error|unknown skill|skill not found|failed)\b", re.I)


@dataclass
class Activity:
    skills: list = field(default_factory=list)   # canonical names of skills whose Skill call succeeded, in order
    can_write: bool = False                       # some call could have written a file
    final_text: str = ""                          # the last assistant text (the report), cut to REPORT_CAP
    refused: str = ""                             # why the transcript could not be used, "" when it was


REPORT_CAP = 20_000


def trusted_path(payload: dict) -> tuple[Path | None, str]:
    """(transcript path, problem). The path is None when it cannot be vouched for; the problem says why."""
    agent_id = str(payload.get("agent_id") or "")
    main = payload.get("transcript_path")
    given = payload.get("agent_transcript_path")
    expected = None
    if agent_id and ID_RE.match(agent_id) and isinstance(main, str) and main:
        expected = Path(main).with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"
    if expected is not None:
        if isinstance(given, str) and given and _real(given) != _real(expected):
            return None, "the transcript path in the payload is not the one this agent's session would have"
        chosen = expected
    elif isinstance(given, str) and given:
        chosen = Path(given)
        if not NAME_RE.match(chosen.name) or chosen.parent.name != "subagents":
            return None, "the transcript path is not an agent transcript"
    else:
        return None, "no transcript path"
    try:
        info = os.lstat(chosen)
    except OSError:
        return None, "the transcript is not readable"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None, "the transcript is not a regular file"
    if info.st_uid != os.getuid():
        return None, "the transcript belongs to another user"
    if info.st_size > MAX_BYTES:
        return None, "the transcript is too large to read"
    return chosen, ""


def _real(path) -> str:
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return str(path)


def canonical(name: str) -> str:
    """A skill's own name: a plugin prefix is dropped (``plugin:tdd`` is ``tdd``), case folded."""
    return name.strip().split(":")[-1].lower()


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return ""


def read(path: Path) -> Activity:
    activity = Activity()
    calls: dict[str, str] = {}  # tool_use id -> skill name asked for
    done: dict[str, bool] = {}  # tool_use id -> the result was not an error
    try:
        handle = path.open(encoding="utf-8", errors="replace")
    except OSError:
        activity.refused = "the transcript is not readable"
        return activity
    with handle:
        for number, line in enumerate(handle):
            if number >= MAX_LINES:
                break
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            blocks = message.get("content") if isinstance(message, dict) else None
            if not isinstance(blocks, list):
                continue
            kind = entry.get("type")
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if kind == "assistant" and block.get("type") == "tool_use":
                    name, tool_input = block.get("name"), block.get("input")
                    if name == "Skill" and isinstance(tool_input, dict):
                        raw = str(tool_input.get("skill") or "")
                        if SKILL_NAME_RE.match(raw.strip()) and isinstance(block.get("id"), str):
                            calls[block["id"]] = canonical(raw)
                    elif name in WRITING_TOOLS or str(name).startswith("mcp__"):
                        activity.can_write = True
                elif kind == "assistant" and block.get("type") == "text":
                    activity.final_text = str(block.get("text") or "")[:REPORT_CAP]
                elif kind == "user" and block.get("type") == "tool_result":
                    ident = block.get("tool_use_id")
                    if isinstance(ident, str) and ident in calls:
                        done[ident] = block.get("is_error") is not True and not ERROR_START.match(
                            _text_of(block.get("content")))
    activity.skills = list(dict.fromkeys(calls[i] for i in calls if done.get(i)))
    return activity
