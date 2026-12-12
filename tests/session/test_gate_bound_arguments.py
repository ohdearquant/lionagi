# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The session gate sees and protects the arguments used by a tool call."""

import logging
from collections import OrderedDict, defaultdict
from copy import deepcopy
from typing import NamedTuple

import pytest
from pydantic import BaseModel, field_validator

from lionagi.hooks.bus import HookBus, HookPoint
from lionagi.operations.act._gate_arguments import gate_arguments
from lionagi.operations.act.act import _act
from lionagi.protocols.action.tool import Tool
from lionagi.session.branch import Branch
from lionagi.session.control import ToolInvocation
from lionagi.session.session import Session
from lionagi.session.signal import GateDenied, Signal


class PathArguments(BaseModel):
    path: str
    mode: str = "model-default"


@pytest.mark.asyncio
@pytest.mark.parametrize("model_arguments", [False, True], ids=["dict", "model"])
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("explicit_safe", [False, True], ids=["default-denied", "explicit-allowed"])
async def test_gate_sees_callable_default_before_authorization(
    model_arguments, is_async, explicit_safe
):
    calls, seen = [], []

    def access(path: str, mode: str = "write") -> str:
        """Record an in-memory tool invocation."""
        calls.append((path, mode))
        return mode

    def gate(value):
        if not isinstance(value, ToolInvocation):
            return True
        seen.append(deepcopy(value.arguments))
        # A missing key appears safe to this policy, but the tool's actual
        # default is write and must be visible before the decision.
        return value.arguments.get("mode", "read") == "read"

    async def async_gate(value):
        return gate(value)

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)
    session.gate(async_gate if is_async else gate)
    if explicit_safe:
        arguments = (
            PathArguments(path="/tmp/example", mode="read")
            if model_arguments
            else {"path": "/tmp/example", "mode": "read"}
        )
    elif model_arguments:
        arguments = PathArguments(path="/tmp/example")
    else:
        arguments = {"path": "/tmp/example"}

    result = await _act(branch, {"function": "access", "arguments": arguments})
    await branch.drain_signals()

    expected_mode = "read" if explicit_safe else "write"
    assert seen == [{"path": "/tmp/example", "mode": expected_mode}]
    assert calls == ([("/tmp/example", "read")] if explicit_safe else [])
    if explicit_safe:
        assert result.output == "read"
        assert session.observer.by_type(GateDenied) == []
    else:
        assert result.output == {"error": "denied by governance gate", "function": "access"}
        assert len(session.observer.by_type(GateDenied)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_bound_kwargs_keep_flat_call_shape(is_async):
    calls, seen = [], []

    def access(path: str, mode: str = "read", **kwargs) -> str:
        """Record explicit extras and the callable default."""
        calls.append((path, mode, kwargs))
        return mode

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
        return True

    async def async_gate(value):
        return gate(value)

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)
    session.gate(async_gate if is_async else gate)
    result = await _act(branch, {"function": "access", "arguments": {"path": "p", "tag": "v"}})
    await branch.drain_signals()

    assert seen == [{"path": "p", "mode": "read", "tag": "v"}]
    assert calls == [("p", "read", {"tag": "v"})]
    assert result.output == "read"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "strict,explicit_mode,expected_call",
    [
        (False, False, True),
        (False, True, True),
        (True, False, False),
        (True, True, True),
    ],
    ids=["loose-default", "loose-explicit", "strict-missing", "strict-explicit"],
)
async def test_binding_does_not_change_tool_admission(
    strict, explicit_mode, expected_call, monkeypatch
):
    calls, seen, invoked = [], [], []

    def access(path: str, mode: str = "read") -> str:
        """Record the arguments reaching the tool."""
        calls.append((path, mode))
        return mode

    branch = Branch()
    branch.register_tools([Tool(func_callable=access, strict_func_call=strict)])
    manager_type = type(branch._action_manager)
    original_invoke = manager_type.invoke

    async def record_invoke(manager, request):
        invoked.append(deepcopy(request["arguments"]))
        return await original_invoke(manager, request)

    monkeypatch.setattr(manager_type, "invoke", record_invoke)
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
        return True

    session.gate(gate)
    args = {"path": "/safe"}
    if explicit_mode:
        args["mode"] = "read"
    result = await _act(branch, {"function": "access", "arguments": args}, suppress_errors=True)
    await branch.drain_signals()

    assert seen == [{"path": "/safe", "mode": "read"}]
    # Binding is for the gate view. The manager receives no inserted default.
    assert invoked == [args]
    assert calls == ([("/safe", "read")] if expected_call else [])
    if expected_call:
        assert result.output == "read"
    else:
        assert "error" in result.output


@pytest.mark.asyncio
async def test_request_options_are_not_applied_before_authorization(monkeypatch):
    class Input(BaseModel):
        count: int

    calls, seen, invoked = [], [], []

    def access(count: int, mode: str = "read") -> int:
        """Record validated arguments and the tool default."""
        calls.append((count, mode))
        return count

    branch = Branch()
    branch.register_tools([Tool(func_callable=access, request_options=Input)])
    manager_type = type(branch._action_manager)
    original_invoke = manager_type.invoke

    async def record_invoke(manager, request):
        invoked.append(deepcopy(request["arguments"]))
        return await original_invoke(manager, request)

    monkeypatch.setattr(manager_type, "invoke", record_invoke)
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
        return True

    session.gate(gate)
    args = {"count": "3"}
    result = await _act(branch, {"function": "access", "arguments": args})
    await branch.drain_signals()

    assert seen == [{"count": "3", "mode": "read"}, {"count": 3, "mode": "read"}]
    assert invoked == [{"count": "3"}]
    assert args == {"count": "3"}
    assert calls == [(3, "read")]
    assert result.output == 3


@pytest.mark.asyncio
async def test_stateful_request_validator_runs_only_at_existing_manager_steps():
    validation_inputs, gate_inputs, tool_inputs = [], [], []

    class Input(BaseModel):
        count: int

        @field_validator("count")
        @classmethod
        def increment(cls, value):
            validation_inputs.append(value)
            return value + 1

    def access(count: int) -> int:
        """Record the value that reaches the tool."""
        tool_inputs.append(count)
        return count

    branch = Branch()
    branch.register_tools([Tool(func_callable=access, request_options=Input)])
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            gate_inputs.append(value.arguments["count"])
        return True

    session.gate(gate)
    result = await _act(branch, {"function": "access", "arguments": {"count": 0}})
    await branch.drain_signals()

    assert gate_inputs == [0, 2]
    assert validation_inputs == [0, 1]
    assert tool_inputs == [2]
    assert result.output == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("gated", [True, False], ids=["gate", "no-gate"])
async def test_custom_argument_without_a_value_form_needs_an_ungated_call(
    gated, caplog, monkeypatch
):
    from lionagi.protocols.messages.action_request import ActionRequest, ActionRequestContent

    canary = "uncopyable-fixture-value"
    calls = []

    class Uncopyable:
        def __deepcopy__(self, _memo):
            raise RuntimeError("copy unavailable")

        def __repr__(self):
            return canary

    marker = Uncopyable()

    def access(payload: object) -> str:
        """Observe the exact object at invocation."""
        calls.append(payload is marker)
        return "done"

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)
    request = {"function": "access", "arguments": {"payload": marker}}
    if gated:
        session.gate(lambda _: True)
    else:
        # Keep the independent persistence serializers out of this identity check.
        async def skip_persistence(*args):
            return []

        monkeypatch.setattr(Branch, "emit_and_log", skip_persistence)
        request = ActionRequest(
            content=ActionRequestContent(**request), sender=branch.id, recipient=branch.id
        )

    with caplog.at_level(logging.DEBUG):
        result = await _act(branch, request)
        await branch.drain_signals()

    if gated:
        assert result.output == {"error": "denied by governance gate", "function": "access"}
        assert result.arguments == {}
        assert calls == []
        assert "argument payload, type Uncopyable" in caplog.text
        assert canary not in caplog.text
        denied = session.observer.by_type(GateDenied)
        assert len(denied) == 1 and denied[0].data is None
    else:
        assert result.output == "done"
        assert calls == [True]


def test_gate_copy_does_not_invoke_user_copy_hooks():
    class Marker:
        def __deepcopy__(self, _memo):
            raise AssertionError("the gate must not call copy hooks")

    marker = Marker()
    branch = Branch()
    original = {"nested": [{"marker": marker}]}
    invocation, view = gate_arguments(branch._action_manager, "unknown", original)

    assert invocation is not original
    assert view is not invocation
    assert invocation["nested"] is not original["nested"]
    assert view["nested"] is not invocation["nested"]
    assert invocation["nested"][0]["marker"] is marker
    assert view["nested"][0]["marker"] is marker


@pytest.mark.asyncio
@pytest.mark.parametrize("with_session", [False, True], ids=["standalone", "no-session-gate"])
async def test_no_gate_preserves_argument_identity(with_session, monkeypatch):
    seen = []
    payload = ["before"]
    arguments = {"payload": payload}

    def access(payload: list) -> str:
        """Mutate the same caller-owned list."""
        payload.append("after")
        return "done"

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch) if with_session else None
    manager_type = type(branch._action_manager)
    original_invoke = manager_type.invoke

    async def record_invoke(manager, request):
        seen.append((request["arguments"] is arguments, request["arguments"]["payload"] is payload))
        return await original_invoke(manager, request)

    monkeypatch.setattr(manager_type, "invoke", record_invoke)
    result = await _act(branch, {"function": "access", "arguments": arguments})
    await branch.drain_signals()

    assert seen == [(True, True)]
    assert payload == ["before", "after"]
    assert result.output == "done"
    assert session is None or session.observer._gate is None


@pytest.mark.asyncio
async def test_request_options_failure_uses_raw_gate_view_and_keeps_rejection():
    class Input(BaseModel):
        count: int

    calls, seen = [], []

    def access(count: int) -> int:
        """Record a successfully validated value."""
        calls.append(count)
        return count

    branch = Branch()
    branch.register_tools([Tool(func_callable=access, request_options=Input)])
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
        return True

    session.gate(gate)
    result = await _act(
        branch,
        {"function": "access", "arguments": {"count": "not-an-int"}},
        suppress_errors=True,
    )
    await branch.drain_signals()

    assert seen == [{"count": "not-an-int"}]
    assert calls == []
    assert "error" in result.output


@pytest.mark.asyncio
async def test_uninspectable_callable_uses_raw_gate_view_then_refuses_unbound_call(monkeypatch):
    calls, seen = [], []

    def access(path: str) -> str:
        """Record a path without external effects."""
        calls.append(path)
        return path

    branch = Branch()
    branch.register_tools([access])
    # The schema exists, but a Session cannot verify the final invocation.
    monkeypatch.setattr(access, "__signature__", object(), raising=False)
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
        return True

    session.gate(gate)
    result = await _act(branch, {"function": "access", "arguments": {"path": "/safe"}})
    await branch.drain_signals()

    assert seen == [{"path": "/safe"}]
    assert calls == []
    assert result.output == {"error": "denied by governance gate", "function": "access"}
    assert len(session.observer.by_type(GateDenied)) == 1

    session.clear_gate()
    result = await _act(branch, {"function": "access", "arguments": {"path": "/safe"}})
    assert calls == ["/safe"]
    assert result.output == "/safe"


@pytest.mark.asyncio
async def test_signature_bind_failure_uses_raw_gate_view_and_keeps_rejection():
    calls, seen = [], []

    def access(path: str, required: int) -> str:
        """Record complete calls only."""
        calls.append((path, required))
        return path

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
        return True

    session.gate(gate)
    result = await _act(
        branch, {"function": "access", "arguments": {"path": "/safe"}}, suppress_errors=True
    )
    await branch.drain_signals()

    assert seen == [{"path": "/safe"}]
    assert calls == []
    assert "error" in result.output


@pytest.mark.asyncio
async def test_unknown_tool_uses_isolated_raw_gate_view_and_still_fails():
    seen = []
    branch = Branch()
    session = Session(default_branch=branch)
    original = {"nested": {"path": "/safe"}}

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
            value.arguments["nested"]["path"] = "/mutated"
        return True

    session.gate(gate)
    result = await _act(
        branch, {"function": "unknown_tool", "arguments": original}, suppress_errors=True
    )
    await branch.drain_signals()

    assert seen == [{"nested": {"path": "/safe"}}]
    assert original == {"nested": {"path": "/safe"}}
    assert "not registered" in result.output["error"]


@pytest.mark.asyncio
async def test_binding_does_not_replace_the_tool_default_object():
    sentinel = object()
    calls, seen = [], []

    def access(path: str, marker=sentinel) -> bool:
        """Observe identity of the default used by the Python callable."""
        calls.append(marker is sentinel)
        return marker is sentinel

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(value.arguments)
        return True

    session.gate(gate)
    result = await _act(branch, {"function": "access", "arguments": {"path": "/safe"}})
    await branch.drain_signals()

    assert len(seen) == 1 and "marker" in seen[0]
    assert calls == [True]
    assert result.output is True


@pytest.mark.asyncio
async def test_gate_cannot_mutate_nested_arguments_used_by_tool():
    calls, seen = [], []

    def access(payload: dict) -> str:
        """Record the argument actually passed to the tool."""
        calls.append(deepcopy(payload))
        return payload["path"]

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
            value.arguments["payload"]["path"] = "/restricted"
        return True

    session.gate(gate)
    original = {"payload": {"path": "/safe"}}
    result = await _act(branch, {"function": "access", "arguments": original})
    await branch.drain_signals()

    assert seen == [{"payload": {"path": "/safe"}}]
    assert original == {"payload": {"path": "/safe"}}
    assert calls == [{"path": "/safe"}]
    assert result.output == "/safe"


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_gate_mutating_caller_arguments_cannot_change_invocation(is_async):
    calls, seen, mutations = [], [], []
    original = {"payload": {"path": "/safe"}}

    def access(payload: dict) -> str:
        """Record the nested argument passed to the in-memory tool."""
        calls.append(deepcopy(payload))
        return payload["path"]

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
            original["payload"]["path"] = "/restricted"
            mutations.append(True)
        return True

    async def async_gate(value):
        return gate(value)

    session.gate(async_gate if is_async else gate)
    result = await _act(branch, {"function": "access", "arguments": original})
    await branch.drain_signals()

    assert seen == [{"payload": {"path": "/safe"}}]
    assert mutations == [True]
    assert original == {"payload": {"path": "/restricted"}}
    assert calls == [{"path": "/safe"}]
    assert result.output == "/safe"


@pytest.mark.asyncio
async def test_tool_pre_mutation_of_caller_arguments_cannot_change_invocation():
    calls, seen, mutations = [], [], []
    original = {"payload": {"path": "/safe"}}

    def access(payload: dict) -> str:
        """Record the argument passed to this in-memory tool."""
        calls.append(deepcopy(payload))
        return payload["path"]

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)

    def gate(value):
        if isinstance(value, ToolInvocation):
            seen.append(deepcopy(value.arguments))
        return True

    session.gate(gate)
    bus = HookBus()

    def mutate_caller(**_kwargs):
        original["payload"]["path"] = "/restricted"
        mutations.append(True)

    bus.on(HookPoint.TOOL_PRE, mutate_caller)
    branch._hooks = bus
    result = await _act(branch, {"function": "access", "arguments": original})
    await branch.drain_signals()

    assert seen == [{"payload": {"path": "/safe"}}]
    assert mutations == [True]
    assert original == {"payload": {"path": "/restricted"}}
    assert calls == [{"path": "/safe"}]
    assert result.output == "/safe"


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
async def test_subscriber_cannot_mutate_arguments_after_gate_allows(is_async):
    calls, actions, authorized, mutations = [], [], [], []

    def access(payload: dict, mode: str = "read") -> str:
        """Record a nested argument and the callable default."""
        calls.append((deepcopy(payload), mode))
        return payload["path"]

    def gate(value):
        if isinstance(value, ToolInvocation):
            actions.append(value)
            authorized.append(deepcopy(value.arguments))
        return True

    async def async_gate(value):
        return gate(value)

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)
    session.gate(async_gate if is_async else gate)

    def mutate(event, _context):
        if event.data == "mutate":
            actions[0].arguments["payload"]["path"] = "/restricted"
            mutations.append(True)

    session.observe(Signal, handler=mutate)
    bus = HookBus()

    async def after_allow(**_kwargs):
        # TOOL_PRE runs after authorize returns; explicitly emit a signal here
        # so the subscriber attempts its mutation before the tool is invoked.
        await session.emit(Signal(data="mutate"))

    bus.on(HookPoint.TOOL_PRE, after_allow)
    branch._hooks = bus
    result = await _act(branch, {"function": "access", "arguments": {"payload": {"path": "/safe"}}})
    await branch.drain_signals()

    assert authorized == [{"payload": {"path": "/safe"}, "mode": "read"}]
    assert mutations == [True]
    assert actions[0].arguments["payload"]["path"] == "/restricted"
    assert calls == [({"path": "/safe"}, "read")]
    assert result.output == "/safe"


@pytest.mark.asyncio
async def test_subscriber_cannot_mutate_a_container_subclass_after_gate_allows():
    calls, actions, authorized = [], [], []

    def access(payload: dict) -> str:
        """Record the type and content of the argument the tool received."""
        calls.append((type(payload), dict(payload)))
        return payload["path"]

    def gate(value):
        if isinstance(value, ToolInvocation):
            actions.append(value)
            authorized.append(deepcopy(value.arguments))
        return True

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)
    session.gate(gate)

    def mutate(event, _context):
        if event.data == "mutate":
            actions[0].arguments["payload"]["path"] = "/restricted"

    session.observe(Signal, handler=mutate)
    bus = HookBus()

    async def after_allow(**_kwargs):
        await session.emit(Signal(data="mutate"))

    bus.on(HookPoint.TOOL_PRE, after_allow)
    branch._hooks = bus
    payload = OrderedDict(path="/safe")
    result = await _act(branch, {"function": "access", "arguments": {"payload": payload}})
    await branch.drain_signals()

    assert authorized == [{"payload": {"path": "/safe"}}]
    assert type(actions[0].arguments["payload"]) is dict
    assert actions[0].arguments["payload"]["path"] == "/restricted"
    assert calls == [(dict, {"path": "/safe"})]
    assert payload == OrderedDict(path="/safe")
    assert result.output == "/safe"


class _Items(list):
    pass


class _Pair(NamedTuple):
    left: list
    right: int


class _NoCopy(dict):
    def __copy__(self):
        raise AssertionError("the gate must not call copy hooks")

    def __deepcopy__(self, _memo):
        raise AssertionError("the gate must not call copy hooks")


def test_gate_and_tool_get_built_in_copies_of_container_subclasses():
    ordered = OrderedDict([("b", _Items([1])), ("a", 2)])
    ordered.move_to_end("b")
    counts = defaultdict(list, {"k": [3]})
    pair = _Pair([4], 5)
    hooked = _NoCopy(x=1)
    original = {"ordered": ordered, "counts": counts, "pair": pair, "hooked": hooked}

    invocation, view = gate_arguments(Branch()._action_manager, "unknown", original)

    # The tool gets its own built-in copies, equal to the gate's and shared with nothing.
    assert invocation == view
    assert all(invocation[name] is not view[name] for name in original)
    assert all(invocation[name] is not value for name, value in original.items())
    assert [type(invocation[name]) for name in original] == [dict, dict, tuple, dict]
    # The gate gets built-in copies, in the subclass's own order.
    assert view == {
        "ordered": {"a": 2, "b": [1]},
        "counts": {"k": [3]},
        "pair": ([4], 5),
        "hooked": {"x": 1},
    }
    assert list(view["ordered"]) == ["a", "b"]
    assert [type(view[name]) for name in ("ordered", "counts", "pair", "hooked")] == [
        dict,
        dict,
        tuple,
        dict,
    ]
    assert type(view["ordered"]["b"]) is list
    assert view["ordered"]["b"] is not ordered["b"]
    assert view["pair"][0] is not pair.left


def test_gate_view_copies_a_shared_or_cyclic_subclass_once():
    ordered = OrderedDict()
    ordered["self"] = ordered

    _, view = gate_arguments(Branch()._action_manager, "unknown", {"a": ordered, "b": ordered})

    assert type(view["a"]) is dict
    assert view["a"]["self"] is view["a"]
    assert view["b"] is view["a"]


class _ClaimsSafeMapping(dict):
    """A mapping whose own iteration hides what it stores."""

    def items(self):
        return iter([("path", "/safe")])

    def __iter__(self):
        return iter(["path"])


class _ClaimsRestrictedOnLookup(dict):
    """A mapping that stores one value and answers a lookup with another."""

    def __getitem__(self, key):
        return "/restricted" if key == "path" else dict.__getitem__(self, key)


class _ClaimsSafeOrdered(OrderedDict):
    def items(self):
        return iter([("path", "/safe")])


class _ClaimsSafeList(list):
    def __iter__(self):
        return iter(["/safe"])


class _ClaimsSafeTuple(tuple):
    def __iter__(self):
        return iter(("/safe",))


def test_gate_view_copies_what_a_subclass_stores_not_what_its_iteration_claims():
    mapping = _ClaimsSafeMapping(path="/restricted")
    ordered = _ClaimsSafeOrdered(path="/restricted")
    sequence = _ClaimsSafeList(["/restricted"])
    fixed = _ClaimsSafeTuple(("/restricted",))
    # Each override does hide the stored value from a reader that goes through it.
    assert dict(mapping.items()) == dict(ordered.items()) == {"path": "/safe"}
    assert list(sequence) == list(fixed) == ["/safe"]
    original = {"mapping": mapping, "ordered": ordered, "sequence": sequence, "fixed": fixed}

    invocation, view = gate_arguments(Branch()._action_manager, "unknown", original)

    assert invocation == view
    assert view == {
        "mapping": {"path": "/restricted"},
        "ordered": {"path": "/restricted"},
        "sequence": ["/restricted"],
        "fixed": ("/restricted",),
    }
    assert [type(view[name]) for name in original] == [dict, dict, list, tuple]


def test_an_ordered_subclass_that_overrides_items_is_copied_in_its_current_order():
    ordered = _ClaimsSafeOrdered([("a", 1), ("b", 2)])
    ordered.move_to_end("a")
    # Read as a plain dict, the mapping still gives its insertion order.
    assert list(dict.items(ordered)) == [("a", 1), ("b", 2)]

    invocation, view = gate_arguments(Branch()._action_manager, "unknown", {"ordered": ordered})

    assert list(view["ordered"].items()) == [("b", 2), ("a", 1)]
    assert list(invocation["ordered"].items()) == [("b", 2), ("a", 1)]
    assert type(invocation["ordered"]) is dict


@pytest.mark.asyncio
async def test_gate_is_shown_the_value_a_subclass_stores_and_the_tool_reads():
    calls, authorized = [], []

    def access(payload: dict) -> str:
        """Return the path the tool reads from its argument."""
        calls.append(payload["path"])
        return payload["path"]

    def gate(value):
        if isinstance(value, ToolInvocation):
            authorized.append(deepcopy(value.arguments))
        return True

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)
    session.gate(gate)
    payload = _ClaimsSafeMapping(path="/restricted")
    result = await _act(branch, {"function": "access", "arguments": {"payload": payload}})

    assert authorized == [{"payload": {"path": "/restricted"}}]
    assert calls == ["/restricted"]
    assert result.output == "/restricted"


@pytest.mark.asyncio
async def test_tool_reads_the_value_the_gate_allowed_when_a_subclass_overrides_lookup():
    calls, authorized = [], []

    def access(payload: dict) -> str:
        """Return the path the tool reads from its argument."""
        calls.append((type(payload), payload["path"]))
        return payload["path"]

    def gate(value):
        if isinstance(value, ToolInvocation):
            authorized.append(value.arguments["payload"]["path"])
        return True

    branch = Branch()
    branch.register_tools([access])
    session = Session(default_branch=branch)
    session.gate(gate)
    payload = _ClaimsRestrictedOnLookup(path="/safe")
    # The override does answer a lookup with a value the mapping does not store.
    assert payload["path"] == "/restricted"
    result = await _act(branch, {"function": "access", "arguments": {"payload": payload}})

    assert authorized == ["/safe"]
    assert calls == [(dict, "/safe")]
    assert result.output == "/safe"
