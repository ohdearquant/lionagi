# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The Session decision must cover the arguments that reach the callable."""

import importlib
from dataclasses import dataclass
from functools import cached_property

import pytest
from pydantic import BaseModel, ConfigDict, PrivateAttr, computed_field, field_serializer

from lionagi.hooks.bus import HookBus, HookPoint
from lionagi.ln.concurrency import sleep
from lionagi.operations.act._gate_arguments import _binding_key
from lionagi.operations.act.act import _act
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.action.tool_hooks import ActionGovernanceDeniedError
from lionagi.protocols.messages import ActionRequest, ActionResponse
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.imodel import iModel
from lionagi.session.branch import Branch
from lionagi.session.control import ToolInvocation
from lionagi.session.session import Session
from lionagi.session.signal import GateDenied


def _branch():
    """Exercise tool dispatch without consulting the installed provider catalog."""
    endpoint = Endpoint(
        config={"name": "local", "provider": "stub", "endpoint": "chat", "auth_type": "none"}
    )
    return Branch(chat_model=iModel(endpoint=endpoint))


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

    branch = _branch()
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

    branch = _branch()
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

    branch = _branch()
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
async def test_unverifiable_or_refused_final_invocation_never_runs(cause, caplog):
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

    branch = _branch()
    branch.register_tools([Tool(func_callable=inspect_value, preprocessor=transform)])
    session = Session(default_branch=branch)
    session.gate(gate)
    result = await _act(branch, {"function": "inspect_value", "arguments": {"value": "initial"}})

    if cause == "bind":
        assert "cannot verify final tool invocation (TypeError)" in caplog.text
        assert "unbound" not in caplog.text
    assert len(proposals) == (1 if cause in {"bind", "gate-removed"} else 2)
    assert calls == []
    denied = session.observer.by_type(GateDenied)
    assert len(denied) == 1 and denied[0].data is None
    assert result.output == {"error": "denied by governance gate", "function": "inspect_value"}


@dataclass(slots=True)
class _Record:
    count: int


class _Request(BaseModel):
    model_config = ConfigDict(extra="allow")
    count: int


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["unchanged", "admission", "final"])
@pytest.mark.parametrize("form", ["bytearray", "set", "model", "extra", "dataclass"])
async def test_gate_checks_shared_values_at_both_decisions(window, form):
    payload = {
        "bytearray": bytearray(b"a"),
        "set": {1},
        "model": _Request(count=1),
        "extra": _Request(count=1, other=[1]),
        "dataclass": _Record(1),
    }[form]
    calls, decisions, changed = [], [], []

    def access(payload: object, mode: str = "read") -> str:
        """Run only with the authorized payload."""
        calls.append(payload)
        return mode

    def mutate():
        if form == "bytearray":
            payload[0] += 1
        elif form == "set":
            payload.add(2)
        elif form == "extra":
            payload.other.append(2)
        else:
            payload.count += 1
        changed.append(True)

    async def gate(action):
        if isinstance(action, ToolInvocation):
            decisions.append(action.arguments["mode"])
            if len(decisions) == 2:
                await sleep(0)
                mutate()
        return True

    def rewrite(args):
        return {**args, "mode": "write"} if window == "final" else args

    branch = _branch()
    branch.register_tools([Tool(func_callable=access, preprocessor=rewrite)])
    session = Session(default_branch=branch)
    session.gate(gate)
    if window == "admission":
        bus = HookBus()
        bus.on(HookPoint.TOOL_PRE, lambda **kw: mutate())
        branch._hooks = bus

    result = await _act(branch, {"function": "access", "arguments": {"payload": payload}})
    await branch.drain_signals()

    assert decisions == (["read", "write"] if window == "final" else ["read"])
    if window == "unchanged":
        assert calls == [payload] and calls[0] is payload
        assert result.output == "read"
        assert not session.observer.by_type(GateDenied)
        if form == "bytearray":
            entries = [
                log.content for log in branch.logs if log.content.get("function") == "access"
            ]
            assert len(entries) == 1
            assert entries[0]["arguments"] == "<unserializable>"
            assert entries[0]["execution"]["response"] == "read"
            assert [m.output for m in branch.messages if isinstance(m, ActionResponse)] == ["read"]
    else:
        assert changed == [True]
        assert not calls
        assert result.output == {"error": "denied by governance gate", "function": "access"}
        denied = session.observer.by_type(GateDenied)
        assert len(denied) == 1 and denied[0].data is None


@pytest.mark.asyncio
async def test_a_rewrite_to_an_unverifiable_value_is_refused(caplog):
    calls = []

    class Custom:
        pass

    def access(payload: object):
        """Record any invocation."""
        calls.append(payload)

    branch = _branch()
    branch.register_tools(
        [Tool(func_callable=access, preprocessor=lambda _: {"payload": Custom()})]
    )
    session = Session(default_branch=branch)
    session.gate(lambda _: True)
    result = await _act(branch, {"function": "access", "arguments": {"payload": 1}})

    assert not calls
    assert result.output["error"] == "denied by governance gate"
    assert "argument payload, type Custom" in caplog.text
    assert len(session.observer.by_type(GateDenied)) == 1


def test_binding_snapshot_reads_storage_without_copy_comparison_or_serialization_hooks():
    used = []

    class Model(BaseModel):
        count: int

        _private: int = PrivateAttr(default=1)

        @computed_field
        @cached_property
        def label(self) -> str:
            used.append("computed")
            return "example"

        @field_serializer("count")
        def render(self, count):
            used.append("serializer")
            return count

        def __eq__(self, other):
            used.append("comparison")
            return True

    @dataclass
    class Record:
        model: Model

        def __deepcopy__(self, memo):
            used.append("copy")
            return self

    record = Record(Model(count=1))
    args = {"record": record, "again": record}
    initial = _binding_key(args)
    assert used == []
    assert record.model.label == "example"
    used.clear()
    record.model._private = 2
    assert initial == _binding_key(args)
    record.model.count = 2
    assert initial != _binding_key(args)
    assert used == []


def test_binding_snapshot_distinguishes_values_and_terminates_on_cycles():
    from datetime import datetime
    from decimal import Decimal
    from enum import Enum
    from fractions import Fraction
    from pathlib import PureWindowsPath
    from uuid import UUID

    class Choice(str, Enum):
        FIRST = "first"
        SECOND = "second"

    content = bytearray(b"a")
    args = {
        "values": [
            1j,
            Decimal("1.0"),
            Fraction(1, 3),
            UUID(int=1),
            range(5),
            PureWindowsPath("a"),
            frozenset({Choice.FIRST}),
            datetime(2026, 1, 1),
            memoryview(content),
        ]
    }
    args["values"].append(args)
    before = _binding_key(args)
    assert before == _binding_key(args)
    content[0] += 1
    assert before != _binding_key(args)
    content[0] -= 1
    args["values"][6] = frozenset({Choice.SECOND})
    assert before != _binding_key(args)
