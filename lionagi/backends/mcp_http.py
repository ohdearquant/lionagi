"""An MCP server at an address, for a server that is already running (lionagi ADR-0157 Amendment 8).

The client speaks MCP's Streamable HTTP transport: each message is one POST, and a request's answer is
one JSON message or an event stream that ends with it. What it asks of a server, and how a server's
tools become handlers, is `mcp_client`'s. The stream a client may hold open for a server's own
messages is never opened, since this client offers a server nothing.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import string
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from typing import Any, Self

import httpx

from lionagi.backends.mcp_client import _GRACE, _LIMIT, MCPConnection, MCPError
from lionagi.backends.openrouter import _endpoint, _loopback

__all__ = ("MCPHTTPClient",)

_ERROR = 2048  # how much of a refusal's body is read to say why
_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")  # a header's name (RFC 9110)
# the headers this client writes itself, or that the connection does
_OURS = frozenset({
    "accept", "accept-encoding", "connection", "content-length", "content-type", "host",
    "mcp-protocol-version", "mcp-session-id", "transfer-encoding",
})  # fmt: skip
_DIGITS = (
    string.ascii_uppercase + string.ascii_lowercase + string.digits + "+/"
)  # base64's, in order
_CODED = string.ascii_letters + string.digits + "+/-_=%"  # what base64 or hex is written in
_MAYBE = "the call may have run, and it is not sent again"
# a failure before any of the request was sent; after any other, the server may have it
_UNSENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.LocalProtocolError,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
)


def _open(url: httpx.URL, timeout: float) -> httpx.AsyncClient:
    """What the client connects with. No redirect is followed: it would carry the headers to an address
    nobody named. Each request has a connection of its own, so none goes out on one the server is
    closing, where a call that never arrived would read as one that may have run. The environment
    names a proxy for a remote address only, never for this machine's own."""
    return httpx.AsyncClient(
        follow_redirects=False,
        limits=httpx.Limits(max_keepalive_connections=0),
        timeout=httpx.Timeout(None, connect=timeout),
        trust_env=not _loopback(url.host),
    )


class MCPHTTPClient(MCPConnection):
    """One MCP server at `url`, an https address or http to a loopback one; `async with` opens and
    ends the session with it.

    `headers` go with every request to that address, and are where a credential belongs: no error of
    this client's and no printed form of it holds a value given there, as it was sent or
    percent-encoded, escaped, in base64 or in hex. One of fewer than three characters is looked for in
    base64 or hex only where it stands alone. `timeout` bounds the start and each listing, every page
    of it together; `call_timeout`, when given, each tool call.

    A call is sent once. One whose connection fails after the server may have it fails, saying it may
    have run; the next call opens a connection of its own. A server that no longer knows the session
    fails that call and every later one."""

    def __init__(
        self,
        name: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        call_timeout: float | None = None,
    ) -> None:
        super().__init__(name, timeout=timeout, call_timeout=call_timeout)
        _endpoint(url)
        try:
            self._url = httpx.URL(url)
        except httpx.InvalidURL:
            raise ValueError(f"server {name!r}: url is not an address") from None
        _endpoint(str(self._url))  # as it will be connected to, should the two readings differ
        self._headers = dict(headers or {})
        for header, value in self._headers.items():
            if not isinstance(header, str) or not _NAME.fullmatch(header):
                raise ValueError(f"server {name!r}: a header's name is not one HTTP takes")
            if header.lower() in _OURS:
                raise ValueError(f"server {name!r}: the client writes the header {header!r} itself")
            if not (isinstance(value, str) and _sendable(value)):
                # the value is not shown: it may be a credential
                raise ValueError(
                    f"server {name!r}: the value of header {header!r} is not printable ASCII "
                    "with no space at either end"
                )
        # what no error shows, and the most characters one of them takes
        self._hidden, self._coded, self._longest = _shown(self._headers.values())
        self._http: httpx.AsyncClient | None = None
        self._session: str | None = None
        self._asks: set[asyncio.Task[Any]] = set()  # the requests waiting on the server
        self._closed = False

    async def start(self) -> Self:
        if self._http is not None or self._closed:
            raise MCPError(f"server {self.name!r}: a client starts once")
        self._http = _open(self._url, self.timeout)
        try:
            await self._greet()
        except BaseException:
            await self.close()
            raise
        return self

    async def request(self, method: str, params: Any = None, timeout: float | None = None) -> Any:
        """One request and its answer's result. A request cancelled while it waits, or not answered
        within `timeout`, is cancelled at the server too."""
        if self._gone is not None:
            raise MCPError(self._gone)
        ident = next(self._ids)
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "method": method}
        if params is not None:
            message["params"] = params
        # a task of its own, so that `close` can end it and the caller still hears why
        ask = asyncio.create_task(self._ask(message))
        self._asks.add(ask)
        ask.add_done_callback(self._asks.discard)
        try:
            async with asyncio.timeout(timeout):
                return await ask
        except TimeoutError:
            await self._cancel(method, ident, f"the client stopped waiting after {timeout} s")
            raise MCPError(
                f"server {self.name!r} did not answer {method} within {timeout} s"
            ) from None
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if self._closed and task is not None and not task.cancelling():
                raise MCPError(self._gone or f"server {self.name!r} is gone") from None
            await self._cancel(method, ident, "the caller cancelled it")
            raise

    async def close(self) -> None:
        """End the session and every request still waiting, which fails. A second close does
        nothing."""
        if self._closed:
            return
        self._closed = True
        known = self._gone is None  # a session the server forgot has no end to tell it of
        if known:
            self._gone = f"the session with server {self.name!r} was closed"
        waiting = [*self._asks]
        for ask in waiting:
            ask.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
        if self._http is None:
            return
        try:
            if known and self._session is not None:
                # a server may decline to end a session (405): there is nothing more to do then
                with contextlib.suppress(httpx.HTTPError, TimeoutError):
                    async with asyncio.timeout(_GRACE):
                        async with self._http.stream("DELETE", self._url, headers=self._with()):
                            pass
        finally:
            await self._http.aclose()

    # --- the messages --------------------------------------------------------------------------

    def _with(self) -> dict[str, str]:
        headers = {
            **self._headers,
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",  # what is read is what is counted against the limit
            "Content-Type": "application/json",
        }
        if self._session is not None:
            headers["Mcp-Session-Id"] = self._session
        if self.server:
            headers["Mcp-Protocol-Version"] = self.server["protocolVersion"]
        return headers

    async def _ask(self, message: dict[str, Any]) -> Any:
        """Send a request and read its answer's result."""
        method = message["method"]
        async with self._post(message) as response:
            if method == "initialize":
                session = response.headers.get("mcp-session-id")
                if session is not None and not (_sendable(session) and len(session) <= 4096):
                    raise MCPError(f"server {self.name!r} named a session that cannot be sent back")
                self._session = session
            kind = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if kind == "text/event-stream":
                bodies = self._events(method, response)
            elif kind == "application/json":
                bodies = self._whole(method, response)
            else:
                raise self._failed(
                    method, f"answered {method} with no message (status {response.status_code})"
                )
            async with contextlib.aclosing(bodies):
                async for body in bodies:
                    try:
                        found = json.loads(body)
                    except (ValueError, RecursionError):
                        continue
                    for each in found if isinstance(found, list) else [found]:
                        if not isinstance(each, dict):
                            continue
                        if isinstance(each.get("method"), str):
                            if "id" in each:
                                await self._answer(each)
                        elif type(each.get("id")) is int and each["id"] == message["id"]:
                            return self._result(each)
        raise self._failed(method, f"ended its answer to {method} without one")

    def _result(self, message: dict[str, Any]) -> Any:
        error = message.get("error")
        if error is None:
            return message.get("result")
        text = error.get("message") if isinstance(error, dict) else error
        code = error.get("code") if isinstance(error, dict) else None
        raise MCPError(self._without(f"server {self.name!r}: {text} ({code})"))

    @contextlib.asynccontextmanager
    async def _post(self, message: dict[str, Any]) -> AsyncIterator[httpx.Response]:
        """The response to one message, refused unless the server took it."""
        if self._http is None:
            raise MCPError(f"server {self.name!r} is not started")
        method = message.get("method", "an answer")
        data = json.dumps(message).encode()
        try:
            async with self._http.stream(
                "POST", self._url, content=data, headers=self._with()
            ) as response:
                if not response.is_success:
                    raise await self._refused(method, response)
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise self._failed(method, f"answered {method} in an encoding not asked for")
                yield response
        except _UNSENT as e:
            raise MCPError(
                self._without(f"server {self.name!r} could not be reached: {type(e).__name__}: {e}")
            ) from None
        except httpx.HTTPError as e:
            raise self._failed(
                method, f"was cut off during {method}: {type(e).__name__}: {e}"
            ) from None

    async def _refused(self, method: str, response: httpx.Response) -> MCPError:
        status = response.status_code
        if response.is_redirect:
            return MCPError(
                f"server {self.name!r} redirected {method} to another address (status {status}), "
                "which is not followed"
            )
        if status == 404 and self._session is not None:
            self._gone = (
                f"server {self.name!r} no longer knows this session (status 404), so nothing more "
                "is sent in it"
            )
            return MCPError(self._gone)
        held = bytearray()
        whole = True
        async for chunk in response.aiter_raw():
            held += chunk
            if len(held) >= _ERROR + self._longest:
                whole = False
                break
        said = self._without(held.decode(errors="replace"))
        if not whole and self._longest:
            said = said[: -self._longest]  # where the reading stopped, a value may stand in part
        said = " ".join(said.split())[:_ERROR]
        why = f"refused {method} (status {status})" + (f": {said}" if said else "")
        # a request it would not take did not run; one it failed in may have
        return (
            self._failed(method, why) if status >= 500 else MCPError(f"server {self.name!r} {why}")
        )

    def _failed(self, method: str, why: str) -> MCPError:
        why = self._without(f"server {self.name!r} {why}")
        return MCPError(f"{why}; {_MAYBE}" if method == "tools/call" else why)

    def _without(self, text: str) -> str:
        """`text` with every header value given taken out: a server or a library may repeat what it
        was sent. One found in base64 or hex goes with the whole run of characters it stands in,
        since those beside it hold its first and last bytes. Those are looked for first: a short value
        may be among the characters of its own encoding."""
        parts, at = [], 0
        while found := self._coded.search(text, at):
            parts.append(text[at : found.start()].rstrip(_CODED))
            at = found.end()
            while at < len(text) and text[at] in _CODED:
                at += 1
        parts.append(text[at:])
        return "[header]".join(self._hidden.sub("[header]", part) for part in parts)

    async def _send(self, message: dict[str, Any]) -> None:
        """Send a message that has no answer."""
        try:
            async with asyncio.timeout(self.timeout):
                async with self._post(message):
                    pass
        except TimeoutError:
            raise MCPError(
                f"server {self.name!r} did not take {message.get('method', 'an answer')} within "
                f"{self.timeout} s"
            ) from None

    async def _tell(self, message: dict[str, Any]) -> None:
        """Send a message the server may take or leave, waiting at most `_GRACE`."""
        with contextlib.suppress(MCPError, TimeoutError):
            async with asyncio.timeout(_GRACE):
                await self._send(message)

    async def _cancel(self, method: str, ident: int, reason: str) -> None:
        """Tell the server a request is no longer waited for. A start is never cancelled (MCP forbids
        it), and closing the connection does not cancel anything."""
        if method == "initialize" or self._gone is not None:
            return
        note = {"requestId": ident, "reason": reason}
        await self._tell({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": note})

    async def _answer(self, message: dict[str, Any]) -> None:
        """A request of the server's: a ping is answered, and anything else is refused."""
        answer: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        if message["method"] == "ping":
            answer["result"] = {}
        else:
            said = f"this client offers no {message['method']}"
            answer["error"] = {"code": -32601, "message": said}
        await self._tell(answer)

    # --- the bodies ----------------------------------------------------------------------------

    async def _whole(self, method: str, response: httpx.Response) -> AsyncIterator[bytes]:
        held = bytearray()
        async for chunk in response.aiter_raw():
            held += chunk
            if len(held) > _LIMIT:
                raise self._failed(method, f"sent a message over {_LIMIT} bytes")
        yield bytes(held)

    async def _events(self, method: str, response: httpx.Response) -> AsyncIterator[bytes]:
        """The data of each event of a stream. One the stream ends in the middle of is no event."""
        rest = bytearray()
        data: list[bytes] = []
        held = 0
        after_return = False
        async for chunk in response.aiter_raw():
            if after_return and chunk.startswith(b"\n"):
                chunk = chunk[1:]  # the second half of a line end the last chunk was cut in
            after_return = chunk.endswith(b"\r")
            chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            rest += chunk
            if b"\n" in chunk:
                *lines, last = bytes(rest).split(b"\n")
                rest = bytearray(last)
                for line in lines:
                    if not line:
                        if data:
                            yield b"\n".join(data)
                            # a burst already read does not keep other tasks from running
                            await asyncio.sleep(0)
                        data, held = [], 0
                        continue
                    field, _, value = line.partition(b":")
                    if field == b"data":
                        data.append(value.removeprefix(b" "))
                        held += len(value) + 1
                        if held > _LIMIT:  # before the event is given, should it end in this chunk
                            break
            if held + len(rest) > _LIMIT:
                raise self._failed(method, f"sent a message over {_LIMIT} bytes")


def _shown(values: Iterable[str]) -> tuple[re.Pattern[str], re.Pattern[str], int]:
    """What matches one of `values` as an error could show it, what matches one in base64 or hex, and
    the most characters either takes. A value is matched whole or without its scheme (the token of
    `Bearer <token>`), as it stands or quoted by Python or JSON, with any of its characters spelled as
    `_spelled` says. One encoded twice over, or split, is not recognised."""
    parts = {part for value in values for part in (value, value.rpartition(" ")[2])}
    forms = {form for part in parts for form in (part, repr(part)[1:-1], json.dumps(part)[1:-1])}
    longest = max(map(len, forms), default=0) * len(r"\u0000")
    raws = [part.encode() for part in parts]
    within = "|".join(code for raw in raws if len(raw) > 2 for code in _within(raw)) or "(?!)"
    alone = _any(code for raw in raws if len(raw) < 3 for code in _alone(raw)).pattern
    coded = re.compile(rf"{within}|(?<![A-Za-z0-9])(?:0x)?(?:{alone})(?![A-Za-z0-9])")
    return _any(forms), coded, longest


def _any(forms: Iterable[str]) -> re.Pattern[str]:
    """Matches any of `forms`, the longest first, so that one which begins with another is matched
    whole; nothing when there are none."""
    ordered = sorted(set(forms), key=len, reverse=True)
    return re.compile("|".join("".join(map(_spelled, form)) for form in ordered) or "(?!)")


def _within(raw: bytes) -> Iterator[str]:
    """Patterns of `raw` in hex, and in either alphabet of base64 wherever in a longer text it may stand.
    Each character of base64 holds six bits, so one at either end of `raw` may hold bits of a
    neighbour's too: it is matched by those that are `raw`'s."""
    yield _any((raw.hex(), raw.hex().upper())).pattern
    for before in range(3):
        after = -(before + len(raw)) % 3
        least, most = (
            base64.b64encode(other * before + raw + other * after).decode()
            for other in (b"\x00", b"\xff")
        )
        yield "".join(map(_between, least, most))


def _between(least: str, most: str) -> str:
    """A pattern of the base64 characters that agree with these two in every bit the two share; nothing
    when they share none."""
    low = _DIGITS.index(least)
    free = low ^ _DIGITS.index(most)
    if free == 63:
        return ""
    chars = [char for at, char in enumerate(_DIGITS) if at & ~free == low]
    plain = "".join(char for char in chars if char.isalnum())
    ways = [_spelled(way) for char in chars if char in "+/" for way in (char, "-_"[char == "/"])]
    if plain:
        ways.append(_spelled(plain) if len(plain) == 1 else f"[{plain}]")
    return f"(?:{'|'.join(ways)})"


def _alone(raw: bytes) -> Iterator[str]:
    """`raw` in hex, and in either alphabet of base64 with and without its padding, for one so short that
    ordinary words hold its codes: it is known only by having no letter or digit beside it."""
    yield raw.hex()
    yield raw.hex().upper()
    for code in (base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()):
        yield code
        yield code.rstrip("=")


def _spelled(char: str) -> str:
    """The ways one character may be written: percent-encoded or as a JSON escape, in either case of
    hex; a space as a form writes it; a slash as JSON may; a hyphen as a tool's registered name has it;
    or as it is."""
    code = f"(?i:{ord(char):02x})"
    other = {" ": r"|\+", "/": r"|\\/", "-": "|_"}.get(char, "")
    return rf"(?:%{code}|\\u00{code}{other}|{re.escape(char)})"


def _sendable(value: str) -> bool:
    """Whether a header may hold `value`: printable ASCII, with no space at either end."""
    return bool(value) and value.isascii() and value.isprintable() and value == value.strip()
