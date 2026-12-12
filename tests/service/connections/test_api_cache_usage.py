# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Response cache counts belong to the request that observed them."""

import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest

from lionagi.protocols.types import EventStatus
from lionagi.service._api_telemetry import collect_api_turn
from lionagi.service.connections.api_calling import APICalling
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.connections.endpoint_config import EndpointConfig
from lionagi.service.imodel import iModel
from lionhub.serve.cli._api_usage import APIUsageCollector
from tests.service.hooks.test_hooked_event import _fake_hook


def _endpoint(provider, path=None):
    path = path or ("messages" if provider == "anthropic" else "chat/completions")
    return Endpoint(config=EndpointConfig(name="test", endpoint=path, provider=provider))


def _collector():
    return APIUsageCollector(run_id="run", branch_id="branch")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "usage", "expected"),
    [
        (
            "openai",
            {"prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 12}},
            (0, 12),
        ),
        ("openai", {"input_tokens_details": {"cached_tokens": 9}}, (9, None)),
        ("anthropic", {"cache_read_input_tokens": 2, "cache_creation_input_tokens": 3}, (2, 3)),
        (
            "openai",
            {"prompt_tokens_details": {"cached_tokens": True, "cache_write_tokens": -1}},
            (None, None),
        ),
        (
            "anthropic",
            {"cache_read_input_tokens": "7", "cache_creation_input_tokens": 0},
            (None, 0),
        ),
        (
            "openai",
            {"prompt_tokens_details": {"cached_tokens": 1.0, "cache_write_tokens": None}},
            (None, None),
        ),
        ("openrouter", {"prompt_tokens_details": {"cached_tokens": 7}}, (7, None)),
        (
            "openrouter",
            {"prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 5}},
            (0, 5),
        ),
        ("openrouter", {"prompt_tokens_details": {}}, (None, None)),
        ("openrouter", {"input_tokens_details": {"cached_tokens": 9}}, (None, None)),
        ("other", {"cache_read_input_tokens": 1, "cache_creation_input_tokens": 2}, (None, None)),
        ("openai", {}, (None, None)),
    ],
)
async def test_successful_response_records_each_valid_count(monkeypatch, provider, usage, expected):
    path = "responses" if "input_tokens_details" in usage else None
    endpoint = _endpoint(provider, path)
    response = {"usage": usage}
    monkeypatch.setattr(endpoint, "_call", AsyncMock(return_value=response))
    collector = _collector()
    with collect_api_turn(collector, 1):
        call = APICalling(endpoint=endpoint, payload={"model": "test"})
    await call.invoke()
    assert call.status is EventStatus.COMPLETED
    assert call.response == response
    row = collector.snapshot()["requests"][0]
    assert (row["cache_read_tokens"], row["cache_write_tokens"]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["embeddings", "responses"])
async def test_other_openai_shapes_do_not_claim_chat_usage(monkeypatch, path):
    endpoint = _endpoint("openai", path)
    monkeypatch.setattr(
        endpoint,
        "_call",
        AsyncMock(return_value={"usage": {"prompt_tokens_details": {"cached_tokens": 7}}}),
    )
    collector = _collector()
    with collect_api_turn(collector, 1):
        call = APICalling(endpoint=endpoint, payload={"model": "test"})
    await call.invoke()
    row = collector.snapshot()["requests"][0]
    assert (row["cache_read_tokens"], row["cache_write_tokens"]) == (None, None)


@pytest.mark.asyncio
async def test_counts_outside_signed_64_bit_range_stay_serializable(monkeypatch, tmp_path):
    from lionhub.orchestration.runs import RunDir

    endpoint = _endpoint("openai")
    responses = iter([2**63 - 1, 2**63, 10**5000])

    async def call(*args, **kwargs):
        return {"usage": {"prompt_tokens_details": {"cached_tokens": next(responses)}}}

    monkeypatch.setattr(endpoint, "_call", call)
    collector = _collector()
    with collect_api_turn(collector, 1):
        calls = [APICalling(endpoint=endpoint, payload={"model": "test"}) for _ in range(3)]
    for call_event in calls:
        await call_event.invoke()
    manifest = {"api_usage": collector.snapshot()}
    assert [r["cache_read_tokens"] for r in manifest["api_usage"]["requests"]] == [
        2**63 - 1,
        None,
        None,
    ]
    run = RunDir(run_id="run", state_root=tmp_path / "run", artifact_root=tmp_path / "artifacts")
    run.write_manifest(manifest)
    assert run.read_manifest()["api_usage"] == manifest["api_usage"]


@pytest.mark.asyncio
async def test_post_hook_failure_and_cancel_leave_counts_unknown(monkeypatch):
    endpoint = _endpoint("openai")
    monkeypatch.setattr(
        endpoint,
        "_call",
        AsyncMock(return_value={"usage": {"prompt_tokens_details": {"cached_tokens": 5}}}),
    )
    monkeypatch.setattr("lionagi.service.hooks.hooked_event.global_hook_logger.alog", AsyncMock())
    collector = _collector()
    with collect_api_turn(collector, 1):
        failed = APICalling(endpoint=endpoint, payload={"model": "test"})
        cancelled = APICalling(endpoint=endpoint, payload={"model": "test"})
    failed._post_invoke_hook_event = _fake_hook(EventStatus.FAILED)
    cancelled._post_invoke_hook_event = _fake_hook(
        should_exit=True, exit_cause=asyncio.CancelledError()
    )
    await failed.invoke()
    with pytest.raises(asyncio.CancelledError):
        await cancelled.invoke()
    assert failed.status is EventStatus.FAILED
    assert cancelled.status is EventStatus.CANCELLED
    assert all(row["cache_read_tokens"] is None for row in collector.snapshot()["requests"])


@pytest.mark.asyncio
async def test_response_updates_its_own_frame_and_not_closed_or_unowned(monkeypatch):
    endpoint = _endpoint("openai")

    async def call(request, headers, **kwargs):
        await asyncio.sleep(0)
        return {"usage": {"prompt_tokens_details": {"cached_tokens": request["number"]}}}

    monkeypatch.setattr(endpoint, "_call", call)
    first, second, closed = _collector(), _collector(), _collector()
    with collect_api_turn(first, 1):
        a = APICalling(endpoint=endpoint, payload={"number": 1})
    with collect_api_turn(second, 2):
        b = APICalling(endpoint=endpoint, payload={"number": 2})
    with collect_api_turn(closed, 1):
        c = APICalling(endpoint=endpoint, payload={"number": 3})
    unowned = APICalling(endpoint=endpoint, payload={"number": 4})
    closed.close()
    await asyncio.gather(b.invoke(), unowned.invoke(), c.invoke(), a.invoke())
    assert first.snapshot()["requests"][0]["cache_read_tokens"] == 1
    assert second.snapshot()["requests"][0]["cache_read_tokens"] == 2
    assert closed.snapshot()["requests"][0]["cache_read_tokens"] is None


@pytest.mark.asyncio
async def test_retry_records_only_the_final_returned_response(monkeypatch):
    from lionagi.service.resilience import RetryConfig

    endpoint = _endpoint("openai")
    endpoint.retry_config = RetryConfig(
        max_retries=1, base_delay=0.001, jitter=False, retry_exceptions=(RuntimeError,)
    )
    transport = AsyncMock(
        side_effect=[
            RuntimeError("retry"),
            {"usage": {"prompt_tokens_details": {"cached_tokens": 5, "cache_write_tokens": 8}}},
        ]
    )
    monkeypatch.setattr(endpoint, "_call", transport)
    collector = _collector()
    with collect_api_turn(collector, 1):
        call = APICalling(endpoint=endpoint, payload={"model": "test"})
    await call.invoke()
    assert call.status is EventStatus.COMPLETED, call.execution.error
    assert transport.await_count == 2
    row = collector.snapshot()["requests"][0]
    assert (row["cache_read_tokens"], row["cache_write_tokens"]) == (5, 8)


@pytest.mark.asyncio
async def test_local_cache_miss_records_and_hit_stays_unknown(monkeypatch):
    from aiocache import SimpleMemoryCache, caches
    from aiocache.serializers import JsonSerializer

    from lionagi.config import settings

    monkeypatch.setattr(settings.aiocache_config, "alias", "default")
    cache = SimpleMemoryCache(serializer=JsonSerializer())
    monkeypatch.setattr(caches, "get", lambda alias: cache)
    endpoint = _endpoint("openai")
    response = {
        "usage": {
            "prompt_tokens": 12,
            "completion_tokens": 8,
            "prompt_tokens_details": {"cached_tokens": 11, "cache_write_tokens": 4},
        },
    }
    transport = AsyncMock(return_value=response)
    monkeypatch.setattr(endpoint, "_call", transport)
    collector = _collector()
    payload = {"model": str(uuid.uuid4())}
    with collect_api_turn(collector, 1):
        first = APICalling(endpoint=endpoint, payload=payload, cache_control=True)
        second = APICalling(endpoint=endpoint, payload=payload, cache_control=True)
    async with iModel(endpoint=endpoint, api_key="test-key") as model:
        await model.invoke(api_call=first)
        await model.invoke(api_call=second)
    assert first.status is second.status is EventStatus.COMPLETED
    assert second.response == response and isinstance(second.response, dict)
    assert transport.await_count == 1
    rows = collector.snapshot()["requests"]
    assert (rows[0]["cache_read_tokens"], rows[0]["cache_write_tokens"]) == (11, 4)
    assert (rows[1]["cache_read_tokens"], rows[1]["cache_write_tokens"]) == (None, None)
    assert [(row["input_tokens"], row["output_tokens"]) for row in rows] == [
        (12, 8),
        (None, None),
    ]
    assert collector.snapshot()["totals"] == {"input_tokens": 12, "output_tokens": 8}


@pytest.mark.asyncio
async def test_cache_hit_does_not_hide_a_later_miss(monkeypatch):
    from aiocache import SimpleMemoryCache, caches
    from aiocache.serializers import JsonSerializer

    from lionagi.config import settings

    monkeypatch.setattr(settings.aiocache_config, "alias", "default")
    cache = SimpleMemoryCache(serializer=JsonSerializer())
    monkeypatch.setattr(caches, "get", lambda alias: cache)
    endpoint = _endpoint("openai")
    transport = AsyncMock(
        side_effect=[
            {"usage": {"prompt_tokens_details": {"cached_tokens": 5}}},
            {"usage": {"prompt_tokens_details": {"cached_tokens": 12}}},
        ]
    )
    monkeypatch.setattr(endpoint, "_call", transport)
    collector = _collector()
    with collect_api_turn(collector, 1):
        first = APICalling(endpoint=endpoint, payload={"key": "first"}, cache_control=True)
        hit = APICalling(endpoint=endpoint, payload={"key": "first"}, cache_control=True)
        miss = APICalling(endpoint=endpoint, payload={"key": "second"}, cache_control=True)
    await first.invoke()
    await hit.invoke()
    await miss.invoke()

    rows = collector.snapshot()["requests"]
    assert [row["cache_read_tokens"] for row in rows] == [5, None, 12]
    assert transport.await_count == 2


@pytest.mark.asyncio
async def test_nested_endpoint_in_cache_lookup_does_not_claim_outer_hit(monkeypatch):
    import aiocache

    nested = _endpoint("openai")
    monkeypatch.setattr(nested, "_call", AsyncMock(return_value={}))
    cached = {"usage": {"prompt_tokens_details": {"cached_tokens": 9}}}

    def decorator(**kwargs):
        def wrap(fn):
            async def hit(*args, **kwargs):
                await nested.call({"model": "nested"}, skip_payload_creation=True)
                return cached

            return hit

        return wrap

    monkeypatch.setattr(aiocache, "cached", decorator)
    endpoint = _endpoint("openai")
    collector = _collector()
    with collect_api_turn(collector, 1):
        call = APICalling(endpoint=endpoint, payload={"model": "outer"}, cache_control=True)
    await call.invoke()
    assert call.status is EventStatus.COMPLETED, call.execution.error
    assert call.response == cached
    assert collector.snapshot()["requests"][0]["cache_read_tokens"] is None


@pytest.mark.asyncio
async def test_override_nested_call_cannot_mark_outer_cache_hit(monkeypatch):
    import aiocache

    nested = _endpoint("openai")
    monkeypatch.setattr(nested, "_call", AsyncMock(return_value={}))
    cached = {"usage": {"prompt_tokens_details": {"cached_tokens": 9}}}

    class DelegatingEndpoint(Endpoint):
        async def call(self, *args, **kwargs):
            await nested.call({"model": "nested"}, skip_payload_creation=True)
            return await super().call(*args, **kwargs)

    def decorator(**kwargs):
        def wrap(fn):
            async def hit(*args, **kwargs):
                return cached

            return hit

        return wrap

    monkeypatch.setattr(aiocache, "cached", decorator)
    endpoint = DelegatingEndpoint(config=_endpoint("openai").config)
    collector = _collector()
    with collect_api_turn(collector, 1):
        call = APICalling(endpoint=endpoint, payload={"model": "outer"}, cache_control=True)
    await call.invoke()
    assert call.status is EventStatus.COMPLETED and call.response == cached
    assert collector.snapshot()["requests"][0]["cache_read_tokens"] is None


@pytest.mark.asyncio
async def test_instance_override_nested_call_cannot_mark_outer_cache_hit(monkeypatch):
    from aiocache import SimpleMemoryCache, caches
    from aiocache.serializers import JsonSerializer

    from lionagi.config import settings

    nested = _endpoint("openai")
    nested_transport = AsyncMock(return_value={})
    monkeypatch.setattr(nested, "_call", nested_transport)
    cached = {"usage": {"prompt_tokens_details": {"cached_tokens": 9}}}
    monkeypatch.setattr(settings.aiocache_config, "alias", "default")
    cache = SimpleMemoryCache(serializer=JsonSerializer())
    monkeypatch.setattr(caches, "get", lambda alias: cache)
    endpoint = _endpoint("openai")
    transport = AsyncMock(return_value=cached)
    monkeypatch.setattr(endpoint, "_call", transport)
    original_call = endpoint.call
    collector = _collector()
    payload = {"model": str(uuid.uuid4())}
    with collect_api_turn(collector, 1):
        first = APICalling(endpoint=endpoint, payload=payload, cache_control=True)
        second = APICalling(endpoint=endpoint, payload=payload, cache_control=True)
    await first.invoke()

    async def wrapped_call(*args, **kwargs):
        await nested.call({"model": "nested"}, skip_payload_creation=True)
        return await original_call(*args, **kwargs)

    monkeypatch.setattr(endpoint, "call", wrapped_call)
    await second.invoke()
    assert first.status is second.status is EventStatus.COMPLETED
    assert second.response == cached and isinstance(second.response, dict)
    assert transport.await_count == nested_transport.await_count == 1
    rows = collector.snapshot()["requests"]
    assert rows[0]["cache_read_tokens"] == 9
    assert rows[1]["cache_read_tokens"] is None


@pytest.mark.asyncio
async def test_streamed_usage_is_not_reported_as_a_final_response(monkeypatch):
    endpoint = _endpoint("openai")

    async def stream(**kwargs):
        yield {"usage": {"prompt_tokens_details": {"cached_tokens": 9}}}

    monkeypatch.setattr(endpoint, "stream", stream)
    collector = _collector()
    with collect_api_turn(collector, 1):
        call = APICalling(endpoint=endpoint, payload={"model": "test", "stream": True})
    assert [item async for item in call.stream()]
    row = collector.snapshot()["requests"][0]
    assert (row["cache_read_tokens"], row["cache_write_tokens"]) == (None, None)


@pytest.mark.asyncio
async def test_the_response_cache_key_holds_no_credential(monkeypatch):
    from aiocache import SimpleMemoryCache, caches
    from aiocache.serializers import JsonSerializer

    from lionagi.config import settings

    monkeypatch.setattr(settings.aiocache_config, "alias", "default")
    cache = SimpleMemoryCache(serializer=JsonSerializer())
    monkeypatch.setattr(caches, "get", lambda alias: cache)
    secret = "sk-test-" + uuid.uuid4().hex
    other = "sk-test-" + uuid.uuid4().hex
    sent = []

    async def transport(payload, headers, **kwargs):
        sent.append(dict(headers))
        return {"ok": len(sent)}

    endpoints = []
    for key in (secret, other):
        endpoint = Endpoint(
            config=EndpointConfig(
                name="test", endpoint="chat/completions", provider="openai", api_key=key
            )
        )
        monkeypatch.setattr(endpoint, "_call", transport)
        endpoints.append(endpoint)
    request = {"model": "gpt-4.1-mini", "messages": [{"role": "user", "content": uuid.uuid4().hex}]}

    first = await endpoints[0].call(request, cache_control=True)
    again = await endpoints[0].call(request, cache_control=True)
    second_key = await endpoints[1].call(request, cache_control=True)

    # The request itself still carries the real credential.
    assert any(secret in str(value) for value in sent[0].values())
    # One entry per key, and a repeat with the same key is a hit.
    assert first == again == {"ok": 1}
    assert second_key == {"ok": 2}
    keys = list(cache._cache)
    assert len(keys) == 2
    assert all(secret not in str(k) and other not in str(k) for k in keys)
    assert all("hmac-sha256:" in str(k) for k in keys)


@pytest.mark.asyncio
async def test_pair_list_headers_and_keyword_arguments_stay_out_of_the_cache_key(monkeypatch):
    from aiocache import SimpleMemoryCache, caches
    from aiocache.serializers import JsonSerializer

    from lionagi.config import settings

    monkeypatch.setattr(settings.aiocache_config, "alias", "default")
    cache = SimpleMemoryCache(serializer=JsonSerializer())
    monkeypatch.setattr(caches, "get", lambda alias: cache)
    token = "sk-test-" + uuid.uuid4().hex
    password = uuid.uuid4().hex
    proxy = f"http://user:{password}@proxy.invalid:8080"
    sent = []

    async def transport(payload, headers, **kwargs):
        sent.append((list(headers), kwargs))
        return {"ok": len(sent)}

    # An endpoint with no stored key leaves a caller's header list as given.
    endpoint = Endpoint(
        config=EndpointConfig(
            name="test", endpoint="chat/completions", provider="openai", auth_type="none"
        )
    )
    monkeypatch.setattr(endpoint, "_call", transport)
    payload = {"model": str(uuid.uuid4())}
    pairs = [("Authorization", f"Bearer {token}"), ("X-Trace", "t1")]

    first = await endpoint.call(
        payload, cache_control=True, skip_payload_creation=True, extra_headers=pairs, proxy=proxy
    )
    again = await endpoint.call(
        payload, cache_control=True, skip_payload_creation=True, extra_headers=pairs, proxy=proxy
    )

    # The request still carries the real header and keyword argument.
    assert sent[0] == (pairs, {"proxy": proxy})
    assert first == again == {"ok": 1}
    keys = [str(k) for k in cache._cache]
    assert len(keys) == 1
    assert token not in keys[0] and password not in keys[0]
    assert "X-Trace" in keys[0]


@pytest.mark.asyncio
async def test_a_proxy_keyword_stays_out_of_the_body_and_the_cache_key(monkeypatch):
    from aiocache import SimpleMemoryCache, caches
    from aiocache.serializers import JsonSerializer

    from lionagi.config import settings

    monkeypatch.setattr(settings.aiocache_config, "alias", "default")
    cache = SimpleMemoryCache(serializer=JsonSerializer())
    monkeypatch.setattr(caches, "get", lambda alias: cache)
    password = uuid.uuid4().hex
    proxy = f"http://user:{password}@proxy.invalid:8080"
    sent = []

    async def transport(payload, headers, **kwargs):
        sent.append((dict(payload), kwargs))
        return {"ok": len(sent)}

    endpoint = Endpoint(
        config=EndpointConfig(
            name="test", endpoint="chat/completions", provider="openai", auth_type="none"
        )
    )
    monkeypatch.setattr(endpoint, "_call", transport)
    request = {"model": "gpt-4.1-mini", "messages": [{"role": "user", "content": uuid.uuid4().hex}]}

    # The ordinary path: the payload is built from the request and the keyword arguments.
    first = await endpoint.call(request, cache_control=True, proxy=proxy, ssl=False)
    again = await endpoint.call(request, cache_control=True, proxy=proxy, ssl=False)

    body, options = sent[0]
    assert "proxy" not in body and "ssl" not in body and password not in str(body)
    assert options == {"proxy": proxy, "ssl": False}
    assert first == again == {"ok": 1}
    keys = [str(k) for k in cache._cache]
    assert len(keys) == 1
    assert password not in keys[0]


@pytest.mark.asyncio
async def test_keyword_values_with_the_same_text_get_separate_cache_entries(monkeypatch):
    from aiocache import SimpleMemoryCache, caches
    from aiocache.serializers import JsonSerializer

    from lionagi.config import settings

    monkeypatch.setattr(settings.aiocache_config, "alias", "default")
    cache = SimpleMemoryCache(serializer=JsonSerializer())
    monkeypatch.setattr(caches, "get", lambda alias: cache)
    sent = []

    async def transport(payload, headers, **kwargs):
        sent.append(kwargs)
        return {"ok": len(sent)}

    endpoint = Endpoint(
        config=EndpointConfig(
            name="test", endpoint="chat/completions", provider="openai", auth_type="none"
        )
    )
    monkeypatch.setattr(endpoint, "_call", transport)
    payload = {"model": str(uuid.uuid4())}

    none = await endpoint.call(payload, cache_control=True, skip_payload_creation=True, proxy=None)
    text = await endpoint.call(
        payload, cache_control=True, skip_payload_creation=True, proxy="None"
    )

    assert (none, text) == ({"ok": 1}, {"ok": 2})
    assert sent == [{"proxy": None}, {"proxy": "None"}]


@pytest.mark.asyncio
async def test_keyword_values_holding_different_secrets_get_separate_cache_entries(monkeypatch):
    from aiocache import SimpleMemoryCache, caches
    from aiocache.serializers import JsonSerializer
    from pydantic import SecretStr

    from lionagi.config import settings

    monkeypatch.setattr(settings.aiocache_config, "alias", "default")
    cache = SimpleMemoryCache(serializer=JsonSerializer())
    monkeypatch.setattr(caches, "get", lambda alias: cache)
    secret = "sk-test-" + uuid.uuid4().hex
    other = "sk-test-" + uuid.uuid4().hex
    sent = []

    async def transport(payload, headers, **kwargs):
        sent.append(kwargs)
        return {"ok": len(sent)}

    endpoint = Endpoint(
        config=EndpointConfig(
            name="test", endpoint="chat/completions", provider="openai", auth_type="none"
        )
    )
    monkeypatch.setattr(endpoint, "_call", transport)
    payload = {"model": str(uuid.uuid4())}

    async def call(token):
        return await endpoint.call(
            payload,
            cache_control=True,
            skip_payload_creation=True,
            auth={"token": SecretStr(token)},
        )

    first = await call(secret)
    again = await call(secret)
    second = await call(other)

    assert (first, again, second) == ({"ok": 1}, {"ok": 1}, {"ok": 2})
    assert [kwargs["auth"]["token"].get_secret_value() for kwargs in sent] == [secret, other]
    keys = [str(k) for k in cache._cache]
    assert len(keys) == 2
    assert all(secret not in k and other not in k for k in keys)


def test_the_cache_key_digest_reads_secrets_inside_containers():
    import hashlib
    import hmac
    from collections import OrderedDict

    from pydantic import SecretStr

    from lionagi.service.connections import endpoint as endpoint_mod
    from lionagi.service.connections.endpoint import _cache_key_digest

    def digest_of_repr(value):
        key = endpoint_mod._CACHE_KEY_HMAC_KEY
        return "hmac-sha256:" + hmac.new(key, repr(value).encode(), hashlib.sha256).hexdigest()[:16]

    for wrap in (
        lambda s: {"token": s},
        lambda s: [s],
        lambda s: ("x", s),
        lambda s: {s},
        lambda s: frozenset({s}),
        lambda s: {"outer": [{"inner": (s,)}]},
    ):
        a, b = wrap(SecretStr("secret-a")), wrap(SecretStr("secret-b"))
        assert _cache_key_digest(a) != _cache_key_digest(b)
        # A secret reads as its text, as it does at the top level.
        assert _cache_key_digest(a) == _cache_key_digest(wrap("secret-a"))
    assert _cache_key_digest(SecretStr("secret-a")) == _cache_key_digest("secret-a")

    # A value with no secret in it keeps the digest of its own repr, subclass included.
    plain = OrderedDict([("a", [1, (2, "three")])])
    assert _cache_key_digest(plain) == digest_of_repr(plain)

    # A container that holds itself is read once and still keys its secret.
    loop_a, loop_b = [SecretStr("secret-a")], [SecretStr("secret-b")]
    loop_a.append(loop_a)
    loop_b.append(loop_b)
    assert _cache_key_digest(loop_a) != _cache_key_digest(loop_b)
