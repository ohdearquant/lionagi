# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a Branch's context providers give before a turn (ADR-0008)."""

import asyncio
import logging

import pytest

from lionagi import Branch
from lionagi.protocols.context_providers import ContextProviderRegistry, ProviderReport


class Says:
    def __init__(self, text=None):
        self.text = text

    async def provide(self, branch, instruction):
        if isinstance(self.text, BaseException):
            raise self.text
        return self.text


class Named(Says):
    name = "its own"


class Plain:
    def provide(self, branch, instruction):
        return "no coroutine"


def _registry(budget=None, **given):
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
        blank=Says(" \n"),
        raises=Says(RuntimeError("boom")),
        ended=Says(asyncio.CancelledError()),
        number=Says(3),
        plain=Plain(),
        last=Says("some of it"),
    )
    with caplog.at_level(logging.WARNING):
        report = await registry.gather(None, None)
    assert report == ProviderReport(
        blocks=["hello world", "some of it"],
        fired=[{"provider_name": "first", "tokens": 2}, {"provider_name": "last", "tokens": 3}],
        failed=["raises", "ended", "number", "plain"],
    )
    assert "'raises' raised" in caplog.text and "RuntimeError: boom" in caplog.text


async def test_all_are_asked_at_the_same_time_and_shown_in_their_order():
    both = asyncio.Barrier(2)

    class Waits(Says):
        async def provide(self, branch, instruction):
            await both.wait()
            await asyncio.sleep(0.01 if self.text == "one" else 0)
            return self.text

    asked = _registry(one=Waits("one"), two=Waits("two")).gather(None, None)
    assert (await asyncio.wait_for(asked, 5)).blocks == ["one", "two"]


async def test_a_call_that_is_cancelled_cancels_each_provider():
    asked, ended = [], []

    class Waits:
        async def provide(self, branch, instruction):
            asked.append(self)
            try:
                await asyncio.Event().wait()
            finally:
                ended.append(self)

    task = asyncio.create_task(_registry(one=Waits(), two=Waits()).gather(None, None))
    while len(asked) < 2:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(ended) == 2


@pytest.mark.parametrize(
    ("budget", "shown", "skipped"),
    [
        (None, "low high equal", ""),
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


async def test_one_provider_registered_twice_is_shown_twice():
    twice, registry = Says("hello world"), ContextProviderRegistry(5)
    for provider in (twice, Says("between"), twice):
        registry.register(provider)
    report = await registry.gather(None, None)
    assert report.blocks == ["hello world", "between", "hello world"]


@pytest.mark.parametrize(("most", "skipped"), [(None, []), (2, []), (1, ["one"])])
async def test_a_provider_may_be_given_a_limit_of_its_own(most, skipped):
    registry = _registry(one=(Says("hello world"), {"max_tokens": most}))
    assert (await registry.gather(None, None)).skipped == skipped


@pytest.mark.parametrize("tokens", [0, -1])
def test_a_limit_that_lets_nothing_through_is_an_error(tokens):
    registry = ContextProviderRegistry()
    with pytest.raises(ValueError, match="budget is at least one token"):
        registry.budget = tokens
    with pytest.raises(ValueError, match="max_tokens is at least one token"):
        registry.register(Says(), max_tokens=tokens)
    assert registry.budget is None and not registry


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
    assert not branch.clone().providers
