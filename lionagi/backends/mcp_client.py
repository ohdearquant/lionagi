"""The tools of an MCP server as the runtime's handlers (lionagi ADR-0157 D9, ADR-0112).

A server is started as a child process and spoken to over its standard streams, one JSON-RPC message
a line (MCP's stdio transport); `mcp_http` speaks to one at an address. Each tool it advertises
becomes a `Handler` registered under `mcp__{server}__{tool}`, whose spec is built from the tool's
input schema; a call sends the server its own name for the tool. A server's tools register whole or
not at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import keyword
import os
import re
import signal
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from importlib import metadata
from typing import Any, ClassVar, Literal, Self, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

from lionagi.runtime.actor import Actor, Handler

__all__ = (
    "MCPClient",
    "MCPConnection",
    "MCPError",
    "MCPToolError",
    "PROTOCOL_VERSION",
    "handlers",
    "qualified_name",
    "register",
)

# the MCP revision this client asks for, and the revisions it speaks: a server answering with one of
# these is spoken to, since the requests this client makes are the same in each, and a server answering
# with any other is refused, as the specification has a client do with a revision it does not support
PROTOCOL_VERSION = "2025-06-18"
_SPOKEN = ("2024-11-05", "2025-03-26", PROTOCOL_VERSION)
_LISTED = 64 * 1024 * 1024  # the most a server's tool listing may hold over all its pages, in bytes
_LIMIT = 16 * 1024 * 1024  # the longest message a server may send, in bytes
_SERVER = re.compile(r"[A-Za-z][A-Za-z0-9_]*")  # a server's name: one word a call can say
_TOOL = re.compile(r"[A-Za-z0-9_-]+")  # a tool's own name, as providers take it (ADR-0112 D6)
_LONGEST = 64  # the longest tool name a provider takes (ADR-0112 D6)
_KEPT = 8192  # how much of a server's standard error is kept to explain its end
_GRACE = 2.0  # how long a server has to exit, once its input closes and again once it is told to
_LAST = 0.5  # how long the calls waiting on a server whose output ended wait to be told why
_TOOLS = 1024  # the most tools a server may advertise
# what a server is started with beside the environment its configuration names: what a program needs
# to run, and none of the parent's keys or tokens
_PASSED = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ",
    "SYSTEMROOT",
)  # fmt: skip


class MCPError(Exception):
    """An MCP server could not be started, spoken to or registered, or answered a request with an
    error."""


class MCPToolError(MCPError):
    """A tool answered its call as failed (`isError`); the message is what it said."""


def qualified_name(server: str, tool: str) -> str:
    """The name a server's tool is registered and called under: `mcp__{server}__{tool}`, with a `-`
    of the tool's name said as `_`, since a model's call names a command as a Python name does
    (ADR-0112 D1). Refused, never shortened, past 64 characters (ADR-0112 D6)."""
    _check_server(server)
    if not _TOOL.fullmatch(tool):
        raise MCPError(f"server {server!r} tool {tool!r}: a tool name is letters, digits, _ and -")
    name = f"mcp__{server}__{tool.replace('-', '_')}"
    if len(name) > _LONGEST:
        raise MCPError(
            f"server {server!r} tool {tool!r}: {name!r} is {len(name)} characters, over "
            f"{_LONGEST}; load the server under a shorter name"
        )
    return name


def _check_server(server: str) -> None:
    # `__` separates the server from the tool, so it may not stand inside the server's name
    if not _SERVER.fullmatch(server) or "__" in server:
        raise MCPError(
            f"server name {server!r}: a letter, then letters, digits and single _; "
            "load the server under another name"
        )


class MCPConnection(ABC):
    """One MCP server, however it is reached: what is asked of it is the same over either transport,
    and each transport says how a message goes out and how its answer comes back."""

    def __init__(self, name: str, *, timeout: float, call_timeout: float | None) -> None:
        _check_server(name)
        self.name = name
        self.timeout = timeout
        self.call_timeout = call_timeout
        self.server: dict[str, Any] = {}  # what the server said of itself when it started
        self._ids = itertools.count(1)
        self._gone: str | None = None  # why the server can no longer be spoken to

    async def __aenter__(self) -> Self:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @abstractmethod
    async def start(self) -> Self: ...

    @abstractmethod
    async def request(
        self, method: str, params: Any = None, timeout: float | None = None
    ) -> Any: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def _send(self, message: dict[str, Any]) -> None: ...

    def _without(self, text: str) -> str:
        """`text`, which holds what the server said, as an error may show it: a transport that sends
        the server a credential takes it out."""
        return text

    async def _greet(self) -> None:
        """Open the conversation: refused when the server answers in a revision this client does not
        speak."""
        hello = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "lionagi", "version": _version()},
        }
        answer = await self.request("initialize", hello, self.timeout)
        version = answer.get("protocolVersion") if isinstance(answer, dict) else None
        if not isinstance(version, str):
            raise MCPError(f"server {self.name!r} answered initialize without a protocol version")
        if version not in _SPOKEN:
            raise MCPError(
                f"server {self.name!r} answered initialize with protocol version "
                f"{self._without(version)[:64]!r}, which this client does not speak (it asked for "
                f"{PROTOCOL_VERSION})"
            )
        self.server = answer
        await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def tools(self) -> list[dict[str, Any]]:
        """Every tool the server advertises, across its pages. `timeout` bounds the listing whole,
        so a server that answers each page at once with yet another cursor is still stopped, and a
        server that advertises over `_TOOLS` tools, or whose pages and cursors hold over `_LISTED`
        bytes, is refused."""
        tools: list[dict[str, Any]] = []
        held = 0
        cursor: Any = None
        seen: set[str] = set()
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    # the page waits on the listing's deadline, and is cancelled at the server
                    # when that passes
                    answer = await self.request("tools/list", {"cursor": cursor} if cursor else {})
                    page = answer.get("tools") if isinstance(answer, dict) else None
                    if not isinstance(page, list):
                        raise MCPError(
                            f"server {self.name!r} answered tools/list without a list of tools"
                        )
                    try:
                        held += len(json.dumps(page))
                    except (TypeError, ValueError, RecursionError):
                        held = _LISTED + 1  # a page that cannot be measured is not kept
                    if held > _LISTED:
                        raise MCPError(f"server {self.name!r} listed tools over {_LISTED} bytes")
                    tools += page
                    if len(tools) > _TOOLS:
                        raise MCPError(f"server {self.name!r} advertised over {_TOOLS} tools")
                    cursor = answer.get("nextCursor")
                    if not cursor:
                        return tools
                    if not isinstance(cursor, str) or cursor in seen:
                        raise MCPError(
                            f"server {self.name!r} gave tools/list a cursor it already gave"
                        )
                    # a cursor is kept and sent back, so it counts as the pages do
                    held += len(cursor.encode("utf-8", "surrogatepass"))
                    if held > _LISTED:
                        raise MCPError(f"server {self.name!r} listed tools over {_LISTED} bytes")
                    seen.add(cursor)
        except TimeoutError:
            raise MCPError(
                f"server {self.name!r} did not list its tools within {self.timeout} s "
                f"({len(seen) + 1} pages asked for)"
            ) from None

    async def call(self, tool: str, arguments: Mapping[str, Any]) -> Any:
        """Call `tool`, by the server's own name for it. The value is the tool's structured content
        when it gives one, else its content as text; a tool that answers as failed raises
        `MCPToolError` with what it said."""
        answer = await self.request(
            "tools/call", {"name": tool, "arguments": dict(arguments)}, self.call_timeout
        )
        if not isinstance(answer, dict):
            raise MCPError(self._without(f"server {self.name!r} answered {tool!r} with no result"))
        content = _content(answer.get("content"))
        if answer.get("isError"):
            raise MCPToolError(self._without(content))
        if "structuredContent" in answer:
            return answer["structuredContent"]
        return content


class MCPClient(MCPConnection):
    """One MCP server, started as `command *args` and spoken to over its standard streams; `async
    with` starts and stops it.

    The server is started with `env` and the few variables a program needs to run (`PATH`, `HOME`,
    the locale and the like), never the rest of this process's environment, and in a session of its
    own, so a signal meant for this process does not reach it. `timeout` bounds the start and each
    listing, every page of it together; `call_timeout`, when given, each tool call. Stopping it
    closes its input, then terminates and at last kills its process group, and waits for it. When
    the server exits, stopped or of its own accord, any process it started and left in its group is
    killed."""

    def __init__(
        self,
        name: str,
        command: str,
        args: Iterable[str] = (),
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        timeout: float = 30.0,
        call_timeout: float | None = None,
    ) -> None:
        super().__init__(name, timeout=timeout, call_timeout=call_timeout)
        self.command = command
        self.args = tuple(args)
        self.env = dict(env or {})
        self.cwd = cwd
        self.proc: asyncio.subprocess.Process | None = None
        self._waiting: dict[int, asyncio.Future[Any]] = {}
        self._writing = asyncio.Lock()
        self._stderr = bytearray()
        self._tasks: tuple[asyncio.Task[Any], ...] = ()

    async def start(self) -> Self:
        env = {k: os.environ[k] for k in _PASSED if k in os.environ}
        loop = asyncio.get_running_loop()
        try:
            transport, protocol = await loop.subprocess_exec(
                lambda: _Streams(_LIMIT, loop),
                self.command,
                *self.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**env, **self.env},
                cwd=self.cwd,
                start_new_session=True,
            )
        except OSError as e:
            raise MCPError(f"server {self.name!r} could not be started: {e}") from e
        self.proc = asyncio.subprocess.Process(transport, protocol, loop)
        exited = asyncio.create_task(self.proc.wait())
        drained = asyncio.create_task(self._drain())
        self._tasks = (asyncio.create_task(self._read(exited, drained)), drained, exited)
        try:
            await self._greet()
        except BaseException:
            await self.close()
            raise
        return self

    async def request(self, method: str, params: Any = None, timeout: float | None = None) -> Any:
        """One request and its answer's result. `timeout` bounds the sending and the answer together,
        so a server that stops reading its input holds a request no longer than one that never
        answers. A request cancelled while it waits, or not answered within `timeout`, is cancelled
        at the server too; a server that will not take that cancel is stopped (see `_cancel`)."""
        if self._gone is not None:
            raise MCPError(self._gone)
        ident = next(self._ids)
        waiting = asyncio.get_running_loop().create_future()
        self._waiting[ident] = waiting
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "method": method}
        if params is not None:
            message["params"] = params
        try:
            async with asyncio.timeout(timeout):
                await self._send(message)
                return await waiting
        except TimeoutError:
            self._drop(ident, waiting)
            await self._cancel(method, ident, f"the client stopped waiting after {timeout} s")
            raise MCPError(
                f"server {self.name!r} did not answer {method} within {timeout} s"
            ) from None
        except asyncio.CancelledError:
            self._drop(ident, waiting)
            await self._cancel(method, ident, "the caller cancelled it")
            raise
        finally:
            self._drop(ident, waiting)  # the sending failed, or the answer was read

    def _drop(self, ident: int, waiting: asyncio.Future[Any]) -> None:
        """Let a request go that nothing waits for now. It leaves the requests still waiting, so a
        stop that fails them all (see `_cancel`) sets no failure on it that nothing would read; one
        already set, by a reading that ended while the request was still being sent, counts as read
        once the future is cancelled."""
        self._waiting.pop(ident, None)
        waiting.cancel()

    async def _cancel(self, method: str, ident: int, reason: str) -> None:
        """Tell the server a request is no longer waited for, so it can stop the work. A start is
        never cancelled (MCP forbids it): a server that does not answer it is stopped instead.

        The telling waits at most `_GRACE`. A server that does not take the note in that time has
        stopped reading its input, so nothing can be said to it again: it is stopped, and every
        request after this one fails at once."""
        if method == "initialize" or self._gone is not None:
            return
        note = {"requestId": ident, "reason": reason}
        try:
            async with asyncio.timeout(_GRACE):
                await self._send(
                    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": note}
                )
        except MCPError:
            pass
        except TimeoutError:
            self._gone = f"server {self.name!r} stopped reading its input, so it was stopped"
            if self.proc is not None and self.proc.returncode is None:
                _stop(self.proc, kill=False)  # it would not see its input close: no wait for that
            await self.close()

    async def close(self) -> None:
        """Stop the server and wait for it; a request still waiting fails. A second close does
        nothing."""
        if self._gone is None:
            self._gone = f"server {self.name!r} was stopped"
        proc = self.proc
        try:
            if proc is not None and proc.returncode is None:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
                for kill in (None, False, True):  # its input closed, then terminate, then kill
                    if kill is not None:
                        _stop(proc, kill=kill)
                    try:
                        await asyncio.wait_for(proc.wait(), None if kill else _GRACE)
                        break
                    except TimeoutError:
                        continue
        finally:
            if proc is not None:
                _stop(proc, kill=True)  # a wait that was cancelled leaves the server running
            for task in self._tasks:
                task.cancel()
            for task in self._tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self._fail(self._gone)

    # --- the streams ---------------------------------------------------------------------------

    async def _send(self, message: dict[str, Any]) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            raise MCPError(self._gone or f"server {self.name!r} is not running")
        data = json.dumps(message).encode() + b"\n"
        async with self._writing:  # one message at a time, whole
            try:
                proc.stdin.write(data)
                await proc.stdin.drain()
            except (ConnectionError, RuntimeError) as e:
                raise MCPError(f"server {self.name!r} stopped reading: {e}") from e

    async def _read(self, *last: asyncio.Task[Any]) -> None:
        """Read the server's messages until its output ends: an answer settles its request, a
        request of the server's is answered, a notification is let go. However the reading ends,
        every request still waiting fails, so none waits for an answer nothing will read. `last` is
        what tells why it ended: the server's exit, and the end of its standard error."""
        assert self.proc is not None and self.proc.stdout is not None
        why = "closed its output"
        try:
            try:
                why = await self._receive(self.proc.stdout)
            except Exception as e:  # a fault of this reader's own: the server is no longer heard
                why = f"could not be read: {type(e).__name__}: {e}"
            # the reading ended: wait a moment for the exit and the last of standard error, to say
            # why. A server that closed its output and runs on keeps the calls no longer than that
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait(last, timeout=_LAST)  # one not done by then runs on
            code = self.proc.returncode
            tail = self._stderr.decode(errors="replace").strip()
            self._gone = self._gone or (
                f"server {self.name!r} {why}"
                + (f" and exited with code {code}" if code is not None else "")
                + (f": {tail}" if tail else "")
            )  # fmt: skip
        finally:
            self._fail(self._gone or f"server {self.name!r} {why}")

    async def _receive(self, stream: asyncio.StreamReader) -> str:
        """Settle requests from the server's messages until its output ends; says why it ended."""
        while True:
            try:
                line = await stream.readline()
            except ValueError:  # longer than the limit: the stream is out of step, so it ends
                return f"sent a message over {_LIMIT} bytes"
            if not line:
                return "closed its output"
            # a line already buffered is read without suspending, so each line yields once: a burst
            # of lines, skipped or not, does not keep other tasks and their deadlines from running
            await asyncio.sleep(0)
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                continue  # not a message: output of the server's own that strayed onto the stream
            if not isinstance(message, dict):
                continue
            if isinstance(message.get("method"), str):
                if "id" in message:
                    await self._answer(message)
                continue
            ident = message.get("id")
            # this client's ids are ints: an answer under any other id (a list, an object, `true`,
            # `2.0`) answers nothing of this client's, whatever it compares equal to
            waiting = self._waiting.get(ident) if type(ident) is int else None
            if waiting is None or waiting.done():
                continue
            error = message.get("error")
            if error is not None:
                text = error.get("message") if isinstance(error, dict) else error
                code = error.get("code") if isinstance(error, dict) else None
                waiting.set_exception(MCPError(f"server {self.name!r}: {text} ({code})"))
            else:
                waiting.set_result(message.get("result"))

    async def _drain(self) -> None:
        """Read the server's standard error, so a full pipe never stalls it, keeping the tail."""
        assert self.proc is not None and self.proc.stderr is not None
        while chunk := await self.proc.stderr.read(4096):
            self._stderr += chunk
            del self._stderr[:-_KEPT]

    async def _answer(self, message: dict[str, Any]) -> None:
        """A request of the server's: a ping is answered, and anything else is refused, since this
        client offers the server nothing (its capabilities are empty).

        The answer waits at most `_GRACE` to be taken, since this reading waits on it. A server that
        does not take it in that time has stopped reading its input: it is stopped, its output then
        ends, and so does this reading, failing every request still waiting. A server already gone
        is not answered."""
        if self._gone is not None:
            return
        ident, method = message["id"], message["method"]
        if method == "ping":
            answer: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "result": {}}
        else:
            error = {"code": -32601, "message": f"this client offers no {method}"}
            answer = {"jsonrpc": "2.0", "id": ident, "error": error}
        try:
            async with asyncio.timeout(_GRACE):
                await self._send(answer)
        except MCPError:
            pass
        except TimeoutError:
            self._gone = f"server {self.name!r} stopped reading its input, so it was stopped"
            if self.proc is not None and self.proc.returncode is None:
                _stop(self.proc, kill=False)  # not `close`: that waits for this reading to end

    def _fail(self, why: str | None) -> None:
        for waiting in self._waiting.values():
            if not waiting.done():
                waiting.set_exception(MCPError(why or f"server {self.name!r} is gone"))


class _Streams(asyncio.subprocess.SubprocessStreamProtocol):
    """A server's streams, as `asyncio.create_subprocess_exec` makes them, that also end what the
    server left in its process group as its exit is seen.

    The group is signalled here and not later: its number is the server's only while a process is in
    it, and once the group is empty the system may give the number to another. Nor does this wait on
    `Process.wait`, which on some versions of Python returns only once the pipes have closed too,
    and a process left behind can hold them open."""

    def connection_made(self, transport: Any) -> None:
        self._group = transport.get_pid()
        super().connection_made(transport)

    def process_exited(self) -> None:
        if hasattr(os, "killpg"):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self._group, signal.SIGKILL)
        super().process_exited()


def _stop(proc: asyncio.subprocess.Process, *, kill: bool) -> None:
    """Terminate, or kill, the server's process group, which it leads, so a process it started goes
    too. Where there are no process groups (Windows) the server alone is stopped, and terminating
    it there is already killing it. A server that has exited is not signalled (see `_Streams`)."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL if kill else signal.SIGTERM)
        elif kill:
            proc.kill()
        else:
            proc.terminate()


def _content(content: Any) -> str:
    """A tool result's content as text: its text parts as they are, any other part by its kind."""
    parts = []
    for item in content if isinstance(content, list) else ():
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        resource = item["resource"] if isinstance(item.get("resource"), dict) else {}
        if kind == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
        elif kind == "resource" and isinstance(resource.get("text"), str):
            parts.append(resource["text"])
        else:
            uri = item.get("uri") or resource.get("uri")
            what = " ".join(str(v) for v in (kind, item.get("mimeType"), uri) if v)
            parts.append(f"[{what}]")
    return "\n".join(parts)


def _version() -> str:
    """The installed lionagi's version, read from its distribution: a backend imports nothing of
    lionagi beyond the runtime and the backends (ADR-0157 D1)."""
    try:
        return metadata.version("lionagi")
    except metadata.PackageNotFoundError:
        return "unknown"


# --- the tools as handlers ---------------------------------------------------------------------


class MCPTool(BaseModel):
    """The base of each MCP tool's spec. A spec checks the arguments' top level against the tool's
    schema, which is what the model is shown and what a provider's tool calling is sent; the server
    checks the rest.

    A value is read as the type its property declares, as every handler's arguments are: text that
    says a number, which is how a model's own text reaches a call, goes to the server as the number.
    One that does not say a value of that type is refused, so none is sent of a type the property
    does not take."""

    # a key the schema does not name goes to the server, which says whether it takes it
    model_config = ConfigDict(extra="allow", protected_namespaces=())
    __mcp_schema__: ClassVar[dict[str, Any]] = {"type": "object"}

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        # a copy the caller may change: the schema is JSON, as the server sent it
        return json.loads(json.dumps(cls.__mcp_schema__))


class _ClosedTool(MCPTool):
    """The base of a tool whose schema takes no key it does not name (`additionalProperties: false`)."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=())


_TYPES: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": int | float,
    "boolean": bool,
    "null": type(None),
    "object": dict[str, Any],
}


def _annotation(schema: Any) -> Any:
    """A property's type, from its schema's `enum` or `type`; whatever else it says is the server's
    to check."""
    if not isinstance(schema, Mapping):
        return Any
    values = schema.get("enum")
    if (
        isinstance(values, list)
        and values
        and all(v is None or isinstance(v, (str, int, float, bool)) for v in values)
    ):
        return Literal[tuple(values)]  # type: ignore[valid-type]
    kind = schema.get("type")
    kinds = [kind] if isinstance(kind, str) else kind
    if not isinstance(kinds, list) or not kinds or not all(isinstance(k, str) for k in kinds):
        return Any
    each = [
        list[_annotation(schema.get("items"))] if k == "array" else _TYPES.get(k, Any)
        for k in kinds
    ]
    return each[0] if len(each) == 1 else Union[tuple(each)]  # noqa: UP007


def _field_name(key: str, taken: set[str]) -> str:
    """The attribute a property is held under: its own name when Python and pydantic take it, else a
    made one, with the property's name as its alias either way."""
    name = key
    if (
        not key.isidentifier()
        or keyword.iskeyword(key)
        or key.startswith(("_", "model_"))
        or hasattr(BaseModel, key)
    ):
        name = "field"
    while name in taken:
        name += "_"
    taken.add(name)
    return name


def _spec(server: str, name: str, tool: Mapping[str, Any]) -> type[MCPTool]:
    schema = tool.get("inputSchema")
    if not isinstance(schema, Mapping) or schema.get("type") != "object":
        raise MCPError(
            f"server {server!r} tool {tool['name']!r}: its input schema is not an object"
        )
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    if not isinstance(properties, Mapping) or not isinstance(required, list):
        raise MCPError(f"server {server!r} tool {tool['name']!r}: its input schema is malformed")
    # a key the schema requires without describing it is required all the same, of any type
    named = {
        **properties,
        **{k: {} for k in required if isinstance(k, str) and k not in properties},
    }
    fields: dict[str, Any] = {}
    taken: set[str] = set()
    for key, prop in named.items():
        about = prop.get("description") if isinstance(prop, Mapping) else None
        field = Field(
            ... if key in required else None,
            alias=key,
            description=about if isinstance(about, str) else None,
        )
        fields[_field_name(key, taken)] = (_annotation(prop), field)
    base = _ClosedTool if schema.get("additionalProperties") is False else MCPTool
    description = tool.get("description")
    try:
        spec = create_model(
            name,
            __base__=base,
            __doc__=description if isinstance(description, str) else None,
            __module__=__name__,
            **fields,
        )
    except (TypeError, ValueError, ValidationError) as e:
        raise MCPError(
            f"server {server!r} tool {tool['name']!r}: its schema is not usable: {e}"
        ) from e
    spec.__spec_name__ = name  # type: ignore[attr-defined]
    spec.__mcp_schema__ = dict(schema)
    return spec


def _caller(client: MCPConnection, tool: str) -> Any:
    async def call(request: BaseModel, context: Any) -> Any:
        arguments = request.model_dump(mode="json", by_alias=True, exclude_unset=True)
        return await client.call(tool, arguments)

    return call


async def handlers(client: MCPConnection, *, requires: Iterable[str] = ()) -> list[Handler]:
    """A handler for each tool the server advertises, or `MCPError` and none (ADR-0112 D3): a tool
    whose name or schema cannot be taken, or two tools said under one name, refuse the server whole.

    Each handler requires the privileges `requires` names. Each is a write (it waits for every earlier
    command of its turn): what a server's tool does is the server's to say, and nothing it says of
    itself is taken as a promise."""
    if isinstance(requires, str):
        raise TypeError(
            f"requires={requires!r} names privileges one to an item; pass ({requires!r},) for one"
        )
    needs = frozenset(requires)  # once: an iterator would be spent on the first tool
    found: dict[str, str] = {}
    built = []
    listed = await client.tools()
    try:
        for tool in listed:
            if not isinstance(tool, Mapping) or not isinstance(tool.get("name"), str):
                raise MCPError(f"server {client.name!r} advertised a tool with no name")
            name = qualified_name(client.name, tool["name"])
            if name in found:
                raise MCPError(
                    f"server {client.name!r}: tools {found[name]!r} and {tool['name']!r} would both "
                    f"be called {name!r}"
                )
            found[name] = tool["name"]
            spec = _spec(client.name, name, tool)
            built.append(Handler(spec, _caller(client, tool["name"]), needs))
    except MCPError as e:  # it names the tool, and may quote its schema
        said = client._without(str(e))
        if said == str(e):
            raise
        raise MCPError(said) from None
    return built


async def register(
    actor: Actor, client: MCPConnection, *, requires: Iterable[str] = ()
) -> list[str]:
    """Register every tool of the server on `actor`, or none: a name `actor` already holds refuses
    the server whole. Returns the names registered, in the server's order."""
    built = await handlers(client, requires=requires)
    held = sorted(h.name for h in built if h.name in actor.operable)
    if held:
        raise MCPError(
            client._without(
                f"server {client.name!r}: {held} are already registered on {actor.name}; "
                "nothing of the server was registered"
            )
        )
    for handler in built:
        actor.register(handler)
    return [h.name for h in built]
