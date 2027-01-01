"""What a test gives the model backends in place of a network."""

from collections.abc import AsyncIterator, Callable

import httpx

from lionagi.backends import _transport


def answer_with(monkeypatch, answer: Callable[[httpx.Request], object]) -> None:
    """Each request a model backend sends is answered by `answer(request)`: it returns an
    `httpx.Response`, or raises what the connection would."""

    async def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(_transport, "_client", client)


class CutBody(httpx.AsyncByteStream):
    """A body that fails as it is read."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error or httpx.RemoteProtocolError("the peer closed the connection")

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"{"
        raise self.error
