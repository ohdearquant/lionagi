# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Observable delay and cancellation behavior on the default asyncio backend."""

from __future__ import annotations

import asyncio
import time

import pytest

from lionagi import Branch
from lionagi._errors import ExecutionError
from lionagi.testing import TestBranch, scripted_imodel


def _model(delay_ms):
    return scripted_imodel(
        [
            {
                "type": "error",
                "kind": "value_error",
                "message": "delayed error",
                "delay_ms": delay_ms,
            },
            {"type": "text", "content": "next response"},
        ]
    )


async def test_an_error_is_raised_after_its_delay():
    branch = Branch(chat_model=_model(50))
    task = asyncio.create_task(branch.chat("Hi"))
    async with asyncio.timeout(5):
        await asyncio.sleep(0.01)
        assert not task.done()
        with pytest.raises(ExecutionError, match="delayed error"):
            await task
        assert await branch.chat("Hi") == "next response"


def test_a_call_cancelled_in_its_delay_took_its_answer_from_the_script():
    async def cancelled() -> None:
        branch = Branch(chat_model=_model(10_000))
        task = asyncio.create_task(branch.chat("Hi"))
        async with asyncio.timeout(5):
            while not TestBranch.calls(branch):  # the script has given the call its answer
                await asyncio.sleep(0.001)
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await branch.chat("Hi") == "next response"

    began = time.monotonic()
    asyncio.run(cancelled())  # it joins the thread of the call, which must not wait out the delay
    assert time.monotonic() - began < 5
