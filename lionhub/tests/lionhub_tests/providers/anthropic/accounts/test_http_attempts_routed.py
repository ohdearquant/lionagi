# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0027. A Messages send, a reservation and a billable request have distinct owners."""

import json

import httpx
import pytest

from lionagi.service._api_telemetry import collect_api_turn
from lionagi.service.imodel import iModel
from lionagi.service.resilience import RetryConfig
from lionhub.providers._usage_pricing import _estimate_api_usage_cost
from lionhub.providers.anthropic.accounts._pricing import estimate_response_cost
from lionhub.serve.cli._api_usage import APIUsageCollector
from tests.service.accounts import test_routed_endpoint as routed
from tests.service.connections.test_http_attempts import _rows, _transport


@pytest.fixture(autouse=True)
def reset_router():
    yield
    routed._cleanup_router()


def _reply(stream, headers):
    if stream:
        return httpx.Response(200, headers=headers, content=b"".join(routed._stream_pieces()))
    return httpx.Response(200, headers=headers, json=routed._response().body)


async def _send(model, stream):
    event = await model.create_event(**routed.REQUEST, stream=stream)
    if stream:
        assert [chunk async for chunk in model.stream(api_call=event)]
    else:
        assert await model.invoke(api_call=event) is event
        assert event.response["model"] == routed.MODEL
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_routed_retry_keeps_reservations_cost_and_response_separate(
    monkeypatch, tmp_path, stream
):
    path = routed._install_accounts(monkeypatch, tmp_path)
    sent = []

    def handler(request):
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(429, headers={"request-id": "busy", "retry-after": "3"}, json={})
        return _reply(stream, {"request-id": "done", "x-request-id": "wrong-provider"})

    _transport(monkeypatch, handler)
    model = iModel(provider="anthropic", model=routed.MODEL)
    model.endpoint.retry_config = RetryConfig(max_retries=1, base_delay=0.01, jitter=False)
    collector = APIUsageCollector(run_id="run-a", branch_id="branch-a")
    with collect_api_turn(collector, 1, estimate_cost=_estimate_api_usage_cost):
        event = await _send(model, stream)
    attempts = routed._attempts(path)
    assert len(sent) == len(attempts) == 2
    assert all(r.headers["x-api-key"] == routed.CANARY for r in sent)
    first, second = _rows(event)
    assert first["status"] == 429 and second["status"] == 200
    assert first["exception"] is second["exception"] is None
    assert first["response_headers"] == {"request-id": "busy", "retry-after": "3"}
    assert first["delay_ms"] is not None and first["delay_ms"] >= 0
    assert second["response_headers"] == {"request-id": "done"}
    usage = collector.close()
    (record,) = usage["requests"]
    assert record["selected_attempts"] == [
        {"attempt_id": row[0], "provider": "anthropic", "account_label": row[1]} for row in attempts
    ]
    wire = json.loads(sent[1].content)
    expected = {"input_tokens": 100, "output_tokens": 5}
    price, revision = estimate_response_cost(routed.MODEL, expected, wire)
    assert (record["input_tokens"], record["output_tokens"]) == (100, 5)
    assert price is not None and record["estimated_cost_nusd"] == price
    assert usage["price_table_version"] == revision
    assert model.calls_sent == 1
    encoded = json.dumps([usage, first, second])
    assert routed.CANARY not in encoded and routed.KEY_NAME not in encoded


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("configured", [False, True])
async def test_no_collector_records_exactly_one_send_and_checks_actual_key(
    monkeypatch, tmp_path, stream, configured
):
    install = routed._install_accounts if configured else routed._install_unconfigured
    path = install(monkeypatch, tmp_path)
    sent = []

    def handler(request):
        sent.append(request.headers["x-api-key"])
        return _reply(stream, {"request-id": "echo-" + sent[-1], "retry-after": "7"})

    _transport(monkeypatch, handler)
    options = {} if configured else {"api_key": routed.CANARY}
    model = iModel(provider="anthropic", model=routed.MODEL, **options)
    event = await _send(model, stream)
    assert sent == [routed.CANARY]
    if configured:
        assert len(routed._attempts(path)) == 1
    else:
        assert not path.exists()
    (row,) = _rows(event)
    assert row["status"] == 200
    assert row["response_headers"] == {"retry-after": "7"}


@pytest.mark.asyncio
async def test_independent_probe_during_the_same_endpoint_call_is_not_a_retry(
    monkeypatch, tmp_path
):
    routed._install_accounts(monkeypatch, tmp_path)
    await routed._seed_probe_account()
    model = iModel(provider="anthropic", model=routed.MODEL)
    sent = []

    async def handler(request):
        sent.append(json.loads(request.content)["max_tokens"])
        if sent[-1] == 1:
            return httpx.Response(
                200,
                headers={"request-id": "probe-only"},
                json={
                    "id": "probe",
                    "model": routed._expected_probe_model(),
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            )
        result = await model.endpoint.probe_blocked_account("primary")
        assert result.http_status == 200
        return _reply(False, {"request-id": "outer"})

    _transport(monkeypatch, handler)
    event = await _send(model, False)
    assert sent == [routed.REQUEST["max_tokens"], 1]
    (row,) = _rows(event)
    assert row["response_headers"] == {"request-id": "outer"}
