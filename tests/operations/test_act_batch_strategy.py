# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What `act` does with several requests, one after the other or together: their order, one that fails or is
refused, a cancel, and the messages it leaves."""

import asyncio

import pytest

from lionagi import Branch, Session
from lionagi.conversation.message import ActionRequest, ActionResponse

# the first call of a tool reads the plugins of the home folder and the working one
pytestmark = pytest.mark.usefixtures("plugin_home")
BOTH = pytest.mark.parametrize("strategy", ["concurrent", "sequential"])


class Tools:
    """A Branch with a tool that answers after a while, one that answers, one that fails and one that waits."""

    def __init__(self):
        self.ran, self.waiting = [], asyncio.Event()
        self.branch = Branch(tools=[self.slow, self.quick, self.fails, self.waits])

    async def slow(self, n: int = 0):
        self.ran.append("slow begins")
        await asyncio.sleep(0.01)
        self.ran.append("slow ends")
        return f"slow {n}"

    def quick(self, n: int = 0):
        self.ran.append("quick")
        return f"quick {n}"

    def fails(self):
        self.ran.append("fails")
        raise RuntimeError("it broke")

    async def waits(self):
        self.waiting.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.ran.append("stopped")

    def act(self, *names, **given):
        asked = [{"function": n, "arguments": {}} if isinstance(n, str) else n for n in names]
        return self.branch.act(asked, **given)


@BOTH
async def test_the_answers_are_in_the_order_of_the_requests(strategy):
    tools = Tools()
    got = await tools.act("slow", "quick", strategy=strategy)
    one_by_one = ["slow begins", "slow ends", "quick"]
    together = ["slow begins", "quick", "slow ends"]
    assert tools.ran == (one_by_one if strategy == "sequential" else together)
    assert [one.output for one in got] == ["slow 0", "quick 0"]
    # the messages are in the order in which the tools ended
    kept = [m.output for m in tools.branch.messages if isinstance(m, ActionResponse)]
    assert kept == ["slow 0", "quick 0"][:: 1 if strategy == "sequential" else -1]


@BOTH
async def test_one_that_fails_is_answered_and_the_others_run(strategy):
    tools = Tools()
    first, failed, last = await tools.act("slow", "fails", "quick", strategy=strategy)
    assert (first.output, last.output) == ("slow 0", "quick 0")
    assert "it broke" in failed.output["error"] and "fails" in tools.ran


async def test_one_that_fails_ends_what_follows_it_when_errors_are_raised():
    tools = Tools()
    with pytest.raises(RuntimeError, match="it broke"):
        await tools.act("fails", "quick", strategy="sequential", suppress_errors=False)
    assert tools.ran == ["fails"]


@BOTH
async def test_one_that_is_refused_is_answered_and_the_others_run(strategy):
    tools = Tools()
    session = Session(default_branch=tools.branch)
    session.before(lambda run, call, arguments: "not now" if call.name == "slow" else None)
    refused, last = await tools.act("slow", "quick", strategy=strategy)
    assert refused.output["error"] == "refused: not now"
    assert last.output == "quick 0" and tools.ran == ["quick"]


@BOTH
async def test_a_cancel_reaches_the_tool_that_works(strategy):
    tools = Tools()
    task = asyncio.create_task(tools.act("waits", "quick", strategy=strategy))
    await asyncio.wait_for(tools.waiting.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert tools.ran[-1] == "stopped" and (strategy == "concurrent" or len(tools.ran) == 1)


@BOTH
async def test_each_answer_names_its_own_request(strategy):
    tools = Tools()
    asked = [{"function": name, "arguments": {"n": n}} for n, name in enumerate(("slow", "quick"))]
    await tools.act(*asked, strategy=strategy)
    requests = [m for m in tools.branch.messages if isinstance(m, ActionRequest)]
    answers = [m for m in tools.branch.messages if isinstance(m, ActionResponse)]
    by_id = {str(m.id): m.content.arguments for m in requests}
    assert len(by_id) == len(answers) == 2
    assert all(by_id[m.content.action_request_id] == m.content.arguments for m in answers)
    assert {m.output for m in answers} == {"slow 0", "quick 1"}
