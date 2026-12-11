# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Prepare a session gate's view without changing tool admission."""

import inspect
from typing import Any


def _structural_copy(
    value: Any, memo: dict[int, Any] | None = None, *, subclasses: bool = False
) -> Any:
    """Copy built-in containers without invoking object copy hooks.

    With ``subclasses``, a ``dict``, ``list`` or ``tuple`` subclass (an ``OrderedDict``,
    a ``defaultdict``, a named tuple) is copied too, into the exact built-in type, in
    the order its own iteration gives. Without it, a subclass is returned as it is.
    """
    if subclasses:
        if not isinstance(value, (dict, list, tuple)):
            return value
    elif type(value) not in (dict, list, tuple):
        return value
    if memo is None:
        memo = {}
    key = id(value)
    if key in memo:
        return memo[key]
    if isinstance(value, dict):
        result: Any = {}
        memo[key] = result
        for item_key, item_value in value.items():
            result[item_key] = _structural_copy(item_value, memo, subclasses=subclasses)
        return result
    if isinstance(value, list):
        result = []
        memo[key] = result
        result.extend(_structural_copy(item, memo, subclasses=subclasses) for item in value)
        return result
    result = tuple(_structural_copy(item, memo, subclasses=subclasses) for item in value)
    # A tuple may have been reached again through a list during recursion.
    return memo.setdefault(key, result)


def gate_arguments(manager: Any, function: Any, arguments: dict) -> tuple[dict, dict]:
    """Return invocation arguments and an isolated, default-bound gate view.

    Unknown tools are not resolved here: plugin activation belongs to the
    action manager, after the session gate. Failed inspection or binding leaves
    the gate with the supplied arguments, as before.
    """
    # The invocation copies exact dicts, lists and tuples and keeps every other
    # object, a container subclass included, so the tool gets the caller's types.
    # The gate's view also copies container subclasses, into the built-in types,
    # so nothing the gate is shown is shared with what the tool runs. A later
    # change to a caller-owned subclass, or to the callable's own mutable default
    # object, still reaches the tool.
    invocation = _structural_copy(arguments)

    view = invocation
    try:
        tool = manager.registry.get(function)
        if tool is not None:
            signature = inspect.signature(tool.func_callable)
            bound = signature.bind(**invocation)
            bound.apply_defaults()
            view = {}
            for name, value in bound.arguments.items():
                kind = signature.parameters[name].kind
                if kind is inspect.Parameter.VAR_KEYWORD:
                    view.update(value)
                elif kind is not inspect.Parameter.VAR_POSITIONAL:
                    view[name] = value
    except Exception:
        view = invocation

    return invocation, _structural_copy(view, subclasses=True)
