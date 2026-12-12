# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Prepare a session gate's view without changing tool admission."""

import inspect
import logging
import struct
from collections import OrderedDict
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from pathlib import PosixPath, PurePosixPath, PureWindowsPath, WindowsPath
from types import MemberDescriptorType
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel

_logger = logging.getLogger(__name__)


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


class _UnverifiableArgumentError(TypeError):
    """Only the outer parameter and the unsupported type identify the problem."""


def _binding_key(arguments: dict) -> tuple:
    """Capture stored values, preserving order, sharing and cycles without serializers.

    Pydantic fields and extras participate. Private attributes and computed fields
    do not, even when a computed property has already cached its value.
    """
    seen = {}

    def key(value, name):
        kind = type(value)
        if kind is str or kind is bytes or kind is int or kind is bool or value is None:
            return (kind, value)
        if kind is float:
            return (float, struct.pack(">d", value))
        if kind is complex:
            return (complex, struct.pack(">dd", value.real, value.imag))
        if kind is object:  # A stateless default sentinel. The compared views keep it alive.
            return (object, id(value))
        if kind is range:
            return (range, value.start, value.stop, value.step)
        if kind is Decimal:
            return (Decimal, value.as_tuple())
        if kind is Fraction:
            return (Fraction, value.numerator, value.denominator)
        if kind is UUID:
            return (UUID, value.int, value.is_safe.name)
        if kind is date or kind is timedelta:
            return (kind, value)
        if kind is datetime or kind is time:
            # Native equality can ignore fold and normalize away a zone difference.
            day = value.date() if kind is datetime else None
            return (
                kind,
                day,
                value.hour,
                value.minute,
                value.second,
                value.microsecond,
                value.fold,
                key(value.tzinfo, name),
            )
        if kind is timezone:
            return (timezone, value.utcoffset(None), value.tzname(None))
        if kind is ZoneInfo:
            return (ZoneInfo, value.key)
        if any(kind is cls for cls in (PurePosixPath, PureWindowsPath, PosixPath, WindowsPath)):
            return (kind, value.parts)
        if issubclass(kind, Enum):
            return (id(kind), object.__getattribute__(value, "_name_"))

        index = id(value)
        if index in seen:
            return ("ref", seen[index])
        seen[index] = len(seen)
        if kind is dict:
            return (dict, tuple((key(k, name), key(v, name)) for k, v in value.items()))
        if kind is list or kind is tuple:
            return (kind, tuple(key(item, name) for item in value))
        if kind is set or kind is frozenset:
            return (kind, frozenset(key(item, name) for item in value))
        if kind is bytearray:
            return (kind, bytes(value))
        if kind is memoryview:
            return (
                kind,
                value.format,
                value.shape,
                value.strides,
                value.suboffsets,
                value.readonly,
                value.tobytes(),
            )
        if issubclass(kind, BaseModel):
            stored = object.__getattribute__(value, "__dict__")
            extra = object.__getattribute__(value, "__pydantic_extra__")
            declared = type.__getattribute__(kind, "model_fields")
            data = tuple((k, key(stored[k], name)) for k in declared if k in stored)
            return (id(kind), data, key(extra, name))
        if is_dataclass(kind):

            def stored_field(field):
                raw = inspect.getattr_static(value, field.name)
                if type(raw) is MemberDescriptorType:  # A slots=True field.
                    raw = object.__getattribute__(value, field.name)
                return (field.name, key(raw, name))

            return (id(kind), tuple(stored_field(field) for field in fields(kind)))
        raise _UnverifiableArgumentError(name, type.__getattribute__(kind, "__name__"))

    return tuple((key(k, k), key(v, k)) for k, v in arguments.items())


async def _final_check(branch, function, proposal):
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

    def same_policy():
        return branch._observer is owner and getattr(owner, "_gate", None) is gate

    async def refuse(cause=None):
        reason = "cannot verify final tool invocation"
        if type(cause) is _UnverifiableArgumentError:
            name, kind = cause.args
            name = name if type(name) is str and name.isidentifier() else "<argument>"
            kind = kind if type(kind) is str and kind.isidentifier() else "<type>"
            reason += f" (argument {name}, type {kind})"
        elif cause is not None:
            reason += f" ({type(cause).__name__})"
        if cause is not None:
            _logger.warning("%s", reason)
        result = GateResult(
            False,
            "session_gate",
            function,
            "authorize",
            reason,
            errored=True,
        )
        await owner._publish_gate_denial(result=result)

    try:
        # Keep the original shared leaves, detached from edits to the gate's own
        # container view. Replacing a value can be authorized; mutating it cannot.
        original = _structural_copy(proposal)
        admitted = _binding_key(original)
    except Exception as exc:
        return await refuse(exc)

    async def check(target, arguments):
        try:
            # Detach rewritten containers before awaiting a stateful gate. No
            # hook, validator or plugin resolver is replayed here.
            invocation = _structural_copy(arguments)
            view = _structural_copy(_bound(target, invocation))
            final = _binding_key(view)
            stable = _binding_key(original) == admitted
            reuse = target is initial_target and admitted == final
        except Exception as exc:
            return await refuse(exc)
        if not stable or not same_policy():
            return await refuse()
        if not reuse:
            action = ToolInvocation(function=function, arguments=view, branch_id=branch_id)
            if not await branch.authorize(action):
                return None  # The Session already published the denial.
            # The callable's own defaults are live through the await. Never
            # invoke with a different binding, or ask the policy a third time.
            try:
                current = _structural_copy(_bound(target, invocation))
                stable = _binding_key(current) == final
            except Exception as exc:
                return await refuse(exc)
            if not stable or not same_policy():
                return await refuse()
        return invocation

    return check
