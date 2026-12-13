# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Selected-account receipts come from real reservations after key resolution."""

import json

import pytest

from lionagi.service._api_telemetry import collect_api_turn
from lionagi.service._prompt_cache import ledger_for, prompt_cache_call
from lionagi.service.accounts._types import AccountRoutingError
from lionagi.service.resilience import RetryConfig
from lionhub.providers._usage_pricing import _estimate_api_usage_cost
from lionhub.providers.anthropic.accounts._pricing import estimate_response_cost
from lionhub.serve.cli._api_usage import APIUsageCollector
from tests.service.accounts import test_routed_endpoint as routed


@pytest.fixture(autouse=True)
def reset_router():
    yield
    routed._cleanup_router()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["invoke", "stream"])
async def test_routed_cost_uses_the_tier_in_the_wire_request(monkeypatch, tmp_path, stream):
    routed._install_accounts(monkeypatch, tmp_path)
    response = routed.StubResponse(pieces=routed._stream_pieces()) if stream else routed._response()
    model, transport = routed._model(monkeypatch, [response])
    collector = APIUsageCollector(run_id="run-a", branch_id="branch-a")
    with collect_api_turn(collector, 1, estimate_cost=_estimate_api_usage_cost):
        if stream:
            async for _ in model.stream(**routed.REQUEST):
                pass
        else:
            await model.invoke(**routed.REQUEST)

    (post,) = transport.calls
    wire = json.loads(post["data"])
    raw_usage = {"input_tokens": 100, "output_tokens": 5}
    assert "service_tier" not in routed.REQUEST and wire["service_tier"] == "standard_only"
    cost, revision = estimate_response_cost(routed.MODEL, raw_usage, wire)
    assert cost is not None and revision is not None
    usage = collector.close()
    (row,) = usage["requests"]
    assert (row["input_tokens"], row["output_tokens"]) == (100, 5)
    assert row["estimated_cost_nusd"] == cost
    assert usage["price_table_version"] == revision


_OPUS = "claude-opus-5-5"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "served", "cost"),
    [(routed.MODEL, _OPUS, 1_000_000), (_OPUS, routed.MODEL, None)],
    ids=["served-opus", "requested-opus"],
)
async def test_fast_http_response_uses_the_served_model(
    monkeypatch, tmp_path, requested, served, cost
):
    path = routed._install_accounts(monkeypatch, tmp_path)
    response = routed._response(usage={"input_tokens": 100, "output_tokens": 5, "speed": "fast"})
    response.body["model"] = served
    monkeypatch.setattr(routed, "MODEL", requested)
    model, transport = routed._model(monkeypatch, [response])
    collector = APIUsageCollector(run_id="run-a", branch_id="branch-a")
    with collect_api_turn(collector, 1, estimate_cost=_estimate_api_usage_cost):
        await model.invoke(**{**routed.REQUEST, "model": requested})
    (call,) = transport.calls
    assert json.loads(call["data"])["model"] == requested
    usage = collector.close()
    (row,) = usage["requests"]
    assert row["served_model"] == served
    assert row["estimated_cost_nusd"] == usage["estimated_cost_nusd"] == cost
    assert usage["price_table_version"] == (routed.CURRENT_REVISION.id if cost else None)
    expected = ("settled", cost, "complete") if cost else ("open", None, "unpriced_speed")
    assert routed._attempts(path)[0][2:] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial", "deltas", "stop", "output", "cost", "outcome"),
    [
        ("fast", [{}], True, 0, None, "usage_incomplete"),
        ("fast", [], True, 0, None, "usage_incomplete"),
        ("fast", [{"output_tokens": 5}], False, 5, None, "stream_truncated"),
        ("fast", [{"output_tokens": 5, "speed": "standard"}], True, 5, None, "unpriced_speed"),
        ("standard", [{"output_tokens": 5, "speed": "fast"}], True, 5, None, "unpriced_speed"),
        (
            "fast",
            [{"speed": "standard"}, {"speed": "fast", "output_tokens": 5}],
            True,
            5,
            None,
            "unpriced_speed",
        ),
        ("future", [{"output_tokens": 5, "speed": "fast"}], True, 5, None, "unpriced_speed"),
        (
            "fast",
            [{"output_tokens": 2, "speed": "fast"}, {"output_tokens": 5}],
            True,
            5,
            1_000_000,
            "complete",
        ),
        (None, [{"output_tokens": 5, "speed": "fast"}], True, 5, 1_000_000, "complete"),
        ("fast", [{"output_tokens": 0}], True, 0, 800_000, "complete"),
        ("standard", [{"output_tokens": 5}], True, 5, 500_000, "complete"),
        (None, [{"output_tokens": 5}], False, 5, 500_000, "stream_usage_estimate"),
    ],
    ids=[
        "empty-delta",
        "start-only",
        "missing-stop",
        "fast-standard",
        "standard-fast",
        "conflict-repeated",
        "unknown-fast",
        "repeated-fast",
        "delta-fast",
        "explicit-zero",
        "standard",
        "ordinary-truncated",
    ],
)
async def test_messages_stream_preserves_counts_and_prices_only_supported_evidence(
    monkeypatch, tmp_path, initial, deltas, stop, output, cost, outcome
):
    path = routed._install_accounts(monkeypatch, tmp_path)
    # Match the requested model so a truncated stream can otherwise qualify for an estimate.
    monkeypatch.setattr(routed, "MODEL", _OPUS)
    start = {"input_tokens": 100, "output_tokens": 0}
    if initial is not None:
        start["speed"] = initial
    events = [
        {"type": "message_start", "message": {"id": "msg_s", "model": _OPUS, "usage": start}},
        routed._PARTIAL_TEXT,
        *({"type": "message_delta", "usage": delta} for delta in deltas),
    ]
    if stop:
        events.append({"type": "message_stop"})
    response = routed.StubResponse(pieces=[routed._sse(events)])
    model, transport = routed._model(monkeypatch, [response])
    collector = APIUsageCollector(run_id="run-a", branch_id="branch-a")
    with collect_api_turn(collector, 1, estimate_cost=_estimate_api_usage_cost):
        async for _ in model.stream(**{**routed.REQUEST, "model": _OPUS}):
            pass
    (call,) = transport.calls
    assert json.loads(call["data"])["model"] == _OPUS
    usage = collector.close()
    (row,) = usage["requests"]
    assert (row["served_model"], row["input_tokens"], row["output_tokens"]) == (_OPUS, 100, output)
    assert row["estimated_cost_nusd"] == usage["estimated_cost_nusd"] == cost
    assert usage["price_table_version"] == (
        routed.CURRENT_REVISION.id if cost is not None else None
    )
    (attempt,) = routed._attempts(path)
    if outcome == "stream_usage_estimate":
        assert attempt[2] == "settled" and attempt[3] > cost and attempt[4] == outcome
    else:
        assert attempt[2:] == ("open" if cost is None else "settled", cost, outcome)


@pytest.mark.asyncio
async def test_real_retry_attempts_belong_to_one_constructed_request(monkeypatch, tmp_path):
    path = routed._install_accounts(monkeypatch, tmp_path)
    model, transport = routed._model(monkeypatch, [routed.StubResponse(429), routed._response()])
    model.endpoint.retry_config = RetryConfig(max_retries=1, base_delay=0.01, jitter=False)
    collector = APIUsageCollector(run_id="run-a", branch_id="branch-a")

    with collect_api_turn(collector, 1):
        result = await model.invoke(**routed.REQUEST)

    assert result.response["model"] == routed.MODEL
    assert len(transport.calls) == 2
    ledger = routed._attempts(path)
    usage = collector.close()
    (row,) = usage["requests"]
    assert row["dispatch_started"] is True
    assert row["selected_attempts"] == [
        {"attempt_id": item[0], "provider": "anthropic", "account_label": item[1]}
        for item in ledger
    ]
    assert len(ledger) == 2 and ledger[0][0] != ledger[1][0]
    assert usage["account_labels"] == [{"provider": "anthropic", "label": "primary"}]
    assert routed.CANARY not in json.dumps(usage)
    assert routed.KEY_NAME not in json.dumps(usage)


@pytest.mark.asyncio
async def test_failed_key_resolution_has_no_selected_attempt(monkeypatch, tmp_path):
    path = routed._install_accounts(monkeypatch, tmp_path, key="bad")
    model, transport = routed._model(monkeypatch, [])
    collector = APIUsageCollector(run_id="run-a", branch_id="branch-a")

    with collect_api_turn(collector, 1):
        result = await model.invoke(**routed.REQUEST)

    assert isinstance(result.execution.error, AccountRoutingError)
    (row,) = collector.close()["requests"]
    assert row["dispatch_started"] is True
    assert row["selected_attempts"] == []
    assert transport.calls == []
    assert len(routed._attempts(path)) == 1


@pytest.mark.asyncio
async def test_actual_key_overlap_suppresses_an_otherwise_valid_account_label(
    monkeypatch, tmp_path
):
    label = "primary-account"
    routed._install_accounts(
        monkeypatch,
        tmp_path,
        accounts=[{"name": label, "key_env": routed.KEY_NAME, "budget_usd": "20"}],
        key=label,
    )
    model, transport = routed._model(monkeypatch, [routed._response()])
    collector = APIUsageCollector(run_id="run-a", branch_id="branch-a")
    with collect_api_turn(collector, 1):
        await model.invoke(**routed.REQUEST)

    usage = collector.close()
    (row,) = usage["requests"]
    (attempt,) = row["selected_attempts"]
    assert attempt["provider"] == "anthropic"
    assert attempt["account_label"] is None
    assert usage["account_labels"] == []
    assert label not in json.dumps(usage)
    assert transport.calls[0]["headers"]["x-api-key"] == label


@pytest.mark.asyncio
async def test_direct_endpoint_selection_does_not_borrow_an_ambient_turn(monkeypatch, tmp_path):
    routed._install_accounts(monkeypatch, tmp_path)
    model, transport = routed._model(monkeypatch, [routed._response()])
    collector = APIUsageCollector(run_id="run-a", branch_id="branch-a")
    with collect_api_turn(collector, 1):
        await model.endpoint.call(routed.REQUEST)
    assert len(transport.calls) == 1
    assert collector.close()["requests"] == []


@pytest.mark.asyncio
async def test_selected_attempt_sink_failure_preserves_real_response(monkeypatch, tmp_path):
    routed._install_accounts(monkeypatch, tmp_path)
    model, transport = routed._model(monkeypatch, [routed._response()])
    collector = APIUsageCollector(run_id="run-a", branch_id="branch-a")

    def broken(*args, **kwargs):
        raise RuntimeError("observation unavailable")

    monkeypatch.setattr(collector, "record_selected_attempt", broken)
    with collect_api_turn(collector, 1):
        result = await model.invoke(**routed.REQUEST)
    assert result.response["model"] == routed.MODEL
    assert len(transport.calls) == 1


@pytest.mark.asyncio
async def test_each_routed_attempt_is_noted_for_the_prompt_cache_under_its_account(
    monkeypatch, tmp_path
):
    routed._install_accounts(monkeypatch, tmp_path)
    model, transport = routed._model(monkeypatch, [routed.StubResponse(429), routed._response()])
    model.endpoint.retry_config = RetryConfig(max_retries=1, base_delay=0.01, jitter=False)

    with prompt_cache_call(ledger_for({})) as call:
        await model.invoke(**routed.REQUEST)

    assert len(transport.calls) == 2
    assert [route for route, _started in call.attempts] == ["primary", "primary"]
