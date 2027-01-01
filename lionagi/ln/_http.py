"""The HTTP client lionagi's own requests go out on: a call of a model, a web search."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx


def _connect() -> httpx.AsyncClient:
    """No redirect is followed: it would carry a key to an address nobody named. The environment names a
    proxy for a remote address only, since a key goes to this machine's own over plain http. A connection
    is kept a minute, so the next turn of a conversation opens none; the time a request may take is its
    sender's to limit. No cookie is kept: requests with different keys share the client, and one key's
    cookie would go out with another's."""
    return httpx.AsyncClient(
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
        follow_redirects=False,
        limits=httpx.Limits(max_keepalive_connections=100, keepalive_expiry=60.0),
        timeout=httpx.Timeout(None),
        mounts={f"all://{host}": None for host in ("localhost", "127.0.0.1", "[::1]")},
    )


# the client of each event loop that sends, with the generator that closes it as the loop ends
_CLIENTS: dict[
    asyncio.AbstractEventLoop, tuple[httpx.AsyncClient, AsyncGenerator[httpx.AsyncClient]]
] = {}


async def _until_the_loop_ends(client: httpx.AsyncClient) -> AsyncGenerator[httpx.AsyncClient]:
    """Yields *client* once. `asyncio.run` closes the generators its loop leaves open before it closes
    the loop, and this one closes the client's connections there."""
    try:
        yield client
    finally:
        _CLIENTS.pop(asyncio.get_running_loop(), None)
        await client.aclose()


async def client() -> httpx.AsyncClient:
    """The running loop's client: a connection belongs to the loop it was opened on. A proxy of the
    environment that cannot be used is an `httpx.ProxyError` that says so."""
    loop = asyncio.get_running_loop()
    if loop not in _CLIENTS:
        for ended in [known for known in list(_CLIENTS) if known.is_closed()]:
            _CLIENTS.pop(ended, None)  # closed without closing its generators
        try:
            made = _connect()
        except (ImportError, ValueError) as e:  # of a kind httpx cannot use as installed
            raise httpx.ProxyError(f"the environment's proxy cannot be used: {e}") from None
        except httpx.InvalidURL:  # its text can hold a part of the address, and so of a password
            raise httpx.ProxyError(
                "the environment's proxy cannot be used: its address is not a URL"
            ) from None
        holder = _until_the_loop_ends(made)
        _CLIENTS[loop] = made, holder
        await anext(holder)
    return _CLIENTS[loop][0]
