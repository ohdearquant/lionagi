# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Counting the calls running on a Branch, so that an overlap can be reported.

This module imports nothing from lionagi, so the Branch, the Session and the flow functions can
all import it at module level.
"""

from __future__ import annotations

import warnings
from collections.abc import AsyncIterator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lionagi.session.branch import Branch

_OVERLAP_WARNING = (
    "A chat started on a Branch while another was still running on it. lionagi 2.0.0 runs "
    "chats on one Branch one at a time; await the first call, or use a separate Branch for "
    "concurrent work."
)

# The counted calls the current context was entered from. A task started inside a call copies
# this, and can outlive the call, so an entry only makes a call nested while it is still
# counted. The Branch objects are compared, not their ids, so a Branch rebuilt from another's
# serialized form stays a separate Branch.
_COUNTED_CALLS: ContextVar[tuple[_IndependentCall, ...]] = ContextVar(
    "lionagi_branch_counted_calls", default=()
)


def _counts_calls(obj: object) -> bool:
    """Whether *obj* keeps a count of the calls running on it, as a Branch does."""
    return type(getattr(obj, "_running_calls", None)) is int


class _IndependentCall:
    """One call on a Branch, counted while it runs so that an overlap can be reported.

    lionagi 2.0.0 runs the independent calls on one Branch one at a time. Until then, an
    independent call that starts while another call is still running on the same Branch emits
    a ``FutureWarning`` that names the line which started it.

    Counted: ``chat``, ``chat_and_record``, ``communicate``, ``operate``, ``ReAct``, the
    streams ``run`` and ``ReActStream``, and a flow on the Branch its root operations run on.
    ``act`` is not counted, as the first call or as the second. A custom operation counts
    through the first of these it reaches. A counted method called while the current context
    is inside a running call on the same Branch is part of that call and never warns:
    ``chat_and_record`` reaching ``chat``, ``operate`` reaching ``communicate``, or an
    operation a flow dispatches. It is still counted until it ends, so if it outlives the
    call it was part of, a call started after that one ended overlaps it.

    A stream is one call from its first step until it is exhausted or closed. The consumer's
    loop body runs outside it, so a chat started there is a second call. A stream abandoned
    without being closed stays counted until it is finalized.

    A task started inside a counted call is part of that call only while the call runs. A
    call it makes on the same Branch after the counted call has ended is a call of its own.
    """

    __slots__ = ("_branch", "_counted", "_token")

    def __init__(self, branch: Branch) -> None:
        self._branch = branch
        self._counted = False
        self._token = None

    def _admit(self, stacklevel: int) -> None:
        branch = self._branch
        nested = any(held._counted and held._branch is branch for held in _COUNTED_CALLS.get())
        if not nested and branch._running_calls:
            warnings.warn(_OVERLAP_WARNING, FutureWarning, stacklevel=stacklevel + 1)
        branch._running_calls += 1
        self._counted = True

    def _inside(self) -> Any:
        return _COUNTED_CALLS.set((*_COUNTED_CALLS.get(), self))

    def __enter__(self) -> _IndependentCall:
        # Entered by the entry point itself, so stacklevel 3 is the line that called it.
        self._admit(3)
        self._token = self._inside()
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._token is not None:
            _COUNTED_CALLS.reset(self._token)
            self._token = None
        self.release()

    def open(self) -> None:
        """Count a stream at its first step; called from the stream's own body."""
        self._admit(3)

    async def step(self, stream: AsyncIterator[Any]) -> Any:
        """Take one step of ``stream`` inside this call."""
        token = self._inside() if self._counted else None
        try:
            return await stream.__anext__()
        finally:
            if token is not None:
                _COUNTED_CALLS.reset(token)

    def release(self) -> None:
        """End the call; a second release does nothing."""
        if self._counted:
            self._counted = False
            self._branch._running_calls -= 1
