"""The request the HTTP backends share, on a real connection to a server in this process: which
connection it takes, how long it may last, and where it may go (lionagi ADR-0157 D5)."""

import asyncio
import contextlib
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from lionagi.backends import (
    Anthropic,
    AnthropicError,
    ChatCompletions,
    ChatCompletionsError,
    Gemini,
    OpenAIResponses,
    _transport,
)
from lionagi.runtime import Message

HERE = "http://127.0.0.1:1/v1"
KEY = "sk-made.up.transport.key.0123"
FINE = b'HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n{"ok": true}'


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    for name in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@contextlib.asynccontextmanager
async def _server(monkeypatch, answer):
    """`answer(writer)` is awaited for each request. Gives the hosts connected to, one for each
    connection. A socket file stands in for the port, so nothing listens on the network."""
    connected = []

    async def serve(reader, writer):
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).lower()
                await reader.readexactly(int(head.split(b"content-length: ")[1].split(b"\r")[0]))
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


async def _fine(writer):
    writer.write(FINE)


def _ask(url=HERE, timeout=5.0, key=KEY):
    return _transport._post(url, {"x-api-key": key}, b"{}", key, timeout, lambda body: body)


def test_calls_in_one_loop_share_a_connection_and_it_is_closed_with_the_loop(monkeypatch):
    async def go():
        async with _server(monkeypatch, _fine) as connected:
            for _ in range(3):
                assert (await _ask()).data == {"ok": True}
            assert connected == ["127.0.0.1"]
            return await _transport._client()

    first, second = asyncio.run(go()), asyncio.run(go())
    assert first is not second and first.is_closed and second.is_closed
    assert not _transport._CLIENTS


def test_a_cookie_answered_to_one_key_is_not_sent_with_another(monkeypatch):
    sent = []

    async def answer(self, request):
        sent.append((request.headers["x-api-key"], request.headers.get("cookie")))
        return httpx.Response(200, headers={"set-cookie": "sid=first; Path=/"}, json={"ok": True})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)

    async def go():
        for key in (KEY, KEY[::-1]):
            assert (await _ask("https://api.example.com/v1", key=key)).data == {"ok": True}

    asyncio.run(go())
    assert sent == [(KEY, None), (KEY[::-1], None)]


def test_a_connection_the_server_closed_is_not_used_again(monkeypatch):
    async def go():
        closed = asyncio.Event()

        async def answer(writer):
            writer.write(FINE)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            closed.set()

        async with _server(monkeypatch, answer) as connected:
            for _ in range(2):
                closed.clear()
                assert (await _ask()).data == {"ok": True}
                await closed.wait()
            assert len(connected) == 2

    asyncio.run(go())


@pytest.mark.parametrize(
    ("first", "error"),
    [
        (
            b"HTTP/1.1 200 OK\r\nX-Pad: ",
            "request failed: TimeoutError: the response did not arrive",
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 900\r\n\r\n",
            "request failed: TimeoutError: the response did not arrive",
        ),
        (
            b"HTTP/1.1 503 Unavailable\r\nContent-Length: 900\r\n\r\n",
            "HTTP 503: (the body could not be read: TimeoutError)",
        ),
    ],
    ids=["headers", "body", "refusal"],
)
def test_an_answer_sent_a_byte_at_a_time_is_cut_at_the_request_timeout(monkeypatch, first, error):
    # every read is answered in time, so only a limit on the whole request ends it
    async def drip(writer):
        writer.write(first)
        for _ in range(200):
            writer.write(b"x")
            await writer.drain()
            await asyncio.sleep(0.02)

    async def go():
        async with _server(monkeypatch, drip):
            began = time.monotonic()
            answer = await _ask(timeout=0.2)
            assert time.monotonic() - began < 1.5
            return answer

    answer = asyncio.run(go())
    assert answer.data is None and answer.error.startswith(error)


def test_a_cancelled_call_closes_its_connection(monkeypatch):
    async def go():
        asked, gone = asyncio.Event(), asyncio.Event()

        async def silent(writer):
            asked.set()
            while not writer.transport.is_closing():
                await asyncio.sleep(0.01)
                writer.write(b" ")
            gone.set()

        async with _server(monkeypatch, silent):
            call = asyncio.create_task(_ask())
            await asked.wait()
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            await asyncio.wait_for(gone.wait(), 5)

    asyncio.run(go())


def test_the_environments_proxy_takes_a_remote_address_and_never_this_machines(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")

    async def go():
        async with _server(monkeypatch, _fine) as connected:
            for host in ("127.0.0.1", "localhost", "[::1]", "api.example.com"):
                assert (await _ask(f"http://{host}/v1")).data == {"ok": True}
            return connected

    assert asyncio.run(go()) == ["127.0.0.1", "localhost", "::1", "proxy.invalid"]


@pytest.mark.parametrize(
    "proxy", ["ftp://me:hushed@proxy.invalid", "http://me:hushed/1@proxy.invalid"]
)
def test_a_proxy_that_cannot_be_used_is_named_as_the_cause(monkeypatch, proxy):
    monkeypatch.setenv("ALL_PROXY", proxy)
    error = asyncio.run(_ask()).error
    assert error.startswith("the environment's proxy cannot be used: ")
    assert "hushed" not in error


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "make",
    [
        lambda: ChatCompletions(
            model="m",
            url="https://api.example.com/v1/chat/completions",
            routing=False,
            credentials=lambda: KEY,
            retries=0,
        ),
        lambda: Anthropic(model="claude-made-up", credentials=lambda: KEY, retries=0),
        lambda: OpenAIResponses(model="m", credentials=lambda: KEY, retries=0),
        lambda: Gemini(model="m", credentials=lambda: KEY, retries=0),
    ],
    ids=["chat-completions", "messages", "responses", "gemini"],
)
def test_a_redirect_is_a_failed_attempt_and_the_key_goes_nowhere_else(monkeypatch, make, status):
    reached = []

    async def answer(self, request):
        reached.append(request.url.host)
        return httpx.Response(status, headers={"location": "https://elsewhere.example/collect"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    backend = make()
    with pytest.raises((ChatCompletionsError, AnthropicError), match=f"HTTP {status}"):
        asyncio.run(backend([Message("user", "hi")]))
    (call,) = backend.calls
    assert call["attempts"] == 1 and call["error"].startswith(f"HTTP {status}")
    assert len(reached) == 1 and reached != ["elsewhere.example"]
    assert KEY not in repr(call)
