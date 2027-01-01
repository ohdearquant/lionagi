"""What a test gives lionagi's requests in place of a network."""

import asyncio
import contextlib
import tempfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx

from lionagi.ln import _http


def answer_with(monkeypatch, answer: Callable[[httpx.Request], object]) -> None:
    """Each request a model backend sends is answered by `answer(request)`: it returns an
    `httpx.Response`, or raises what the connection would."""

    async def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(_http, "client", client)


class CutBody(httpx.AsyncByteStream):
    """A body that fails as it is read."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error or httpx.RemoteProtocolError("the peer closed the connection")

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"{"
        raise self.error


@contextlib.asynccontextmanager
async def served(monkeypatch, answer):
    """A server in this process, whatever host a request names: `answer(writer)` is awaited for each
    request. Gives the hosts connected to, one for each connection. A socket file stands in for the
    port, so nothing listens on the network."""
    connected = []

    async def serve(reader, writer):
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).lower()
                _, _, length = head.partition(b"content-length: ")
                await reader.readexactly(int(length.split(b"\r")[0] or 0))
                await answer(writer)
                await writer.drain()
        writer.close()

    with tempfile.TemporaryDirectory() as folder:
        path = str(Path(folder) / "s")

        async def connect(self, host, port, **_):
            connected.append(host)
            return await self.connect_unix_socket(path)

        monkeypatch.setattr("httpcore._backends.auto.AutoBackend.connect_tcp", connect)
        server = await asyncio.start_unix_server(serve, path)
        try:
            yield connected
        finally:
            server.close()
