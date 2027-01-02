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


class StandIn:
    """`async with` opens it at `url`, a port only this machine reaches, and closes it. `requests` are the
    bodies posted to a path that ends in `/responses`, and `unread` counts those that could not be read. Any
    program on this machine can post one: whose it is, the reader tells by what it holds."""

    def __init__(self) -> None:
        self.url = ""
        self.requests: list[dict] = []
        self.unread = 0

    async def __aenter__(self) -> StandIn:
        self._server = await asyncio.start_server(self._connected, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()

    async def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError, ValueError):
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
                with contextlib.suppress(ValueError):
                    size = int(headers.get("content-length", "-1"))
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
        writer.close()
