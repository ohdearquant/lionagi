# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0027. Exercise real endpoint dispatch against an in-memory HTTP transport."""

import asyncio
import gc
import json
import time
from contextlib import aclosing
from types import CodeType, FrameType, FunctionType, MethodType, ModuleType

import httpx
import pytest

from lionagi.ln.concurrency import patterns
from lionagi.protocols.generic.event import EventStatus
from lionagi.service.connections.api_calling import APICalling
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.connections.endpoint_config import EndpointConfig
from lionagi.service.resilience import APIClientError, RetryConfig


def _endpoint(provider="openai", path="chat/completions", *, attempts=1, explicit=False):
    config = EndpointConfig(
        name="test",
        provider=provider,
        endpoint=path,
        base_url="https://wire.invalid/v1",
        api_key="synthetic-key",
        max_retries=attempts,
    )
    endpoint = Endpoint(config=config)
    if explicit:
        endpoint.retry_config = RetryConfig(max_retries=attempts - 1, base_delay=2, jitter=False)
    return endpoint


def _call(endpoint, model="test", **options):
    return APICalling(
        endpoint=endpoint,
        payload={"model": model, "messages": [{"role": "user", "content": "one"}]},
        **options,
    )


def _transport(monkeypatch, handler):
    def client(self, *args, **kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)

    monkeypatch.setattr(Endpoint, "_create_http_session", client)
    monkeypatch.setattr(Endpoint, "_assert_ssrf_safe_url", lambda self: None)


def _rows(call, dropped=0):
    rows = call.metadata["http_attempts"]
    assert call.metadata["http_attempts_dropped"] == dropped
    assert 0 < len(rows) <= 32 and rows[-1]["delay_ms"] is None
    assert all(set(row) == {"status", "exception", "response_headers", "delay_ms"} for row in rows)
    return rows


def _absent(call):
    assert {"http_attempts", "http_attempts_dropped"}.isdisjoint(call.metadata)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True], ids=["native", "configured"])
@pytest.mark.parametrize("fail", [429, "transport"])
async def test_only_the_elapsed_retry_sleep_is_charged_to_the_preceding_send(
    monkeypatch, explicit, fail
):
    ticks = 1_000_000_000
    waits = []
    sent = []

    async def sleep(delay):
        nonlocal ticks
        waits.append(delay)
        ticks += 17_999_999

    def handler(request):
        nonlocal ticks
        sent.append(ticks)
        ticks += 810_000_000  # Response time and error handling are outside the sleep.
        if len(sent) == 1:
            if fail == "transport":
                raise httpx.ReadTimeout("private-detail", request=request)
            return httpx.Response(429, headers={"Retry-After": "9"}, json={})
        return httpx.Response(200, headers={"X-Request-ID": "req2"}, json={"answer": 4})

    monkeypatch.setattr(time, "monotonic_ns", lambda: ticks)
    monkeypatch.setattr(patterns.anyio, "sleep", sleep)
    _transport(monkeypatch, handler)
    call = _call(_endpoint(attempts=2, explicit=explicit))
    await call.invoke()
    assert call.status == EventStatus.COMPLETED and call.response == {"answer": 4}
    assert sent == [1_000_000_000, 1_827_999_999]
    assert len(waits) == 1 and waits[0] >= 1
    assert _rows(call) == [
        {
            "status": None if fail == "transport" else 429,
            "exception": "ReadTimeout" if fail == "transport" else None,
            "response_headers": {} if fail == "transport" else {"retry-after": "9"},
            "delay_ms": 17,
        },
        {
            "status": 200,
            "exception": None,
            "response_headers": {"x-request-id": "req2"},
            "delay_ms": None,
        },
    ]
    assert "private-detail" not in json.dumps(call.metadata)


@pytest.mark.asyncio
async def test_an_unobserved_retry_still_uses_the_default_sleep(monkeypatch):
    calls = []
    sleeps = []

    async def operation():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("temporary")
        return 42

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(patterns.anyio, "sleep", sleep)
    assert await patterns.retry(operation, attempts=2, base_delay=0.125, jitter=0) == 42
    assert calls == [1, 1] and sleeps == [0.125]


def _assert_forgotten(root, marker):
    # Walk retained instance data, including private fields. A truncated public
    # list is insufficient if a second history still holds the first response.
    seen = set()
    pending = [root]
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, str):
            assert marker not in item
        elif isinstance(item, bytes):
            assert marker.encode() not in item
        elif not isinstance(
            item, (type, ModuleType, FunctionType, MethodType, CodeType, FrameType)
        ):
            pending.extend(gc.get_referents(item))


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [32, 33, 65])
async def test_oldest_send_is_discarded_with_its_headers(monkeypatch, count):
    sent = 0
    waits = []
    marker = "first-response-only"

    def request_id(index):
        # Decimal suffixes can match Content-Length and be omitted.
        return marker if index == 1 else f"RID-{chr(65 + index // 26)}{chr(65 + index % 26)}"

    def handler(request):
        nonlocal sent
        sent += 1
        value = request_id(sent)
        return httpx.Response(
            503 if sent < count else 200, headers={"X-Request-ID": value}, json={"answer": 1}
        )

    async def sleep(delay):
        waits.append(delay)

    monkeypatch.setattr(patterns.anyio, "sleep", sleep)
    monkeypatch.setattr(time, "monotonic_ns", lambda: 100)
    _transport(monkeypatch, handler)
    call = _call(_endpoint(attempts=count, explicit=True))
    await call.invoke()
    assert call.response == {"answer": 1} and sent == count and len(waits) == count - 1
    rows = _rows(call, count - 32)
    assert len(rows) == 32
    assert [r["response_headers"]["x-request-id"] for r in rows] == [
        request_id(i) for i in range(count - 31, count + 1)
    ]
    assert [r["status"] for r in rows] == [503] * 31 + [200]
    assert [r["delay_ms"] for r in rows] == [0] * 31 + [None]
    if count > 32:
        _assert_forgotten(call, marker)


@pytest.mark.asyncio
@pytest.mark.parametrize("status, attempts", [(400, 1), (503, 3), (200, 1)])
async def test_http_status_survives_rejection_exhaustion_and_invalid_json(
    monkeypatch, status, attempts
):
    sent = []
    waits = []

    def handler(request):
        sent.append(request.method)
        return httpx.Response(status, content=b"not json", headers={"X-Request-ID": "failed"})

    async def no_wait(delay):
        waits.append(delay)

    monkeypatch.setattr(patterns.anyio, "sleep", no_wait)
    _transport(monkeypatch, handler)
    call = _call(_endpoint(attempts=3))
    with pytest.raises(json.JSONDecodeError if status == 200 else APIClientError) as error:
        await call._core_invoke()
    if status != 200:
        assert error.value.status_code == status
    assert len(sent) == attempts and len(waits) == attempts - 1
    rows = _rows(call)
    assert [r["status"] for r in rows] == [status] * attempts
    assert all(r["exception"] is None for r in rows)
    assert all(r["response_headers"] == {"x-request-id": "failed"} for r in rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before", "transport", "sleep", "next"])
async def test_cancellation_or_a_refused_retry_does_not_invent_a_send_or_delay(monkeypatch, stage):
    endpoint = _endpoint(attempts=2)
    sent = []
    stopped = asyncio.CancelledError("stop")

    def handler(request):
        sent.append(request.method)
        if stage == "transport":
            raise stopped
        return httpx.Response(429, json={})

    def refuse():
        raise stopped

    async def sleep(delay):
        if stage == "sleep":
            raise stopped
        # The request client cannot be acquired on the retry.
        monkeypatch.setattr(endpoint, "_create_http_session", refuse)

    if stage == "before":
        monkeypatch.setattr(endpoint, "_require_api_key", refuse)
    monkeypatch.setattr(patterns.anyio, "sleep", sleep)
    _transport(monkeypatch, handler)
    call = _call(endpoint)
    with pytest.raises(asyncio.CancelledError) as caught:
        await call._core_invoke()
    assert caught.value is stopped
    if stage == "before":
        assert not sent
        _absent(call)
    else:
        assert len(sent) == 1
        assert _rows(call) == [
            {
                "status": None if stage == "transport" else 429,
                "exception": None,
                "response_headers": {},
                "delay_ms": None,
            }
        ]


@pytest.mark.asyncio
async def test_open_circuit_and_old_records_have_no_http_history(monkeypatch):
    from lionagi.service.resilience import CircuitBreaker, CircuitBreakerOpenError

    endpoint = _endpoint()
    endpoint.circuit_breaker = CircuitBreaker(failure_threshold=1, recovery_time=300)
    sent = []

    def handler(request):
        sent.append(request.method)
        return httpx.Response(400, json={})

    _transport(monkeypatch, handler)
    call = _call(endpoint)

    def restore():
        # The runtime Execution is serialized for display. Supply a fresh
        # instance via its default factory and the endpoint via the constructor.
        record = json.loads(call.model_dump_json(exclude={"execution"}))
        return APICalling.model_validate({**record, "endpoint": endpoint})

    _absent(restore())
    with pytest.raises(APIClientError):
        await call._core_invoke()
    assert _rows(call)[0]["status"] == 400
    restored = restore()
    assert _rows(restored) == _rows(call)
    with pytest.raises(CircuitBreakerOpenError):
        await call._core_invoke()
    _absent(call)
    assert len(sent) == 1
    assert _rows(restored)[0]["status"] == 400


@pytest.mark.asyncio
async def test_real_cache_hit_does_not_inherit_the_miss_history(monkeypatch):
    from aiocache import SimpleMemoryCache, caches
    from aiocache.serializers import JsonSerializer

    from lionagi.config import settings

    monkeypatch.setattr(settings.aiocache_config, "alias", "default")
    cache = SimpleMemoryCache(serializer=JsonSerializer())
    monkeypatch.setattr(caches, "get", lambda alias: cache)
    sent = []

    def handler(request):
        sent.append(request.method)
        return httpx.Response(200, headers={"X-Request-ID": "miss"}, json={"answer": 42})

    _transport(monkeypatch, handler)
    endpoint = _endpoint()
    miss, hit = [_call(endpoint, cache_control=True) for _ in range(2)]
    await miss.invoke()
    await hit.invoke()
    assert miss.response == hit.response == {"answer": 42} and len(sent) == 1
    assert _rows(miss)[0]["response_headers"] == {"x-request-id": "miss"}
    _absent(hit)


@pytest.mark.asyncio
async def test_nested_and_concurrent_calls_have_independent_histories(monkeypatch):
    endpoint = _endpoint()
    outer, child, other = (_call(endpoint, name) for name in ("outer", "child", "other"))
    entered = asyncio.Event()
    resumed = asyncio.Event()

    async def handler(request):
        name = json.loads(request.content)["model"]
        if name == "outer":
            entered.set()
            await asyncio.wait_for(resumed.wait(), timeout=3)
            await child.invoke()
        elif name == "other":
            await asyncio.wait_for(entered.wait(), timeout=3)
            resumed.set()
        return httpx.Response(200, headers={"X-Request-ID": name.upper()}, json={"owner": name})

    _transport(monkeypatch, handler)
    await asyncio.gather(outer.invoke(), other.invoke())
    for call, name in ((outer, "outer"), (other, "other"), (child, "child")):
        assert call.response == {"owner": name}
        (row,) = _rows(call)
        assert row["response_headers"] == {"x-request-id": name.upper()}


@pytest.mark.asyncio
async def test_interleaved_streams_release_ownership_before_yield_and_close(monkeypatch):
    endpoint = _endpoint()
    sent = []

    def handler(request):
        name = json.loads(request.content)["model"]
        sent.append(name)
        if name == "consumer":
            return httpx.Response(200, headers={"X-Request-ID": name.upper()}, json={"answer": 9})
        return httpx.Response(
            200,
            headers={"X-Request-ID": name.upper()},
            text='data: {"type":"response.output_text.delta","delta":"hi"}\n\ndata: [DONE]\n\n',
        )

    _transport(monkeypatch, handler)
    first, second = (_call(endpoint, name, streaming=True) for name in ("a", "b"))
    async with aclosing(first.stream()) as a, aclosing(second.stream()) as b:
        assert (await anext(a)).content == "hi"
        assert (await anext(b)).content == "hi"
        # A raw endpoint call is not owned by either suspended consumer.
        assert await endpoint.call({"model": "consumer"}) == {"answer": 9}
        await a.aclose()
        assert [chunk.type async for chunk in b] == ["result"]
    assert sent == ["a", "b", "consumer"]
    for call, name in ((first, "a"), (second, "b")):
        (row,) = _rows(call)
        assert row["status"] == 200
        assert row["response_headers"] == {"x-request-id": name.upper()}


@pytest.mark.asyncio
async def test_stream_body_error_preserves_status_and_does_not_invent_a_transport_failure(
    monkeypatch,
):
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
            raise httpx.ReadError("after response")

    _transport(monkeypatch, lambda request: httpx.Response(200, stream=Broken()))
    call = _call(_endpoint(), streaming=True)
    assert [chunk.content async for chunk in call.stream()] == ["hi"]
    assert call.status == EventStatus.FAILED
    (row,) = _rows(call)
    assert row == {"status": 200, "exception": None, "response_headers": {}, "delay_ms": None}
