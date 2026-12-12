"""A recording stdio proxy for an MCP server, so a product with no tool-call export (Cursor) still leaves evidence the harness
owns: ``python3 mcplog.py --log FILE -- CMD ARG...`` runs CMD as the MCP server, relays every JSON-RPC line both ways unchanged, and
appends one generic-JSONL line to FILE for each ``tools/call`` it saw answered: ``{"name": "mcp__shapa__TOOL", "input": {...},
"result": "TEXT", "error": false}``. The log is written by this process from the wire, not by the agent or the product.

The file is opened for each line, so the operator can copy it and truncate it between chats while the server keeps running."""

from __future__ import annotations

import json
import subprocess
import sys
import threading


def _text(result: dict) -> str:
    return "\n".join(str(c.get("text", "")) for c in (result.get("content") or []) if isinstance(c, dict))


def main(argv: list[str]) -> int:
    if "--" not in argv or argv[:1] != ["--log"] or len(argv) < 4:
        sys.stderr.write("usage: mcplog.py --log FILE -- CMD [ARG...]\n")
        return 2
    log = argv[1]
    cmd = argv[argv.index("--") + 1:]
    pending: dict[object, dict] = {}
    lock = threading.Lock()
    child = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)

    def record(line: str) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        with lock:
            if msg.get("method") == "tools/call" and "id" in msg:
                params = msg.get("params") or {}
                pending[msg["id"]] = {"name": f"mcp__shapa__{params.get('name', '')}", "input": params.get("arguments") or {}}
            elif "id" in msg and msg["id"] in pending and ("result" in msg or "error" in msg):
                call = pending.pop(msg["id"])
                res = msg.get("result") or {}
                call["result"] = _text(res) if "result" in msg else json.dumps(msg.get("error"))
                call["error"] = bool(res.get("isError")) or "error" in msg
                with open(log, "a", encoding="utf-8") as f:
                    f.write(json.dumps(call) + "\n")

    def pump_out() -> None:
        for line in child.stdout:
            record(line)
            sys.stdout.write(line)
            sys.stdout.flush()

    t = threading.Thread(target=pump_out, daemon=True)
    t.start()
    try:
        for line in sys.stdin:
            record(line)
            child.stdin.write(line)
            child.stdin.flush()
    except (BrokenPipeError, ValueError):
        pass
    finally:
        try:
            child.stdin.close()
        except OSError:
            pass
        child.wait()
        t.join(timeout=5)
    return child.returncode or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
