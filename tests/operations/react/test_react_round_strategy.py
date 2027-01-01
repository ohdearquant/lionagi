# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A round declaring 'sequential' narrows its own batch; a caller's strategy is kept."""

import asyncio
from types import MappingProxyType
from typing import Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field, model_validator

from lionagi.ln import AlcallParams
from lionagi.operations.react import ReActAnalysis
from lionagi.testing import TestBranch

from ._tool_trace import said, tool_branch

pytestmark = pytest.mark.asyncio

SEQUENTIAL = {"action_strategy": "sequential"}
CONCURRENT = {"action_strategy": "concurrent"}


class Seen:
    """A tool, and for each of its calls in order whether another was in flight beside it.

    A call stays in flight until a second one has entered or a bounded number of suspension
    points has passed, so calls that run one at a time end without waiting on a timer.
    """

    def __init__(self):
        self.now = 0
        self.calls = {}

    @property
    def tool(self):
        async def hold(n: int) -> int:
            """Stay in flight until another call has entered, or give up after a bound."""
            self.now += 1
            self.calls[n] = "alone"
            for _ in range(50):
                if self.now >= 2:
                    self.calls[n] = "together"
                    break
                await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.now -= 1
            return n

        return hold


def turn(declared, *numbers):
    return {
        "analysis": "Use the requested tools",
        "extension_needed": False,
        "action_requests": [{"function": "hold", "arguments": {"n": n}} for n in numbers],
        **declared,
    }


@pytest.mark.parametrize(
    ("asked", "rounds", "ran"),
    [
        ({}, [(SEQUENTIAL, 1, 2)], ["alone", "alone"]),
        ({}, [({}, 1, 2)], ["together", "together"]),
        ({}, [({}, 1), (SEQUENTIAL, 2, 3)], ["alone", "alone", "alone"]),
        ({}, [(SEQUENTIAL, 1), ({}, 2, 3)], ["alone", "together", "together"]),
        ({}, [(SEQUENTIAL, 1, 2), (CONCURRENT, 3, 4)], ["alone"] * 2 + ["together"] * 2),
        (SEQUENTIAL, [({}, 1, 2), (CONCURRENT, 3, 4)], ["alone"] * 4),
    ],
    ids=[
        "declared-on-the-first-round",
        "declared-nowhere",
        "declared-on-the-second-round-only",
        "a-later-round-does-not-inherit-it",
        "a-later-round-declares-the-other",
        "the-caller-asked-for-it",
    ],
)
async def test_each_round_of_react_runs_its_calls_as_it_declares(asked, rounds, ran):
    seen = Seen()
    turns = [
        turn(*one) | {"extension_needed": left > 0}
        for left, one in zip(range(len(rounds) - 1, -1, -1), rounds)
    ]
    branch = tool_branch(turns, [seen.tool], "done")

    got = await branch.ReAct(instruction="run", tools=True, max_extensions=1, **asked)
    assert got == "done"
    assert list(seen.calls.items()) == list(enumerate(ran, 1))


class SequentialByDefault(BaseModel):
    analysis: str = ""
    extension_needed: bool = False
    action_strategy: Literal["sequential", "concurrent"] = "sequential"


class SequentialByFactory(SequentialByDefault):
    action_strategy: Literal["sequential", "concurrent"] = Field(
        default_factory=lambda: "sequential"
    )


class SetByAfterValidator(SequentialByDefault):
    action_strategy: Literal["sequential", "concurrent"] = "concurrent"

    @model_validator(mode="after")
    def _narrow_when_omitted(self):
        if "action_strategy" not in self.model_fields_set:
            self.action_strategy = "sequential"
        return self


class SetByBeforeValidator(SequentialByDefault):
    action_strategy: Literal["sequential", "concurrent"] = "concurrent"

    @model_validator(mode="before")
    @classmethod
    def _narrow_when_omitted(cls, data):
        return {**SEQUENTIAL, **data}


class Aliased(SequentialByDefault):
    action_strategy: Literal["sequential", "concurrent"] = Field(
        "concurrent", alias="actionStrategy"
    )


class AliasedByName(Aliased):
    model_config = ConfigDict(populate_by_name=True)


@pytest.mark.parametrize(
    "form", [SequentialByDefault, SequentialByFactory, SetByAfterValidator, SetByBeforeValidator]
)
async def test_what_the_form_fills_in_is_not_a_declaration(form):
    """The calls run before the answer is read, so only what the model wrote can order them."""
    seen = Seen()
    branch = TestBranch.from_text([said(turn({}, 1, 2), form)], tools=[seen.tool])

    got = await branch.operate(instruction="run both", response_format=form, actions=True)
    assert got.action_strategy == "sequential"
    assert seen.calls == {1: "together", 2: "together"}


@pytest.mark.parametrize(
    ("form", "declared", "asked"),
    [
        (SequentialByDefault, SEQUENTIAL, {}),
        (Aliased, {"actionStrategy": "sequential"}, {}),
        (AliasedByName, {"actionStrategy": "sequential"}, {}),
        (ReActAnalysis, {}, SEQUENTIAL),
        (ReActAnalysis, CONCURRENT, SEQUENTIAL),
        (ReActAnalysis, SEQUENTIAL, {"call_params": AlcallParams(kw={"max_concurrent": 3})}),
        (
            ReActAnalysis,
            SEQUENTIAL,
            {"call_params": AlcallParams(kw=MappingProxyType({"max_concurrent": 3}))},
        ),
    ],
    ids=[
        "the-forms-own-default-said",
        "under-its-alias",
        "under-its-alias-or-name",
        "the-caller-alone",
        "the-turn-cannot-loosen-it",
        "the-caller-cannot-widen-it",
        "nor-with-a-read-only-mapping",
    ],
)
async def test_one_who_says_sequential_is_enough(form, declared, asked):
    seen = Seen()
    branch = TestBranch.from_text([said(turn(declared, 1, 2), form)], tools=[seen.tool])

    await branch.operate(instruction="run both", response_format=form, actions=True, **asked)
    assert list(seen.calls.items()) == [(1, "alone"), (2, "alone")]


@pytest.mark.parametrize("declared", [{}, SEQUENTIAL], ids=["undeclared", "sequential"])
async def test_a_declared_sequential_turn_keeps_the_callers_call_timeout(declared):
    """A turn the model runs one call at a time is still bounded by the caller's retry_timeout."""

    async def hold(n: int) -> int:
        """Wait for a release that never comes."""
        await asyncio.Event().wait()
        return n

    branch = TestBranch.from_text([said(turn(declared, 1))], tools=[hold])
    going = branch.operate(
        instruction="go",
        response_format=ReActAnalysis,
        actions=True,
        call_params=AlcallParams(retry_timeout=0.05),
    )
    task = asyncio.ensure_future(going)
    done, _ = await asyncio.wait({task}, timeout=5)
    task.cancel()
    assert done, "the call outlived the caller's retry_timeout"
    with pytest.raises(TimeoutError):
        task.result()
