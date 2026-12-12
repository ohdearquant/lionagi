# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The Session decision must cover the arguments that reach the callable."""

import importlib

import pytest

from lionagi.hooks.bus import HookBus, HookPoint
from lionagi.operations.act.act import _act
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.action.tool_hooks import ActionGovernanceDeniedError
from lionagi.protocols.messages import ActionRequest, ActionResponse
from lionagi.session.branch import Branch
from lionagi.session.control import ToolInvocation
from lionagi.session.session import Session
from lionagi.session.signal import GateDenied


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("stage", ["hook", "preprocessor", "in-place"])
@pytest.mark.parametrize("suppress", [False, True])
async def test_late_refusal_has_one_denial_and_failure_only(stage, is_async, suppress, monkeypatch):
    stages, proposals, calls, posts, errors, successes, refusals = [], [], [], [], [], [], []

    def access(payload: dict, mode: str = "read") -> str:
        """Record the final input."""
        calls.append((payload, mode))
        return mode

    def pre(_name, arguments):
        stages.append("hook")
        if stage == "hook":
            return {"payload": {"path": "changed"}}
        if stage == "in-place":
            arguments["payload"]["path"] = "changed"

    async def process(arguments):
        stages.append("preprocessor")
        return {"payload": {"path": "changed"}} if stage == "preprocessor" else arguments

    def gate(action):
        if not isinstance(action, ToolInvocation):
            return True
        proposals.append(action)
        return action.arguments["payload"]["path"] == "original"

    async def async_gate(action):
        return gate(action)

    branch = Branch()
    branch.register_tools([Tool(func_callable=access, preprocessor=process)])
    session = Session(default_branch=branch)
    session.gate(async_gate if is_async else gate)
    branch._action_manager.add_tool_pre_hook(pre)
    branch._action_manager.add_tool_post_hook(lambda *args: posts.append(args))
    bus = HookBus()
    bus.on(HookPoint.TOOL_POST, lambda **kw: successes.append(kw))
    bus.on(HookPoint.TOOL_ERROR, lambda **kw: errors.append(kw))
    branch._hooks = bus
    module = importlib.import_module("lionagi.operations.act.act")
    monkeypatch.setattr(module, "record_guard_refusal", lambda **kw: refusals.append(kw))
    request = {"function": "access", "arguments": {"payload": {"path": "original"}}}
    result = await _act(branch, request, suppress_errors=suppress)
    await branch.drain_signals()

    assert proposals == [
        ToolInvocation(
            function="access",
            arguments={"payload": {"path": path}, "mode": "read"},
            branch_id=str(branch.id),
        )
        for path in ("original", "changed")
    ]
    assert stages == ["hook", "preprocessor"]
    assert calls == successes == []
    assert len(posts) == len(errors) == len(refusals) == 1
    assert posts[0][:3] == ("access", {"payload": {"path": "changed"}}, None)
    assert isinstance(posts[0][3], ActionGovernanceDeniedError)
    assert isinstance(errors[0]["error"], ActionGovernanceDeniedError)
    assert errors[0]["call_id"] == refusals[0]["call_id"]
    denied = session.observer.by_type(GateDenied)
    assert len(denied) == 1 and denied[0].data is None
    assert result.output == {"error": "denied by governance gate", "function": "access"}
    requests = [m for m in branch.messages if isinstance(m, ActionRequest)]
    replies = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert len(requests) == len(replies) == 1
    assert requests[0].arguments == {"payload": {"path": "original"}}
    assert replies[0].output == result.output


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [False, True])
async def test_only_a_changed_binding_needs_a_second_decision(change):
    calls, proposals, stages = [], [], []
    replacement = {"payload": [True if change else 1]}

    async def observe(payload: list) -> str:
        """Record the value and type the tool sees."""
        calls.append((payload[0], type(payload[0])))
        return "done"

    def preprocess(_arguments):
        stages.append("processed")
        return replacement

    async def gate(action):
        if isinstance(action, ToolInvocation):
            proposals.append(type(action.arguments["payload"][0]))
            action.arguments["payload"].clear()
            if len(proposals) == 2:
                replacement["payload"].clear()
        return True

    branch = Branch()
    branch.register_tools([Tool(func_callable=observe, preprocessor=preprocess)])
    session = Session(default_branch=branch)
    session.gate(gate)
    result = await _act(branch, {"function": "observe", "arguments": {"payload": [1]}})

    assert proposals == ([int, bool] if change else [int])
    assert stages == ["processed"]
    assert calls == ([(True, bool)] if change else [(1, int)])
    assert result.output == "done"
    assert not session.observer.by_type(GateDenied)


@pytest.mark.asyncio
@pytest.mark.parametrize("early", [False, True])
async def test_lazy_tool_is_resolved_once_after_admission_and_defaults_are_checked(
    monkeypatch, early
):
    calls, proposals, resolutions = [], [], []

    def read(mode: str = "restricted") -> str:
        """Report the actual default."""
        calls.append(mode)
        return mode

    def resolve(_manager, name):
        resolutions.append(name)
        return Tool(func_callable=read)

    def gate(action):
        if isinstance(action, ToolInvocation):
            proposals.append(action.arguments)
            return not early and action.arguments.get("mode") != "restricted"
        return True

    branch = Branch()
    monkeypatch.setattr(type(branch._action_manager), "_resolve_plugin_tool", resolve)
    session = Session(default_branch=branch)
    session.gate(gate)
    result = await _act(branch, {"function": "read", "arguments": {}})

    assert resolutions == ([] if early else ["read"])
    assert proposals == ([{}] if early else [{}, {"mode": "restricted"}])
    assert calls == []
    assert result.output == {"error": "denied by governance gate", "function": "read"}
    assert len(session.observer.by_type(GateDenied)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["bind", "gate-removed", "default-changed", "invalid", "raised"])
async def test_unverifiable_or_refused_final_invocation_never_runs(cause):
    calls, proposals = [], []

    def inspect_value(value: str, mode: str = "read") -> str:
        """Observe the value and default."""
        calls.append((value, mode))
        return value

    def transform(_arguments):
        if cause == "bind":
            return {"other": "unbound"}
        if cause == "gate-removed":
            session.clear_gate()
        return {"value": "changed"}

    async def gate(action):
        if isinstance(action, ToolInvocation):
            proposals.append(action.arguments)
            if len(proposals) == 2:
                if cause == "default-changed":
                    inspect_value.__defaults__ = ("different",)
                elif cause == "invalid":
                    return "allow"
                elif cause == "raised":
                    raise RuntimeError("private reason")
        return True

    branch = Branch()
    branch.register_tools([Tool(func_callable=inspect_value, preprocessor=transform)])
    session = Session(default_branch=branch)
    session.gate(gate)
    result = await _act(branch, {"function": "inspect_value", "arguments": {"value": "initial"}})

    assert len(proposals) == (1 if cause in {"bind", "gate-removed"} else 2)
    assert calls == []
    denied = session.observer.by_type(GateDenied)
    assert len(denied) == 1 and denied[0].data is None
    assert result.output == {"error": "denied by governance gate", "function": "inspect_value"}
