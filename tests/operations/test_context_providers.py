# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a Branch's context providers give before a turn, and what they are told after it (ADR-0008)."""

import logging

import pytest

from lionagi import Branch
from lionagi.protocols.context_providers import ContextProviderRegistry, ProviderReport


class Says:
    def __init__(self, text=None, reason=None):
        self.text, self.degradation_reason = text, reason

    async def provide(self, branch, instruction):
        if isinstance(self.text, Exception):
            raise self.text
        return self.text


class Writes(Says):
    def __init__(self, gives=None):
        super().__init__()
        self.gives, self.told = gives, []

    async def writeback(self, branch, action_responses):
        self.told.append((branch, action_responses))
        if isinstance(self.gives, Exception):
            raise self.gives
        return self.gives


class Named(Says):
    name = "its own"


def _registry(budget=2000, **given):
    """Each provider under its name, given alone or with what it is registered with."""
    registry = ContextProviderRegistry(budget)
    for name, provider in given.items():
        provider, options = provider if isinstance(provider, tuple) else (provider, {})
        registry.register(provider, name=name, **options)
    return registry


async def test_one_that_fails_or_says_nothing_does_not_keep_the_others_out(caplog):
    registry = _registry(
        first=Says("hello world"),
        silent=Says(),
        empty=Says(""),
        raises=Says(RuntimeError("boom")),
        number=Says(3),
        down=Says(reason="transport_failure"),
        partly=Says("some of it", reason="refused"),
        code=Says(reason=404),
    )
    with caplog.at_level(logging.WARNING):
        report = await registry.gather(None, None)
    assert report == ProviderReport(
        blocks=["hello world", "some of it"],
        fired=[{"provider_name": "first", "tokens": 2}, {"provider_name": "partly", "tokens": 3}],
        failed=["raises", "number"],
        degraded=[
            {"provider_name": "down", "reason": "transport_failure"},
            {"provider_name": "partly", "reason": "refused"},
        ],
    )
    assert "'raises' raised" in caplog.text and "boom" in caplog.text
    assert "'down' degraded: transport_failure" in caplog.text
    assert registry.stats == {
        "recall_turns": 1,
        "blocks_injected": 2,
        "failed": 2,
        "degraded_turns": 1,
        "writeback_records": 0,
        "writeback_failed": 0,
    }


@pytest.mark.parametrize(
    ("budget", "shown", "skipped"),
    [
        (6, "low high equal", ""),
        (5, "high equal", "low"),
        (2, "high", "equal low"),
        (1, "", "high equal low"),
    ],
)
async def test_the_lowest_priority_is_left_out_first(budget, shown, skipped):
    """Of equal ones the one registered last. What is shown keeps the order of registration."""
    registry = _registry(
        budget,
        low=Says("hello world"),
        high=(Says("hello world"), {"priority": 1}),
        equal=(Says("hello world"), {"priority": 1}),
    )
    report = await registry.gather(None, None)
    assert [one["provider_name"] for one in report.fired] == shown.split()
    assert report.skipped == skipped.split()
    assert registry.stats["recall_turns"] == bool(shown)


@pytest.mark.parametrize(("most", "skipped"), [(None, []), (2, []), (1, ["one"])])
async def test_a_provider_may_be_given_a_limit_of_its_own(most, skipped):
    registry = _registry(one=(Says("hello world"), {"max_tokens": most}))
    assert (await registry.gather(None, None)).skipped == skipped


async def test_what_the_tools_gave_is_told_to_each_that_writes(caplog):
    branch, results = object(), [object()]
    raises, other, writes = Writes(RuntimeError("no disk")), Writes({"written": 3}), Writes(3)
    registry = _registry(reads=Says(), raises=raises, other=other, writes=writes)
    await registry.gather_writeback(branch, results)
    assert raises.told == other.told == writes.told == [(branch, results)]
    assert "context provider 'raises' writeback raised; skipping" in caplog.text
    assert "'other'" not in caplog.text
    assert (registry.stats["writeback_records"], registry.stats["writeback_failed"]) == (3, 1)


async def test_a_branch_makes_its_registry_when_it_is_asked_for_it():
    branch = Branch()
    assert branch._context_providers is None
    registry = branch.providers
    assert branch.providers is registry and not registry and len(registry) == 0
    assert await registry.gather(branch, None) == ProviderReport()

    registry.register(Named())
    registry.register(Named(), name="given")
    registry.register(Says())
    assert registry and len(registry) == 3
    assert registry.names == ["its own", "given", "Says"]
