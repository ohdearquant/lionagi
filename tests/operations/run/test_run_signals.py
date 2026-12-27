# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for per-message stream emission onto the session bus."""

from __future__ import annotations

from pydantic import BaseModel

from lionagi import Session
from lionagi.operations._observe import emit_message as _emit_message_signal
from lionagi.protocols.messages import (
    ActionRequest,
    ActionResponse,
    AssistantResponse,
)
from lionagi.protocols.messages.assistant_response import AssistantResponseContent


class Finding(BaseModel):
    claim: str
    confidence: float = 0.5


def _assistant(text: str) -> AssistantResponse:
    return AssistantResponse(
        content=AssistantResponseContent(assistant_response=text),
        sender=None,
        recipient="user",
    )


async def test_a_reply_reaches_the_bus_as_a_message_and_nothing_else():
    s = Session()
    seen, found = [], []
    s.observe(AssistantResponse, lambda msg, _: seen.append(msg.response))
    s.observe(Finding, lambda f, _: found.append(f.claim))
    text = '```json\n{"finding": {"claim": "x"}}\n```'
    await _emit_message_signal(s.default_branch, _assistant(text))
    assert (seen, found) == ([text], [])


# -- tool-use / tool-result signals -----------------------------------------


async def test_action_request_signal():
    s = Session()
    calls = []
    s.observe(ActionRequest, lambda req, _: calls.append(req.function))

    req = s.default_branch.msgs.create_action_request(
        function="search", arguments={"q": "lion"}, sender=None, recipient="user"
    )
    await _emit_message_signal(s.default_branch, req)

    # observe(ActionRequest) fires exactly once — off the MessageAdded envelope's
    # unwrapped payload. There is no separate ActionRequestSignal carrying the
    # same message, which would double-fire this data-type observer.
    assert calls == ["search"]
    matched = s.observer.by_type(ActionRequest)
    assert len(matched) == 1 and matched[0].data.arguments == {"q": "lion"}


async def test_action_response_signal():
    s = Session()
    outputs = []
    s.observe(ActionResponse, lambda res, _: outputs.append(res.output))

    branch = s.default_branch
    req = branch.msgs.create_action_request(
        function="search", arguments={"q": "x"}, sender=None, recipient="user"
    )
    res = branch.msgs.create_action_response(
        action_request=req, action_output={"hits": 3}, sender="user", recipient=None
    )
    await _emit_message_signal(branch, res)

    # Fires once via the MessageAdded envelope (no separate ActionResponseSignal).
    assert outputs == [{"hits": 3}]
    matched = s.observer.by_type(ActionResponse)
    assert len(matched) == 1 and matched[0].data.output == {"hits": 3}


async def test_tool_stats_aggregation():
    # the motivating use case: count tool calls by function from the bus
    s = Session()
    branch = s.default_branch
    for fn in ("search", "search", "read"):
        req = branch.msgs.create_action_request(
            function=fn, arguments={}, sender=None, recipient="user"
        )
        await _emit_message_signal(branch, req)

    reqs = s.observer.by_type(ActionRequest)
    counts: dict[str, int] = {}
    for ev in reqs:
        counts[ev.data.function] = counts.get(ev.data.function, 0) + 1
    assert counts == {"search": 2, "read": 1}


async def test_standalone_branch_emit_noop():
    from lionagi import Branch

    b = Branch()
    await _emit_message_signal(b, _assistant('{"finding": {"claim": "x"}}'))
    req = b.msgs.create_action_request(function="f", arguments={}, sender=None, recipient="user")
    await _emit_message_signal(b, req)
    assert b._observer is None  # no observer was lazily created
