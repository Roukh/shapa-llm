"""The reply-shape check of the turn's ``Stop`` hook: the message that ends a job has the shape the operator set.

The SHAPE comes from the policy (``[gates]`` in ``shapa.toml``), nothing is fixed here but the defaults: the
operator's report for the end of a job is :data:`PARAGRAPHS` plain paragraphs of at most :data:`MAX_CHARS`
characters in all. ``gates.reply = "on"`` switches the check on, ``gates.reply_paragraphs`` and
``gates.reply_max_chars`` change the shape. PLAIN means no markdown structure: no heading, list, table, quote
or code fence.

What is graded is the final message of a turn that ENDED A JOB, and a job end is read from what the turn did, never
from the words it used: the turn (everything after the operator's last real prompt, read from the session
transcript) called an editing tool, or ran ``git commit``, ``gh pr create`` or ``shapa ledger close``. A turn that
only answered a question is not graded.

It blocks at most once and never loops:

* ``stop_hook_active`` (the stop is already the result of a block) does nothing and spends nothing;
* a message is blocked once: its digest is kept in the gates' state, so the same text is never blocked twice;
* a session gets at most :data:`MAX_BLOCKS` of these blocks, whatever the flag says;
* the block is spent in the state, under its lock, BEFORE it is returned; a lock not taken or a state not
  written means no block;
* any other failure (an unreadable transcript, a bad payload) is no block.

The transcript path is the harness's, but it is still checked: a regular file of the current user, not a link,
read only in its last :data:`TAIL_BYTES`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat

from shapa.gates import state

PARAGRAPHS = 3
MAX_CHARS = 1100
MAX_BLOCKS = 3
TAIL_BYTES = 8 * 1024 * 1024
MAX_MESSAGE = 200_000
TABLE = "reply"  # session -> {"n": blocks spent, "seen": [digests of the messages already blocked]}
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
#: A command that STARTS a shell segment (after ``;``, ``&``, ``|``, ``(`` or a newline), so a word in an ``echo`` is none.
JOB_END_COMMAND = re.compile(r"(?:^|[;&|(\n])\s*(?:\w+=\S*\s+)*(?:git\s+(?:-[Cc]\s+\S+\s+)*commit|gh\s+pr\s+create|"
                             r"(?:\S*/)?shapa\s+ledger\b[^;&|\n]*\bclose)(?![\w-])")
#: One test per kind, run on one line at a time: a pattern that starts at ``^`` with ``\s*`` in multiline mode can
#: run on across the newlines that follow, which costs time quadratic in the number of blank lines. A line is read once.
STRUCTURE = (
    (re.compile(r"\s{0,3}#{1,6}\s"), "a heading"),
    (re.compile(r"(?:[-*+]|\d{1,3}[.)])\s+\S"), "a list"),
    (re.compile(r">\s?\S"), "a quote"),
    (re.compile(r"(?:```|~~~)"), "a code fence"),
    (re.compile(r"(?:={3,}|-{3,}|\*{3,}|_{3,})\Z"), "a rule line"),
)
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
TABLE_KIND = "a table"


def paragraphs(text: str) -> list[str]:
    """The blocks of *text* between blank (whitespace-only) lines, in one pass."""
    blocks: list[str] = []
    current: list[str] = []
    for line in text.strip().split("\n"):
        if line.strip():
            current.append(line)
        elif current:
            blocks.append("\n".join(current))
            current = []
    if current:
        blocks.append("\n".join(current))
    return blocks


def markup(text: str) -> list[str]:
    """The kinds of markup *text* holds, in the order of :data:`STRUCTURE` (a table after the list), one pass over its lines."""
    seen: set[str] = set()
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if STRUCTURE[0][0].match(line):
            seen.add(STRUCTURE[0][1])
        loose = line.lstrip()
        for pattern, name in STRUCTURE[1:4]:
            if pattern.match(loose):
                seen.add(name)
        if len(stripped) >= 2 and stripped[0] == "|" and stripped[-1] == "|":
            seen.add(TABLE_KIND)
        if STRUCTURE[4][0].fullmatch(stripped):
            seen.add(STRUCTURE[4][1])
    order = ["a heading", "a list", TABLE_KIND, "a quote", "a code fence", "a rule line"]
    return [name for name in order if name in seen]


def problems(text: str, want_paragraphs: int = PARAGRAPHS, max_chars: int = MAX_CHARS) -> list[str]:
    """What is wrong with *text* against the shape; empty when it fits."""
    found: list[str] = []
    count = len(paragraphs(text))
    if count != want_paragraphs:
        found.append(f"{count} paragraph{'s' * (count != 1)} (the shape is exactly {want_paragraphs})")
    size = len(text.strip())
    if size > max_chars:
        found.append(f"{size} characters (at most {max_chars})")
    kinds = markup(text)
    if kinds:
        found.append("markup that is not plain text: " + ", ".join(kinds))
    return found


# --- the transcript -----------------------------------------------------------------------------------------

def _tail(path: str) -> list[dict]:
    """The JSON entries of the last TAIL_BYTES of the session transcript; [] when it cannot be trusted."""
    try:
        info = os.lstat(path)
        if not str(path).endswith(".jsonl") or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return []
        with open(path, "rb") as handle:
            if info.st_size > TAIL_BYTES:
                handle.seek(info.st_size - TAIL_BYTES)
                handle.readline()  # the first line is cut in the middle
            raw = handle.read(TAIL_BYTES)
    except (OSError, ValueError):
        return []
    entries = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _blocks(entry: dict) -> list[dict]:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _is_prompt(entry: dict) -> bool:
    """A user entry that is a real prompt (text), not the result of a tool call."""
    if entry.get("type") != "user" or entry.get("isMeta") is True:
        return False
    return any(b.get("type") == "text" and str(b.get("text") or "").strip() for b in _blocks(entry))


def read_turn(path: str) -> tuple[str, bool]:
    """``(the final assistant text, whether the turn ended a job)`` from the transcript at *path*."""
    entries = _tail(path)
    start = max((i for i, e in enumerate(entries) if _is_prompt(e)), default=-1)
    final, ended = "", False
    for entry in entries[start + 1:]:
        if entry.get("type") != "assistant":
            continue
        texts = []
        for block in _blocks(entry):
            if block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
            elif block.get("type") == "tool_use":
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                if block.get("name") in EDIT_TOOLS:
                    ended = True
                elif block.get("name") == "Bash" and JOB_END_COMMAND.search(str(tool_input.get("command") or "")):
                    ended = True
        if texts:
            final = "\n\n".join(texts)
    return final[:MAX_MESSAGE], ended


# --- the check ----------------------------------------------------------------------------------------------

def on_stop(payload: dict, values: dict) -> str:
    """The text to block this stop with, or ``""``. The block is spent in the state before it is returned."""
    session = str(payload.get("session_id") or "")
    if payload.get("stop_hook_active") or not SESSION_ID.match(session):
        return ""
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not path:
        return ""
    message, ended = read_turn(path)
    if not ended or not message.strip():
        return ""
    want = values.get("gates.reply_paragraphs", PARAGRAPHS)
    limit = values.get("gates.reply_max_chars", MAX_CHARS)
    found = problems(message, want, limit)
    if not found:
        return ""
    digest = hashlib.sha1(message.strip().encode("utf-8", errors="replace")).hexdigest()[:16]
    box: dict = {}

    def spend(table: dict) -> None:
        record = table.setdefault(TABLE, {}).get(session)
        record = record if isinstance(record, dict) else {"n": 0, "seen": []}
        seen = [d for d in record.get("seen", []) if isinstance(d, str)]
        if int(record.get("n", 0)) >= MAX_BLOCKS or digest in seen:
            return
        table[TABLE][session] = {"n": int(record.get("n", 0)) + 1, "seen": [*seen, digest][-MAX_BLOCKS:]}
        box["spent"] = True

    held, _ = state.transact(spend)
    if not held or not box.get("spent"):
        return ""
    return (f"Your final message does not fit the report shape for the end of a job: {'; '.join(found)}. Send your "
            f"final message again as exactly {want} plain paragraph{'s' * (want != 1)} of at most {limit} characters "
            "in all, with no headings, lists, tables or code blocks; put long material in a file. This check runs "
            "once per message.")
