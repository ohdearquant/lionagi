# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""List conversion utilities with flattening, deduplication, and NA handling."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import Enum
from typing import Any

from pydantic import BaseModel
from pydantic_core import PydanticUndefinedType

from .types import UndefinedType, UnsetType

__all__ = ("to_list",)

_ABSENT = (type(None), UndefinedType, UnsetType, PydanticUndefinedType)
_BYTES = (str, bytes, bytearray)
# What is one item although it can be walked
_WHOLE = (*_BYTES, Mapping, BaseModel, Enum)
_TUPLE_SET = (tuple, set, frozenset)


def _equal(left: Any, right: Any) -> bool:
    """Whether two values are equal. Values that cannot be compared, two arrays for one, are not."""
    try:
        return left is right or bool(left == right)
    except (AttributeError, RecursionError, TypeError, ValueError):
        return False


def _is_among(value: Any, kept: list[Any]) -> bool:
    try:
        return value in kept
    except (AttributeError, RecursionError, TypeError, ValueError):
        return any(_equal(value, one) for one in kept)


def _unique(values: Iterable[Any]) -> list[Any]:
    """The first of each group of equal values, in order: looked up by its hash, or compared when it has none."""
    seen: set[Any] = set()
    compared: list[Any] = []
    out: list[Any] = []
    for value in values:
        try:
            if value in seen:
                continue
            seen.add(value)
        except (TypeError, ValueError):  # a view of memory that can be written to says ValueError
            if _is_among(value, compared):
                continue
            compared.append(value)
        out.append(value)
    return out


def _items(value: Any, use_values: bool) -> list[Any]:
    if isinstance(value, _ABSENT):
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, type) and issubclass(value, Enum):
        members = value.__members__.values()
        return [member.value for member in members] if use_values else list(members)
    if use_values and isinstance(value, _BYTES):
        return list(value)
    if use_values and isinstance(value, Mapping):
        return list(value.values())
    if isinstance(value, Iterable) and not isinstance(value, (*_BYTES, Mapping, BaseModel)):
        return list(value)
    return [value]


def _walked(items: list[Any], flatten: bool, dropna: bool, whole: tuple[type, ...]) -> list[Any]:
    out: list[Any] = []
    for item in items:
        if dropna and isinstance(item, _ABSENT):
            continue
        if isinstance(item, whole) or not isinstance(item, Iterable):
            out.append(item)
            continue
        inner = _walked(list(item), flatten, dropna, whole)
        if flatten:
            out.extend(inner)
        else:
            out.append(inner)
    return out


def to_list(
    input_: Any,
    /,
    *,
    flatten: bool = False,
    dropna: bool = False,
    unique: bool = False,
    use_values: bool = False,
    flatten_tuple_set: bool = False,
) -> list:
    """Convert any input to a list with optional flatten/dropna/unique/use_values transforms; raises ValueError if unique without flatten."""
    if unique and not flatten:
        raise ValueError("unique=True requires flatten=True")
    whole = _WHOLE if flatten_tuple_set else (*_WHOLE, *_TUPLE_SET)
    out = _walked(_items(input_, use_values), flatten, dropna, whole)
    return _unique(out) if unique else out
