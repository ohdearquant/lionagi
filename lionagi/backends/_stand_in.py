"""A server on this machine in the place of a program's provider, which reads what the program asks its
model and answers with an error (ADR-0157 D11).

No model is asked. The program sends its login here as it would to the provider; it is read past and kept
nowhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

__all__ = ("StandIn",)

_ANSWER = json.dumps(
    {"error": {"type": "invalid_request_error", "message": "lionagi checks this program"}}
).encode()
_MOST = 16 * 1024 * 1024  # bytes of all the bodies together; one past them is not read


class StandIn:
    """`async with` opens it at `url`, a port only this machine reaches, and closes it with every
    connection still open. `requests` are the bodies posted to a path that ends in `/responses`, and `unread`
    counts those that could not be read. Any program on this machine can post one: whose it is, the reader
    tells by what it holds."""

    def __init__(self) -> None:
        self.url = ""
        self.requests: list[dict] = []
        self.unread = 0
        self._room = _MOST
        self._open: set[asyncio.Task] = set()

    async def __aenter__(self) -> StandIn:
        self._server = await asyncio.start_server(self._connected, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()
        for task in self._open:
            task.cancel()
        await asyncio.gather(*self._open, return_exceptions=True)

    def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.ensure_future(self._answer(reader, writer))
        self._open.add(task)
        task.add_done_callback(self._open.discard)
        task.add_done_callback(lambda _: writer.close())

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(
            ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError
        ):
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            line, *rest = head.split("\r\n")
            pairs = (header.partition(":") for header in rest)
            headers = {name.strip().lower(): value.strip() for name, _, value in pairs}
            status = "404 Not Found"
            if "upgrade" in headers:
                # a program that tried a web socket goes on over HTTP
                status = "426 Upgrade Required"
            elif line.startswith("POST ") and line.split()[1].endswith("/responses"):
                status = "400 Bad Request"  # not tried again
                self.unread += 1  # until it is read
                with contextlib.suppress(ValueError, RecursionError):
                    size = int(headers.get("content-length", "-1"))
                    if size > self._room:
                        raise ValueError("past what is held")
                    self._room -= max(size, 0)
                    body = json.loads(await reader.readexactly(size))
                    if isinstance(body, dict):
                        self.requests.append(body)
                        self.unread -= 1
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(_ANSWER)}\r\nConnection: close\r\n\r\n".encode()
                + _ANSWER
            )
            await writer.drain()
