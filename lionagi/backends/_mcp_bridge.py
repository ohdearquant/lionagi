"""The bridge a command-line agent starts as its MCP server (lionagi ADR-0157 D6).

It connects to the turn's `ToolServer` over the local socket its environment names, presents the
secret (from its environment, or from the file its environment names) and the run and turn it is
for, and then relays MCP between the agent's standard streams and the server, line by line. A
refusal is written to standard error and the bridge exits 1, which the agent reports as an MCP
server that did not start.

It runs as `python -I <this file>`, so it imports the standard library alone: nothing from the
working directory or the user's packages is read.
"""

import json
import os
import socket
import sys
import threading


def _up(sock: socket.socket) -> None:
    """The agent's messages to the server, until the agent closes its end."""
    try:
        for line in sys.stdin.buffer:
            sock.sendall(line)
    except OSError:
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def main() -> int:
    try:
        path = os.environ["LIONAGI_TOOLS_SOCKET"]
        secret = os.environ.pop("LIONAGI_TOOLS_SECRET", None)
        if secret is None:
            with open(os.environ["LIONAGI_TOOLS_SECRET_FILE"], encoding="utf-8") as f:
                secret = f.read()
        hello = {
            "secret": secret,
            "run": os.environ["LIONAGI_TOOLS_RUN"],
            "turn": int(os.environ["LIONAGI_TOOLS_TURN"]),
        }
    except (KeyError, ValueError) as e:
        sys.stderr.write(f"lionagi tools bridge: its environment is incomplete: {e}\n")
        return 2
    except OSError as e:
        sys.stderr.write(f"lionagi tools bridge: the secret cannot be read: {e}\n")
        return 2
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
        sock.sendall(json.dumps(hello).encode() + b"\n")
        incoming = sock.makefile("rb")
        answer = json.loads(incoming.readline() or b"{}")
    except (OSError, ValueError) as e:
        sys.stderr.write(f"lionagi tools bridge: the server cannot be reached: {e}\n")
        return 1
    if not isinstance(answer, dict) or answer.get("ok") is not True:
        why = answer.get("refused") if isinstance(answer, dict) else None
        sys.stderr.write(f"lionagi tools bridge: refused: {why or 'no answer'}\n")
        return 1
    threading.Thread(target=_up, args=(sock,), daemon=True).start()
    out = sys.stdout.buffer
    try:
        for line in incoming:
            out.write(line)
            out.flush()
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
