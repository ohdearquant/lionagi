# Copyright (c) 2025-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Cancellation helpers for structured concurrency (anyio-backed)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import anyio

CancelScope = anyio.CancelScope
__all__ = (
    "CancelScope",
    "fail_after",
    "move_on_after",
)


@contextmanager
def fail_after(seconds: float | None) -> Iterator[CancelScope]:
    """Context manager that raises TimeoutError after seconds (None = no timeout, still cancellable)."""
    if seconds is None:
        # No timeout, but still cancellable by outer scopes
        with CancelScope() as scope:
            yield scope
        return
    with anyio.fail_after(seconds) as scope:
        yield scope


@contextmanager
def move_on_after(seconds: float | None) -> Iterator[CancelScope]:
    """Context manager that silently cancels after seconds; check scope.cancelled_caught on exit."""
    if seconds is None:
        # No timeout, but still cancellable by outer scopes
        with CancelScope() as scope:
            yield scope
        return
    with anyio.move_on_after(seconds) as scope:
        yield scope
