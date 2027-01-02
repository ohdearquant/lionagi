# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypeAlias
from uuid import UUID

from pydantic import BaseModel

from lionagi.ln import to_dict
from lionagi.ln.types import Enum

from ..generic.element import ID, Element, _is_observable

__all__ = (
    "MessageRole",
    "MESSAGE_FIELDS",
    "validate_sender_recipient",
    "serialize_sender_recipient",
)


class MessageRole(str, Enum):
    """Predefined roles for conversation participants or message semantics."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    UNSET = "unset"
    ACTION = "action"


SenderRecipient: TypeAlias = MessageRole | str | UUID
"""Sender/recipient: a UUID, string ID, or MessageRole enum value."""


MESSAGE_FIELDS = ["created_at", "role", "content", "id", "sender", "recipient", "metadata"]


def validate_sender_recipient(value: Any, /) -> SenderRecipient:
    """Normalize a sender/recipient to MessageRole, UUID, or string; raises ValueError if unrecognized."""
    if isinstance(value, MessageRole):
        return value

    if isinstance(value, UUID):
        return value

    if _is_observable(value):
        return value.id

    if value is None:
        return MessageRole.UNSET

    if value in MessageRole.allowed():
        return MessageRole(value)

    # Plain strings (user names, identifiers, etc): try to parse as ID, else keep as-is.
    if isinstance(value, str):
        try:
            return ID.get_id(value)
        except Exception:
            return value

    raise ValueError("Invalid sender or recipient")


def serialize_sender_recipient(value: Any) -> str | None:
    if not value:
        return None
    # Check instance types first before enum membership
    if isinstance(value, Element):
        return str(value.id)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, MessageRole):
        return value.value
    if isinstance(value, str):
        return value
    return str(value)


def _coerce_id_field(data: dict[str, Any], key: str) -> str | None:
    """Return data[key] coerced to str, leaving an absent or falsy value unchanged."""
    val = data.get(key)
    return str(val) if val else val


def _unwrap_action_data(data: dict[str, Any], nested_key: str) -> tuple[str, dict[str, Any]]:
    """Extract function and arguments from data, supporting a legacy nested-key wrapper."""
    inner = data[nested_key] if nested_key in data else data
    return _function_name(inner.get("function", "")), _arguments_of(inner.get("arguments"))


def _function_name(given: Any) -> str:
    if isinstance(given, Callable):
        given = given.__name__
    if hasattr(given, "function"):
        given = given.function
    if not isinstance(given, str):
        raise ValueError("Function must be a string or callable")
    return given


def _arguments_of(given: Any) -> dict[str, Any]:
    """The arguments of one call: a dict, an object with fields, or the JSON text of an object. A list of one of
    these is that one, and an empty one is no argument."""
    why = None
    try:
        read = _one_of(given)
        if isinstance(read, str):
            read = _one_of(to_dict(read, fuzzy_parse=True))
        if read is None:
            return {}
        if isinstance(read, Mapping | BaseModel) or not isinstance(read, Iterable):
            read = read if isinstance(read, dict) else to_dict(read)
    except Exception as e:  # noqa: BLE001  what is no JSON, and an object that does not say what it holds
        read, why = None, e
    if not isinstance(read, dict):
        raise ValueError("Arguments must be a dictionary") from why
    return read


def _one_of(given: Any) -> Any:
    if isinstance(given, list | tuple) and len(given) < 2:
        return given[0] if given else None
    return given


# File: lionagi/protocols/messages/base.py
