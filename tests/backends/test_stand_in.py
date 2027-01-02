"""The server that stands in a program's provider's place while the program is checked (ADR-0157 D11)."""

import asyncio
import json

from lionagi.backends import _stand_in
from lionagi.backends._stand_in import StandIn


async def _posted(asked: StandIn, body: bytes, size: int | None = None) -> tuple:
    reader, writer = await asyncio.open_connection("127.0.0.1", int(asked.url.rsplit(":", 1)[1]))
    size = len(body) if size is None else size
    writer.write(f"POST /v1/responses HTTP/1.1\r\nContent-Length: {size}\r\n\r\n".encode() + body)
    await writer.drain()
    return reader, writer


async def _status(asked: StandIn, body: bytes) -> str:
    reader, writer = await _posted(asked, body)
    line = (await reader.readline()).decode()
    writer.close()
    return line.split()[1]


async def test_it_holds_no_more_than_its_limit_of_all_bodies_together(monkeypatch):
    """A body past the limit is not read, and counts as one that could not be."""
    body = json.dumps({"n": "x" * 100}).encode()
    monkeypatch.setattr(_stand_in, "_MOST", 2 * len(body))
    async with StandIn() as asked:
        for held, unread in ((1, 0), (2, 0), (2, 1)):
            assert await _status(asked, body) == "400"
            assert (len(asked.requests), asked.unread) == (held, unread)


async def test_a_body_that_cannot_be_read_is_counted_and_answered():
    async with StandIn() as asked:
        for n, body in enumerate((b"{", b"[1]", b"[" * 100_000), start=1):
            assert await _status(asked, body) == "400"
            assert (asked.requests, asked.unread) == ([], n)


async def test_a_request_still_coming_ends_with_it():
    """A program that posts a body without ending it holds nothing open once the check is over, and its
    request counts as one that could not be read."""
    before = asyncio.all_tasks()
    async with StandIn() as asked:
        reader, writer = await _posted(asked, b'{"a"', size=100)
        while not asked.unread:
            await asyncio.sleep(0)
    assert asyncio.all_tasks() == before
    assert (asked.requests, asked.unread) == ([], 1)
    assert await asyncio.wait_for(reader.read(), 10) == b""  # no answer, and the connection closed
    writer.close()
