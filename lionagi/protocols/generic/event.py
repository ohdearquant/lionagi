# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import contextlib
from enum import Enum as _Enum
from typing import Any

from lionagi import ln
from lionagi.ln import to_dict
from lionagi.ln.types import Unset, UnsetType, not_sentinel

__all__ = (
    "EventStatus",
    "Execution",
)


_SIMPLE_TYPE = (str, bytes, bytearray, int, float, type(None), _Enum)


class EventStatus(str, ln.types.Enum):
    """Status states for event execution lifecycle."""

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    ABORTED = "aborted"


# How many groups inside each other are written with their members. `ln.json_dumps` refuses what is nested some hundreds
# of levels deep, and past Python's recursion limit no record would be written at all.
_MAX_GROUPS = 100


def _written(error: BaseException, groups: int = _MAX_GROUPS) -> dict[str, Any]:
    """The name and the message of an error, and those of the errors in a group. Of a group in too many others the
    number of its members is written."""
    written: dict[str, Any] = {"error": type(error).__name__, "message": str(error)}
    if isinstance(error, BaseExceptionGroup):
        if groups:
            written["exceptions"] = [_written(one, groups - 1) for one in error.exceptions]
        else:
            written["nested_count"] = len(error.exceptions)
    return written


class Execution:
    """Mutable execution state for an event (status, duration, response, error)."""

    __slots__ = ("status", "duration", "response", "error", "retryable")

    def __init__(
        self,
        duration: float | None | UnsetType = Unset,
        response: Any = None,
        status: EventStatus = EventStatus.PENDING,
        error: str | BaseException | None = None,
        retryable: bool | None | UnsetType = Unset,
    ) -> None:
        self.status = status
        self.duration = duration
        self.response = response
        self.error = error
        self.retryable = retryable

    def __str__(self) -> str:
        dur = self.duration if not_sentinel(self.duration) else "<unset>"
        retry = self.retryable if not_sentinel(self.retryable) else "<unset>"
        return (
            f"Execution(status={self.status.value}, duration={dur}, "
            f"response={self.response}, error={self.error}, "
            f"retryable={retry})"
        )

    def to_dict(self) -> dict:
        res_ = Unset
        json_serializable = True

        if not isinstance(self.response, _SIMPLE_TYPE):
            json_serializable = False
            try:
                ln.json_dumps(self.response)
                res_ = self.response
                json_serializable = True
            except Exception:
                with contextlib.suppress(Exception):
                    d_ = to_dict(
                        self.response,
                        recursive=True,
                        recursive_python_only=False,
                        use_enum_values=True,
                    )
                    ln.json_dumps(d_)
                    res_ = d_
                    json_serializable = True

        if res_ is Unset and not json_serializable:
            res_ = "<unserializable>"

        return {
            "status": self.status.value,
            "duration": self.duration if not_sentinel(self.duration) else None,
            "response": res_ if not_sentinel(res_) else self.response,
            "error": _written(self.error) if isinstance(self.error, BaseException) else self.error,
            "retryable": self.retryable if not_sentinel(self.retryable) else None,
        }
