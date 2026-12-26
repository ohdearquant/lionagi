"""The MCP server through which a command-line agent reaches the run's handlers, one per turn
(lionagi ADR-0157 D6).

A command-line backend starts its program with the program's own tools off and this server as its
only tool channel. For each turn it opens a `ToolServer`: a directory only this user can open, a
local socket in it, a secret of 32 random bytes, and beside them an MCP configuration file that
names the bridge (`_mcp_bridge.py`) with the socket's path and the secret in the bridge's
environment, never on a command line. The program starts the bridge; the bridge presents the secret
and the run and turn it is for, and from then on relays MCP between the program's standard streams
and this server. A program that takes its servers on its own command line, where every process on
the machine can read them, is handed instead the path of a file in that directory holding the secret
(`bridge(secret_file=True)`).

The server takes one connection, the first that presents this turn's secret, run and turn, and
refuses every other, each refusal kept in `refused`. Each tool it offers is one of the handlers the
run's profile names, under its spec's name with every character a model's tool name may not hold
written `_`, and its input schema is the spec's JSON schema. A call goes through `Actor.call`, so it
is checked and lands on the run's record as any command does. The server runs at most
`_IN_FLIGHT` of the client's requests at once and answers one past them with an error, unrun. A
request the client gives up on (`notifications/cancelled`) is cancelled: its call lands as
cancelled, and the client is sent no answer to it, as MCP has it. One cancelled before its call
reaches the actor (the cancel read in the same pass as its request) never runs and leaves nothing
on the record. A cancel that arrives while the
answer is already being sent is too late: the client may still receive that answer, which MCP lets
it drop, and the call stands on the record as it ended. At the turn's end the server
closes the socket, cancels the calls still running (each lands as cancelled), removes the
directory and forgets the secret.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from importlib import metadata
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from lionagi.runtime.actor import Actor

__all__ = ("BRIDGE", "PROTOCOL_VERSIONS", "ToolServer", "ToolServerError")

# the MCP revisions this server speaks, newest first; a client asking for another gets the newest
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
# the program the agent starts as its MCP server: standard library only, run isolated (`-I`)
BRIDGE = Path(__file__).with_name("_mcp_bridge.py")
_HELLO_S = 5.0  # how long a connection has to present its secret once it has connected
_LIMIT = 16 * 1024 * 1024  # the longest message a client may send, in bytes
# the most requests the client may have running at once: one past them is answered with an error and
# never run, so a client cannot pile up handler work without end
_IN_FLIGHT = 16
_UNSAID = re.compile(r"[^A-Za-z0-9_-]")  # what a model's tool name may not hold
_CANCELLED = "the call was cancelled before it finished; it is on the record as cancelled"


def _version() -> str:
    """The installed lionagi's version, read from its distribution: a backend imports nothing of
    lionagi beyond the runtime and the backends (ADR-0157 D1). A source tree that was never
    installed has none to report."""
    try:
        return metadata.version("lionagi")
    except metadata.PackageNotFoundError:
        return "unknown"


class ToolServerError(Exception):
    """A turn's tools cannot be offered: the run is not live, two handlers would be offered under
    one tool name, or the server is used outside the time it is open."""


class ToolServer:
    """One turn's MCP server over the handlers of `actor`'s live run `run`; `async with` opens and
    closes it. Once open, `config` is the MCP configuration file to hand the program and `bridge()`
    its server entry."""

    def __init__(self, actor: Actor, run: str, turn: int, *, name: str = "lionagi") -> None:
        live = actor.runs.get(run)
        if live is None:
            raise ToolServerError(f"{actor.name} has no live run {run!r}")
        self.actor = actor
        self.run = run
        self.turn = turn
        self.name = name  # the server's name in the configuration, which the program shows
        self.specs: dict[str, str] = {}  # tool name -> the spec name it calls
        self.tools: list[dict[str, Any]] = []
        for spec_name in actor.subset(live.profile):
            spec = actor.handlers[spec_name].spec
            tool = _UNSAID.sub("_", spec_name)
            if tool in self.specs:
                raise ToolServerError(
                    f"{spec_name!r} and {self.specs[tool]!r} would both be offered as the tool {tool!r}"
                )
            self.specs[tool] = spec_name
            self.tools.append(
                {
                    "name": tool,
                    "description": inspect.cleandoc(spec.__dict__.get("__doc__") or ""),
                    "inputSchema": spec.model_json_schema(),
                }
            )
        self.directory: Path | None = None
        self.socket: Path | None = None
        self.config: Path | None = None
        self.secret_file: Path | None = None  # the secret, for a bridge started from a command line
        self.refused: list[str] = []  # why each connection turned away was refused
        self.called = 0  # the tool calls this server has taken to the actor
        self._secret: str | None = None
        self._server: asyncio.Server | None = None
        self._taken = False  # a client has connected; no other ever will
        self._closed = False
        self._connections: set[asyncio.Task] = set()
        self._calls: set[asyncio.Task] = set()
        self._running: dict[int | str, asyncio.Task] = {}  # the client's requests by id
        self._given_up: set[asyncio.Task] = set()  # requests the client cancelled: never answered
        self._writing = asyncio.Lock()

    async def __aenter__(self) -> ToolServer:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def start(self) -> ToolServer:
        """Make the directory, listen on its socket, mint the secret and write the configuration."""
        if self._closed or self._server is not None:
            raise ToolServerError("a ToolServer opens once")
        self.directory = Path(tempfile.mkdtemp(prefix="lionagi-tools-"))  # 0o700: this user alone
        try:
            self._secret = secrets.token_bytes(32).hex()
            self.socket = self.directory / "sock"
            self._server = await asyncio.start_unix_server(
                self._connected, path=self.socket, limit=_LIMIT
            )
            os.chmod(self.socket, 0o600)
            self.secret_file = self.directory / "secret"
            fd = os.open(self.secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(self._secret)
            self.config = self.directory / "mcp.json"
            fd = os.open(self.config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"mcpServers": {self.name: self.bridge()}}, f)
        except BaseException:
            await self.close()
            raise
        return self

    def bridge(self, *, secret_file: bool = False) -> dict[str, Any]:
        """The MCP server entry the program starts: this interpreter running the bridge isolated,
        with the socket's path, the secret, the run and the turn in its environment. With
        `secret_file` the environment names the file holding the secret instead of the secret, for a
        program that is handed the entry on its command line."""
        if self._secret is None or self.socket is None or self.secret_file is None:
            raise ToolServerError("the server is not open")
        secret = (
            {"LIONAGI_TOOLS_SECRET_FILE": str(self.secret_file)}
            if secret_file
            else {"LIONAGI_TOOLS_SECRET": self._secret}
        )
        return {
            "command": sys.executable,
            "args": ["-I", str(BRIDGE)],
            "env": {
                "LIONAGI_TOOLS_SOCKET": str(self.socket),
                **secret,
                "LIONAGI_TOOLS_RUN": self.run,
                "LIONAGI_TOOLS_TURN": str(self.turn),
            },
        }

    async def close(self) -> None:
        """Stop listening, cancel the calls still running (each lands as cancelled), remove the
        directory and forget the secret. Closing again does nothing."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._server is not None:
                self._server.close()
            running = [*self._calls, *self._connections]
            for task in running:
                task.cancel()
            if running:
                await asyncio.gather(*running, return_exceptions=True)
            if self._server is not None:
                await self._server.wait_closed()
        finally:
            self._secret = None
            if self.directory is not None:
                shutil.rmtree(self.directory, ignore_errors=True)

    def _admit(self, hello: Any) -> str | None:
        """Why a connection is refused, or None for the one this turn takes."""
        if self._closed or self._secret is None:
            return "the turn has ended"
        if not isinstance(hello, dict) or not isinstance(hello.get("secret"), str):
            return "no secret was presented"
        if not hmac.compare_digest(hello["secret"].encode(), self._secret.encode()):
            return "the secret presented is not this turn's"
        run, turn = hello.get("run"), hello.get("turn")
        if run != self.run or type(turn) is not int or turn != self.turn:
            return f"the connection is for run {run!r} turn {turn!r}, not for this turn"
        if self._taken:
            return "another client is already connected"
        return None

    async def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._connections.add(task)
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), _HELLO_S)
                hello = json.loads(line) if line else None
            # ValueError: not JSON, or past the limit; RecursionError: nested past the parser's depth
            except (TimeoutError, ValueError, RecursionError):
                hello = None
            why = self._admit(hello)
            if why is not None:
                self.refused.append(why)
                await self._send(writer, {"refused": why})
                return
            self._taken = True
            await self._send(writer, {"ok": True})
            await self._serve(reader, writer)
        except ConnectionError:
            pass
        finally:
            if task is not None:
                self._connections.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Read the client's messages until it goes away. Each request runs in a task of its own, so
        calls that arrive together run together, up to `_IN_FLIGHT` of them; one past them is
        answered with an error at once and never runs. A call still running when the client goes
        away settles and lands all the same."""
        while True:
            try:
                line = await reader.readline()
            except ValueError:  # longer than the limit: the stream is out of step, so it ends
                await self._send(writer, _error(None, -32700, f"a message over {_LIMIT} bytes"))
                return
            if not line:
                return
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):  # not JSON, or nested past the parser's depth
                await self._send(writer, _error(None, -32700, "the message is not JSON"))
                continue
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                ident = message.get("id") if isinstance(message, dict) else None
                await self._send(writer, _error(ident, -32600, "not a JSON-RPC 2.0 message"))
                continue
            if "method" not in message or "id" not in message:
                # a notification, or an answer to a request this server never makes: only a cancel
                # does anything
                if message.get("method") == "notifications/cancelled":
                    self._cancel(message.get("params"))
                continue
            key = _key(message["id"])
            if key is not None and key in self._running:
                taken = "a request with this id is still running; this one was not run"
                await self._send(writer, _error(message["id"], -32600, taken))
                continue
            if len(self._calls) >= _IN_FLIGHT:
                busy = (
                    f"{_IN_FLIGHT} requests are already running; this one was not run: send it "
                    "again once one of them has answered"
                )
                await self._send(writer, _error(message["id"], -32000, busy))
                continue
            call = asyncio.create_task(self._request(message, writer))
            self._calls.add(call)
            call.add_done_callback(self._calls.discard)
            call.add_done_callback(self._given_up.discard)
            if key is not None:
                self._running[key] = call
                call.add_done_callback(lambda _, key=key: self._running.pop(key, None))

    def _cancel(self, params: Any) -> None:
        """The client gave up on the request `params` names: it is cancelled, its call lands as
        cancelled, and the client is sent no answer to it. A request that is not running, or a
        cancel that names none, changes nothing."""
        key = _key(params.get("requestId")) if isinstance(params, dict) else None
        task = self._running.get(key) if key is not None else None
        if task is not None and not task.done():
            self._given_up.add(task)
            task.cancel()

    async def _request(self, message: dict[str, Any], writer: asyncio.StreamWriter) -> None:
        ident, method, params = message["id"], message["method"], message.get("params")
        try:
            if method == "initialize":
                asked = params.get("protocolVersion") if isinstance(params, dict) else None
                result: dict[str, Any] = {
                    "protocolVersion": asked
                    if asked in PROTOCOL_VERSIONS
                    else PROTOCOL_VERSIONS[0],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": self.name, "version": _version()},
                }
                answer = _answer(ident, result)
            elif method == "ping":
                answer = _answer(ident, {})
            elif method == "tools/list":
                answer = _answer(ident, {"tools": self.tools})
            elif method == "tools/call":
                try:
                    answer = await self._call(ident, params)
                except asyncio.CancelledError:
                    # cancelled from the actor's side (its alias, or the run's end): the client hears
                    # so; at the turn's end the connection goes with the server and hears nothing,
                    # and a request the client cancelled itself is not answered
                    if not self._closed and asyncio.current_task() not in self._given_up:
                        await self._send(writer, _tool(ident, _CANCELLED, error=True))
                    raise
            else:
                answer = _error(ident, -32601, f"this server has no method {method!r}")
        except Exception as e:  # an answer the server cannot make: the client hears why
            answer = _error(ident, -32603, f"{type(e).__name__}: {e}")
        await self._send(writer, answer)

    async def _call(self, ident: Any, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _error(ident, -32602, "tools/call takes the tool's name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error(ident, -32602, "tools/call takes the tool's arguments as an object")
        live = self.actor.runs.get(self.run)
        if self._closed or live is None or live.turn != self.turn:
            return _tool(ident, "the turn this server was for has ended; nothing ran", error=True)
        tool = params["name"]
        self.called += 1
        result = await self.actor.call(
            live, self.specs.get(tool, tool), arguments, alias=f"mcp_{_UNSAID.sub('_', tool)[:48]}"
        )
        if result.ok:
            return _tool(ident, _text(result.value))
        return _tool(ident, result.error or result.reason or "failed", error=True)

    async def _send(self, writer: asyncio.StreamWriter, message: dict[str, Any]) -> None:
        data = json.dumps(message).encode() + b"\n"
        async with self._writing:  # one message at a time, whole
            if writer.is_closing():
                return  # the client went away: what it asked still landed on the record
            with contextlib.suppress(ConnectionError):
                writer.write(data)
                await writer.drain()


def _key(ident: Any) -> int | str | None:
    """A request id the server can find its request by: a string or an integer (`true` is no id,
    though it equals 1), else None."""
    if isinstance(ident, str) or (isinstance(ident, int) and not isinstance(ident, bool)):
        return ident
    return None


def _answer(ident: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def _error(ident: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def _tool(ident: Any, text: str, *, error: bool = False) -> dict[str, Any]:
    return _answer(ident, {"content": [{"type": "text", "text": text}], "isError": error})


def _text(value: Any) -> str:
    """A handler's return as the text of a tool result."""
    if isinstance(value, str):
        return value
    if isinstance(value, BaseModel):
        return value.model_dump_json()
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):  # ValueError: a value that refers to itself
        return str(value)
