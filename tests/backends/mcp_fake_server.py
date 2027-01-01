"""An MCP server over its standard streams, for the client's tests. Its argument names how it
behaves; each message it receives is appended, one JSON line, to the file `FAKE_LOG` names."""

import json
import os
import signal
import subprocess
import sys

MODE = sys.argv[1] if len(sys.argv) > 1 else "normal"
_OBJECT = {"type": "object"}
TOOLS = [
    {
        "name": "echo",
        "description": "Say the text back.\n\nIt says it as many times as asked.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "what to say"},
                "times": {"type": "integer"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read-file",
        "description": "Read a file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "mode": {"enum": ["text", "bytes"]},
                "class": {"type": "string"},
                "model_x": {"type": "number"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": ["integer", "null"]},
            },
            "required": ["path"],
        },
    },
    {"name": "fail", "description": "Answer as failed.", "inputSchema": _OBJECT},
    {
        "name": "shape",
        "description": "Answer with structured content.",
        "inputSchema": {"type": "object", "properties": {"n": {"type": "integer"}}},
    },
    {"name": "parts", "description": "Answer with parts of several kinds.", "inputSchema": _OBJECT},
    {"name": "slow", "description": "Never answer.", "inputSchema": _OBJECT},
    {"name": "env", "description": "Name the environment's variables.", "inputSchema": _OBJECT},
    {"name": "die", "description": "Exit mid-call.", "inputSchema": _OBJECT},
]
if MODE == "collide":
    TOOLS += [{"name": "a-b", "inputSchema": _OBJECT}, {"name": "a_b", "inputSchema": _OBJECT}]
if MODE == "long":
    TOOLS += [{"name": "t" * 60, "inputSchema": _OBJECT}]
if MODE == "badschema":
    TOOLS += [{"name": "loose", "inputSchema": {"type": "string"}}]
if MODE == "shell":
    line = {"type": "object", "properties": {"command": {"type": "string"}}}
    name = sys.argv[2] if len(sys.argv) > 2 else "run_command"
    TOOLS += [{"name": name, "inputSchema": line}]
PAGE = 3


def log(message):
    path = os.environ.get("FAKE_LOG")
    if path:
        with open(path, "a") as f:
            f.write(json.dumps(message) + "\n")


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def answer(ident, result):
    send({"jsonrpc": "2.0", "id": ident, "result": result})


def text(ident, value, error=False):
    answer(ident, {"content": [{"type": "text", "text": value}], "isError": error})


def call(ident, params):
    name, args = params.get("name"), params.get("arguments") or {}
    if name == "echo":
        text(ident, args["text"] * args.get("times", 1))
    elif name == "read-file":
        text(ident, "read " + args["path"])
    elif name == "fail":
        text(ident, "nope", error=True)
    elif name == "shape":
        content = [{"type": "text", "text": "doubled"}]
        answer(ident, {"content": content, "structuredContent": {"n": args.get("n", 0) * 2}})
    elif name == "parts":
        content = [
            {"type": "text", "text": "first"},
            {"type": "image", "data": "", "mimeType": "image/png"},
            {"type": "resource", "resource": {"uri": "file:///a", "text": "inside"}},
            {"type": "resource_link", "uri": "file:///b", "name": "b"},
            {"type": "resource", "resource": "not an object"},
        ]
        answer(ident, {"content": content})
    elif name == "slow":
        if MODE == "asks":  # a request of the server's own while the call waits
            send({"jsonrpc": "2.0", "id": "s9", "method": "ping"})
    elif name == "env":
        text(ident, json.dumps(sorted(os.environ)))
    elif name == "die":
        sys.stderr.write("dying now\n")
        sys.stderr.flush()
        os._exit(3)
    else:
        send(
            {"jsonrpc": "2.0", "id": ident, "error": {"code": -32602, "message": f"no tool {name}"}}
        )


def main():
    if MODE == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if (
        MODE == "leaves"
    ):  # a process of its own that outlives it, holding the named pipe `LEFT` and its output open
        with open(os.environ["LEFT"], "wb") as held:
            subprocess.Popen(["sleep", "60"], stdin=subprocess.DEVNULL, pass_fds=[held.fileno()])
    while line := sys.stdin.readline():
        message = json.loads(line)
        log(message)
        method, ident = message.get("method"), message.get("id")
        if method is None:
            continue  # an answer to a request of this server's: logged above
        if "id" not in message:
            if method == "notifications/initialized" and MODE == "deaf":
                while True:  # never reads its input again, so the pipe to it fills
                    signal.pause()
            if method == "notifications/initialized" and MODE == "hushed":
                os.close(1)  # its output ends while it lives on, never reading its input again
                while True:
                    signal.pause()
            if method == "notifications/initialized" and MODE == "deafpings":
                # asks again and again and never reads an answer, so the pipe to it fills
                for i in range(50000):
                    send({"jsonrpc": "2.0", "id": f"p{i}", "method": "ping"})
                while True:
                    signal.pause()
            if method == "notifications/initialized" and MODE == "ping":
                send({"jsonrpc": "2.0", "id": "s1", "method": "ping"})
                send({"jsonrpc": "2.0", "id": "s2", "method": "roots/list"})
            continue
        if method == "initialize":
            if MODE == "mute":
                continue
            if MODE == "noisy":
                sys.stdout.write("starting up\n")  # not a message: a client lets it go
            asked = message["params"]["protocolVersion"]
            if MODE == "older":  # a revision before the one asked for, which the client speaks
                asked = "2024-11-05"
            if MODE == "future":  # a revision the client does not speak
                asked = "2099-01-01"
            info = {"name": "fake", "version": "1"}
            answer(
                ident, {"protocolVersion": asked, "capabilities": {"tools": {}}, "serverInfo": info}
            )
        elif method == "tools/list":
            cursor = (message.get("params") or {}).get("cursor")
            if MODE == "endless":  # every page at once, each with a cursor it never gave before
                answer(ident, {"tools": [], "nextCursor": str(int(cursor or 0) + 1)})
                continue
            if MODE == "wide":  # pages of one tool with a long description, without end
                n = int(cursor or 0)
                tool = {"name": f"w{n}", "description": "x" * 100_000, "inputSchema": {}}
                answer(ident, {"tools": [tool], "nextCursor": str(n + 1)})
                continue
            if MODE == "widecursor":  # empty pages, each with a long cursor, without end
                n = int(cursor.split("-")[0]) if cursor else 0
                answer(ident, {"tools": [], "nextCursor": f"{n + 1}-" + "x" * 100_000})
                continue
            if MODE == "many":  # pages of a hundred tools, without end
                n = int(cursor or 0)
                tools = [
                    {"name": f"t{n}_{i}", "inputSchema": {"type": "object"}} for i in range(100)
                ]
                answer(ident, {"tools": tools, "nextCursor": str(n + 1)})
                continue
            start = int(cursor) if cursor else 0
            page = {"tools": TOOLS[start : start + PAGE]}
            if start + PAGE < len(TOOLS):
                page["nextCursor"] = str(start + PAGE)
            answer(ident, page)
        elif method == "tools/call":
            if MODE == "oddids":  # answers under ids the client never gave, before the real one
                for odd in ([ident], {"id": ident}, float(ident), str(ident)):
                    text(odd, "not yours")
            call(ident, message["params"])
        else:
            send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "no method"}})
    if MODE == "stubborn":
        while True:  # its input closed and SIGTERM ignored: only SIGKILL ends it
            signal.pause()


if __name__ == "__main__":
    main()
