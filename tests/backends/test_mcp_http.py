"""An MCP server at an address (lionagi ADR-0157 D12).

Each case talks to a small HTTP server in the same process. It listens on a local socket the client's
connections are pointed at, so nothing here needs a port; the last case takes a loopback port, and is
skipped where none may be had.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import tempfile
import time
import uuid
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from lionagi.backends import mcp_http
from lionagi.backends.mcp_client import MCPError, MCPToolError, handlers, register
from lionagi.backends.mcp_http import MCPHTTPClient
from lionagi.runtime import Actor, Kind, Profile, RunRequest

TOKEN = "tok-3f9a77c1"
TOOLS = [
    {
        "name": "echo",
        "description": "Say it back.",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
    }
]


class Server:
    """Answers MCP over HTTP. A case replaces `on_call` to answer a tools/call its own way: it is
    given the message and the connection's writer, and either writes the response itself or returns
    the result to send."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, dict[str, str], Any]] = []  # verb, headers, message
        self.connections = 0
        self.session: str | None = "s-1"
        self.on_call: Any = self._echo
        self.tools: list[dict] = TOOLS
        self.first: bytes | None = None  # a whole response to give the first request

    async def _echo(self, message, writer):
        return text(message["params"]["arguments"].get("text", ""))

    def asked(self, method: str) -> list[dict]:
        return [m for _, _, m in self.seen if isinstance(m, dict) and m.get("method") == method]

    async def __call__(self, reader, writer):
        self.connections += 1
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            line, *rest = head.split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (h.partition(":") for h in rest if h)}
            body = await reader.readexactly(int(headers.get("content-length", 0)))
            message = json.loads(body) if body else None
            self.seen.append((line.split(" ")[0], headers, message))
            if self.first is not None:
                writer.write(self.first)
                return
            method = message.get("method") if message else None
            if method == "initialize":
                info = {"protocolVersion": "2025-03-26", "capabilities": {}, "serverInfo": {}}
                extra = {"Mcp-Session-Id": self.session} if self.session else {}
                writer.write(reply(message, info, **extra))
            elif method == "tools/list":
                writer.write(reply(message, {"tools": self.tools}))
            elif method == "tools/call":
                result = await self.on_call(message, writer)
                if result is not None:
                    writer.write(reply(message, result))
            else:
                writer.write(response(202))
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            with contextlib.suppress(ConnectionError):
                writer.close()


def text(value: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": value}], "isError": error}


def response(status: int, body: bytes = b"", **headers: str) -> bytes:
    lines = [f"HTTP/1.1 {status} X", f"Content-Length: {len(body)}", "Connection: close"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def reply(message: dict, result: Any, **headers: str) -> bytes:
    body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
    return response(200, body, **{"Content-Type": "application/json", **headers})


STREAM = b"HTTP/1.1 200 X\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"


def event(message: Any, end: bytes = b"\n") -> bytes:
    return b"event: message" + end + b"data: " + json.dumps(message).encode() + end + end


def answer(message: dict, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


@contextlib.asynccontextmanager
async def _listens(server: Server, start):
    """What `start` listens with, answered by `server`. Every connection is gone when this is left: one
    still open when the loop ends would be reported in whichever test runs when it is collected."""
    held: set[Any] = set()  # each connection's task
    busy: set[Any] = set()  # those the server has not finished with
    over = False

    async def accept(reader, writer):
        task = asyncio.current_task()
        held.add(task)
        if not over:
            busy.add(task)
            with contextlib.suppress(asyncio.CancelledError):
                await server(reader, writer)
            busy.discard(task)
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()

    listening = await start(accept)
    try:
        yield listening
    finally:
        over = True
        listening.close()
        for task in busy:
            task.cancel()
        await asyncio.gather(*held)
        await listening.wait_closed()


def _go(server: Server, main, monkeypatch, **kw: Any) -> Any:
    """Run `main(client)` with a client of `server`, not yet started."""

    async def whole():
        with tempfile.TemporaryDirectory(prefix="mh-") as directory:
            path = os.path.join(directory, "s")

            def connects(url, timeout):
                return httpx.AsyncClient(
                    transport=httpx.AsyncHTTPTransport(
                        uds=path, limits=httpx.Limits(max_keepalive_connections=0)
                    ),
                    timeout=httpx.Timeout(None, connect=timeout),
                )

            monkeypatch.setattr(mcp_http, "_open", connects)
            kw.setdefault("headers", {"Authorization": f"Bearer {TOKEN}"})
            client = MCPHTTPClient("far", "http://127.0.0.1:1/mcp", **kw)
            async with _listens(server, lambda accept: asyncio.start_unix_server(accept, path)):
                try:
                    return await main(client)
                finally:
                    await client.close()

    return asyncio.run(asyncio.wait_for(whole(), 30))


def test_a_servers_tools_run_as_handlers_and_every_request_carries_the_headers_and_session(
    monkeypatch,
):
    server = Server()
    actor = Actor(f"http-{uuid.uuid4().hex[:8]}")

    async def main(client):
        async with client:
            names = await register(actor, client)

            async def backend(messages):
                return '<lact r>mcp__far__echo(text="hi")</lact>'

            run = await actor.run(Profile("p"), RunRequest(inputs=("go",), max_turns=1), backend)
        return names, run

    names, run = _go(server, main, monkeypatch)
    assert names == ["mcp__far__echo"]
    (row,) = [e.content for e in run.record.entries if e.kind is Kind.RESULT]
    assert (row.spec, row.ok, row.value) == ("mcp__far__echo", True, "hi")
    assert [(verb, m and m["method"]) for verb, _, m in server.seen] == [
        ("POST", "initialize"),
        ("POST", "notifications/initialized"),
        ("POST", "tools/list"),
        ("POST", "tools/call"),
        ("DELETE", None),  # the session is ended with the client
    ]
    assert all(h["authorization"] == f"Bearer {TOKEN}" for _, h, _ in server.seen)
    first, *later = [h for _, h, _ in server.seen]
    assert "mcp-session-id" not in first and "mcp-protocol-version" not in first
    # the session and the revision the server named, from then on
    assert {h["mcp-session-id"] for h in later} == {"s-1"}
    assert {h["mcp-protocol-version"] for h in later} == {"2025-03-26"}
    assert server.connections == len(server.seen)  # each request on a connection of its own


def test_a_server_that_names_no_session_is_sent_none_and_has_none_to_end(monkeypatch):
    server = Server()
    server.session = None

    async def main(client):
        async with client:
            return await client.call("echo", {"text": "x"})

    assert _go(server, main, monkeypatch) == "x"
    assert not any("mcp-session-id" in h for _, h, _ in server.seen)
    assert [verb for verb, _, _ in server.seen] == ["POST"] * 3


@pytest.mark.parametrize("end", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize("size", [1, 7, 10_000])
def test_an_answer_on_a_stream_is_read_however_it_is_cut(monkeypatch, end, size):
    """Comments, notifications and answers to other requests before it are let go."""
    server = Server()

    async def on_call(message, writer):
        other = {"jsonrpc": "2.0", "id": 999, "result": text("not yours")}
        note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
        split = json.dumps(answer(message, text("é done")), ensure_ascii=False).encode()
        cut = split.index(b" ") + 1  # one message over two data lines, which a newline joins
        body = b": hello" + end + end + event(note, end) + b"data: stray" + end + end
        body += event(other, end)
        body += b"data: " + split[:cut] + end + b"data:" + split[cut:] + end + end
        writer.write(STREAM)
        for i in range(0, len(body), size):
            writer.write(body[i : i + size])
            await writer.drain()
            if size > 1:
                await asyncio.sleep(0)

    server.on_call = on_call

    async def main(client):
        async with client:
            return await client.call("echo", {})

    assert _go(server, main, monkeypatch) == "é done"


def test_the_servers_own_requests_on_a_stream_are_answered(monkeypatch):
    server = Server()

    async def on_call(message, writer):
        writer.write(STREAM + event({"jsonrpc": "2.0", "id": "p", "method": "ping"}))
        writer.write(event({"jsonrpc": "2.0", "id": "r", "method": "roots/list"}))
        writer.write(event(answer(message, text("after"))))

    server.on_call = on_call

    async def main(client):
        async with client:
            return await client.call("echo", {})

    assert _go(server, main, monkeypatch) == "after"
    answers = {m["id"]: m for _, _, m in server.seen if m and "method" not in m}
    assert answers["p"]["result"] == {} and answers["r"]["error"]["code"] == -32601


@pytest.mark.parametrize("how", ["no response", "half a stream", "half a message", "500"])
def test_a_call_cut_off_after_it_may_have_arrived_says_so_and_is_not_sent_again(monkeypatch, how):
    server = Server()

    async def on_call(message, writer):
        if message["params"]["arguments"].get("text") == "again":
            return text("on")
        if how == "half a stream":
            whole = event(answer(message, text("lost")))
            writer.write(STREAM + whole[:-1])  # the blank line that ends the event never comes
        elif how == "half a message":
            writer.write(reply(message, text("lost"))[:-5])
        elif how == "500":
            writer.write(response(500, b"broke"))

    server.on_call = on_call

    async def main(client):
        async with client:
            with pytest.raises(MCPError, match="the call may have run, and it is not sent again"):
                await client.call("echo", {"text": "x"})
            sent = len(server.asked("tools/call"))
            return sent, await client.call("echo", {"text": "again"})

    # sent once, and the call after it goes out as any does
    assert _go(server, main, monkeypatch) == (1, "on")


def test_a_call_that_never_left_or_was_refused_does_not_say_it_may_have_run(monkeypatch):
    server = Server()

    async def on_call(message, writer):
        writer.write(response(400, b"bad arguments"))

    server.on_call = on_call

    async def main(client):
        async with client:
            with pytest.raises(MCPError) as refused:
                await client.call("echo", {})
            client._http._transport = httpx.AsyncHTTPTransport(uds="/nonexistent/socket")
            with pytest.raises(MCPError) as unsent:
                await client.call("echo", {})
        return str(refused.value), str(unsent.value)

    refused, unsent = _go(server, main, monkeypatch)
    assert "refused tools/call (status 400): bad arguments" in refused
    assert "could not be reached" in unsent
    assert "may have run" not in refused + unsent


def test_a_redirect_is_refused_and_the_credential_goes_nowhere_else(monkeypatch):
    server = Server()
    server.first = response(307, Location="http://127.0.0.1:2/elsewhere")

    async def main(client):
        with pytest.raises(MCPError, match=r"redirected initialize .*status 307.*not followed"):
            await client.start()

    _go(server, main, monkeypatch)
    assert len(server.seen) == 1


def test_a_forgotten_session_fails_the_call_and_every_later_one_and_opens_no_other(monkeypatch):
    server = Server()

    async def on_call(message, writer):
        writer.write(response(404))

    server.on_call = on_call

    async def main(client):
        async with client:
            for _ in range(2):
                with pytest.raises(MCPError, match="no longer knows this session"):
                    await client.call("echo", {})

    _go(server, main, monkeypatch)
    # one call reached it; no second start, and no end of a session it does not know
    assert len(server.asked("tools/call")) == len(server.asked("initialize")) == 1
    assert "DELETE" not in [verb for verb, _, _ in server.seen]


@pytest.mark.parametrize("pad", [0, 2040, 2050])
def test_no_error_repeats_a_header_the_server_sent_back(monkeypatch, pad):
    """Whole, without its scheme, or in part where what is read of the body ends."""
    server = Server()
    said = b"x" * pad + f" Bearer {TOKEN} and {TOKEN} ".encode() + b"y" * 5000
    server.first = response(401, said)

    async def main(client):
        with pytest.raises(MCPError) as refused:
            await client.start()
        return str(refused.value), repr(client)

    error, printed = _go(server, main, monkeypatch)
    assert "status 401" in error and len(error) < 2300
    assert "tok-" not in error and TOKEN not in printed
    if not pad:
        assert "[header] and [header]" in error


@pytest.mark.parametrize("pad", [0, 55])
def test_a_refused_revision_is_named_without_the_header_it_repeats(monkeypatch, pad):
    """Also where the header would stand across the end of what is shown."""
    server = Server()
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "v" * pad + TOKEN}}
    ).encode()
    server.first = response(200, body, **{"Content-Type": "application/json"})

    async def main(client):
        with pytest.raises(MCPError, match="does not speak") as refused:
            await client.start()
        return str(refused.value)

    assert "tok-" not in _go(server, main, monkeypatch)


OBJECT = {"type": "object"}


@pytest.mark.parametrize(
    ("token", "tools", "why"),
    [
        (TOKEN, [{"name": f"{TOKEN}!", "inputSchema": OBJECT}], "letters, digits"),
        (TOKEN, [{"name": TOKEN + "x" * 60, "inputSchema": OBJECT}], "characters, over"),
        (TOKEN, [{"name": TOKEN, "inputSchema": {}}], "not an object"),
        (TOKEN, [{"name": TOKEN, "inputSchema": {**OBJECT, "required": 1}}], "malformed"),
        (TOKEN, [{"name": TOKEN, "inputSchema": OBJECT}] * 2, "would both"),
        ("a\\b'c\"d", [{"name": "a\\b'c\"d", "inputSchema": OBJECT}], "letters, digits"),
    ],
)
def test_a_refused_tool_is_named_without_the_header_it_repeats(monkeypatch, token, tools, why):
    server = Server()
    server.tools = tools

    async def main(client):
        async with client:
            with pytest.raises(MCPError, match=why) as refused:
                await handlers(client)
        return str(refused.value)

    error = _go(server, main, monkeypatch, headers={"Authorization": f"Bearer {token}"})
    assert "[header]" in error
    for shown in (token, token.replace("-", "_"), repr(token)[1:-1]):
        assert shown not in error


def test_a_name_already_held_is_named_without_the_header_it_repeats(monkeypatch):
    server = Server()
    server.tools = [{"name": TOKEN, "inputSchema": OBJECT}]
    actor = Actor(Profile("a", frozenset()))

    async def main(client):
        async with client:
            await register(actor, client)
            with pytest.raises(MCPError, match="already registered") as refused:
                await register(actor, client)
        return str(refused.value)

    error = _go(server, main, monkeypatch)
    assert "mcp__far__[header]" in error and "3f9a77c1" not in error


def test_a_header_that_begins_with_another_is_taken_out_whole():
    client = MCPHTTPClient(
        "far", "https://example.com/mcp", headers={"X-Team": "blue", "X-Key": "blue-3f9a77c1"}
    )
    assert client._without("sent blue-3f9a77c1 by blue") == "sent [header] by [header]"


@pytest.mark.parametrize(
    "value",
    [
        "token=blue-3f9a77c1; scope=read",
        'Digest username="me", response="blue-3f9a77c1", nc=1',
        "session=blue-3f9a77c1",
    ],
)
def test_a_value_that_a_header_names_is_taken_out_and_a_short_word_is_left(value):
    client = MCPHTTPClient("far", "https://example.com/mcp", headers={"X-Key": value})
    held = "blue-3f9a77c1"
    for shown in (held, held.upper(), quote(held).replace("-", "%2d"), held.encode().hex()):
        assert client._without(f"read by me: {shown}!") == "read by me: [header]!"


def test_a_header_is_taken_out_in_any_case_and_a_short_one_as_it_was_given():
    given = {"X-Team": "blue", "Authorization": "Bearer Made.Up.3f9a77c1"}
    client = MCPHTTPClient("far", "https://example.com/mcp", headers=given)
    text = "BLUE and blue: made.up.3f9a77c1 MADE.UP.3F9A77C1"
    assert client._without(text) == "BLUE and [header]: [header] [header]"


ODD = "q7+Zk/9d-T%x=="  # a token with characters an encoder changes


@pytest.mark.parametrize(
    "shown",
    [
        quote(ODD, safe=""),
        "q7%2bZk%2f9d-T%25x%3d%3d",
        quote(ODD, safe="/"),
        "".join(f"%{ord(c):02X}" for c in ODD),
        "".join(f"\\u{ord(c):04x}" for c in ODD),
        ODD.replace("/", "\\/"),
        ODD.replace("-", "_"),
    ],
    ids=["percent", "lower", "partly", "every", "json", "slash", "name"],
)
def test_an_encoded_header_is_taken_out_of_a_refusal_and_of_a_tools_error(shown):
    client = MCPHTTPClient(
        "far", "https://example.com/mcp", headers={"Authorization": f"Bearer {ODD}"}
    )
    for text in (shown, f"Bearer {shown}", f"Bearer%20{shown}", f"Bearer+{shown}"):
        refused = asyncio.run(
            client._refused("tools/list", Body(f"no: {text} is old".encode(), status=401))
        )
        assert str(refused).endswith(": no: [header] is old")
        with pytest.raises(MCPError, match=r": no: \[header\] \(1\)$"):
            client._result({"error": {"code": 1, "message": f"no: {text}"}})


@pytest.mark.parametrize("lead", ["", "a", "ab"])
@pytest.mark.parametrize("value", ["Bearer secret", f"Bearer {ODD}", "Bearer ~~~???>>>~~~"])
def test_a_header_in_base64_or_hex_is_taken_out_with_what_it_stands_in(value, lead):
    """Alone, or behind other text, which moves where its base64 begins."""
    client = MCPHTTPClient("far", "https://example.com/mcp", headers={"Authorization": value})
    raw = f"{lead}{value};".encode()
    standard = base64.b64encode(raw).decode()
    for shown in (
        standard,
        base64.urlsafe_b64encode(raw).decode(),
        quote(standard, safe=""),
        raw.hex(),
        raw.hex().upper(),
    ):
        assert client._without(f"no: {shown} is old, {shown}") == "no: [header] is old, [header]"


@pytest.mark.parametrize("value", ["Q", "jz", "abc", "~?~?", "Bearer s3"])
def test_a_short_header_standing_alone_in_base64_or_hex_is_taken_out(value):
    client = MCPHTTPClient("far", "https://example.com/mcp", headers={"X-Key": value})
    for raw in (value.encode(), value.rpartition(" ")[2].encode()):
        standard = base64.b64encode(raw).decode()
        for shown in (
            standard,
            standard.rstrip("="),
            base64.urlsafe_b64encode(raw).decode(),
            quote(standard, safe=""),
            raw.hex(),
            raw.hex().upper(),
            f"0x{raw.hex()}",
        ):
            assert client._without(f"no: {shown}, '{shown}'") == "no: [header], '[header]'"


@pytest.mark.parametrize("lead", ["", "x", "xy"])
@pytest.mark.parametrize("value", ["7", "ab", "abc", "~?~", "s3cr", "Q7+/z", "Bearer s3"])
def test_a_short_header_in_base64_or_hex_is_taken_out_wherever_it_stands(value, lead):
    """In the code of a longer text, and with letters right beside the code."""
    client = MCPHTTPClient("far", "https://example.com/mcp", headers={"X-Key": value})
    for tail in ("", "x", "xy"):
        raw = f"{lead}{value.rpartition(' ')[2]}{tail}".encode()
        standard = base64.b64encode(raw).decode()
        for code in (
            standard,
            base64.urlsafe_b64encode(raw).decode(),
            quote(standard, safe=""),
            raw.hex(),
            raw.hex().upper(),
        ):
            for shown in (code, f"x{code}", f"{code.rstrip('=')}x"):
                assert client._without(f"no: {shown}, '{shown}'") == "no: [header], '[header]'"


@pytest.mark.parametrize("lead", ["", "x", "xy"])
@pytest.mark.parametrize("other", ["abb", "cbc", "aBc"])
def test_the_base64_and_hex_of_another_value_are_left(other, lead):
    client = MCPHTTPClient("far", "https://example.com/mcp", headers={"X-Key": "abc"})
    raw = f"{lead}{other}".encode()
    text = f"no: {base64.b64encode(raw).decode()} {raw.hex()}"
    assert client._without(text) == text


@pytest.mark.parametrize("value", ["7", "ab", "v2", "blue"])
def test_a_short_header_leaves_the_words_of_an_error_that_do_not_hold_it(value):
    client = MCPHTTPClient("far", "https://example.com/mcp", headers={"X-Key": value})
    text = "the argument 'path' must name a file in the workspace, and MyConfig.json (line 1350) is not"
    assert client._without(text) == text


def test_a_long_message_is_cleaned_in_little_time():
    client = MCPHTTPClient(
        "far", "https://example.com/mcp", headers={"Authorization": f"Bearer {ODD}", "X-Key": TOKEN}
    )
    coded = base64.b64encode(TOKEN.encode()).decode()
    begun = time.process_time()
    for text in ("a" * 500_000, "%" * 500_000, f"{coded} " * 10_000, coded * 10_000):
        assert TOKEN not in client._without(text) and coded not in client._without(text)
    assert time.process_time() - begun < 30


@pytest.mark.parametrize("char", ["%", "\\", "%25", "\\u005c", "/", "a"])
def test_a_header_of_one_repeated_piece_is_looked_for_in_little_time(char):
    client = MCPHTTPClient("far", "https://example.com/mcp", headers={"X-Key": char * 200 + "!"})
    begun = time.process_time()
    for piece in (char, quote(char, safe=""), json.dumps(char)[1:-1]):
        text = piece * 199 + "?"
        assert client._without(text) == text
    assert time.process_time() - begun < 5


class Body:
    """A response whose body arrives in exactly these pieces."""

    def __init__(self, *pieces: bytes, status: int = 200) -> None:
        self.pieces, self.status_code, self.is_redirect = pieces, status, False

    async def aiter_raw(self):
        for piece in self.pieces:
            yield piece


def test_a_line_end_cut_in_two_ends_one_line():
    client = MCPHTTPClient("far", "https://example.com/mcp")
    body = Body(b'data: {"a":\r', b"\ndata: 1}\r", b"\n\r", b"\n")

    async def main():
        return [each async for each in client._events("tools/call", body)]

    assert asyncio.run(main()) == [b'{"a":\n1}']


def test_a_header_cut_where_the_reading_of_a_refusal_stops_is_not_shown_in_part():
    """What was taken out before it leaves room for it within the length an error shows."""
    value = f"Bearer {TOKEN}"
    client = MCPHTTPClient("far", "https://example.com/mcp", headers={"Authorization": value})
    sent = f"{value} ".encode() * 200
    stop = next(n for n in range(2048 + 6 * len(value), len(sent)) if sent[:n].endswith(b"tok-3f"))
    refused = asyncio.run(client._refused("tools/list", Body(sent[:stop], sent[stop:], status=401)))
    assert "[header]" in str(refused) and "tok-" not in str(refused)


def test_a_tools_failure_and_a_servers_error_are_told_apart(monkeypatch):
    server = Server()

    async def on_call(message, writer):
        if message["params"]["name"] == "echo":
            return text(f"nope, {TOKEN}", error=True)
        error = {"code": -32602, "message": f"no tool for {TOKEN}"}
        body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "error": error}).encode()
        writer.write(response(200, body, **{"Content-Type": "application/json"}))

    server.on_call = on_call

    async def main(client):
        async with client:
            with pytest.raises(MCPToolError, match=r"^nope, \[header\]$"):
                await client.call("echo", {})
            with pytest.raises(MCPError, match=r"no tool for \[header\] \(-32602\)"):
                await client.call("other", {})

    _go(server, main, monkeypatch)


@pytest.mark.parametrize("end", ["timed out", "cancelled"])
def test_a_call_given_up_on_is_cancelled_at_the_server(monkeypatch, end):
    server = Server()
    arrived = asyncio.Event()

    async def on_call(message, writer):
        if message["params"]["arguments"]:
            return text("on")
        writer.write(STREAM)
        arrived.set()
        await asyncio.sleep(20)

    server.on_call = on_call

    async def main(client):
        async with client:
            call = asyncio.create_task(client.call("echo", {}))
            await arrived.wait()
            if end == "cancelled":
                call.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await call
            else:
                with pytest.raises(MCPError, match="did not answer tools/call within 0.5 s"):
                    await call
            return await client.call("echo", {"text": "x"})

    timeout = 0.5 if end == "timed out" else None
    assert _go(server, main, monkeypatch, call_timeout=timeout) == "on"
    (note,) = server.asked("notifications/cancelled")
    assert note["params"]["requestId"] == server.asked("tools/call")[0]["id"]


def test_a_server_that_does_not_take_the_cancel_holds_the_caller_no_longer_than_the_grace(
    monkeypatch,
):
    monkeypatch.setattr(mcp_http, "_GRACE", 0.3)
    server = Server()
    held = server.__call__

    async def on_call(message, writer):
        await asyncio.sleep(20)

    async def deaf(reader, writer):
        if server.asked("tools/call"):
            await asyncio.sleep(20)  # reads nothing more
        await held(reader, writer)

    server.on_call = on_call

    async def main(client):
        async with client:
            started = time.monotonic()
            with pytest.raises(MCPError, match="did not answer"):
                await client.call("echo", {})
            took = time.monotonic() - started
        return took, time.monotonic() - started

    class Deaf(Server):
        async def __call__(self, reader, writer):
            await deaf(reader, writer)

    took, closed = _go(Deaf(), main, monkeypatch, call_timeout=0.3)
    assert took < 3 and closed < 5  # the end of the session waits no longer either


def test_closing_fails_a_call_that_waits(monkeypatch):
    server = Server()
    arrived = asyncio.Event()

    async def on_call(message, writer):
        arrived.set()
        await asyncio.sleep(20)

    server.on_call = on_call

    async def main(client):
        await client.start()
        call = asyncio.create_task(client.call("echo", {}))
        await arrived.wait()
        await client.close()
        await client.close()  # a second close does nothing
        with pytest.raises(MCPError, match="was closed"):
            await call
        with pytest.raises(MCPError, match="was closed"):
            await client.call("echo", {})
        with pytest.raises(MCPError, match="starts once"):
            await client.start()

    _go(server, main, monkeypatch)
    assert [verb for verb, _, _ in server.seen].count("DELETE") == 1


@pytest.mark.parametrize("kind", ["json", "one line", "many lines"])
def test_a_message_past_the_limit_is_refused(monkeypatch, kind):
    monkeypatch.setattr(mcp_http, "_LIMIT", 100_000)
    server = Server()

    async def on_call(message, writer):
        if kind == "json":
            return text("x" * 200_000)
        writer.write(STREAM)
        line = b"data: " + b"x" * 1000 + (b"\n" if kind == "many lines" else b"")
        for _ in range(200):
            writer.write(line)
            await writer.drain()
        await asyncio.sleep(20)

    server.on_call = on_call

    async def main(client):
        async with client:
            with pytest.raises(MCPError, match="sent a message over 100000 bytes"):
                await client.call("echo", {})

    _go(server, main, monkeypatch)


def test_an_event_past_the_limit_is_refused_when_it_ends_in_the_chunk_that_brought_it(monkeypatch):
    monkeypatch.setattr(mcp_http, "_LIMIT", 100)
    client = MCPHTTPClient("far", "https://example.com/mcp")
    got = []

    async def main():
        async for each in client._events(
            "tools/list", Body(b"data: ok\n\ndata: " + b"x" * 200 + b"\n\n")
        ):
            got.append(each)

    with pytest.raises(MCPError, match="sent a message over 100 bytes"):
        asyncio.run(main())
    assert got == [b"ok"]


@pytest.mark.parametrize(
    ("first", "why"),
    [
        (response(202), "answered initialize with no message"),
        (response(200, b"<html>", **{"Content-Type": "text/html"}), "with no message"),
        (response(200, b"{", **{"Content-Type": "application/json"}), "without one"),
        (
            response(200, b"x", **{"Content-Type": "application/json", "Content-Encoding": "gzip"}),
            "an encoding not asked for",
        ),
    ],
)
def test_an_answer_that_is_no_message_refuses_the_start(monkeypatch, first, why):
    server = Server()
    server.first = first

    async def main(client):
        with pytest.raises(MCPError, match=why) as refused:
            await client.start()
        assert "may have run" not in str(refused.value)

    _go(server, main, monkeypatch)


@pytest.mark.parametrize(
    "url",
    [
        "https://user:tok-3f9a77c1@example.com/mcp",
        "http://user:tok-3f9a77c1@127.0.0.1/mcp",
        "ftp://127.0.0.1/mcp",
        " http://127.0.0.1/mcp",  # the two readings of an address differ on this one
        "/mcp",
        "",
        None,
    ],
)
def test_an_address_that_is_none_or_has_a_credential_in_it_is_refused(url):
    with pytest.raises(ValueError) as refused:
        MCPHTTPClient("far", url)
    assert TOKEN not in str(refused.value)


@pytest.mark.parametrize("url", ["http://10.0.0.7:8000/mcp", "http://tools:8000/mcp"])
def test_a_server_of_the_local_network_is_taken(url):
    assert str(MCPHTTPClient("near", url, headers={"X-Key": TOKEN})._url) == url


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": f"Bearer {TOKEN}\r\nX-Other: 1"},
        {"Authorization": f"Bearer {TOKEN} "},
        {"Authorization": f"Bearer {TOKEN}é"},
        {"Authorization": ""},
        {"Bad Name": TOKEN},
        {"mcp-session-id": TOKEN},
        {"Host": TOKEN},
    ],
)
def test_a_header_that_cannot_be_sent_is_refused_without_showing_its_value(headers):
    with pytest.raises(ValueError) as refused:
        MCPHTTPClient("far", "https://example.com/mcp", headers=headers)
    assert TOKEN not in str(refused.value)


def test_a_loopback_server_is_reached_past_a_proxy_the_environment_names(monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    server = Server()

    async def start(accept):
        try:
            return await asyncio.start_server(accept, "127.0.0.1", 0)
        except PermissionError:
            pytest.skip("no loopback port may be bound here")

    async def main():
        async with _listens(server, start) as listening:
            port = listening.sockets[0].getsockname()[1]
            async with MCPHTTPClient("far", f"http://127.0.0.1:{port}/mcp") as client:
                return await client.call("echo", {"text": "x"})

    assert asyncio.run(asyncio.wait_for(main(), 30)) == "x"
