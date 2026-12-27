# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Deep arguments cannot bypass a session gate when its snapshot fails."""

import sys

import pytest

from lionagi.hooks.bus import HookBus, HookPoint
from lionagi.operations.act.act import _act
from lionagi.session.branch import Branch


def _nested_value(depth: int, leaf: str):
    value = leaf
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.asyncio
async def test_deep_argument_without_gate_still_reaches_manager_unchanged(monkeypatch):
    class ReachedManager(BaseException):
        pass

    class SummarySafeArguments(dict):
        def __str__(self):
            return "<deep arguments>"

    branch = Branch()
    # Avoid the existing argument-summary repr limit while checking gate-free identity.
    arguments = SummarySafeArguments(payload=_nested_value(sys.getrecursionlimit() + 100, "leaf"))
    seen = []

    async def invoke(_manager, request):
        seen.append(request["arguments"] is arguments)
        raise ReachedManager

    monkeypatch.setattr(type(branch._action_manager), "invoke", invoke)
    with pytest.raises(ReachedManager):
        await _act(branch, {"function": "tool", "arguments": arguments})

    assert seen == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("verbose_action", [False, True])
@pytest.mark.parametrize("suppress_errors", [False, True])
@pytest.mark.parametrize("representation", ["deep-plain", "forced-error"])
async def test_plain_deep_arguments_reach_manager_without_gate(
    monkeypatch, verbose_action, suppress_errors, representation
):
    class ReachedManager(BaseException):
        pass

    class Unrenderable:
        def __repr__(self):
            raise RecursionError("test representation failure")

    if representation == "deep-plain":
        arguments = {"payload": _nested_value(50_000, "private-leaf")}
        try:
            expected_summary = str(arguments)[:200]
        except RecursionError:
            expected_summary = "<arguments too deeply nested>"
    else:
        arguments = {"payload": Unrenderable()}
        with pytest.raises(RecursionError):
            str(arguments)
        expected_summary = "<arguments too deeply nested>"

    branch = Branch()
    seen = []
    pre_calls = []
    bus = HookBus()

    async def on_pre(**kwargs):
        pre_calls.append(kwargs)

    bus.on(HookPoint.TOOL_PRE, on_pre)
    branch._hooks = bus

    async def invoke(_manager, request):
        seen.append(request["arguments"] is arguments)
        raise ReachedManager

    monkeypatch.setattr(type(branch._action_manager), "invoke", invoke)
    with pytest.raises(ReachedManager):
        await _act(
            branch,
            {"function": "tool", "arguments": arguments},
            verbose_action=verbose_action,
            suppress_errors=suppress_errors,
        )
    assert seen == [True]
    assert len(pre_calls) == 1
    assert pre_calls[0]["args_summary"] == expected_summary


@pytest.mark.asyncio
async def test_other_log_serialization_error_still_surfaces():
    calls = []

    def tool(payload: list):
        """Record each call that reaches the tool."""
        calls.append(payload)
        return "ran"

    branch = Branch()
    branch.register_tools([tool])

    with pytest.raises(ValueError, match="non-finite"):
        await _act(branch, {"function": "tool", "arguments": {"payload": [float("nan")]}})

    assert len(calls) == 1
