# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""One opt-in deadline for all work in a flow (ADR-0069, items 1 and 8)."""

from __future__ import annotations

import asyncio
import math
import time
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from functools import partial

from lionagi._errors import LionError
from lionagi._errors import TimeoutError as LionTimeoutError
from lionagi.ln.concurrency import CancelScope
from lionagi.service._admission_notice import _flow_observer
from lionhub.orchestration.job import classify_exception


def _current_time() -> float:
    """Read the same loop clock in tasks and in timer callbacks, which have no task."""
    return asyncio.get_running_loop().time()


def _validate_grace(timeout, grace) -> None:
    if grace is None:
        return
    try:
        if type(grace) not in (float, int) or not math.isfinite(grace) or grace < 0:
            raise ValueError("--deadline-grace must be finite and nonnegative.")
        if type(timeout) not in (int, float) or timeout <= 0 or not math.isfinite(timeout + grace):
            raise ValueError("--deadline-grace requires a positive --timeout.")
    except OverflowError:
        raise ValueError("The flow timeout and grace must have a finite sum.") from None


class _FlowDeadlineError(LionError):
    """An operation or checkpoint failed, even if cleanup lasted until the cutoff."""


class _Late(asyncio.CancelledError):
    """The clock beat the timer callback, or a task suppressed cancellation."""


def _provider_timeout(error):
    if isinstance(error, (TimeoutError, LionTimeoutError)):
        return True
    if error is None:
        return False
    from httpx import TimeoutException

    return isinstance(error, TimeoutException)


class _Attempt:
    """One row per attempted call, never per chunk. No request or reply data."""

    def __init__(self, run, kind, operation):
        run.check()
        self.run = run
        self.watch = None
        self.total = None
        self.retryable = False
        self.row = run.record(kind, operation)
        if kind in ("stream", "provider"):
            run.errors.discard(operation)
        run.active.add(self)

    def limit(self, error=None):
        # On cancellation the outer watchdog may already have fired, while
        # the provider is still closing. The total wins a tie with silence.
        if self.row["limit"] is not None:
            return self.row["limit"]
        if self.watch:
            scope, reason = self.watch
            if scope.cancel_called and scope.deadline < self.run.cutoff:
                return reason
        if self.total and self.total.cancel_called and self.total.deadline < self.run.cutoff:
            return "run_timeout"
        if self.row["kind"] != "assignment" and _provider_timeout(error):
            return "provider_limit"
        return None

    def permanent_failure(self):
        return (
            self.row["kind"] in ("stream", "provider", "command")
            and self.row["outcome"] == "failed"
            and not (self.retryable and self.row["limit"] == "first_output")
        )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        run = self.run
        if exc is None:
            run.check()
        elif isinstance(exc, Exception):
            # Freeze the decision without replacing the exception with _Late.
            run.stop_if_due()
        if run.stopped is not None or run.closed:
            return
        run.active.discard(self)
        reason = self.limit(exc)
        if reason:
            self.row.update(outcome="failed", limit=reason)
        elif isinstance(exc, Exception):
            self.row["outcome"] = "failed"
        elif exc is None and self.row["outcome"] == "unknown":
            self.row["outcome"] = "completed"
        if self.permanent_failure():
            run.errors.add(self.row["operation"])


class _Deadline:
    def __init__(self, timeout, grace, scope):
        self.start = _current_time()
        self.deadline = self.start + timeout
        self.cutoff = self.deadline + grace
        self.scope = scope
        self.timer = self.writer = self.stopped = None
        self.phase = "setup"
        self.active = set()
        self.attempts = []
        self.counts = Counter()
        self.failed = self.closed = False
        self.errors = set()
        self.report = dict(timeout=timeout, grace=grace, attempts=self.attempts)
        self.commands = {}
        self.unlaunched = {}
        self.saves = {}

    def record(self, kind, operation, *, phase=None, limit=None):
        self.counts[operation, kind] += 1
        row = dict(
            phase=phase or self.phase,
            operation=operation,
            kind=kind,
            attempt=self.counts[operation, kind],
            outcome="unknown",
            limit=limit,
        )
        self.attempts.append(row)
        return row

    def arm(self):
        remaining = self.cutoff - _current_time()
        if remaining > 0:
            self.timer = asyncio.get_running_loop().call_later(remaining, self.arm)
        else:
            self.expire()

    def expire(self):
        if self.stopped is not None:
            return
        self.stopped = _current_time()
        for attempt in self.active:
            reason = attempt.limit()
            if reason:
                attempt.row.update(outcome="failed", limit=reason)
            elif attempt.row["outcome"] == "unknown":
                attempt.row["limit"] = "B"
        self.failed = (
            self.failed or bool(self.errors) or any(a.permanent_failure() for a in self.active)
        )
        # Observer writes are ordinary asyncio tasks outside the anyio scope.
        # A sibling's known storage failure still wins over an unsettled call.
        phase = self.phase
        for operation, task in self.saves.items():
            if task.done():
                if not task.cancelled() and task.exception() is not None:
                    self.failed = True
                continue
            if not self.active:
                phase = "result_save"
            self.record("save", operation, phase="result_save", limit="B")
            task.cancel()
        if not any(r["limit"] == "B" for r in self.attempts):
            self.record("phase", phase, phase=phase, limit="B")
        self.report.update(
            limit="B",
            phase=phase,
            attempts=[r.copy() for r in self.attempts],
            decided_at=time.time(),
            decision_seconds=self.stopped - self.start,
        )
        self.scope.cancel()

    def stop_if_due(self) -> bool:
        if not self.closed and self.stopped is None and _current_time() >= self.cutoff:
            self.expire()
        return self.closed or self.stopped is not None

    def check(self):
        if self.stop_if_due():
            raise _Late

    def enter(self, phase):
        self.check()
        self.phase = phase

    @contextmanager
    def assignment(self, operation):
        token = _flow_observer.set(partial(_Attempt, self, operation=operation))
        try:
            with _Attempt(self, "assignment", operation) as attempt:
                yield attempt.row
                self.check()
                self.errors.discard(operation)
        finally:
            _flow_observer.reset(token)

    async def invoke(self, op):
        from lionagi.protocols.types import EventStatus

        with self.assignment(str(op.id)) as row:
            # This is the last point at which we can prove no launch.
            self.unlaunched.pop(op.id, None)
            await op.invoke()
            self.check()
            if op.execution.status == EventStatus.FAILED:
                self.failed = True
                row["outcome"] = "failed"
            elif op.execution.status != EventStatus.COMPLETED:
                row["outcome"] = "cancelled"

    async def finish(self, env, error):
        external = error is not None and classify_exception(error) in ("aborted", "cancelled")
        if external:
            self.report["external_stop"] = type(error).__name__
        self.report.setdefault("phase", self.phase)
        if self.stopped is None and isinstance(error, LionTimeoutError):
            self.report["limit"] = "admission"
        env._run_manifest["flow_deadline"] = self.report
        if self.writer is not None:
            with CancelScope(shield=True):
                try:
                    await self.writer.finish_deadline(self)
                except Exception as exc:
                    self.report["checkpoint"] = "unconfirmed"
                    if external:
                        return
                    raise _FlowDeadlineError(
                        "Could not confirm the final flow checkpoint. Do not rely on it for resume."
                    ) from exc
        if self.stopped is None or external:
            return
        if error is not None:
            if not isinstance(error, Exception):
                return  # A process-level interruption is already propagating.
            raise _FlowDeadlineError(
                "Flow failed while stopping at the deadline cutoff."
            ) from error
        if self.failed:
            raise _FlowDeadlineError("A flow operation failed before the deadline cutoff.")
        message = "Flow reached the deadline cutoff."
        if self.report.get("checkpoint") == "confirmed":
            message += " Explicit resume may repeat external effects."
        else:
            message += " No resumable checkpoint was confirmed."
        raise LionTimeoutError(message)


@asynccontextmanager
async def _bounded_flow(env, timeout, grace):
    """Decide on the event loop. Shutdown and terminal recording may take longer."""
    scope = CancelScope()
    run = _Deadline(timeout, grace, scope)
    env._flow_wait = run
    error = None
    try:
        with scope:
            run.arm()
            try:
                run.check()
                yield run
                run.check()
            finally:
                if run.timer is not None:
                    run.timer.cancel()
                run.stop_if_due()
    except _Late:
        pass
    except BaseException as exc:
        error = exc
        if run.stopped is None or not isinstance(exc, Exception):
            raise
    finally:
        run.closed = True
        try:
            await run.finish(env, error)
        finally:
            run.writer = None
            run.saves = {}
            del env._flow_wait
