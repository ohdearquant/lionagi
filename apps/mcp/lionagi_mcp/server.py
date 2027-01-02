"""A project's profiles and flows as the tools of an MCP client, over standard input and output (lionagi
ADR-0167 D4).

A run goes on in this process whether or not a request waits for it, and is cancelled when the client closes
the input. Nothing but the protocol is written to the output: what a library prints goes to standard error.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
import threading
from collections.abc import Callable, Coroutine
from typing import Any, BinaryIO

from lionagi.project import Project, ProjectError
from lionagi.runtime import StoreError
from lionagi.runtime.flow import FlowError
from lionagi.version import __version__

__all__ = ("TOOLS", "Server", "main")

# the revisions of the protocol it speaks, the newest first; a client that asks for another gets that
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_WAIT = (
    30  # the seconds a call waits for a run when it does not say: under the 60 many clients allow
)
_LINE = 64 * 1024 * 1024  # the longest message read, in bytes

_WAITS = {
    "type": "number",
    "minimum": 0,
    "description": f"seconds to wait for the end, {_WAIT} when left out. A run that takes longer goes on, "
    "and its outcome is null: ask for its result later.",
}
_ID = {"type": "string", "description": "the id of a run or a flow"}


def _tool(
    name: str, description: str, required: tuple[str, ...] = (), /, **properties: Any
) -> dict[str, Any]:
    schema = {"type": "object", "properties": properties, "required": list(required)}
    return {"name": name, "description": description, "inputSchema": schema}


TOOLS = (
    _tool("profiles", "List the profiles and the flows of this project, with what each is for."),
    _tool(
        "run",
        "Give one task to a profile, which is a model with its instructions and tools, and get its answer.",
        ("text", "profile"),
        text={"type": "string", "description": "the task, with all the profile has to know for it"},
        profile={"type": "string", "description": "a name from `profiles`"},
        wait=_WAITS,
    ),
    _tool(
        "flow",
        "Run a flow, whose steps are runs of profiles, and get its output.",
        ("name",),
        name={"type": "string", "description": "a flow from `profiles`"},
        variables={
            "type": "object",
            "additionalProperties": {"type": "string"},
            "description": "the variables its steps name",
        },
        wait=_WAITS,
    ),
    _tool(
        "result",
        "Read a run or a flow: its outcome, its output or error and, of a flow, its steps.",
        ("id",),
        id=_ID,
        wait=_WAITS | {"description": "seconds to wait for its end, none when left out"},
    ),
    _tool(
        "runs",
        "List the latest runs and flows of this project, the last first, without their output.",
        limit={"type": "integer", "minimum": 1, "description": "how many, 20 when left out"},
    ),
    _tool("cancel", "Stop a run or a flow that this server started.", ("id",), id=_ID),
)
_ARGUMENTS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
_TYPES = {"string": str, "number": (int, float), "integer": int, "object": dict}


class _ArgumentError(ValueError):
    """Arguments a tool does not take."""


class Server:
    """The tools over one project. `write` is given each message for the client."""

    def __init__(self, project: Project, write: Callable[[dict[str, Any]], None]) -> None:
        self.project = project
        self._write = write
        self._running: dict[
            str, asyncio.Task
        ] = {}  # the runs started here that have not ended, by id
        self._requests: dict[Any, asyncio.Task] = {}  # the client's requests under way, by id

    async def serve(self, reader: asyncio.StreamReader) -> None:
        """Answers the client until it closes the input, and then cancels what still runs."""
        try:
            while line := await reader.readline():
                if line.strip():
                    self.take(line)
        finally:
            tasks = [*self._requests.values(), *self._running.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def take(self, line: bytes) -> None:
        """Starts on one message. Each request has a task of its own, so that one may wait beside others."""
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return self._write(_error(None, -32700, "the message is not JSON"))
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._write(_error(None, -32600, "not a JSON-RPC 2.0 message"))
        method, ident = message.get("method"), message.get("id")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if method is None and not message.keys() & {"result", "error"}:
            ident = ident if _is_id(ident) else None
            return self._write(_error(ident, -32600, "the message names no method"))
        if "id" not in message or method is None:  # a notification, or an answer nobody waits for
            given_up = params.get("requestId")
            if method == "notifications/cancelled" and _is_id(given_up):
                if (waiting := self._requests.get(given_up)) is not None:
                    waiting.cancel()
            return None
        if not _is_id(ident) or ident in self._requests:
            return self._write(
                _error(None, -32600, "the id of a request is a text or a number of its own")
            )
        task = self._requests[ident] = asyncio.create_task(self._answer(ident, method, params))
        task.add_done_callback(lambda _: self._requests.pop(ident, None))
        return None

    async def _answer(self, ident: Any, method: str, params: dict[str, Any]) -> None:
        if method == "initialize":
            asked = params.get("protocolVersion")
            result: dict[str, Any] = {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "lionagi", "version": __version__},
                "instructions": "Runs agents of a lionagi project. `profiles` lists them.",
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": list(TOOLS)}
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str) or name not in _ARGUMENTS:
                return self._write(_error(ident, -32602, f"there is no tool {name!r}"))
            result = await self._call(name, arguments)
        else:
            return self._write(_error(ident, -32601, f"this server has no method {method!r}"))
        return self._write({"jsonrpc": "2.0", "id": ident, "result": result})

    async def _call(self, name: str, arguments: Any) -> dict[str, Any]:
        try:
            _check(name, arguments)
            said, failed = await getattr(self, f"_{name}")(**arguments), False
        except (ProjectError, FlowError, StoreError, _ArgumentError) as e:
            said, failed = str(e), True
        except Exception as e:  # a model that cannot be made or asked, before its run has a row
            said, failed = f"{type(e).__name__}: {e}", True
        text = said if isinstance(said, str) else json.dumps(said, ensure_ascii=False)
        text = text.encode(
            errors="replace"
        ).decode()  # half a character of a model's is no JSON text
        return {"content": [{"type": "text", "text": text}], "isError": failed}

    async def _profiles(self) -> dict[str, Any]:
        return {
            "profiles": {
                name: {"description": held.description, "model": held.model, "tools": held.tools}
                for name, held in self.project.profiles().items()
            },
            "flows": {
                name: {"steps": {step.name: step.say for step in flow.steps}}
                for name, flow in self.project.flows().items()
            },
        }

    async def _run(self, text: str, profile: str, wait: float = _WAIT) -> dict[str, Any]:
        return await self._started(
            lambda opened: self.project.run(text, profile, opened=opened), wait
        )

    async def _flow(
        self, name: str, variables: dict[str, str] | None = None, wait: float = _WAIT
    ) -> dict[str, Any]:
        def work(opened: Callable[[str], None]) -> Coroutine[Any, Any, Any]:
            return self.project.flow(name, variables, opened=lambda what, run_id: opened(run_id))

        return await self._started(work, wait)

    async def _started(
        self, work: Callable[[Callable[[str], None]], Coroutine[Any, Any, Any]], wait: float
    ) -> dict[str, Any]:
        """Starts `work`, which gives its id as it opens, and its result once it ended or `wait` is over."""
        opened: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        def told(run_id: str) -> None:  # of a flow, its own id comes first
            if not opened.done():
                opened.set_result(run_id)
                self._running[run_id] = task

        def ended(_: asyncio.Task) -> None:
            if opened.done() and not opened.cancelled():
                self._running.pop(opened.result(), None)
            if not task.cancelled():
                task.exception()  # it is on the row of the run

        task = asyncio.create_task(work(told))
        task.add_done_callback(ended)
        try:
            await asyncio.wait({task, opened}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            if not opened.done():
                task.cancel()  # the client gave up before there was an id to ask for
            raise
        if not opened.done():
            return await task  # refused before it had a row: raises why
        await asyncio.wait({task}, timeout=wait)
        return await self._row(opened.result())

    async def _row(self, run_id: str) -> dict[str, Any]:
        return await self.project.result(run_id)

    async def _result(self, id: str, wait: float = 0) -> dict[str, Any]:  # noqa: A002
        if wait and (task := self._running.get(id)) is not None:
            await asyncio.wait({task}, timeout=wait)
        return await self._row(id)

    async def _runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = await self.project.runs(limit)
        return [{k: v for k, v in row.items() if k != "output"} for row in rows]

    async def _cancel(self, id: str) -> dict[str, Any]:  # noqa: A002
        if (task := self._running.get(id)) is None:
            raise _ArgumentError(f"no run {id} of this server is under way")
        task.cancel()
        await asyncio.wait({task})
        return await self._row(id)


def _check(name: str, arguments: Any) -> None:
    """Refuses arguments that are not as the tool's schema has them."""
    schema = _ARGUMENTS[name]
    takes = schema["properties"]
    if not isinstance(arguments, dict):
        raise _ArgumentError(f"{name} takes its arguments as an object")
    if wrong := [k for k in arguments if k not in takes]:
        raise _ArgumentError(
            f"{name} takes {', '.join(takes) or 'no argument'}, not {', '.join(wrong)}"
        )
    if missing := [k for k in schema["required"] if k not in arguments]:
        raise _ArgumentError(f"{name} needs {', '.join(missing)}")
    for key, value in arguments.items():
        asked = takes[key]
        fits = isinstance(value, _TYPES[asked["type"]]) and not isinstance(value, bool)
        if fits and "additionalProperties" in asked:
            fits = all(isinstance(v, str) for v in value.values())
        if not fits or "minimum" in asked and not value >= asked["minimum"]:
            raise _ArgumentError(
                f"{name}: {key} is {value!r}, and it takes: {asked['description']}"
            )


def _is_id(value: Any) -> bool:
    return isinstance(value, str | int) and not isinstance(value, bool)


def _error(ident: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}


def _fed(reader: asyncio.StreamReader, source: int) -> None:
    """Hands what comes in on `source` to `reader`, from a thread: a file or a console is no pipe the loop
    can watch. It reads the number itself, since a thread inside `sys.stdin` can hang the process's end."""
    loop = asyncio.get_running_loop()

    def read() -> None:
        with contextlib.suppress(RuntimeError, OSError):  # the loop or the input is closed
            while data := os.read(source, 65536):
                loop.call_soon_threadsafe(reader.feed_data, data)
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(reader.feed_eof)

    threading.Thread(target=read, daemon=True).start()


async def _served(project: Project, output: BinaryIO) -> None:
    def write(message: dict[str, Any]) -> None:
        output.write(json.dumps(message).encode() + b"\n")
        output.flush()

    task = asyncio.current_task()
    with contextlib.suppress(NotImplementedError):  # where the loop takes no signals
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    reader = asyncio.StreamReader(limit=_LINE)
    _fed(reader, 0)
    await Server(project, write).serve(reader)


def main(argv: list[str] | None = None) -> int:
    about = "An MCP server, over standard input and output, for the agents of a lionagi project."
    top = argparse.ArgumentParser(prog="lionagi-mcp", description=about)
    top.add_argument("--version", action="version", version=f"lionagi {__version__}")
    top.add_argument(
        "-C",
        "--dir",
        default=".",
        help="the project, with its files in .lionagi; here when left out",
    )
    args = top.parse_args(argv)
    output = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)  # what is printed from here on is no message of the protocol
    try:
        with Project(args.dir) as project:
            asyncio.run(_served(project, output))
    except (KeyboardInterrupt, asyncio.CancelledError, BrokenPipeError):
        return 0
    except ProjectError as e:
        print(f"lionagi-mcp: {e}", file=sys.stderr)
        return 1
    return 0
