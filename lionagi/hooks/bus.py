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

from lionagi._removed import warn_removed
from lionagi.ln.concurrency import maybe_await
from lionagi.ln.types import Enum
from lionagi.session.signal import Signal

if TYPE_CHECKING:
    from lionagi.session.observer import SessionObserver

logger = logging.getLogger("lionagi.hooks")

_emitting_bus: ContextVar[HookBus | None] = ContextVar("emitting_hook_bus", default=None)


def _current_emitting_bus() -> HookBus | None:
    return _emitting_bus.get()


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

    # emitted in lionhub.orchestration.runs setup_agent_persist / teardown_persist
    SESSION_START = "session.start"
    SESSION_END = "session.end"
    BRANCH_CREATE = "branch.create"
    BRANCH_END = "branch.end"
    # emitted in operations/chat/chat.py and operations/run/run.py, bracketing
    # a session-bound iModel invocation/stream (see operations/_api_hooks.py)
    API_PRE_CALL = "api.pre_call"
    API_POST_CALL = "api.post_call"
    API_STREAM_CHUNK = "api.stream_chunk"
    TOOL_PRE = "tool.pre"  # emitted in operations/act/act.py before tool invocation
    TOOL_POST = "tool.post"  # emitted in operations/act/act.py on successful invocation
    TOOL_ERROR = "tool.error"  # emitted in operations/act/act.py on invocation error
    MESSAGE_ADD = "message.add"  # live: emitted in session/branch.py
    # deprecated compatibility vocabulary: no owner has supplied a payload
    # contract or production emit site (see docs/reference/agent-hooks.md)
    ARTIFACT_CREATED = "artifact.created"
    # emitted in operations/chat/chat.py and operations/run/run.py, immediately
    # before provider invocation / streaming begins, when a turn-origin token
    # is present on the operation context (see operations/_turn_origin.py)
    USER_PROMPT_SUBMIT = "prompt.submit"


# HookPoints with no production emit site. Registering a handler on one of
# these is accepted (the enum member is real) but never fires — DORMANT_POINTS
# is what turns that mismatch from silent into a warned one (see HookBus.on()).
DORMANT_POINTS = frozenset({HookPoint.ARTIFACT_CREATED})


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
        if point is HookPoint.API_STREAM_CHUNK:
            warn_removed("hook-chunk")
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
        """Fire handlers sequentially; exceptions logged, not propagated.

        A write the store refused in compatibility mode
        (``StateCompatibilityRefused``, from a handler or from the message retry
        flush before ``SESSION_END``) is the one exception raised: it ends the
        emit, so later handlers do not run, and the signal is recorded with the
        refusal first.
        """
        from lionagi._state_refusal import refusal_in  # noqa: PLC0415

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
                except Exception as exc:  # noqa: BLE001 — hook isolation invariant
                    if refusal_in(exc) is not None:
                        # A write the store refused in compatibility mode, alone or inside a
                        # group, stops the run instead of leaving it unpersisted (ADR-0128 D6).
                        raise
                    logger.exception("Hook failed: %s", point.value)
        except Exception as exc:
            refusal = refusal_in(exc)
            if refusal is None:
                raise
            await self._record(
                point, {**kwargs, "exception": f"{type(refusal).__name__}: {refusal}"}
            )
            raise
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
        record that it happened. A queue the store refuses in compatibility mode
        raises that refusal, once every queue has been flushed.
        """
        from lionagi._state_refusal import StateCompatibilityRefused  # noqa: PLC0415

        flushed = True
        refusal = None
        for retry_queue in getattr(self, "_message_retry_queues", {}).values():
            try:
                if not await retry_queue.flush_final():
                    flushed = False
            except StateCompatibilityRefused as exc:
                if refusal is None:
                    refusal = exc
                else:
                    # The first refusal is raised; each later one is logged, so none goes
                    # unreported.
                    logger.error("Message flush refused another queue: %s", exc)
        if refusal is not None:
            raise refusal
        return flushed


# ── Decorator for user-defined handlers ───────────────────────────────────────


def hook(point: HookPoint | str) -> Callable[[HookHandler], HookHandler]:
    """Tag a callable as a handler for *point* (registered at load time)."""
    point_enum = point if isinstance(point, HookPoint) else HookPoint(point)

    def _wrap(fn: HookHandler) -> HookHandler:
        fn.__lionagi_hook_point__ = point_enum  # type: ignore[attr-defined]
        return fn

    return _wrap
