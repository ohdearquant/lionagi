# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Prepare a session gate's view without changing tool admission."""

import inspect
import struct
from collections import OrderedDict
from typing import Any


def _structural_copy(value: Any, memo: dict[int, Any] | None = None) -> Any:
    """Copy dicts, lists and tuples, subclasses included, into the exact built-in types.

    The copy reads what each container stores through the base type's own iteration,
    never through an ``items``, ``__iter__`` or ``__getitem__`` a subclass overrides, and it
    invokes no copy hook. An ``OrderedDict`` keeps its order. Any other object is returned
    as it is.
    """
    if not isinstance(value, (dict, list, tuple)):
        return value
    if memo is None:
        memo = {}
    key = id(value)
    if key in memo:
        return memo[key]
    if isinstance(value, dict):
        result: Any = {}
        memo[key] = result
        # ``OrderedDict.items`` reads the entries in the mapping's current order, which
        # ``move_to_end`` can make differ from the insertion order ``dict.items`` reads.
        items = OrderedDict.items if isinstance(value, OrderedDict) else dict.items
        for item_key, item_value in items(value):
            result[item_key] = _structural_copy(item_value, memo)
        return result
    if isinstance(value, list):
        result = []
        memo[key] = result
        result.extend(_structural_copy(item, memo) for item in list.__iter__(value))
        return result
    result = tuple(_structural_copy(item, memo) for item in tuple.__iter__(value))
    # A tuple may have been reached again through a list during recursion.
    return memo.setdefault(key, result)


def _bound(target: Any, arguments: dict) -> dict:
    """Expose callable defaults and flatten **kwargs without changing the call."""
    signature = inspect.signature(target)
    bound = signature.bind(**arguments)
    bound.apply_defaults()
    view = {}
    for name, value in bound.arguments.items():
        kind = signature.parameters[name].kind
        if kind is inspect.Parameter.VAR_KEYWORD:
            view.update(value)
        elif kind is not inspect.Parameter.VAR_POSITIONAL:
            view[name] = value
    return view


def gate_arguments(manager: Any, function: Any, arguments: dict) -> tuple[dict, dict]:
    """Keep admission ahead of plugin activation, validators and tool hooks.

    An unavailable signature leaves the original proposal visible. The final
    check requires binding to succeed before the callable can run.
    """
    invocation = _structural_copy(arguments)
    try:
        tool = manager.registry.get(function)
        view = _bound(tool.func_callable, invocation) if tool is not None else invocation
    except Exception:
        view = invocation
    return invocation, _structural_copy(view)


def _binding_key(arguments: dict, opaque: list) -> tuple:
    """Compare isolated built-ins by type, value, order and container sharing.

    Avoid custom equality and hashing. Other Python objects retain their identity
    contract. Keep them alive while comparing so an id cannot be recycled.
    """
    seen = {}

    def key(value):
        kind = type(value)
        if kind is dict or kind is list or kind is tuple:
            index = id(value)
            if index in seen:
                return ("ref", seen[index])
            seen[index] = len(seen)
            if kind is dict:
                return (dict, tuple((key(k), key(v)) for k, v in value.items()))
            return (kind, tuple(key(item) for item in value))
        if kind is str or kind is bytes or kind is int or kind is bool or value is None:
            return (kind, value)
        if kind is float:
            return (float, struct.pack(">d", value))
        opaque.append(value)
        return ("object", id(value))

    return key(arguments)


def _final_check(branch, function, proposal):
    """Capture this admission before the gate can change its own argument view."""
    from lionagi.protocols.action.gate import GateResult
    from lionagi.session.control import ToolInvocation

    owner = branch._observer
    gate = getattr(owner, "_gate", None)
    branch_id = str(branch.id)
    manager = branch._action_manager
    try:
        registered = manager.registry.get(function)
        initial_target = registered.func_callable if registered is not None else None
    except (AttributeError, TypeError):
        initial_target = None
    opaque = []
    admitted = _binding_key(proposal, opaque)

    def same_policy():
        return branch._observer is owner and getattr(owner, "_gate", None) is gate

    async def refuse():
        result = GateResult(
            False,
            "session_gate",
            function,
            "authorize",
            "cannot verify final tool invocation",
            errored=True,
        )
        await owner._publish_gate_denial(result=result)

    async def check(target, arguments, transformed):
        try:
            # Detach rewritten containers before awaiting a stateful gate. No
            # hook, validator or plugin resolver is replayed here.
            invocation = _structural_copy(arguments)
            view = _structural_copy(_bound(target, invocation))
            final = _binding_key(view, opaque)
            reuse = target is initial_target and admitted == final and not (transformed and opaque)
        except Exception:
            return await refuse()
        if not same_policy():
            return await refuse()
        if not reuse:
            action = ToolInvocation(function=function, arguments=view, branch_id=branch_id)
            if not await branch.authorize(action):
                return None  # The Session already published the denial.
            # The callable's own defaults are live through the await. Never
            # invoke with a different binding, or ask the policy a third time.
            try:
                current = _structural_copy(_bound(target, invocation))
                stable = _binding_key(current, opaque) == final
            except Exception:
                stable = False
            if not stable or not same_policy():
                return await refuse()
        return invocation

    return check
