"""Enumerations across the package share ``lionagi.ln.types.Enum``."""

from __future__ import annotations


def test_message_fields_and_roles_read_from_their_enums():
    from lionagi.protocols.messages.base import (
        MESSAGE_FIELDS,
        MessageRole,
        validate_sender_recipient,
    )

    assert MESSAGE_FIELDS == [
        "created_at",
        "role",
        "content",
        "id",
        "sender",
        "recipient",
        "metadata",
    ]
    for role in ("system", "user", "assistant", "unset", "action"):
        assert validate_sender_recipient(role) is MessageRole(role)
