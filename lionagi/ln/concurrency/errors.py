# Copyright (c) 2025-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a cancellation is, alone and inside an exception group."""

from __future__ import annotations

import asyncio

__all__ = (
    "get_cancelled_exc_class",
    "is_cancelled",
    "non_cancel_subgroup",
)


def get_cancelled_exc_class() -> type[BaseException]:
    """``asyncio.CancelledError``."""
    return asyncio.CancelledError


def is_cancelled(exc: BaseException) -> bool:
    """True if exc is a cancellation."""
    return isinstance(exc, asyncio.CancelledError)


def non_cancel_subgroup(eg: BaseExceptionGroup) -> BaseExceptionGroup | None:
    """Non-cancellation sub-group of eg; None if all exceptions were cancellations."""
    _, rest = eg.split(asyncio.CancelledError)
    return rest
