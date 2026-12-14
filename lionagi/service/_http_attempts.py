# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Bounded observations at the HTTP client boundary (ADR-0027).

When response fields qualify, comparison parses the outgoing JSON body for each send.
"""

from __future__ import annotations

import json
import re
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime
from urllib.parse import unquote_to_bytes

from lionagi.ln.concurrency import sleep
from lionagi.service._admission_notice import _flow_attempt

from .resilience import _retry_with_backoff

_OAI = {
    "x-request-id": "id",
    "retry-after": "retry",
    **{
        f"x-ratelimit-{k}-{d}": "duration" if k == "reset" else "count"
        for k in ("limit", "remaining", "reset")
        for d in ("requests", "tokens", "project-tokens")
    },
}
_ANTHROPIC = {
    "request-id": "id",
    "retry-after": "retry",
    **{
        f"anthropic-ratelimit-{d}-{k}": "timestamp" if k == "reset" else "count"
        for d in ("requests", "tokens", "input-tokens", "output-tokens")
        for k in ("limit", "remaining", "reset")
    },
}
_ROUTES = {
    ("openai", "chat/completions"): _OAI,
    ("openai", "responses"): _OAI,
    ("anthropic", "messages"): _ANTHROPIC,
}


def _valid(value: bytes, kind: str) -> bool:
    if not re.fullmatch(rb"[\x20-\x7e]{1,128}", value):
        return False
    if kind == "id":
        return bool(re.fullmatch(rb"[A-Za-z0-9._-]+", value))
    if kind == "duration":
        return bool(re.fullmatch(rb"(?:\d+h)?(?:\d+m)?(?:\d+s)?(?:\d+ms)?", value))
    if kind == "count":
        return value.isdigit()
    if kind == "retry" and value.isdigit():
        return True
    try:
        if kind == "timestamp":
            if not re.fullmatch(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", value):
                return False
            datetime.fromisoformat(value.decode("ascii"))
        else:
            if not re.fullmatch(
                rb"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d\d [A-Z][a-z]{2} \d{4} \d\d:\d\d:\d\d GMT",
                value,
            ):
                return False
            from email.utils import format_datetime, parsedate_to_datetime

            date = parsedate_to_datetime(value.decode("ascii"))
            return format_datetime(date, usegmt=True).encode() == value
    except (ValueError, TypeError, OverflowError):
        return False
    return True


def _json_values(obj):
    if isinstance(obj, list):
        for item in obj:
            yield from _json_values(item)
    elif isinstance(obj, str):
        if len(obj) <= 128:
            yield obj.encode()
    else:
        yield json.dumps(obj, allow_nan=False).encode()


def _header_parts(raw: bytes):
    """Include short components of compound values, even inside simple quotes."""
    if b"\\" in raw or not re.fullmatch(rb"[\t\x20-\x7e]*", raw):
        raise ValueError
    quote = None
    for part in re.split(rb"[=,;:\s]+", raw):
        if not part:
            continue
        if quote is None and part[:1] in (b'"', b"'"):
            quote, part = part[:1], part[1:]
        if quote is not None and part.endswith(quote):
            part, quote = part[:-1], None
        if b'"' in part or b"'" in part:
            raise ValueError
        if part:
            yield part
    if quote is not None:
        raise ValueError


def _sent(request):
    """Yield values transiently, including duplicates and individual components."""
    for name, raw in request.headers.raw:
        yield raw
        yield from _header_parts(raw)
        if raw != raw.strip():
            yield raw.strip()
        name = name.lower()
        if name in (b"authorization", b"proxy-authorization"):
            scheme, *parts = raw.split(None, 1)
            if parts:
                token = parts[0].strip()
                yield token
                if b"," in token or len(token.split()) != 1:
                    raise ValueError
                if scheme.lower() == b"basic":
                    from base64 import b64decode

                    yield from b64decode(token, validate=True).split(b":", 1)
        elif name == b"cookie":
            for pair in raw.split(b";"):
                _, sep, value = pair.partition(b"=")
                if not sep:
                    raise ValueError
                value = value.strip()
                yield value
                if value.startswith(b'"'):
                    if not value.endswith(b'"') or b"\\" in value:
                        raise ValueError
                    value = value[1:-1]
                    yield value
                yield unquote_to_bytes(value)
    url = request.url
    for piece in (*url.userinfo.split(b":", 1), *url.raw_path.partition(b"?")[0].split(b"/")):
        yield piece
        yield unquote_to_bytes(piece)
    for pair in url.query.split(b"&"):
        key, sep, value = pair.partition(b"=")
        piece = value if sep else key
        yield piece
        yield unquote_to_bytes(piece.replace(b"+", b" "))
    if request.content:
        # Retain repeated names and lexical numbers. Unknown encodings fail closed.
        if request.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError
        media = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media != "application/json" and not media.endswith("+json"):
            raise ValueError
        yield from _json_values(
            json.loads(
                request.content,
                object_pairs_hook=lambda pairs: [part for pair in pairs for part in pair],
                parse_float=str,
                parse_int=str,
            )
        )


def _project(endpoint, response):
    allowed = _ROUTES.get((endpoint.config.provider, endpoint.config.endpoint))
    if not allowed:
        return {}
    chosen = {}
    seen = set()
    for raw_name, raw_value in response.headers.raw:
        if not raw_name.isascii():
            continue
        name = raw_name.lower().decode("ascii")
        if name not in allowed:
            continue
        if name in seen:
            chosen.pop(name, None)
        elif _valid(raw_value, allowed[name]):
            chosen[name] = raw_value
        seen.add(name)
    if chosen:
        for value in _sent(response.request):
            if value and len(value) <= 128:
                for name in tuple(chosen):
                    if value in chosen[name]:
                        del chosen[name]
            if not chosen:
                break
    return {k: v.decode("ascii") for k, v in chosen.items()}


_offered = ContextVar("http_offer", default=None)
_active = ContextVar("http_owner", default=None)


@contextmanager
def _bind(variable, history):
    # A copied Context can outlive this step. Invalidate its slot on exit too.
    slot = [history] if history is not None else []
    token = variable.set(slot)
    try:
        yield
    finally:
        slot.clear()
        variable.reset(token)


class _History:
    def __init__(self, event):
        self.endpoint = id(event.endpoint)
        self.rows = []
        self.dropped = 0
        self.delay = None
        self.claimed = False
        self.dirty = False
        event.metadata.pop("http_attempts", None)
        event.metadata.pop("http_attempts_dropped", None)

    @contextmanager
    def offer(self, event):
        try:
            with _bind(_offered, None if self.claimed else self):
                yield
        finally:
            # Publish before returning to the caller, even on an unwind. A
            # suspended stream can be closed before its next advance.
            if self.dirty:
                event.metadata.update(
                    http_attempts=[r.copy() for r in self.rows],
                    http_attempts_dropped=self.dropped,
                )
                self.dirty = False

    async def wait(self, seconds):
        self.delay = None
        try:
            start = time.monotonic_ns()
        except Exception:
            return await sleep(seconds)
        await sleep(seconds)
        try:
            self.delay = (time.monotonic_ns() - start) // 1_000_000
        except Exception:
            self.delay = None

    def start(self):
        if self.rows:
            self.rows[-1]["delay_ms"] = self.delay
        self.delay = None
        if len(self.rows) == 32:
            self.rows.pop(0)
            self.dropped += 1
        row = {"status": None, "exception": None, "response_headers": {}, "delay_ms": None}
        self.rows.append(row)
        self.dirty = True
        return row


def _claim(endpoint):
    offered = _offered.get()
    if offered and offered[0].endpoint == id(endpoint):
        owner = offered.pop()
        owner.claimed = True
        return owner
    return None


def _using(owner):
    return _bind(_active, owner)


def _owner(endpoint):
    slot = _active.get()
    return slot[0] if slot and slot[0].endpoint == id(endpoint) else None


async def _retry(endpoint, default, func, /, *args, **options):
    owner = _owner(endpoint)
    if owner is None:
        return await default(func, *args, **options)
    return await _retry_with_backoff(owner.wait, func, *args, **options)


@contextmanager
def _send(endpoint):
    """Surround just one client operation. The first response fixes the status."""
    owner = _owner(endpoint)
    if not owner:
        yield lambda response: None
        return
    row = owner.start()
    received = False

    def observe(response):
        nonlocal received
        received = True
        try:
            status = response.status_code
            if isinstance(status, int):
                row["status"] = int(status)
            row["response_headers"] = _project(endpoint, response)
        except Exception:
            row["response_headers"] = {}

    try:
        yield observe
    except Exception as exc:
        if not received:
            name = type.__getattribute__(type(exc), "__name__")
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name):
                row["exception"] = name
        raise


async def _request(endpoint, send, /, **kwargs):
    with _send(endpoint) as observe, _flow_attempt("http"):
        response = await send(**kwargs)
        observe(response)
        return response


@asynccontextmanager
async def _stream(endpoint, open_stream, /, **kwargs):
    with _send(endpoint) as observe, _flow_attempt("http"):
        async with open_stream(**kwargs) as response:
            observe(response)
            yield response
