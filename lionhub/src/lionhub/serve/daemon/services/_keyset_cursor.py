# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Opaque keyset cursors for the newest-first list routes.

A cursor names the last row of a page by a position that never changes for
that row (a start or creation time) and its id, together with the filters the
page was read under. The next page continues strictly after that pair, so rows
that change while a client pages through the list cannot shift an unread row
past it, as they can with an offset.
"""

from __future__ import annotations

import base64
import json
import math
from typing import Any

from lionagi._errors import ValidationError

__all__ = ("CURSOR_VERSION", "decode_cursor", "encode_cursor")

CURSOR_VERSION = 1


def encode_cursor(*, anchor: str, position: float, row_id: str, filters: list[Any]) -> str:
    """Encode the position of a page's last row as an opaque URL-safe string.

    ``anchor`` names the ordering column and becomes the payload key for
    ``position``; ``filters`` is the list the matching :func:`decode_cursor`
    call must be given again for the cursor to be accepted.
    """
    payload = {"v": CURSOR_VERSION, anchor: position, "id": row_id, "filters": filters}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str, *, anchor: str, filters: list[Any], what: str) -> tuple[float, str]:
    """Return the ``(position, id)`` a cursor continues after.

    Raises:
        ValidationError: ``Invalid {what} cursor`` for anything that is not a
            cursor :func:`encode_cursor` wrote for this list under these
            filters, including a position that is not a finite number.
    """
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
        if not isinstance(payload, dict) or payload.get("v") != CURSOR_VERSION:
            raise ValueError("unsupported version")
        if payload.get("filters") != filters:
            raise ValueError("filters changed")
        position = payload[anchor]
        row_id = payload["id"]
        if (
            isinstance(position, bool)
            or not isinstance(position, int | float)
            or not isinstance(row_id, str)
            or not row_id
        ):
            raise ValueError("invalid anchor")
        # json reads 1e999 as inf and accepts NaN and Infinity, and an integer
        # past the float range overflows the conversion. No row holds any of them.
        value = float(position)
        if not math.isfinite(value):
            raise ValueError("non-finite anchor")
        return value, row_id
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        # json.JSONDecodeError, binascii.Error and UnicodeDecodeError are ValueErrors.
        raise ValidationError(f"Invalid {what} cursor") from exc
