# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Prepare a session gate's view without changing tool admission."""

import inspect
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


def gate_arguments(manager: Any, function: Any, arguments: dict) -> tuple[dict, dict]:
    """Return invocation arguments and an isolated, default-bound gate view.

    Unknown tools are not resolved here: plugin activation belongs to the
    action manager, after the session gate. Failed inspection or binding leaves
    the gate with the supplied arguments, as before.
    """
    # The tool and the gate each get their own copy of every dict, list and tuple,
    # container subclasses included, built from what each container stores. A subclass
    # reaches the tool as the exact built-in type, so the tool reads the values the
    # gate was shown whatever the subclass overrides, and nothing the gate is shown is
    # shared with what the tool runs. Other objects are shared. A later change to the
    # callable's own mutable default object still reaches the tool.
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

    return invocation, _structural_copy(view)
