# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the ContextProvider injection seam (ADR-0008): registry
budget/failure semantics, and the pre-turn fold that renders provider
blocks into the first message without ever touching the durable record."""

import pytest

from lionagi.protocols.context_providers import ContextProviderRegistry, ProviderReport
from lionagi.session.branch import Branch

# Stub providers


class _StubProvider:
    def __init__(self, text, name="stub"):
        self.text = text
        self.name = name

    async def provide(self, branch, instruction):
        return self.text


class _NoneProvider:
    name = "silent"

    async def provide(self, branch, instruction):
        return None


class _RaisingProvider:
    name = "raiser"

    async def provide(self, branch, instruction):
        raise RuntimeError("boom")


class _DegradingProvider:
    name = "degrader"
    degradation_reason = "transport_failure:ConnectionError"

    async def provide(self, branch, instruction):
        return None


class _RefusingProvider(_DegradingProvider):
    name = "refusing"
    degradation_reason = "op_refused:memory.recall"


class _BadOutput:
    def __bool__(self):
        raise TypeError("provider output cannot be inspected")


class _BadOutputProvider:
    name = "bad-output"

    async def provide(self, branch, instruction):
        return _BadOutput()


class _WritebackProvider:
    def __init__(self, name="writer", records_written=0):
        self.name = name
        self.records_written = records_written
        self.calls = []

    async def provide(self, branch, instruction):
        return None

    async def writeback(self, branch, action_responses):
        self.calls.append((branch, action_responses))
        return self.records_written


class _RaisingWritebackProvider:
    name = "raising-writer"

    async def provide(self, branch, instruction):
        return None

    async def writeback(self, branch, action_responses):
        raise RuntimeError("writeback failed")


class _NonIntWritebackProvider:
    name = "non-int-writer"

    async def provide(self, branch, instruction):
        return None

    async def writeback(self, branch, action_responses):
        return {"written": 3}


# ContextProviderRegistry.gather — unit level


@pytest.mark.asyncio
async def test_gather_reports_fired_names_and_token_counts():
    registry = ContextProviderRegistry()
    registry.register(_StubProvider("hello world"), priority=1, name="p1")

    report = await registry.gather(branch=None, instruction=None)

    assert isinstance(report, ProviderReport)
    assert report.blocks == ["hello world"]
    assert len(report.fired) == 1
    assert report.fired[0]["provider_name"] == "p1"
    assert report.fired[0]["tokens"] > 0
    assert registry.stats["recall_turns"] == 1
    assert registry.stats["blocks_injected"] == 1


@pytest.mark.asyncio
async def test_gather_empty_registry_returns_empty_report():
    registry = ContextProviderRegistry()
    report = await registry.gather(branch=None, instruction=None)
    assert report.blocks == []
    assert report.fired == []
    assert report.skipped == []
    assert report.failed == []
    assert report.degraded == []


@pytest.mark.asyncio
async def test_gather_drops_lowest_priority_first_over_budget():
    registry = ContextProviderRegistry(budget=1)
    registry.register(_StubProvider("aaaa", name="low"), priority=0)
    registry.register(_StubProvider("b", name="high"), priority=10)

    report = await registry.gather(branch=None, instruction=None)

    fired_names = {f["provider_name"] for f in report.fired}
    assert "high" in fired_names
    assert "low" not in fired_names
    assert "low" in report.skipped


@pytest.mark.asyncio
async def test_gather_skips_none_returning_provider():
    registry = ContextProviderRegistry()
    registry.register(_NoneProvider())

    report = await registry.gather(branch=None, instruction=None)

    assert report.blocks == []
    assert report.fired == []


@pytest.mark.asyncio
async def test_gather_contains_raising_provider_and_still_renders_others():
    registry = ContextProviderRegistry()
    registry.register(_RaisingProvider(), priority=5)
    registry.register(_StubProvider("survivor", name="survivor"), priority=1)

    report = await registry.gather(branch=None, instruction=None)

    assert "raiser" in report.failed
    assert report.blocks == ["survivor"]
    assert report.fired[0]["provider_name"] == "survivor"
    assert registry.stats["failed"] == 1


@pytest.mark.asyncio
async def test_gather_records_provider_owned_degradation_separately_from_empty_recall():
    registry = ContextProviderRegistry()
    registry.register(_DegradingProvider())
    registry.register(_NoneProvider())

    report = await registry.gather(branch=None, instruction=None)

    assert report.failed == []
    assert report.degraded == [
        {
            "provider_name": "degrader",
            "reason": "transport_failure:ConnectionError",
        }
    ]
    assert registry.stats["degraded_turns"] == 1


@pytest.mark.asyncio
async def test_gather_counts_degraded_turn_once_and_logs_each_reason(caplog):
    registry = ContextProviderRegistry()
    registry.register(_DegradingProvider(), name="transport")
    registry.register(_RefusingProvider())

    report = await registry.gather(branch=None, instruction=None)

    assert len(report.degraded) == 2
    assert registry.stats["degraded_turns"] == 1
    assert "transport_failure:ConnectionError" in caplog.text
    assert "op_refused:memory.recall" in caplog.text
    assert "transport" in caplog.text
    assert "refusing" in caplog.text


@pytest.mark.asyncio
async def test_gather_contains_bad_provider_output_and_still_renders_others():
    registry = ContextProviderRegistry()
    registry.register(_BadOutputProvider())
    registry.register(_StubProvider("survivor", name="survivor"))

    report = await registry.gather(branch=None, instruction=None)

    assert report.failed == ["bad-output"]
    assert report.blocks == ["survivor"]


@pytest.mark.asyncio
async def test_gather_writeback_calls_registered_hook():
    registry = ContextProviderRegistry()
    writer = _WritebackProvider(records_written=3)
    registry.register(writer)
    branch = object()
    action_responses = [object()]

    await registry.gather_writeback(branch, action_responses)

    assert writer.calls == [(branch, action_responses)]
    assert registry.stats["writeback_records"] == 3


@pytest.mark.asyncio
async def test_gather_writeback_skips_provider_without_hook():
    registry = ContextProviderRegistry()
    registry.register(_StubProvider("context", name="reader"))
    writer = _WritebackProvider()
    registry.register(writer)

    await registry.gather_writeback(None, ["response"])

    assert writer.calls == [(None, ["response"])]


@pytest.mark.asyncio
async def test_gather_writeback_warns_and_continues_to_sibling(caplog):
    registry = ContextProviderRegistry()
    registry.register(_RaisingWritebackProvider())
    writer = _WritebackProvider(name="survivor")
    registry.register(writer)

    await registry.gather_writeback(None, ["response"])

    assert writer.calls == [(None, ["response"])]
    assert "context provider 'raising-writer' writeback raised; skipping" in caplog.text
    assert registry.stats["writeback_failed"] == 1


@pytest.mark.asyncio
async def test_gather_writeback_non_int_return_is_not_a_failure(caplog):
    registry = ContextProviderRegistry()
    registry.register(_NonIntWritebackProvider())

    await registry.gather_writeback(None, ["response"])

    assert registry.stats["writeback_failed"] == 0
    assert registry.stats["writeback_records"] == 0
    assert "writeback raised" not in caplog.text


def test_registry_is_falsy_when_empty():
    registry = ContextProviderRegistry()
    assert not registry
    registry.register(_StubProvider("x"))
    assert registry


# Branch integration — registry lives on Branch (gate ruling Q1)


def test_branch_providers_lazily_created_and_zero_cost_when_unused():
    branch = Branch()
    assert branch._context_providers is None
    registry = branch.providers
    assert isinstance(registry, ContextProviderRegistry)
    assert branch._context_providers is registry
