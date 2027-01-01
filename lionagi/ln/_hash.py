# Copyright (c) 2025 - 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

__all__ = ("hash_obj",)


def _frozen(item: Any) -> Any:
    """The same contents as something Python can hash. A dict and a set lose their order, and a kind is told from another."""
    if item is None or isinstance(item, str | int | float):
        return item
    if isinstance(item, BaseModel):
        return ("model", _frozen(item.model_dump()))
    if isinstance(item, dict):
        return ("dict", frozenset((key, _frozen(value)) for key, value in item.items()))
    if isinstance(item, frozenset | set):
        kind = "frozenset" if isinstance(item, frozenset) else "set"
        return (kind, frozenset(_frozen(one) for one in item))
    if isinstance(item, list | tuple):
        kind = "list" if isinstance(item, list) else "tuple"
        return (kind, tuple(_frozen(one) for one in item))
    if isinstance(item, memoryview):
        item = item.tobytes()
    return str(item)


def hash_obj(data: Any) -> int:
    """One int for equal contents, for a set or a dict of this process. It is no digest: for that, use `hashlib`.

    An object that is none of Python's containers and no pydantic model counts as its text.
    """
    try:
        return hash(_frozen(data))
    except (RecursionError, ValueError) as error:
        # pydantic says it with a ValueError, which has nothing but its text to be told by
        if isinstance(error, ValueError) and "Circular reference" not in str(error):
            raise
        raise TypeError(f"a {type(data).__name__} that holds itself has no hash") from error
