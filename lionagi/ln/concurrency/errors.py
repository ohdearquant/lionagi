# Copyright (c) 2025-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Error/cancellation utilities with backend-agnostic behavior."""

from __future__ import annotations

import asyncio
import sys

import anyio

__all__ = (
    "cancelled_exc_classes",
    "get_cancelled_exc_class",
    "is_cancelled",
    "non_cancel_subgroup",
)


def cancelled_exc_classes() -> tuple[type[BaseException], ...]:
    """The cancellation exception types that can be named outside a running loop."""
    return (asyncio.CancelledError,)


def get_cancelled_exc_class() -> type[BaseException]:
    """Backend-specific cancellation exception type (asyncio.CancelledError or trio.Cancelled)."""
    return anyio.get_cancelled_exc_class()


def is_cancelled(exc: BaseException) -> bool:
    """True if exc is asyncio's or, once trio is imported, trio's cancellation exception."""
    if isinstance(exc, cancelled_exc_classes()):
        return True
    # trio's can only be raised once trio has been imported.
    trio = sys.modules.get("trio")
    return trio is not None and isinstance(exc, trio.Cancelled)


def non_cancel_subgroup(eg: BaseExceptionGroup) -> BaseExceptionGroup | None:
    """Non-cancellation sub-group of eg; None if all exceptions were cancellations."""
    _, rest = eg.split(anyio.get_cancelled_exc_class())
    return rest
