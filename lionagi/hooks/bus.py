# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""HookBus and HookPoint vocabulary for session lifecycle hooks."""

from __future__ import annotations

import logging
import warnings
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from pydantic import Field

from lionagi.ln.concurrency import maybe_await
from lionagi.ln.types import Enum
from lionagi.session.signal import Signal

if TYPE_CHECKING:
    from lionagi.session.observer import SessionObserver

logger = logging.getLogger("lionagi.hooks")

_emitting_bus: ContextVar[HookBus | None] = ContextVar("emitting_hook_bus", default=None)


__all__ = (
    "HookPoint",
    "HookBus",
    "HookSignal",
    "HookHandler",
    "StopHook",
    "hook",
    "DORMANT_POINTS",
)


class HookPoint(str, Enum):
    """Closed vocabulary of session lifecycle hook points (see docs/reference/agent-hooks.md)."""

    # lionagi emits none of these four: they are for a program that keeps sessions to emit
    SESSION_START = "session.start"
    SESSION_END = "session.end"
    BRANCH_CREATE = "branch.create"
    BRANCH_END = "branch.end"
    # emitted in conversation/_notices.py, before and after a model answers
    API_PRE_CALL = "api.pre_call"
    API_POST_CALL = "api.post_call"
    API_STREAM_CHUNK = "api.stream_chunk"  # never emitted: read what Branch.run yields
    TOOL_PRE = "tool.pre"  # emitted in operations/act/act.py before tool invocation
    TOOL_POST = "tool.post"  # emitted in operations/act/act.py on successful invocation
    TOOL_ERROR = "tool.error"  # emitted in operations/act/act.py on invocation error
    MESSAGE_ADD = "message.add"  # live: emitted in conversation/branch.py
    # deprecated compatibility vocabulary: no owner has supplied a payload
    # contract or production emit site (see docs/reference/agent-hooks.md)
    ARTIFACT_CREATED = "artifact.created"
    # emitted in conversation/_notices.py, before the model is asked what a caller submitted
    USER_PROMPT_SUBMIT = "prompt.submit"


# HookPoints with no production emit site. Registering a handler on one of
# these is accepted (the enum member is real) but never fires — DORMANT_POINTS
# is what turns that mismatch from silent into a warned one (see HookBus.on()).
DORMANT_POINTS = frozenset({HookPoint.ARTIFACT_CREATED, HookPoint.API_STREAM_CHUNK})


# HookPoints that propagate handler exceptions (rather than logging and
# swallowing them) so a guard can veto the action about to happen.
_BLOCKING_POINTS = frozenset({HookPoint.TOOL_PRE, HookPoint.USER_PROMPT_SUBMIT})


HookHandler = Callable[..., Awaitable[Any] | Any]


class StopHook(Exception):  # noqa: N818 — control-flow signal, not an error
    """Raised by a handler to skip remaining handlers on this point."""


class HookSignal(Signal):
    """A HookBus emission recorded on the observer transport."""

    point: HookPoint | None = None
    kwargs: dict[str, Any] = Field(default_factory=dict)


def _normalize_point(point: HookPoint | str) -> HookPoint:
    if isinstance(point, HookPoint):
        return point
    return HookPoint(point)  # raises ValueError for unknown values


class HookBus:
    """Per-session pub/sub bus for HookPoint events."""

    def __init__(self, observer: SessionObserver | None = None) -> None:
        self._handlers: dict[HookPoint, list[HookHandler]] = {}
        self._observer = observer

    def bind(self, observer: SessionObserver | None) -> HookBus:
        """Bind (or unbind) this bus to a session's observer. Returns self."""
        self._observer = observer
        return self

    async def _record(self, point: HookPoint, kwargs: dict[str, Any]) -> None:
        """Best-effort record onto the bound observer transport."""
        if self._observer is None:
            return
        try:
            # A store handle handed to a handler on an event reaches that handler, not the
            # transport record: left in, it would be retained on the observer's flow after the
            # run closes the handle, and serialized into a stored signal's payload.
            recorded = {name: value for name, value in kwargs.items() if name != "db"}
            await self._observer.emit(HookSignal(point=point, kwargs=recorded))
        except Exception:  # noqa: BLE001 — transport recording is best-effort
            logger.exception("HookSignal record failed: %s", point.value)

    def on(self, point: HookPoint | str, handler: HookHandler) -> None:
        point = _normalize_point(point)
        if point in DORMANT_POINTS:
            warnings.warn(
                f"Registering a handler on HookPoint.{point.name} ({point.value!r}), which has "
                "no production emit site — this handler will never fire. See "
                "docs/reference/agent-hooks.md for the current wiring status.",
                UserWarning,
                stacklevel=2,
            )
        self._handlers.setdefault(point, []).append(handler)

    def off(self, point: HookPoint | str, handler: HookHandler) -> None:
        point = _normalize_point(point)
        handlers = self._handlers.get(point, [])
        if handler in handlers:
            handlers.remove(handler)

    def handlers_for(self, point: HookPoint | str) -> list[HookHandler]:
        point = _normalize_point(point)
        return list(self._handlers.get(point, []))

    async def blocking_emit(self, point: HookPoint | str, /, **kwargs: Any) -> None:
        """Fire handlers, propagating exceptions (used for TOOL_PRE guards)."""
        point = _normalize_point(point)
        handlers = list(self._handlers.get(point, []))
        for handler in handlers:
            try:
                await maybe_await(handler(**kwargs))
            except StopHook:
                break
            except Exception as exc:
                await self._record(
                    point,
                    {
                        **kwargs,
                        "denied": True,
                        "exception": f"{type(exc).__name__}: {exc}",
                    },
                )
                raise
        await self._record(point, kwargs)

    async def emit(self, point: HookPoint | str, /, **kwargs: Any) -> None:
        """Fire handlers sequentially; exceptions logged, not propagated."""
        point = _normalize_point(point)
        if point in _BLOCKING_POINTS:
            await self.blocking_emit(point, **kwargs)
            return
        token = _emitting_bus.set(self)
        try:
            if point is HookPoint.SESSION_END:
                await self.flush_message_retries()
            handlers = list(self._handlers.get(point, []))
            for handler in handlers:
                try:
                    await maybe_await(handler(**kwargs))
                except StopHook:
                    break
                except Exception:  # noqa: BLE001 — hook isolation invariant
                    logger.exception("Hook failed: %s", point.value)
        finally:
            _emitting_bus.reset(token)
        # MESSAGE_ADD is represented on the signal bus by MessageAdded (emitted
        # directly via on_message_added); a redundant HookSignal here would
        # duplicate every message event on the observable stream.
        if point is not HookPoint.MESSAGE_ADD:
            await self._record(point, kwargs)

    async def flush_message_retries(self) -> bool:
        """Flush default message-hook retries before terminal lifecycle work.

        Returns whether every queue emptied. The queues report their own losses,
        so this is for a caller that can do something about it rather than the
        record that it happened.
        """
        queues = getattr(self, "_message_retry_queues", {}).values()
        return all([await queue.flush_final() for queue in queues])


# ── Decorator for user-defined handlers ───────────────────────────────────────


def hook(point: HookPoint | str) -> Callable[[HookHandler], HookHandler]:
    """Tag a callable as a handler for *point* (registered at load time)."""
    point_enum = point if isinstance(point, HookPoint) else HookPoint(point)

    def _wrap(fn: HookHandler) -> HookHandler:
        fn.__lionagi_hook_point__ = point_enum  # type: ignore[attr-defined]
        return fn

    return _wrap
