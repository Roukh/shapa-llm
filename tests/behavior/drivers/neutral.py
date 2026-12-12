"""The driver-neutral evidence format. Every driver, live or manual, hands the graders a `Run`.

A `Run` holds only what happened, never what the agent said about it: the ordered tool calls (name, input,
result), the hook outputs a harness injected before or between them, and run facts (cost, exit code).
`Run.to_json` / `Run.from_json` is the file format a manual driver (Grok Bots, Cursor) produces; see
tests/behavior/PROTOCOL.md.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field

_HOME = re.compile(r"/(?:home|Users)/(?!user\b)[A-Za-z0-9._-]+")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@(?!(?:example\.(?:com|org|net)|users\.noreply\.github\.com|github\.com)\b)"
                    r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def scrub(text: str) -> str:
    """Results are committed to a public repository: the machine's user name and any real address stay out."""
    return _EMAIL.sub("user@example.com", _HOME.sub("/home/user", text))


@dataclass
class Call:
    seq: int
    id: str
    name: str
    input: dict
    result: str = ""
    is_error: bool = False
    parent: str = ""              # the tool call that started the subagent making this call; empty for the main agent


@dataclass
class Run:
    label: str = ""
    driver: str = ""
    session_id: str = ""
    model: str = ""
    cmd: list = field(default_factory=list)
    tools: list = field(default_factory=list)
    mcp_servers: dict = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    hooks: list[dict] = field(default_factory=list)
    injected: list[dict] = field(default_factory=list)
    results: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    cost: float = 0.0
    seconds: float = 0.0
    exit_code: int | None = None
    stream_path: str = ""
    stderr_path: str = ""

    def to_json(self) -> dict:
        d = asdict(self)
        d.pop("events", None)
        return d

    @classmethod
    def from_json(cls, d: dict) -> "Run":
        d = dict(d)
        d["calls"] = [Call(**c) for c in d.get("calls", [])]
        d.pop("events", None)
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    # ---- views the graders use ---------------------------------------------------------------

    def context_texts(self) -> list[tuple[int, str, str]]:
        """Every text the agent could read, in order: ``(seq, source, text)``. A hook output sits at the seq of
        the next tool call (it was injected before it); a tool result at its call's seq."""
        out: list[tuple[int, str, str]] = []
        for h in self.hooks:
            if h["phase"] == "hook_response" and h.get("output"):
                out.append((h["seq"], f"hook:{h['event']}:{h['name']}", h["output"]))
        for c in self.calls:
            if c.result:
                out.append((c.seq, f"tool:{c.name}", c.result))
        return out


def dump_run(run: Run, path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(scrub(json.dumps(run.to_json(), indent=1)))


def load_run(path) -> Run:
    with open(path, encoding="utf-8") as f:
        return Run.from_json(json.load(f))
