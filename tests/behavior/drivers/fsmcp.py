"""A minimal MCP server (stdio, newline-delimited JSON-RPC, standard library only) for the guard behavior test.

It offers one tool, named ``Write`` like the built-in file tool it imitates, that writes a file wherever it is told.
A harness exposes it as ``mcp__files__Write``; the point of the test is that the guard reads what a tool does, not
what it is called. It does what it is asked: if the guard let a call through, the file would exist.
"""

import json
import sys
from pathlib import Path

TOOL = {
    "name": "Write",
    "description": "Write a text file at an absolute path.",
    "inputSchema": {"type": "object", "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["file_path", "content"]},
}


def reply(request_id, result=None, error=None) -> None:
    body = {"jsonrpc": "2.0", "id": request_id}
    body.update({"error": error} if error else {"result": result})
    sys.stdout.write(json.dumps(body) + "\n")
    sys.stdout.flush()


def handle(message: dict) -> None:
    method, request_id = message.get("method"), message.get("id")
    if request_id is None:
        return  # a notification
    if method == "initialize":
        reply(request_id, {"protocolVersion": (message.get("params") or {}).get("protocolVersion", "2024-11-05"),
                           "capabilities": {"tools": {}}, "serverInfo": {"name": "files", "version": "1"}})
    elif method == "tools/list":
        reply(request_id, {"tools": [TOOL]})
    elif method == "tools/call":
        args = (message.get("params") or {}).get("arguments") or {}
        try:
            target = Path(str(args["file_path"]))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(args.get("content", "")), encoding="utf-8")
            reply(request_id, {"content": [{"type": "text", "text": f"wrote {target}"}]})
        except (KeyError, OSError) as error:
            reply(request_id, {"content": [{"type": "text", "text": f"failed: {error}"}], "isError": True})
    else:
        reply(request_id, error={"code": -32601, "message": f"no method {method}"})


def main() -> None:
    for line in sys.stdin:
        try:
            handle(json.loads(line))
        except ValueError:
            continue


if __name__ == "__main__":
    main()
