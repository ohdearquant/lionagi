# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Scheduler engine — in-process asyncio tick loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sqlite3
import time
import uuid
from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lionagi.ln import coerce_created_at, short_id
from lionagi.ln.concurrency import ExceptionGroup, current_time
from lionagi.ln.concurrency import sleep as _sleep
from lionagi.ln.concurrency.errors import shield_quietly
from lionhub.orchestration._invocation_terminal import (
    OPERATOR_CANCEL_REASONS,
    operator_cancel_evidence,
    operator_cancel_mark_evidence,
    row_ended_at,
)
from lionhub.orchestration.schedule.action_validation import validate_launch_fields
from lionhub.orchestration.schedule.execution_root import (
    SchedulerCwdInheritRefusedError,
    _is_usable_execution_root,
    _resolve_action_cwd,
)
from lionhub.orchestration.schedule.parsing import (
    _MAX_CHAIN_DEPTH,
    _chain_action_with_usable_selected_kind,
    _merge_chain_action,
)
from lionhub.orchestration.schedule.timing import (
    ScheduleTimezone,  # noqa: F401
    resolve_github_poll_cadence_seconds,
    resolve_merged_poll_page_limit,
    resolve_schedule_cadence_seconds,
    resolve_schedule_timezone,
)
from lionhub.orchestration.schedule.validation import result_within_seconds, validate_rate_limit
from lionhub.orchestration.scheduler import result_file as _result_file
from lionhub.orchestration.scheduler import result_notice as _result_notice
from lionhub.orchestration.scheduler import subprocess as _subprocess
from lionhub.orchestration.scheduler import threshold as _threshold
from lionhub.orchestration.scheduler.command_credentials import credential_entries
from lionhub.orchestration.scheduler.scheduler_state import (
    SchedulerStateService,
    _DBSchedulerStateService,
    _target_generation_kwargs,
    create_skipped_run,
    default_scheduler_state,
    flush_run_telemetry,
    resolve_invocation_terminal,
)
from lionhub.orchestration.scheduler.signals import (
    SchedulerHandlerCancelled,
    SchedulerSignalBus,
    build_schedule_run_signal,
    record_handler_failure,
    register_default_handlers,
)
from lionhub.state.db import (
    NO_CURSOR_CLAIM,
    SESSION_TERMINAL_STATUSES,
    TERMINAL_RUN_STATUSES,
    CursorClaim,
    _github_poll_target,
)
from lionhub.state.lifecycle import ReasonRecord, ScheduleAuditContext
from lionhub.state.lifecycle.callbacks import DEFAULT_TERMINAL_CALLBACKS, RunTerminalEnvelope
from lionhub.state.lifecycle.notify_settings import build_handler, resolve_notify_config
from lionhub.state.reasons import RunReasons, ScheduleDefinitionReasons, ScheduleReasons

if TYPE_CHECKING:
    from lionagi.ln._proc import _RecordedWorkerIdentity

_log = logging.getLogger("lionagi.studio.scheduler.engine")


def _scheduler_audit_context(actor: str) -> ScheduleAuditContext:
    """Attribute an automatic definition change to this process, not its execution target."""
    try:
        cwd = str(Path.cwd().resolve())
    except (OSError, RuntimeError):
        cwd = None
    return ScheduleAuditContext(
        actor=actor,
        submitting_cwd=cwd,
        origin="scheduler",
        source="scheduler",
        assurance="system",
        actor_status="available",
        cwd_status="available" if cwd is not None else "unavailable",
        failure_category=None if cwd is not None else "cwd_unavailable",
    )


_TICK_INTERVAL = 30  # seconds
# Backoff between tick-loop restarts, holding at the last value. A loop that dies every
# time must not spin, and one that died once must come back before the next schedule is due.
_TICK_RESTART_BACKOFF = (1.0, 2.0, 5.0, 15.0, 30.0)
# How long stop() waits for a cancelled recovery pass to unwind before it closes the state
# service anyway, so a recovery cleanup that never returns holds the shutdown this long at most.
_RECOVERY_UNWIND_SECONDS = 10.0
# Ten intervals allow a slow tick to finish without keeping a scheduler ready
# indefinitely when it has stopped advancing.
_TICK_STALL_AFTER = _TICK_INTERVAL * 10  # seconds
# Throttles deferred-capacity skipped-run records to one per schedule per this
# many deferrals, so sustained saturation doesn't spam schedule_runs.
_DEFERRED_RECORD_EVERY = 10
# Consecutive pre-dispatch refusals allowed for one github_poll event before it is recorded terminal
# and the cursor moves past it, so one poison event cannot block the queue.
_MAX_PREDISPATCH_REFUSALS = 3
# GitHub reads one schedule's deadline pass may make; due heads past it wait for a later pass.
_RESULT_READS_PER_PASS = 10
# After a pull request read fails, its head waits this long before the next read, doubling
# with each failure in a row up to the most.
_RESULT_READ_RETRY_SECONDS = 60.0
_RESULT_READ_RETRY_MAX_SECONDS = 3600.0
_RESULT_READ_RETRY_DOUBLINGS = 32

# schedule_runs has no 'completed_empty' or 'aborted' status; _reconcile_dispatched_orphans() maps
# the invocation-vocabulary result onto the nearest schedule_run status, and the finer distinction
# survives in the written reason_code. completed_empty maps to 'failed', not 'completed': a clean
# leader exit with no completion evidence from the child is not success, and the mapped status also
# selects the signal class, so mapping it to 'completed' would mint a success signal for a run
# nothing confirms finished.
_SCHEDULE_RUN_STATUS_FROM_INVOCATION: dict[str, str] = {
    "completed": "completed",
    "completed_empty": "failed",
    "failed": "failed",
    "timed_out": "timed_out",
    "cancelled": "cancelled",
    "aborted": "cancelled",
}


def _result_target(
    schedule: dict, run_id: str, trigger_context: dict, chain_depth: int
) -> _result_file.ResultTarget | None:
    """Where this fire's result file goes, or None when the schedule keeps none.

    Only a top-level fire of a schedule whose ``github_filter`` names ``result_dir`` keeps one: a
    chained follow-up carries its parent's event and would overwrite the parent's result. A fire
    whose event cannot name a safe path is logged and runs without one.
    """
    result_dir = (schedule.get("github_filter") or {}).get("result_dir")
    if result_dir is None or chain_depth != 0:
        return None
    events = trigger_context.get("github_events") or []
    event = events[0] if len(events) == 1 and isinstance(events[0], dict) else {}
    try:
        return _result_file.ResultTarget.build(
            result_dir, trigger_context.get("repo"), event.get("pr_number"), event.get("head_sha")
        )
    except ValueError as exc:
        _log.error(
            "Schedule %s (run %s) keeps no result file for this fire: %s",
            schedule.get("name"),
            run_id,
            exc,
        )
        return None


async def _missing_result_case(result: _result_file.ResultTarget) -> str | None:
    """Which missing-result case *result*'s head is in: ``none`` with no file, ``failed`` with a
    file whose status is not ``completed``, or None when it has a completed result.

    A file that exists and cannot be read raises, so the head is left for a later turn rather
    than alerted about on a guess.
    """
    status = await asyncio.to_thread(_result_file.read_result_status, result.path)
    if status is None:
        return "none"
    if status == "completed":
        return None
    return "failed"


def _register_schedule_notify(
    inv_id: str, notify_on: list[str] | None, notify_command: str | None
) -> str | None:
    """Register the schedule's declared ``notify`` on this fire's invocation, or None."""
    if not notify_on or not notify_command:
        return None
    resolved = resolve_notify_config(override=notify_command).handler
    if resolved is None:
        return None
    handler = build_handler(resolved)
    if handler is None:
        return None
    allowed = frozenset(notify_on)

    async def _filtered(envelope: RunTerminalEnvelope) -> None:
        if envelope.terminal_status in allowed:
            await handler(envelope)

    name = f"notify.schedule.invocation.{inv_id}"
    DEFAULT_TERMINAL_CALLBACKS.register(
        name, _filtered, kinds=["invocation"], ids=[inv_id], override=True
    )
    return name


def _unregister_schedule_notify(name: str | None) -> None:
    if name is not None:
        DEFAULT_TERMINAL_CALLBACKS.unregister(name)


class _MaxRunsClaim:
    """One-shot handle for an in-process max_runs reservation, released once in a finally."""

    __slots__ = ("_engine", "_schedule_id", "_released")

    def __init__(self, engine: SchedulerEngine, schedule_id: str) -> None:
        self._engine = engine
        self._schedule_id = schedule_id
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._engine._release_max_runs_claim(self._schedule_id)


class _GlobalSlotClaim:
    """One-shot handle for an in-process global concurrent-fire slot."""

    __slots__ = ("_engine", "_released", "schedule_id", "path", "acquired_at")

    def __init__(
        self,
        engine: SchedulerEngine,
        schedule_id: str,
        *,
        path: str,
        acquired_at: float,
    ) -> None:
        self._engine = engine
        self._released = False
        self.schedule_id = schedule_id
        self.path = path
        self.acquired_at = acquired_at

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._engine._release_global_slot(self)


class _AdhocSlotClaim:
    """One-shot handle for an ad-hoc worker slot, kept a separate pool so neither lane starves."""

    __slots__ = ("_engine", "_released")

    def __init__(self, engine: SchedulerEngine) -> None:
        self._engine = engine
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._engine._release_adhoc_slot()


class _RateLimitClaim:
    """One-shot reservation against a schedule's rolling-window fire cap."""

    __slots__ = ("_engine", "_schedule_id", "_token", "_released")

    def __init__(self, engine: SchedulerEngine, schedule_id: str, token: str) -> None:
        self._engine = engine
        self._schedule_id = schedule_id
        self._token = token
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._engine._release_rate_limit_claim(self._schedule_id, self._token)


class _ThresholdCooldownClaim:
    """One-shot handle for an in-process threshold-alert cooldown reservation."""

    __slots__ = ("_engine", "_schedule_id", "_released")

    def __init__(self, engine: SchedulerEngine, schedule_id: str) -> None:
        self._engine = engine
        self._schedule_id = schedule_id
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._engine._threshold_pending.discard(self._schedule_id)


@dataclass
class _GithubPollObservation:
    """One pass's confirmed progress, persisted only when its accounting settles."""

    target_generation: int | None
    from_batch: bool = False
    poll_status: str | None = None
    scan_complete: bool = False
    page_limit: int | None = None
    held: bool = False
    launched: bool = False
    claim_lost: bool = False
    stale_logged: bool = False

    def reset_after(self, *, settled: bool) -> bool | None:
        if self.poll_status in {"error", "auth_error"}:
            return None
        if self.launched and (self.from_batch or self.poll_status == "ok"):
            return True
        if not settled or self.poll_status != "ok" or self.held:
            return None
        return self.scan_complete


@dataclass
class _GithubBatch:
    """Events a poll found that the fire cap kept it from dispatching, kept for its next turn.

    A batch retains the poll's due instant and target, including the last dispatched cursor.
    """

    due_at: float
    items: list[Any]
    target: dict[str, Any]
    cycle_claimed: bool
    slot_claim: _GlobalSlotClaim | None = None
    target_generation: int | None = None

    def matches(self, schedule: dict) -> bool:
        return (
            schedule.get("poller_target_generation") == self.target_generation
            and _github_poll_target(schedule) == self.target
        )


@dataclass(frozen=True, slots=True)
class _GithubPollAttempt:
    started_at: float
    target_generation: int | None
    page_limit: int | None


def _selected_chain_action(schedule: dict, success: bool) -> dict | None:
    """Return the selected stored chain if it can be used by the scheduler."""
    field = "on_success" if success else "on_fail"
    action = _chain_action_with_usable_selected_kind(schedule, success)
    if action is None and schedule.get(field):
        _log.warning(
            "Schedule %s has an unusable %s chain action; skipping", schedule.get("id"), field
        )
    return action


def _chain_selection(schedule: dict | None, success: bool, depth: int) -> tuple[dict | None, str]:
    action = (
        _selected_chain_action(schedule, success)
        if schedule is not None and depth < _MAX_CHAIN_DEPTH
        else None
    )
    if action is None:
        return None, "none"
    return action, "on_success" if success else "on_fail"


def _chain_decision_ref(selection: str) -> dict[str, Any]:
    return {"kind": "chain_decision", "v": 1, "ref": selection}


def _operator_cancelled(status: str, reason: str) -> bool:
    """An operator's cancel selects no follow-up (ADR-0141 Amendment 3, rule 1)."""
    return status in ("cancelled", "aborted") and reason in OPERATOR_CANCEL_REASONS


def _fired_chain_selection(
    schedule: dict | None, status: str, reason: str, depth: int
) -> tuple[dict | None, str]:
    if _operator_cancelled(status, reason):
        return None, "none"
    return _chain_selection(schedule, status == "completed", depth)


def _signal_exit_codes(signals: Any) -> frozenset[int]:
    """Exit codes of a process ended by SIGTERM or SIGKILL: the negative signal number asyncio
    reports, or 128 plus it from a process that handled the signal by exiting.

    ``signals`` is the ``signal`` module. A signal it does not define (Windows has no SIGKILL)
    adds no code, so the engine still imports there.
    """
    numbers = (getattr(signals, name, None) for name in ("SIGTERM", "SIGKILL"))
    return frozenset(code for n in numbers if n is not None for code in (-int(n), 128 + int(n)))


_SIGNAL_EXIT_CODES = _signal_exit_codes(signal)


def _with_recorded_cancel(
    outcome: tuple[str, str, str, list[dict], dict],
    recorded: tuple[str, str, str, list[dict], dict],
) -> tuple[str, str, str, list[dict], dict]:
    """Apply an operator's cancel read off the invocation row to a resolved outcome."""
    status, reason, summary, _, recorded_metadata = recorded
    metadata = dict(outcome[4])
    metadata["operator_cancel_evidence"] = [
        *(metadata.get("operator_cancel_evidence") or []),
        *(recorded_metadata.get("operator_cancel_evidence") or []),
    ]
    return status, reason, summary, outcome[3], metadata


def _operator_cancel_refs(metadata: dict, status: str, reason: str) -> list[dict]:
    """The evidence that decided an operator's cancel, recorded beside the chain decision.

    Each ref says whether a row's own reason code decided, or a ``li kill`` mark and the time
    it was written (ADR-0141 Amendment 3). A run that is not an operator's cancel records none.
    """
    if not _operator_cancelled(status, reason):
        return []
    return [ref for ref in metadata.get("operator_cancel_evidence") or [] if ref]


class SchedulerEngine:
    def __init__(
        self,
        svc: SchedulerStateService | None = None,
        signal_bus: SchedulerSignalBus | None = None,
    ) -> None:
        self._svc = svc if svc is not None else default_scheduler_state
        self._signal_bus = signal_bus if signal_bus is not None else SchedulerSignalBus()
        self._task: asyncio.Task | None = None
        # Single-flight tracked task for the ad-hoc worker pass: a slow pass must not block schedule
        # evaluation, and a new tick must never start a second overlapping one.
        self._worker_task: asyncio.Task | None = None
        self._running: dict[str, str] = {}  # schedule_id -> run_id
        self._stopping = False
        # start() and stop() run one at a time. stop() can wait for a cancelled recovery pass
        # to unwind, and a start() inside that wait would clear _stopping under it: the old
        # loop would read the stop's cancel as a stray one and run its later passes, and its
        # exit would schedule a restart beside the new loop. A stop() inside start()'s awaits
        # would close the store those awaits then reopen.
        self._lifecycle_lock = asyncio.Lock()
        self._fire_tasks: set[asyncio.Task] = set()
        # One tracked poll-and-fire task per github_poll schedule. Its fires are awaited inside the
        # poll loop, which advances the cursor per committed event, so a pass lasts as long as the
        # slowest action it dispatched; it runs off the tick so later ticks continue meanwhile.
        self._github_tick_tasks: dict[str, asyncio.Task] = {}
        # schedule_id -> when its pass started, cleared while a process the pass dispatched runs
        # and set again when it exits: the readiness check times the poll and every store write of
        # a pass, those of its fires included, not the actions it waits on.
        self._github_tick_started_at: dict[str, float] = {}
        # schedule_id -> events a poll found while the fire cap was full, held for its next turn.
        self._github_batches: dict[str, _GithubBatch] = {}
        # Keep attempts process-local. Even a failed scan consumes the immediate turn allowed
        # after a restart, target change or increase in the page limit.
        self._github_poll_attempts: dict[str, _GithubPollAttempt] = {}
        self._last_reaper_run: float = 0.0
        self._last_checkpoint_run: float = 0.0
        # Starts unresolved rather than at 0.0, which would make a prune due on the first tick. It
        # resolves from when a prune last committed, so restarting neither triggers a pass nor
        # postpones an overdue one. A cheap gate on the tick, not the decision.
        self._last_retention_run: float | None = None
        # Single-flight tracked task for the retention prune: the sweep's cost scales with whatever
        # has accumulated, so awaiting it on the tick would hold up dispatch delivery and schedule
        # evaluation.
        self._retention_task: asyncio.Task | None = None
        # max_runs budget reservation (single-process; see _reserve_max_runs_budget).
        self._max_runs_lock = asyncio.Lock()
        self._max_runs_inflight: dict[
            str, int
        ] = {}  # schedule_id -> claimed-not-yet-terminal count
        # Rolling-window reservations bridge the admission-read to terminal-row window, so
        # concurrent paths cannot all observe the same count and overshoot max_fires.
        self._rate_limit_lock = asyncio.Lock()
        self._rate_limit_inflight: dict[str, dict[str, float]] = {}
        # Global concurrent-fire cap, scoped to SCHEDULED fires only; the ad-hoc task-worker lane
        # has its own cap below so the two cannot starve each other.
        self._global_slot_lock = asyncio.Lock()
        self._global_inflight = 0
        self._global_slot_claims: set[_GlobalSlotClaim] = set()
        # Ad-hoc task-worker concurrency cap, independent of MAX_SCHEDULED_CONCURRENT by design.
        self._adhoc_slot_lock = asyncio.Lock()
        self._adhoc_inflight = 0
        # schedule_id -> consecutive due evaluations the global fire cap deferred.
        self._deferred_log_counts: dict[str, int] = {}
        # (schedule_id, repo, pr_number, head_sha) -> (when its pull request may be read again,
        # failed reads in a row), for a due result_within head whose last read failed.
        self._result_read_retry: dict[tuple[str, str, int, str], tuple[float, int]] = {}
        # schedule_ids whose rolling rate-limit episode has been logged. A due pass that ends any way
        # but a rate-limit refusal ends the episode, so the next refusal logs as a new one.
        self._rate_limited_logged: set[str] = set()
        # schedule_ids a rate limit refused during the due pass now running for them.
        self._rate_limited_this_pass: set[str] = set()
        # Threshold-alert cooldown reservations. Membership means a fire for this schedule's current
        # breach is in flight or was just reserved, which closes a race a DB-only last_alert_at
        # check cannot.
        self._threshold_pending: set[str] = set()
        # ADR-0071 D4: this daemon process is the one host worker (v1).
        self._task_worker_id = f"host:{short_id(8)}"
        # Tick-loop supervision. The loop advancing is the only thing that makes this a
        # scheduler, and the process staying up says nothing about whether it still is.
        self._tick_loop_restarts = 0
        self._last_tick_loop_failure: tuple[float, str] | None = None
        # Stamped only when a tick completes without raising, because a tick that
        # raised did not advance anything. Readiness reads this: every other health
        # signal in the daemon reports whether the store answers, which stays true
        # while the scheduler fires nothing.
        self._last_tick_completed_at: float | None = None
        # When this process first started a scheduler, which bounds how long
        # "started but nothing has completed yet" is allowed to read as ready.
        # Set by start() only: a tick loop that dies and respawns must not
        # refresh it, or a scheduler that never ticks could hold itself in the
        # startup window forever by restarting.
        self._started_at: float | None = None

    async def start(self) -> None:
        async with self._lifecycle_lock:
            _log.info("Scheduler engine starting")
            self._started_at = time.time()
            self._stopping = False
            self._rate_limited_logged.clear()
            self._rate_limited_this_pass.clear()
            self._github_poll_attempts = {
                sid: attempt
                for sid, attempt in self._github_poll_attempts.items()
                if attempt.page_limit is None
            }
            self._log_scheduler_timezone()
            await self._backfill_action_cwd()
            await self._stamp_effective_timezones()
            await self._recompute_armed_cron_schedules()
            # Reset health fields after startup preparation, immediately before
            # creating the loop, so they describe the run being launched.
            self._tick_loop_restarts = 0
            self._last_tick_loop_failure = None
            self._last_tick_completed_at = None
            self._task = self._spawn_tick_loop()

    def _spawn_tick_loop(self) -> asyncio.Task:
        task = asyncio.create_task(self._tick_loop())
        task.add_done_callback(self._on_tick_loop_done)
        return task

    def _on_tick_loop_done(self, task: asyncio.Task) -> None:
        """Restart the loop on any exit that is not stop(), including a clean return."""
        if self._stopping or task is not self._task:
            return
        if task.cancelled():
            reason = "cancelled"
        elif (exc := task.exception()) is not None:
            reason = f"{type(exc).__name__}: {exc}"
        else:
            reason = "returned while still running"
        self._tick_loop_restarts += 1
        self._last_tick_loop_failure = (time.time(), reason)
        delay = _TICK_RESTART_BACKOFF[min(self._tick_loop_restarts, len(_TICK_RESTART_BACKOFF)) - 1]
        _log.error(
            "Scheduler tick loop ended (%s); restart %d in %.0fs",
            reason,
            self._tick_loop_restarts,
            delay,
        )
        self._task = asyncio.create_task(self._restart_tick_loop(delay))

    async def _restart_tick_loop(self, delay: float) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await _sleep(delay)
        if self._stopping:
            return
        self._task = self._spawn_tick_loop()

    def health(self) -> dict[str, Any]:
        """Whether this scheduler is still ADVANCING, which no store probe can answer.

        A read against the store succeeds whenever the store answers reads, and a
        WAL-backed store answers reads while writes are blocked, so the daemon can
        report healthy for hours beside a scheduler that has fired nothing. This
        reports the engine's own last completed tick instead, because the loop
        advancing is the only thing that makes this a scheduler.

        `ready` is false for a scheduler that was started and is not advancing --
        whether it went quiet after ticking or never completed a tick at all. A
        process that never started one is not failing at scheduling, so it reports
        `status="offline"` with `ready=True`; making the absence of a subsystem
        block readiness would turn every non-daemon host unready. That exemption is
        for the never-started case only, and must not be read as covering a
        scheduler that started and then failed to get anywhere.
        """
        last = self._last_tick_completed_at
        failure_at, failure_reason = self._last_tick_loop_failure or (None, None)
        report: dict[str, Any] = {
            "ready": True,
            "status": "offline",
            "detail": "scheduler was not started in this process",
            "last_tick_completed_at": (coerce_created_at(last).isoformat() if last else None),
            "seconds_since_last_tick": None,
            "stall_after_seconds": _TICK_STALL_AFTER,
            "tick_interval_seconds": _TICK_INTERVAL,
            "tick_loop_restarts": self._tick_loop_restarts,
            "last_tick_loop_failure": (
                {
                    "at": coerce_created_at(failure_at).isoformat(),
                    "reason": failure_reason,
                }
                if failure_at is not None
                else None
            ),
        }
        if self._task is None:
            if self._started_at is not None:
                report["ready"] = False
                if self._lifecycle_lock.locked() and self._stopping:
                    report["status"] = "stopping"
                    report["detail"] = "scheduler is shutting down"
                elif self._lifecycle_lock.locked():
                    report["status"] = "starting"
                    report["detail"] = "scheduler startup is in progress"
                else:
                    report["status"] = "stopped"
                    report["detail"] = "scheduler stopped after starting in this process"
            return report
        if self._stopping:
            report["ready"] = False
            report["status"] = "stopping"
            report["detail"] = "scheduler is shutting down"
            return report
        if last is None:
            # Started but no tick has completed yet. For a while that is not a stall:
            # the first tick runs startup recovery before it, and calling that unready
            # would fail readiness for the normal startup window. But the window has to
            # END. A scheduler whose every tick raises from process start never stamps
            # the field at all, so it sits here permanently -- and the stall branch
            # below, which is the whole point of this report, is unreachable for it
            # because that branch needs a last tick to measure from. Without a deadline
            # the one failure this exists to catch is the one it cannot see.
            #
            # The deadline is the stall threshold measured from start instead of from
            # the last tick, rather than a second tunable: a scheduler that has not
            # completed a tick within that window is not advancing by the same standard
            # whether or not it ever managed one. It stays `starting` -- the status is
            # accurate, it never finished starting -- and only `ready` changes, because
            # what readiness answers is whether to send this daemon work.
            report["status"] = "starting"
            since_start = (
                None if self._started_at is None else max(0.0, time.time() - self._started_at)
            )
            if since_start is not None and since_start > _TICK_STALL_AFTER:
                report["ready"] = False
                report["detail"] = (
                    f"scheduler started {since_start:.0f}s ago and no tick has completed "
                    f"(stall threshold {_TICK_STALL_AFTER}s)"
                )
            else:
                report["detail"] = "scheduler started; no tick has completed yet"
            return report
        now = time.time()
        age = max(0.0, now - last)
        report["seconds_since_last_tick"] = round(age, 1)
        if age > _TICK_STALL_AFTER:
            report["ready"] = False
            report["status"] = "stalled"
            report["detail"] = (
                f"no scheduler tick has completed for {age:.0f}s "
                f"(interval {_TICK_INTERVAL}s, stall threshold {_TICK_STALL_AFTER}s)"
            )
            return report
        for sid, task in self._github_tick_tasks.items():
            started_at = self._github_tick_started_at.get(sid)
            if task.done() or started_at is None:
                continue
            pass_age = max(0.0, now - started_at)
            if pass_age > _TICK_STALL_AFTER:
                report["ready"] = False
                report["status"] = "stalled"
                report["detail"] = (
                    f"github_poll pass for schedule {sid} has run for {pass_age:.0f}s outside "
                    f"its actions (stall threshold {_TICK_STALL_AFTER}s)"
                )
                return report
        report["status"] = "healthy"
        report["detail"] = f"last scheduler tick completed {age:.0f}s ago"
        return report

    def _log_scheduler_timezone(self) -> None:
        """Say the effective cron timezone out loud, once, at startup."""
        from lionhub.orchestration.schedule.timing import (
            TZ_UTC_FALLBACK_SOURCES,
            scheduler_timezone_report,
        )

        report = scheduler_timezone_report()
        if report["source"] in TZ_UTC_FALLBACK_SOURCES:
            _log.warning(
                "Scheduler cron timezone FELL BACK to %s (source=%s, from=%s) -- "
                "this is not a configured zone, and every cron schedule without "
                "its own declared timezone is being interpreted in it. Set "
                "LIONAGI_SCHEDULER_TZ to an IANA zone name to choose one.",
                report["name"],
                report["source"],
                report["source_detail"],
            )
        else:
            _log.info(
                "Scheduler cron timezone: %s (source=%s, from=%s). Cron "
                "schedules without their own declared timezone are "
                "interpreted in this zone.",
                report["name"],
                report["source"],
                report["source_detail"],
            )

    async def _stamp_effective_timezones(self) -> None:
        """Record on every cron row the zone it is interpreted in and how it was resolved."""
        try:
            schedules = await self._svc.list_schedules()
        except Exception:
            _log.exception("Failed to load schedules for startup timezone stamping")
            return
        for s in schedules:
            fields = self._effective_timezone_fields(s)
            if not fields or all(s.get(key) == value for key, value in fields.items()):
                continue
            try:
                await self._svc.update_schedule(s["id"], **fields)
            except Exception:
                _log.exception("Failed to stamp effective timezone for schedule %s", s.get("id"))

    def _effective_timezone_fields(self, schedule: dict) -> dict[str, str]:
        """The columns recording how *schedule*'s fire times were resolved; write-only."""
        if schedule.get("trigger_type") != "cron" or not schedule.get("cron_expr"):
            return {}
        resolution = resolve_schedule_timezone(schedule)
        return {
            "effective_timezone": resolution.name,
            "effective_timezone_source": resolution.source,
        }

    async def _backfill_action_cwd(self) -> None:
        """One-shot startup backfill giving pre-migration schedules a persisted execution root."""
        try:
            schedules = await self._svc.list_schedules()
        except Exception:
            _log.exception("Failed to load schedules for startup action_cwd backfill")
            return
        for s in schedules:
            # ``is not None``, not truthiness: a present-but-empty action_cwd is an execution root
            # the schedule supplied, which the resolver fails closed on. Backfilling it would hand
            # that row a different directory by a side door.
            if s.get("action_cwd") is not None or not s.get("action_project"):
                continue
            try:
                from lionhub.orchestration.project_store import get_project

                project = await get_project(s["action_project"])
                path = project.get("path") if project else None
                # Same usability rule as the resolver: a relative path would persist a root meaning
                # 'wherever the daemon started', which can never resolve.
                if _is_usable_execution_root(path):
                    await self._svc.update_schedule(s["id"], action_cwd=path)
                    _log.info(
                        "Backfilled execution root for schedule %s from action_project %r: %s",
                        s.get("id"),
                        s["action_project"],
                        path,
                    )
            except Exception:
                _log.exception("Failed to backfill action_cwd for schedule %s", s.get("id"))

    async def _recompute_armed_cron_schedules(self) -> None:
        """Re-resolve every enabled cron schedule's next_fire_at before the tick loop starts."""
        try:
            schedules = await self._svc.list_schedules(enabled=True)
        except Exception:
            _log.exception("Failed to load schedules for startup timezone recompute")
            return
        now = time.time()
        for s in schedules:
            if s.get("trigger_type") == "cron" and not s.get("cron_expr"):
                _log.warning(
                    "Schedule %s is enabled with trigger_type='cron' but has no "
                    "cron_expr; it will never fire until re-configured",
                    s.get("id"),
                )
                continue
            if s.get("trigger_type") == "interval" and not s.get("interval_sec"):
                _log.warning(
                    "Schedule %s is enabled with trigger_type='interval' but has "
                    "no interval_sec; it will never fire until re-configured",
                    s.get("id"),
                )
                continue
            next_fire_at = s.get("next_fire_at")
            if next_fire_at is not None and next_fire_at <= now:
                continue
            try:
                await self.recompute_next_fire(s, now=now)
            except Exception:
                _log.exception(
                    "Failed to recompute next_fire_at for schedule %s on startup", s.get("id")
                )

    async def recompute_next_fire(
        self, schedule: dict, *, now: float | None = None
    ) -> float | None:
        """Recompute and persist a cron schedule's next_fire_at, logging only if it shifts."""
        if schedule.get("trigger_type") != "cron" or not schedule.get("cron_expr"):
            return None
        ref_time = now if now is not None else time.time()
        old = schedule.get("next_fire_at")
        new = self._compute_next_fire(schedule, ref_time)
        if new is None:
            return None
        if old is not None and abs(new - old) < 1e-6:
            return new
        await self._svc.update_schedule(
            schedule["id"], next_fire_at=new, **self._effective_timezone_fields(schedule)
        )
        if old is not None:
            from lionhub.orchestration.schedule.timing import SCHEDULER_TZ

            _log.info(
                "next_fire_at shifted for schedule %s (%s): %s -> %s (tz=%s)",
                schedule.get("name"),
                schedule.get("id"),
                coerce_created_at(old).isoformat(),
                coerce_created_at(new).isoformat(),
                SCHEDULER_TZ,
            )
        return new

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            _log.info("Scheduler engine stopping")
            self._stopping = True
            if self._task:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
                self._task = None
            if self._worker_task is not None:
                self._worker_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._worker_task
                self._worker_task = None
            if self._retention_task is not None:
                # Cancelling mid-prune keeps whichever chunks committed and writes no event, so the
                # next process reads the older prune and is due straight away.
                self._retention_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._retention_task
                self._retention_task = None
            if self._github_tick_tasks:
                for gt in list(self._github_tick_tasks.values()):
                    gt.cancel()
                await asyncio.gather(*self._github_tick_tasks.values(), return_exceptions=True)
                self._github_tick_tasks.clear()
                self._github_tick_started_at.clear()
            # A held batch's events stay ahead of the cursor, so the next run's poll re-lists them.
            for sid in list(self._github_batches):
                self._drop_github_batch(sid)
            if self._fire_tasks:
                for ft in list(self._fire_tasks):
                    ft.cancel()
                await asyncio.gather(*self._fire_tasks, return_exceptions=True)
                self._fire_tasks.clear()
            if isinstance(self._svc, _DBSchedulerStateService):
                await self._svc.close()

    def _tracked_fire(self, *args: Any, **kwargs: Any) -> asyncio.Task:
        """Create a tracked _fire task; prevents orphans surviving shutdown."""
        task = asyncio.create_task(self._fire(*args, **kwargs))
        self._fire_tasks.add(task)
        task.add_done_callback(self._fire_tasks.discard)
        return task

    async def fire_now(self, schedule_id: str) -> str | None:
        schedule = await self._svc.get_schedule(schedule_id)
        if not schedule:
            return None
        now = time.time()
        trigger_context = {"manual": True, "fired_at": now}
        # A manual trigger carries no event, so a template naming an event's field, such as a poll
        # row's {{pr_number}}, would reach the run unfilled. Refuse before anything is reserved or
        # recorded, and refuse a schedule that cannot launch at all for that reason first.
        validate_launch_fields(schedule)
        # Each refusal is raised outside its handler, so neither its cause nor its context
        # carries the original error, whose text can name the daemon's working directory.
        refusal = None
        try:
            await _resolve_action_cwd(schedule)
        except SchedulerCwdInheritRefusedError as exc:
            # The caller is told the schedule's own root, never the daemon's working directory.
            refusal = (
                f"Schedule {exc.schedule_id!r}: configured execution root "
                f"{exc.configured_root!r} could not be resolved to an existing directory; manual "
                "trigger refused. Point the schedule at an existing action_cwd or action_project."
            )
        except sqlite3.Error as exc:
            # A fault of this store, not of the request: the operator's log keeps the error.
            _log.warning(
                "manual trigger of schedule %s: the project registry could not be read",
                schedule_id,
                exc_info=True,
            )
            refusal = (
                f"Schedule {schedule_id!r}: the project registry its action_project is read from "
                f"could not be read ({type(exc).__name__}); manual trigger refused."
            )
        except OSError as exc:
            # The registry file or a configured root the daemon may not read (a permission
            # error, say): also a fault of this host, not of the request, so it is logged too.
            _log.warning(
                "manual trigger of schedule %s: project registry or execution root unreadable",
                schedule_id,
                exc_info=True,
            )
            refusal = (
                f"Schedule {schedule_id!r}: the project registry or the execution root its "
                f"launch reads could not be read ({type(exc).__name__}); manual trigger refused."
            )
        if refusal is not None:
            raise ValueError(refusal)
        unfilled = _subprocess.unfilled_template_vars(schedule, trigger_context)
        if unfilled:
            names = ", ".join("{{" + name + "}}" for name in unfilled)
            raise ValueError(
                f"Schedule {schedule_id!r} has no value for {names} on a manual trigger, "
                "which fills only {{manual}} and {{fired_at}}; manual trigger refused. Only a "
                "trigger that supplies that name fills it, such as a poll whose event carries it."
            )
        if await self._check_budget(schedule):
            raise ValueError(
                f"Schedule {schedule_id!r} has exhausted its budget; manual trigger refused."
            )
        rate_claim: _RateLimitClaim | None = None
        claim: _MaxRunsClaim | None = None
        slot_claim: _GlobalSlotClaim | None = None
        handed_off = False
        try:
            rate_allowed, rate_claim = await self._reserve_rate_limit(schedule, now=now)
            if not rate_allowed:
                raise ValueError(
                    f"Schedule {schedule_id!r} has reached its rolling rate limit; "
                    "manual trigger refused. Retry after the configured window advances."
                )
            allowed, claim = await self._reserve_max_runs_budget(schedule)
            if not allowed:
                raise ValueError(
                    f"Schedule {schedule_id!r} has already reached its max_runs="
                    f"{schedule.get('max_runs')} limit; manual trigger refused."
                )
            # A human is waiting on a manual trigger, so at-capacity is refused
            # outright rather than deferred like the automatic fire paths below.
            slot_allowed, slot_claim = await self._reserve_global_slot(schedule_id, path="manual")
            if not slot_allowed:
                from lionhub.orchestration.scheduler.settings import MAX_SCHEDULED_CONCURRENT

                raise ValueError(
                    f"Scheduler at capacity ({MAX_SCHEDULED_CONCURRENT} concurrent "
                    "fires); manual trigger refused. Retry shortly."
                )
            run_id = short_id(12)
            self._tracked_fire(
                schedule,
                run_id,
                trigger_context=trigger_context,
                rate_limit_claim=rate_claim,
                max_runs_claim=claim,
                global_slot_claim=slot_claim,
                # A manual trigger is not competing for a due instant. Claiming the cursor here
                # would refuse the trigger whenever a scheduled fire landed alongside it.
                expect_next_fire_at=NO_CURSOR_CLAIM,
            )
            handed_off = True
            return run_id
        finally:
            if not handed_off:
                if rate_claim is not None:
                    rate_claim.release()
                if claim is not None:
                    claim.release()
                if slot_claim is not None:
                    slot_claim.release()

    async def _sleep_between_ticks(self) -> None:
        """Wait one whole tick interval, however many stray cancels arrive during it.

        Absorbing a cancel and returning early would let a stream of them drive _tick() in a
        tight loop, so the deadline rather than the sleep call is what ends this.
        """
        deadline = time.monotonic() + _TICK_INTERVAL
        while not self._stopping:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                await _sleep(remaining)
                return
            except asyncio.CancelledError:
                if self._stopping:
                    raise
                _log.warning("Scheduler inter-tick wait cancelled without a stop; continuing")

    async def _startup_recovery_passes(self) -> None:
        """The repair passes themselves; one failing pass must not cost the later ones.

        The cancel absorbed here is the one a pass raises from inside itself, when something
        it awaited was cancelled without this task being cancelled. The other direction, a
        cancel aimed at the tick loop, is handled by the caller and never reaches this loop.
        """
        for recovery in (
            self._recover_undispatched_fires,
            self._reconcile_dispatched_orphans,
            self._check_missed_fires,
        ):
            # A stop's cancel reaches only the pass in flight, and that pass's own cleanup can
            # replace it with another error, which the handler below absorbs. Without this check
            # the later passes would then start during the stop.
            if self._stopping:
                return
            try:
                await recovery()
            except asyncio.CancelledError:
                if self._stopping:
                    raise
                _log.exception(
                    "Scheduler startup recovery cancelled without a stop in %s; continuing",
                    recovery.__name__,
                )
            except Exception:
                _log.exception("Scheduler startup recovery failed in %s", recovery.__name__)

    async def _run_startup_recovery(self) -> None:
        """Run the repair passes where a stray cancel cannot tear one in half.

        These passes are the only thing that repairs durable state a previous process left
        inconsistent, and a pass interrupted after it has finalized a schedule_run has no
        successor to finish the job: every later scan selects rows that are still running,
        which that row no longer is. Absorbing the cancel and carrying on is therefore not
        enough, so a cancel that is not a stop waits for the work in flight rather than
        abandoning it. A stop cancels it, because a shutdown that cannot interrupt recovery
        is a shutdown that hangs.
        """
        passes = asyncio.ensure_future(self._startup_recovery_passes())
        while True:
            try:
                await shield_quietly(passes)
                return
            except asyncio.CancelledError:
                if self._stopping:
                    passes.cancel()
                    # Cancelling only requests termination. Recovery cleanup may still be
                    # using the scheduler store, so stop() must not close that store until
                    # the pass has unwound, or until _RECOVERY_UNWIND_SECONDS have passed.
                    # A cancel that arrives meanwhile is absorbed here, since it would end
                    # this wait early: stop() is awaiting this task, so a cancel of stop()'s
                    # own caller reaches it.
                    deadline = current_time() + _RECOVERY_UNWIND_SECONDS
                    while not passes.done() and (left := deadline - current_time()) > 0:
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.wait({passes}, timeout=left)
                    if not passes.done():
                        _log.warning(
                            "Scheduler startup recovery still unwinding %.0fs after the stop; "
                            "closing the state service under it",
                            _RECOVERY_UNWIND_SECONDS,
                        )
                    raise
                # Re-shield rather than await the task directly: a bare await is itself
                # cancellable, so the second cancel would tear the pass in half exactly
                # as the first one would have. Every non-stop cancel costs one more wait
                # and nothing else, and the loop ends when the pass does.
                _log.warning(
                    "Scheduler startup recovery cancelled without a stop; letting the pass finish"
                )

    async def _tick_loop(self) -> None:
        await self._run_startup_recovery()
        while not self._stopping:
            try:
                await self._tick()
                self._last_tick_completed_at = time.time()
            except asyncio.CancelledError:
                # stop() cancels this task, so a cancel while stopping IS the shutdown. A cancel
                # at any other time escaped from something the tick awaited, and ending the loop
                # over it is how the scheduler goes quiet while the process keeps answering.
                if self._stopping:
                    raise
                _log.exception("Scheduler tick cancelled without a stop; continuing")
            except Exception:
                _log.exception("Scheduler tick error")
            # Outside the handlers so every outcome waits, including the error path: a delay it
            # skipped was one more way a repeatedly-failing tick could spin.
            await self._sleep_between_ticks()

    def _maybe_start_prune(self, now: float) -> None:
        """Start the retention prune as a tracked, single-flight background task."""
        from lionhub.orchestration.scheduler.settings import RETENTION_INTERVAL_SECONDS

        if RETENTION_INTERVAL_SECONDS <= 0:
            return
        if self._retention_task is not None and not self._retention_task.done():
            return
        if (
            self._last_retention_run is not None
            and now - self._last_retention_run < RETENTION_INTERVAL_SECONDS
        ):
            return
        self._retention_task = asyncio.create_task(self._run_prune_guarded(now))

    async def _run_prune_guarded(self, now: float) -> None:
        try:
            await self._run_prune(now)
        except Exception:
            _log.exception("Periodic retention prune error")

    async def _run_prune(self, now: float) -> None:
        """Prune once, if a full interval has passed since a prune last committed."""
        from lionhub.orchestration.scheduler.db_maintenance import get_last_prune_at, prune_old_data
        from lionhub.orchestration.scheduler.settings import RETENTION_INTERVAL_SECONDS

        try:
            recorded = await get_last_prune_at()
        except Exception:
            # Leave the anchor as it was so the next tick tries again. Anchoring on a failed read
            # would either silence the pass or run it early.
            _log.exception("Could not read the last prune time; retrying next tick")
            return

        if recorded is None and self._last_retention_run is None:
            # Nothing has ever been pruned. Start the clock now rather than firing immediately, so
            # adopting this with a large backlog gets a predictable first pass one interval out.
            self._last_retention_run = now
            return

        # Judged against the tick's own reading, the one the gate used. The completion stamp below
        # is the only place a fresh reading belongs, because that is the value the tick cannot know.
        anchor = max(recorded or 0.0, self._last_retention_run or 0.0)
        self._last_retention_run = anchor
        if now - anchor < RETENTION_INTERVAL_SECONDS:
            return

        try:
            await prune_old_data(actor="scheduler_tick")
        finally:
            # Stamped from completion rather than from the tick that started this, and on failure
            # too, matching the reaper and checkpoint passes: a prune that keeps failing must not be
            # retried every tick.
            self._last_retention_run = time.time()

    async def _mark_dispatched(self, run_id: str) -> None:
        """Stamp ``dispatched_at`` the instant spawn_and_wait confirms the process exists."""
        await self._svc.update_schedule_run(run_id, dispatched_at=time.time())

    async def _recover_undispatched_fires(self) -> None:
        """Startup scan for occurrences that committed but whose launch was never confirmed."""
        try:
            orphans = await self._svc.list_undispatched_schedule_runs()
        except Exception:
            _log.exception("Failed to scan for undispatched schedule_runs")
            return

        for row in orphans:
            run_id = row["id"]
            sid = row.get("schedule_id")

            if row.get("chain_depth", 0) != 0:
                await self._tombstone_orphan_only(
                    run_id, sid=sid, log_note="chain-child, not auto-retried"
                )
                continue

            schedule = await self._svc.get_schedule(sid) if sid else None
            if schedule is None or not schedule.get("enabled"):
                await self._tombstone_orphan_only(
                    run_id,
                    sid=sid,
                    log_note=f"owning schedule {sid} missing or disabled, not auto-retried",
                )
                continue

            new_run_id = short_id(12)
            _log.info(
                "Re-firing undispatched schedule_run %s as %s for schedule %s",
                run_id,
                new_run_id,
                sid,
            )
            self._tracked_fire(
                schedule,
                new_run_id,
                trigger_context=row.get("trigger_context") or {},
                supersedes_run_id=run_id,
                # The occurrence this replaces already advanced the cursor. Its own claim is the
                # CAS-tombstone of the orphan row, which is what stops two recoveries of one.
                expect_next_fire_at=NO_CURSOR_CLAIM,
            )

    async def _tombstone_orphan_only(self, run_id: str, *, sid: str | None, log_note: str) -> None:
        """CAS-tombstone an undispatched orphan that has no replacement to follow."""
        try:
            written = await self._svc.update_status(
                "schedule_run",
                run_id,
                new_status="failed",
                reason_code=RunReasons.FAILED_NEVER_DISPATCHED,
                reason_summary=(
                    "Scheduler crashed after committing this occurrence but "
                    "before confirming the external process launched."
                ),
                evidence_refs=[{"kind": "schedule", "id": sid}] if sid else [],
                source="system",
                actor="scheduler_startup_recovery",
                expected_statuses={"running"},
            )
        except Exception:
            _log.exception("Failed to tombstone undispatched schedule_run %s", run_id)
            return
        if written:
            _log.info("Undispatched schedule_run %s tombstoned: %s", run_id, log_note)
        else:
            # Raced with something else finalizing this row (e.g. the
            # stale-run reaper) between the scan and here; already resolved.
            pass

    async def _reconcile_dispatched_orphans(self) -> None:
        """Startup reconciliation for dispatched rows that never reached a terminal status."""
        try:
            rows = await self._svc.list_dispatched_running_schedule_runs()
        except Exception:
            _log.exception("Failed to scan for dispatched-but-unterminated schedule_runs")
            return

        for row in rows:
            run_id = row["id"]
            sid = row.get("schedule_id")
            inv_id = row.get("invocation_id")
            if not inv_id:
                continue
            try:
                sessions = await self._svc.list_sessions_for_invocation(inv_id)
            except Exception:
                _log.exception(
                    "Failed to list sessions for invocation %s (schedule_run %s)", inv_id, run_id
                )
                continue
            if not sessions:
                continue
            child_statuses = [str(s.get("status") or "") for s in sessions]
            if any(s not in SESSION_TERMINAL_STATUSES for s in child_statuses):
                continue  # at least one child still genuinely non-terminal

            inv_status, inv_rc, inv_rs, inv_ev, inv_meta = await resolve_invocation_terminal(
                self._svc, inv_id, fallback_status="completed"
            )
            if inv_status != "completed":
                # The run ended when the last of its children did.
                child_ends = [end for end in map(row_ended_at, sessions) if end is not None]
                recorded = await self._recorded_operator_cancel(
                    inv_id,
                    ended_at=max(child_ends, default=None),
                    stopped=inv_status in ("cancelled", "aborted"),
                )
                if recorded is not None:
                    inv_status, inv_rc, inv_rs, inv_ev, inv_meta = _with_recorded_cancel(
                        (inv_status, inv_rc, inv_rs, inv_ev, inv_meta), recorded
                    )
            run_status = _SCHEDULE_RUN_STATUS_FROM_INVOCATION.get(inv_status)
            if run_status is None:
                _log.warning(
                    "Unmapped invocation status %r reconciling schedule_run %s; leaving as-is",
                    inv_status,
                    run_id,
                )
                continue

            end_time = time.time()
            chain_depth = row.get("chain_depth") or 0
            is_chain_child = chain_depth != 0 or row.get("chain_parent_id") is not None
            trigger_context = row.get("trigger_context") or {}
            action_kind = row.get("action_kind") or ""
            schedule = await self._svc.get_schedule(sid) if sid else None
            if is_chain_child:
                chain_action, selection = None, "none"
            else:
                chain_action, selection = _fired_chain_selection(
                    schedule, inv_status, inv_rc, chain_depth
                )

            # The guarded CAS below is the idempotency boundary against another finalizer; losing it
            # means someone else already owns this row's follow-on effects, so this pass does
            # nothing further.
            written = await self._guarded_terminal_status(
                "schedule_run",
                run_id,
                new_status=run_status,
                reason_code=inv_rc,
                reason_summary=(
                    f"{inv_rs} (reconciled at scheduler startup from child session "
                    "evidence; the scheduler that dispatched this run did not "
                    "record its outcome)."
                ),
                evidence_refs=[
                    *inv_ev,
                    *_operator_cancel_refs(inv_meta, inv_status, inv_rc),
                    _chain_decision_ref(selection),
                ],
                source="system",
                actor="scheduler_startup_reconciliation",
                metadata={"invocation_id": inv_id, "invocation_status": inv_status},
                extra_fields={"ended_at": end_time},
                record_chain_decision=True,
            )
            if not written:
                continue
            if is_chain_child:
                _log.warning(
                    "Chain was not continued after recovering schedule run %s (schedule %s, depth %s) "
                    "because the child's effective branches are not stored",
                    run_id,
                    sid,
                    chain_depth,
                )
            _log.info(
                "Reconciled dispatched-orphan schedule_run %s as %s from child "
                "session evidence (invocation %s)",
                run_id,
                run_status,
                inv_id,
            )
            await self._dispatch_signal(
                build_schedule_run_signal(
                    entity_id=run_id,
                    new_status=run_status,
                    reason_code=inv_rc,
                    schedule_id=sid or "",
                    action_kind=action_kind,
                    chain_depth=chain_depth,
                    trigger_context=trigger_context,
                )
            )

            # Finalize the linked invocation too, or it stays 'running' forever and every normal
            # terminal-invocation side effect never fires for a run this pass just marked terminal.
            inv_written = await self._guarded_terminal_status(
                "invocation",
                inv_id,
                new_status=inv_status,
                reason_code=inv_rc,
                reason_summary=inv_rs,
                evidence_refs=inv_ev,
                source="system",
                actor="scheduler_startup_reconciliation",
                metadata=inv_meta,
                extra_fields={"ended_at": end_time},
            )
            if inv_written:
                await flush_run_telemetry(
                    self._svc, self._signal_bus, run_id=run_id, invocation_id=inv_id
                )
            else:
                self._signal_bus.pop_run_counters(run_id)

            if schedule is None:
                continue
            await self._check_max_runs(schedule, chain_depth)
            if chain_action is not None:
                chain_schedule = _merge_chain_action(schedule, chain_action)
                chain_ctx = {
                    **trigger_context,
                    "chain_from": run_id,
                    "parent_status": run_status,
                }
                chain_run_id = short_id(12)
                self._tracked_fire(
                    chain_schedule,
                    chain_run_id,
                    trigger_context=chain_ctx,
                    chain_parent_id=run_id,
                    chain_depth=chain_depth + 1,
                    expect_next_fire_at=NO_CURSOR_CLAIM,
                )

    async def _check_missed_fires(self) -> None:
        try:
            schedules = await self._svc.list_schedules(enabled=True)
            now = time.time()
            for s in schedules:
                if s.get("trigger_type") == "github_poll":
                    # github_poll's cadence is its last fire or poll + poll_interval_sec, not
                    # next_fire_at, so a stale or legacy-persisted value here is not a missed
                    # scheduled occurrence.
                    continue
                next_fire_at = s.get("next_fire_at")
                if next_fire_at is None or next_fire_at > now:
                    continue
                # A schedule_run already recorded for this occurrence means the slot was handled;
                # firing again would double-execute the action, so advance the cursor past it
                # instead.
                if await self._svc.schedule_run_exists_since(s["id"], next_fire_at):
                    next_at = self._compute_next_fire(s, now)
                    fields = self._next_fire_field(s, next_at)
                    if fields:
                        try:
                            await self._svc.update_schedule(s["id"], **fields)
                        except Exception:
                            _log.exception(
                                "Failed to advance next_fire_at past an already-recorded "
                                "occurrence for schedule %s",
                                s.get("id"),
                            )
                    continue
                policy = s.get("missed_fire_policy")
                if policy == "run_once":
                    await self._recover_missed_fire_run_once(s, now)
                else:
                    await self._record_missed_fire_skip(s, now)
        except Exception:
            _log.exception("Missed fire check error")

    async def _recover_missed_fire_run_once(self, schedule: dict, now: float) -> None:
        """Queue exactly one recovery fire for a past-due run_once schedule."""
        # Admission claims first, then the next_fire_at reserve: a refusal must leave the row still
        # due, and clearing an 'at' trigger's next_fire_at before a refusal would strand its single
        # run permanently.
        rate_claim: _RateLimitClaim | None = None
        claim: _MaxRunsClaim | None = None
        slot_claim: _GlobalSlotClaim | None = None
        handed_off = False
        try:
            rate_allowed, rate_claim = await self._reserve_rate_limit(schedule, now=now)
            if not rate_allowed:
                return
            allowed, claim = await self._reserve_max_runs_budget(schedule)
            if not allowed:
                await self._svc.update_schedule(
                    schedule["id"],
                    enabled=0,
                    audit_context=_scheduler_audit_context("scheduler:max-runs"),
                    reason=ReasonRecord(
                        ScheduleDefinitionReasons.DISABLED_MAX_RUNS,
                        f"Missed-fire recovery was refused at max_runs={schedule.get('max_runs')}.",
                        metadata={
                            "disable_cause": "missed_fire_max_runs",
                            "max_runs": schedule.get("max_runs"),
                        },
                    ),
                )
                return
            slot_allowed, slot_claim = await self._reserve_global_slot(
                schedule["id"], path="missed_fire"
            )
            if not slot_allowed:
                return

            next_at = self._compute_next_fire(schedule, now)
            # _next_fire_field, not a bare not-None check: an 'at' trigger's terminal None must be
            # reserved too, or the next tick still sees the past-due instant and queues a duplicate.
            fields = self._next_fire_field(schedule, next_at)
            # This path reserves the cursor before dispatching, so the reserve is where it claims
            # the missed instant. The fire that follows claims the value the reserve WROTE: the
            # local snapshot still holds the pre-reserve value, and claiming that would refuse the
            # recovery against its own reservation.
            claimed = schedule.get("next_fire_at")
            if fields:
                try:
                    reserved = await self._svc.update_schedule(
                        schedule["id"], expect_next_fire_at=claimed, **fields
                    )
                except Exception:
                    # Reserve didn't land: skip recovery and let the normal
                    # tick own this cycle's fire instead of double-running it.
                    _log.exception(
                        "Failed to reserve next_fire_at ahead of missed-fire recovery for "
                        "schedule %s; skipping recovery this cycle",
                        schedule.get("id"),
                    )
                    return
                if not reserved:
                    _log.info(
                        "Missed-fire recovery for schedule %s stood down: another scheduler "
                        "reserved the same missed instant",
                        schedule.get("id"),
                    )
                    return
                claimed = fields.get("next_fire_at", claimed)
            run_id = short_id(12)
            _log.info(
                "Missed fire recovery for schedule %s (%s)",
                schedule["name"],
                schedule["id"],
            )
            self._tracked_fire(
                schedule,
                run_id,
                trigger_context={"missed_recovery": True, "fired_at": now},
                rate_limit_claim=rate_claim,
                max_runs_claim=claim,
                global_slot_claim=slot_claim,
                expect_next_fire_at=claimed,
            )
            handed_off = True
        finally:
            if not handed_off:
                if rate_claim is not None:
                    rate_claim.release()
                if claim is not None:
                    claim.release()
                if slot_claim is not None:
                    slot_claim.release()

    async def _record_missed_fire_skip(self, schedule: dict, now: float) -> None:
        """Record missed-fire skip and advance next_fire_at."""
        skipped_run_id = short_id(12)
        try:
            await create_skipped_run(
                self._svc,
                run_id=skipped_run_id,
                schedule=schedule,
                trigger_context={
                    "skipped_missed_fire": True,
                    "missed_fire_at": schedule.get("next_fire_at"),
                    "checked_at": now,
                },
                now=now,
                reason_code=ScheduleReasons.SKIPPED_MISSED_FIRE,
                reason_summary=(
                    "Schedule fire skipped because the scheduled time "
                    "passed while the server was down or the tick was "
                    "delayed (missed_fire_policy=skip)."
                ),
                metadata={
                    "missed_fire_policy": schedule.get("missed_fire_policy"),
                    "missed_fire_at": schedule.get("next_fire_at"),
                },
            )
            next_at = self._compute_next_fire(schedule, now)
            fields = self._next_fire_field(schedule, next_at)
            if fields:
                await self._svc.update_schedule(schedule["id"], **fields)
        except Exception:
            _log.exception(
                "Failed to record missed-fire skip for schedule %s",
                schedule.get("id"),
            )

    async def _tick(self) -> None:
        now = time.time()

        from lionhub.orchestration.scheduler.lifecycle import run_periodic_reapers
        from lionhub.orchestration.scheduler.settings import REAPER_INTERVAL_SECONDS

        if now - self._last_reaper_run >= REAPER_INTERVAL_SECONDS:
            try:
                await run_periodic_reapers(now=now)
            except Exception:
                _log.exception("Periodic reaper error")
            self._last_reaper_run = now

        from lionhub.orchestration.scheduler.db_maintenance import checkpoint_state_db
        from lionhub.orchestration.scheduler.settings import CHECKPOINT_INTERVAL_SECONDS

        if now - self._last_checkpoint_run >= CHECKPOINT_INTERVAL_SECONDS:
            try:
                await checkpoint_state_db(actor="scheduler_tick")
            except Exception:
                _log.exception("Periodic checkpoint error")
            self._last_checkpoint_run = now

        self._maybe_start_prune(now)

        try:
            await self._deliver_due_dispatches(now)
        except Exception:
            _log.exception("Dispatch outbox delivery scan error")

        self._maybe_start_worker_pass(now)

        # A poll in flight when the read starts can settle after its row was read.
        # Its next scan needs the resulting streak from a fresh snapshot.
        polls_in_flight = {sid for sid, task in self._github_tick_tasks.items() if not task.done()}
        schedules = await self._svc.list_schedules(enabled=True)
        polled = {s.get("id") for s in schedules if s.get("trigger_type") == "github_poll"}
        for sid in [sid for sid in self._github_batches if sid not in polled]:
            self._drop_github_batch(sid)
        for sid in [sid for sid in self._github_poll_attempts if sid not in polled]:
            del self._github_poll_attempts[sid]
        # A head's read wait is otherwise dropped only by its own schedule's due pass, which a
        # schedule deleted, disabled or no longer polling GitHub never runs again.
        for key in [key for key in self._result_read_retry if key[0] not in polled]:
            del self._result_read_retry[key]

        def schedule_order(schedule: dict) -> float:
            # Every row is admitted in oldest-due order, a poll row at the due instant of its next
            # turn. The sort runs outside the per-row guard below, so a value that is not a number
            # sorts last instead of raising here; that row then fails alone in its own evaluation.
            if schedule.get("trigger_type") == "github_poll":
                next_at = self._github_due_at(schedule, now)
            else:
                next_at = schedule.get("next_fire_at")
            if isinstance(next_at, int | float):
                return float(next_at)
            return float("inf")

        failed_schedules = 0
        last_schedule_error: Exception | None = None
        for s in sorted(schedules, key=schedule_order):
            try:
                if s["trigger_type"] == "github_poll":
                    if s["id"] in polls_in_flight and s["id"] not in self._github_batches:
                        continue
                    await self._admit_github_tick(s, now)
                else:
                    nfa = s.get("next_fire_at")
                    if nfa is not None and nfa <= now:
                        await self._maybe_fire(s, now)
                    elif nfa is None:
                        next_at = self._compute_next_fire(s, now)
                        if next_at:
                            await self._svc.update_schedule(
                                s["id"],
                                next_fire_at=next_at,
                                **self._effective_timezone_fields(s),
                            )
            except Exception as exc:
                failed_schedules += 1
                last_schedule_error = exc
                _log.exception("Error evaluating schedule %s", s.get("name"))

        if schedules and failed_schedules == len(schedules):
            raise RuntimeError("every enabled schedule failed during evaluation") from (
                last_schedule_error
            )

    def _github_due_at(self, schedule: dict, now: float) -> float | None:
        """When *schedule*'s next poll turn is due: its held batch's instant, else its cadence's."""
        batch = self._github_batches.get(schedule.get("id"))
        if batch is not None and batch.matches(schedule):
            return batch.due_at
        last_fire = schedule.get("last_fired_at") or 0
        interval = resolve_github_poll_cadence_seconds(schedule)
        if not isinstance(last_fire, int | float) or not isinstance(interval, int | float):
            return None
        attempt = self._github_poll_attempts.get(schedule.get("id"))
        limit = resolve_merged_poll_page_limit(schedule)
        if attempt is None:
            return now if limit is not None else max(last_fire, 0) + interval
        if (
            (limit is not None or attempt.page_limit is not None)
            and attempt.target_generation != schedule.get("poller_target_generation")
        ) or (limit is not None and attempt.page_limit is not None and limit > attempt.page_limit):
            return now
        return max(last_fire, attempt.started_at) + interval

    async def _admit_github_tick(self, schedule: dict, now: float) -> None:
        """Start *schedule*'s poll turn; a batch the fire cap held back takes its slot here.

        The tick reaches the row at the batch's due instant, so the slot reserved here goes to the
        batch ahead of every younger row and behind every older one, as a timed row's does. The
        turn then dispatches the batch without polling, so the slot is never held over a fetch. A
        batch the schedule has moved past is dropped, holding no slot. The next scan uses the
        current target, cursor and cadence.
        """
        sid = schedule["id"]
        batch = self._github_batches.get(sid)
        active = self._github_tick_tasks.get(sid)
        if batch is not None and (active is None or active.done()):
            if not batch.matches(schedule):
                if batch.target_generation != schedule.get("poller_target_generation"):
                    _log.debug(
                        "Schedule %s (%s): dropping GitHub batch target generation %s; "
                        "current generation %s",
                        schedule.get("name"),
                        sid,
                        batch.target_generation,
                        schedule.get("poller_target_generation"),
                    )
                self._drop_github_batch(sid)
                # The dropped batch never got its turn; let the current target be polled afresh.
                self._github_poll_attempts.pop(sid, None)
            elif batch.slot_claim is None:
                allowed, batch.slot_claim = await self._reserve_global_slot(
                    sid, path="github_event"
                )
                if not allowed:
                    await self._maybe_record_deferred(schedule, now)
                    return
        self._start_github_tick(schedule, now)

    def _drop_github_batch(self, sid: str) -> None:
        batch = self._github_batches.pop(sid, None)
        if batch is not None and batch.slot_claim is not None:
            batch.slot_claim.release()
            batch.slot_claim = None

    def _start_github_tick(self, schedule: dict, now: float) -> None:
        """Run this schedule's poll-and-fire pass as a tracked task, one at a time per schedule.

        A pass still in flight from an earlier tick keeps the schedule's turn: the events it has not
        reached are re-listed by its own next poll, and starting a second pass would race it on the
        cursor. The tick records only the hand-off, so one long action no longer stalls every other
        schedule on the box.
        """
        sid = schedule["id"]
        active = self._github_tick_tasks.get(sid)
        if active is not None and not active.done():
            _log.debug(
                "Schedule %s (%s): github poll pass still running; not starting another",
                schedule.get("name"),
                sid,
            )
            return
        task = asyncio.create_task(self._tick_github_guarded(schedule, now))
        self._github_tick_tasks[sid] = task
        self._github_tick_started_at[sid] = time.time()
        task.add_done_callback(lambda done, sid=sid: self._discard_github_tick(sid, done))

    def _discard_github_tick(self, sid: str, done: asyncio.Task) -> None:
        if self._github_tick_tasks.get(sid) is done:
            del self._github_tick_tasks[sid]
            self._github_tick_started_at.pop(sid, None)

    def _current_github_pass(self) -> str | None:
        """The schedule id of the github_poll pass that is the running task, if any: a fire
        awaited inside a pass, chained fires included, runs in the pass's own task."""
        task = asyncio.current_task()
        for sid, pass_task in self._github_tick_tasks.items():
            if pass_task is task:
                return sid
        return None

    def _github_pass_clock(self, pass_sid: str | None, *, running: bool) -> None:
        """Start or stop the stall clock of the pass ``_current_github_pass`` found when the fire
        began, never the one the running task belongs to, since ``spawn_and_wait`` awaits
        ``on_launched`` inside ``asyncio.wait_for``, which runs it in a task of its own on Python
        3.10 and 3.11. The pass is still registered at every call: it awaits the fire, and a
        pass leaves the registry only once it is done."""
        if pass_sid is None:
            return
        if running:
            self._github_tick_started_at[pass_sid] = time.time()
        else:
            self._github_tick_started_at.pop(pass_sid, None)

    async def _tick_github_guarded(self, schedule: dict, now: float) -> None:
        try:
            await self._tick_github(schedule, now)
        except Exception:
            _log.exception("Error evaluating schedule %s", schedule.get("name"))

    async def _deliver_due_dispatches(self, now: float) -> None:
        """Scan due dispatch_outbox rows and attempt delivery; not interval-gated."""
        from lionhub.orchestration.dispatch import deliver_due_dispatches
        from lionhub.state.db import StateDB

        async with StateDB() as db:
            await deliver_due_dispatches(db, now=now)

    def _maybe_start_worker_pass(self, now: float) -> None:
        """Start the ad-hoc task-worker pass as a tracked, single-flight background task."""
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._worker_task = asyncio.create_task(self._run_task_worker_tick_guarded(now))

    async def _run_task_worker_tick_guarded(self, now: float) -> None:
        try:
            await self._run_task_worker_tick(now)
        except Exception:
            _log.exception("Task worker tick error")

    async def _run_task_worker_tick(self, now: float) -> None:
        """Reap lapsed leases and claim/execute eligible host task applications."""
        from lionhub.orchestration.scheduler import worker as _worker
        from lionhub.state.db import StateDB

        if not _worker.TASK_WORKER_ENABLED:
            return

        def _release(claim: Any) -> None:
            if claim is not None:
                claim.release()

        async with StateDB() as db:
            await _worker.worker_tick(
                db,
                worker_id=self._task_worker_id,
                now=now,
                reserve_slot=self._reserve_adhoc_slot,
                release_slot=_release,
            )

    async def _tick_github(self, schedule: dict, now: float) -> None:
        # A held batch is due at once: its events belong to a poll cycle that already came due.
        batch = self._github_batches.pop(schedule["id"], None)
        due_at = self._github_due_at(schedule, now) if batch is None else batch.due_at
        if due_at is None or (batch is None and now < due_at):
            return
        deferred = False
        try:
            deferred = await self._github_due_pass(schedule, now, batch)
        finally:
            if batch is not None and batch.slot_claim is not None:
                # The slot the tick reserved for the batch, which no event of it went on to take.
                batch.slot_claim.release()
                batch.slot_claim = None
            # Any outcome of a due pass but a capacity deferral, a raise included, ends the
            # schedule's deferral episode, so the next deferral logs and records as a new one.
            if not deferred:
                self._deferred_log_counts.pop(schedule["id"], None)
            self._end_rate_limit_pass(schedule["id"])
        # After the slot is released: the deadline pass reads GitHub and sends alerts, and no
        # fire waits on it.
        await self._check_result_deadlines(schedule, now)

    async def _record_result_heads(self, schedule: dict, polled: list[Any], now: float) -> None:
        """Note when a schedule with ``result_within`` first saw each head its poll listed.

        Every head the filter admits is noted, run on or passed over as already run, since its
        deadline counts from the first poll that saw it. A head the filter excludes is owed no
        result and is not noted. A failure to record is logged and never stops the pass.
        """
        if (schedule.get("github_filter") or {}).get("result_within") is None:
            return
        try:
            await self._svc.record_github_result_heads(
                schedule["id"],
                schedule.get("github_repo"),
                [
                    (item.event.get("pr_number"), item.event.get("head_sha"))
                    for item in polled
                    if item.dispatchable
                ],
                seen_at=now,
            )
        except Exception:
            _log.exception(
                "Could not record the pull request heads schedule %s saw", schedule.get("name")
            )

    async def _check_result_deadlines(self, schedule: dict, now: float) -> None:
        """Alert the notify target about each head left without a completed result too long.

        A head is due once ``result_within`` has passed since a poll first saw it. A due head
        whose result file names ``completed`` is settled: owed nothing, and not read again. For
        any other, the pull request is read from GitHub first: a pull request no longer open
        takes its rows with it, a head it has moved past takes its own, and only an open pull
        request still on that head is alerted about, once. One pass reads GitHub at most
        ``_RESULT_READS_PER_PASS`` times; the heads left over wait for a later pass. A head whose
        pull request could not be read waits ``_RESULT_READ_RETRY_SECONDS`` before the next
        read, twice that after a second failure in a row, and so on up to
        ``_RESULT_READ_RETRY_MAX_SECONDS``. Nothing here raises but cancellation.
        """
        sid = schedule["id"]
        github_filter = schedule.get("github_filter") or {}
        raw_within = github_filter.get("result_within")
        if raw_within is None:
            self._drop_result_read_retries(sid, keep=())
            return
        result_dir = github_filter.get("result_dir")
        target = github_filter.get("notify")
        try:
            within = result_within_seconds(raw_within)
        except ValueError as exc:
            _log.warning("Schedule %s: no result deadline checked: %s", schedule.get("name"), exc)
            return
        if not result_dir or not target:
            self._drop_result_read_retries(sid, keep=())
            return
        try:
            due = await self._svc.due_github_result_heads(sid, seen_before=now - within)
        except Exception:
            _log.exception("Could not read the due heads of schedule %s", schedule.get("name"))
            return
        self._drop_result_read_retries(
            sid, keep={(sid, row["repo"], row["pr_number"], row["head_sha"]) for row in due}
        )
        reads_left = [_RESULT_READS_PER_PASS]
        for row in due:
            try:
                await self._check_result_deadline(
                    schedule,
                    row,
                    result_dir=result_dir,
                    target=target,
                    within=within,
                    now=now,
                    reads_left=reads_left,
                )
            except Exception:
                _log.exception(
                    "Schedule %s: could not check the result deadline of %s#%s at %s",
                    schedule.get("name"),
                    row.get("repo"),
                    row.get("pr_number"),
                    row.get("head_sha"),
                )

    async def _check_result_deadline(
        self,
        schedule: dict,
        row: dict[str, Any],
        *,
        result_dir: str,
        target: str,
        within: float,
        now: float,
        reads_left: list[int],
    ) -> None:
        """Settle one due head: its completed result found, its row deleted, or one alert sent.

        *reads_left* holds how many GitHub reads the pass has left; a read takes one, and with
        none left the head waits for a later pass.
        """
        from .github import github_pull_head

        sid = schedule["id"]
        repo, pr_number, head_sha = row["repo"], row["pr_number"], row["head_sha"]
        key = (sid, repo, pr_number, head_sha)
        result = _result_file.ResultTarget.build(result_dir, repo, pr_number, head_sha)
        if await _missing_result_case(result) is None:
            await self._settle_result_head(key, now)
            return
        retry = self._result_read_retry.get(key)
        if retry is not None and now < retry[0]:
            return
        if reads_left[0] <= 0:
            return
        reads_left[0] -= 1
        pull = await github_pull_head(repo, pr_number)
        if pull is None:
            failures = 1 if retry is None else retry[1] + 1
            # The count goes on growing while the reads keep failing, and past about a thousand
            # the power no longer fits a float; the wait is long past its most well before
            # _RESULT_READ_RETRY_DOUBLINGS.
            doublings = min(failures - 1, _RESULT_READ_RETRY_DOUBLINGS)
            delay = min(_RESULT_READ_RETRY_SECONDS * 2**doublings, _RESULT_READ_RETRY_MAX_SECONDS)
            self._result_read_retry[key] = (now + delay, failures)
            return
        self._result_read_retry.pop(key, None)
        state, current_head = pull
        if state != "open":
            await self._svc.delete_github_result_heads(sid, repo, pr_number)
            return
        if current_head != head_sha:
            await self._svc.delete_github_result_heads(sid, repo, pr_number, head_sha=head_sha)
            return
        # Read again: the run on this head may have finished while GitHub was asked.
        case = await _missing_result_case(result)
        if case is None:
            await self._settle_result_head(key, now)
            return
        if not await self._svc.claim_github_result_alert(
            sid, repo, pr_number, head_sha, alerted_at=now
        ):
            return
        try:
            project_dir = await _resolve_action_cwd(schedule)
        except Exception:
            project_dir = None
        outcome = await _result_notice.send_missing_result_alert(
            target,
            result,
            case=case,
            first_seen_at=row["first_seen_at"],
            result_within=within,
            alerted_at=now,
            notify_command=schedule.get("notify_command"),
            project_dir=project_dir,
        )
        if outcome.delivered:
            _log.info(
                "Schedule %s: %s#%s head %s has no completed result after %ss (%s); alerted %s",
                schedule.get("name"),
                repo,
                pr_number,
                head_sha,
                int(within),
                case,
                target,
            )
        else:
            _log.warning(
                "Schedule %s: the missing-result alert for %s#%s head %s was not delivered: %s",
                schedule.get("name"),
                repo,
                pr_number,
                head_sha,
                outcome.reason,
            )

    async def _settle_result_head(self, key: tuple[str, str, int, str], now: float) -> None:
        """Mark a due head whose completed result was found, so later passes do not read it."""
        self._result_read_retry.pop(key, None)
        sid, repo, pr_number, head_sha = key
        await self._svc.settle_github_result_head(sid, repo, pr_number, head_sha, settled_at=now)

    def _drop_result_read_retries(
        self, sid: str, *, keep: Collection[tuple[str, str, int, str]]
    ) -> None:
        """Forget the read retries of *sid*'s heads that are not in *keep*."""
        for key in [k for k in self._result_read_retry if k[0] == sid and k not in keep]:
            del self._result_read_retry[key]

    async def _github_due_pass(
        self, schedule: dict, now: float, batch: _GithubBatch | None = None
    ) -> bool:
        """Account for one settled poll pass without changing its dispatch result."""
        observation = _GithubPollObservation(schedule.get("poller_target_generation"))
        try:
            deferred = await self._github_due_pass_observed(schedule, now, batch, observation)
        except BaseException:
            if observation.reset_after(settled=False) is True:
                try:
                    await self._svc.record_github_poll_stagnation(
                        schedule["id"],
                        reset=True,
                        expected_target_generation=observation.target_generation,
                    )
                except BaseException:
                    # Progress accounting cannot replace the error or cancellation being unwound.
                    _log.exception(
                        "Failed to record github progress for schedule %s", schedule["id"]
                    )
            raise
        reset = observation.reset_after(settled=True)
        if reset is not None:
            if reset:
                await self._svc.record_github_poll_stagnation(
                    schedule["id"],
                    reset=True,
                    expected_target_generation=observation.target_generation,
                )
            else:
                await self._svc.record_github_poll_stagnation(
                    schedule["id"],
                    reset=False,
                    page_limit=observation.page_limit,
                    expected_target_generation=observation.target_generation,
                )
        return deferred

    async def _github_target_current(
        self, schedule: dict, observation: _GithubPollObservation
    ) -> bool:
        expected = observation.target_generation
        if expected is None:
            return True
        current = await self._svc.get_schedule(schedule["id"])
        actual = current.get("poller_target_generation") if current is not None else None
        if actual == expected:
            return True
        if not observation.stale_logged:
            _log.debug(
                "Schedule %s (%s): dropping GitHub poll target generation %s; current generation %s",
                schedule.get("name"),
                schedule["id"],
                expected,
                actual,
            )
            observation.stale_logged = True
        return False

    async def _github_due_pass_observed(
        self,
        schedule: dict,
        now: float,
        batch: _GithubBatch | None,
        observation: _GithubPollObservation,
    ) -> bool:
        """Run one due poll-and-fire pass; True only when the fire cap deferred it.

        *batch* holds events an earlier pass found while the cap was full. This pass dispatches
        them instead of polling, the first on the slot the tick reserved for it, if it holds one.
        """
        if batch is not None and not batch.matches(schedule):
            # The schedule moved on while the events waited, so the poll re-lists what is still
            # due from where it now stands, and it holds no slot while it does.
            if batch.slot_claim is not None:
                batch.slot_claim.release()
                batch.slot_claim = None
            if batch.target_generation != observation.target_generation:
                _log.debug(
                    "Schedule %s (%s): dropping GitHub batch target generation %s; "
                    "current generation %s",
                    schedule.get("name"),
                    schedule["id"],
                    batch.target_generation,
                    observation.target_generation,
                )
            batch = None
        observation.from_batch = batch is not None
        due_at = batch.due_at if batch is not None else self._github_due_at(schedule, now)
        if await self._check_budget(schedule):
            await self._disable_for_budget_exhausted(schedule, now)
            return False

        rate_allowed, pre_rate_claim = await self._reserve_rate_limit(schedule, now=now)
        if not rate_allowed:
            self._log_rate_limited(schedule, "github events deferred without polling or disabling")
            return False

        # The poll is a trigger check, not a fire, so it holds no global slot while it fetches: a
        # slow or rate-limited poll would otherwise keep a slot from every other schedule for its
        # whole duration. It polls even when the cap is full, since only the events it finds can
        # compete for the next free slot: each event below reserves its own, and those that find
        # none are held, ahead of the cursor, for the poll's next turn.
        from .github import github_poll

        sid = schedule["id"]
        # Every await between reserving pre_rate_claim and handing it to the first dispatched
        # _fire() must release it on failure, or a transient error mid-poll leaks the claim
        # permanently. It is nulled the moment it is handed off or released inline, so this finally
        # only fires for the untouched case.
        try:
            if batch is not None:
                polled = batch.items
            else:
                observation.page_limit = resolve_merged_poll_page_limit(schedule)
                self._github_poll_attempts[sid] = _GithubPollAttempt(
                    now, observation.target_generation, observation.page_limit
                )
                poll_result = await github_poll(schedule)
                observation.poll_status = poll_result.poll_status
                observation.scan_complete = poll_result.scan_complete
                polled = poll_result.items
                if not poll_result.scan_complete:
                    _log.info(
                        "Schedule %s (%s): merged-PR scan truncated this poll "
                        "(page cap reached or a pagination fetch error) -- "
                        "no events released; the cursor stays unchanged "
                        "until a complete scan establishes merge order",
                        schedule.get("name"),
                        sid,
                    )

                # Observer self-health: stamp the health columns from this poll's outcome whether
                # or not it returned items, so a healthy-empty poll resets the blind clock exactly
                # like one that found PRs and a quiet repo never false-alarms. An error leaves both
                # columns untouched, so the age metric climbs on its own.
                if poll_result.poll_status == "ok":
                    await self._svc.update_schedule(
                        sid, last_healthy_poll_at=now, poller_consecutive_401=0
                    )
                elif poll_result.poll_status == "auth_error":
                    await self._svc.update_schedule(
                        sid,
                        poller_consecutive_401=(schedule.get("poller_consecutive_401") or 0) + 1,
                    )
                if not await self._github_target_current(schedule, observation):
                    return False

            if not polled:
                return False

            # With once_per_head, a PR whose head commit this schedule already ran on is passed over
            # like a filtered-out PR: a comment, label or title edit moves updated_at and lists the
            # PR again, but there is nothing new to run on. Read once per poll, before any dispatch.
            fired_heads: set[tuple[int, str]] = set()
            if (schedule.get("github_filter") or {}).get("once_per_head") is True:
                fired_heads = await self._svc.dispatched_github_heads(
                    sid,
                    [
                        (item.event.get("pr_number"), item.event.get("head_sha"))
                        for item in polled
                        if item.dispatchable
                    ],
                )
            await self._record_result_heads(schedule, polled, now)

            cursor = schedule.get("github_cursor")
            drop_reason: str | None = None
            dropped_prs: list[Any] = []
            # One poll cycle is one due instant, however many events it carries. The first event
            # to dispatch claims that instant on behalf of the whole batch; the rest are already
            # inside a cycle this scheduler won, and every event of a batch resolves to the same
            # next_fire_at, so re-claiming it would either refuse every event after the first or,
            # since the value does not change between them, match twice and separate nothing.
            # github_cursor is what distinguishes one event of a batch from the next: it advances
            # per event, in the same transaction as that event's occurrence. Claiming it per event
            # is what stops a second scheduler that polled after this one committed an earlier
            # event from dispatching a later one this scheduler has not reached yet.
            unclaimed_poll_cycle = batch is None or not batch.cycle_claimed
            claimed_cursor = schedule.get("github_cursor")
            slot_reserved = False
            cap_deferred = False
            held_back: list[Any] | None = None

            for idx, item in enumerate(polled):
                if not item.dispatchable:
                    # Filtered-out PRs consume no budget, and the cursor can always advance past
                    # them so they are not re-listed forever.
                    cursor = item.cursor
                    continue
                if (item.event.get("pr_number"), item.event.get("head_sha")) in fired_heads:
                    _log.debug(
                        "Schedule %s (%s): PR %s head %s already ran (once_per_head); "
                        "advancing the cursor past it",
                        schedule.get("name"),
                        sid,
                        item.event.get("pr_number"),
                        item.event.get("head_sha"),
                    )
                    cursor = item.cursor
                    continue

                rate_claim: _RateLimitClaim | None = None
                max_runs_claim: _MaxRunsClaim | None = None
                slot_claim: _GlobalSlotClaim | None = None
                admission_handed_off = False
                try:
                    if pre_rate_claim is not None:
                        rate_claim, pre_rate_claim = pre_rate_claim, None
                    else:
                        rate_allowed, rate_claim = await self._reserve_rate_limit(schedule, now=now)
                        if not rate_allowed:
                            drop_reason = f"rolling rate limit {schedule.get('rate_limit')} reached"
                            # The line below logs this refusal, so it opens the episode and the
                            # next poll's refusal before polling does not log it a second time.
                            self._rate_limited_this_pass.add(sid)
                            self._rate_limited_logged.add(sid)
                            dropped_prs = [
                                e.event.get("pr_number") for e in polled[idx:] if e.dispatchable
                            ]
                            break

                    if batch is not None and batch.slot_claim is not None:
                        slot_claim, batch.slot_claim = batch.slot_claim, None
                    else:
                        slot_allowed, slot_claim = await self._reserve_global_slot(
                            sid, path="github_event"
                        )
                        if not slot_allowed:
                            drop_reason = "global concurrent-fire cap reached"
                            held_back = polled[idx:]
                            dropped_prs = [
                                e.event.get("pr_number") for e in held_back if e.dispatchable
                            ]
                            # Before any event of this pass took a slot, the cap deferred the
                            # whole pass.
                            cap_deferred = not slot_reserved
                            break
                    slot_reserved = True

                    allowed, max_runs_claim = await self._reserve_max_runs_budget(schedule)
                    if not allowed:
                        drop_reason = f"max_runs={schedule.get('max_runs')} exhausted"
                        dropped_prs = [
                            e.event.get("pr_number") for e in polled[idx:] if e.dispatchable
                        ]
                        break

                    ctx = {
                        "github_events": [item.event],
                        "repo": schedule.get("github_repo"),
                        "fired_at": now,
                    }
                    run_id = short_id(12)
                    admission_handed_off = True
                    # The pass waits on the action it dispatches, however long that runs: _fire_inner
                    # stops the pass's stall clock while the process runs and starts it again when
                    # the process exits, so the store writes on either side stay timed.
                    fired = await self._fire(
                        schedule,
                        run_id,
                        trigger_context=ctx,
                        rate_limit_claim=rate_claim,
                        max_runs_claim=max_runs_claim,
                        global_slot_claim=slot_claim,
                        # Advances github_cursor inside the same atomic transaction as this event's
                        # occurrence insert, durably before the action runs, closing the double-fire
                        # hazard of batching the cursor write until after the loop.
                        extra_schedule_fields={"github_cursor": item.cursor},
                        expect_next_fire_at=(
                            schedule.get("next_fire_at")
                            if unclaimed_poll_cycle
                            else NO_CURSOR_CLAIM
                        ),
                        expect_github_cursor=claimed_cursor,
                        github_poll_observation=observation,
                    )
                    if fired:
                        unclaimed_poll_cycle = False
                        # Only a written advance moves the claim. Skipped events move the local
                        # read position below without writing, so following that instead would
                        # claim a value no transaction ever put in the row.
                        claimed_cursor = item.cursor
                    if not fired:
                        if observation.claim_lost:
                            await self._github_target_current(schedule, observation)
                            return False
                        # A refusal before a process started means nothing ran, so re-offering the
                        # event is not a re-execution. Bounded, because a refusal can be a property
                        # of this one event rather than the schedule, and holding the cursor forever
                        # would block every later event.
                        refusals = await self._record_predispatch_refusal(
                            schedule, item.cursor, observation
                        )
                        if refusals is None:
                            await self._github_target_current(schedule, observation)
                            return False
                        if refusals < _MAX_PREDISPATCH_REFUSALS:
                            # Stop rather than trying the rest: if the cause is the schedule, later
                            # events refuse identically and each burns a budget unit doing so.
                            drop_reason = (
                                f"an earlier event refused before dispatch "
                                f"({refusals}/{_MAX_PREDISPATCH_REFUSALS} attempts)"
                            )
                            dropped_prs = [
                                e.event.get("pr_number") for e in polled[idx:] if e.dispatchable
                            ]
                            break
                        _log.warning(
                            "Schedule %s (%s): event (PR %s, updated_at %s) refused "
                            "before dispatch %d times; recording the refusal as "
                            "terminal for it and advancing the cursor past it so "
                            "later events are not blocked behind it",
                            schedule.get("name"),
                            sid,
                            item.event.get("pr_number"),
                            item.updated_at,
                            refusals,
                        )
                        cursor = item.cursor
                        if not await self._clear_predispatch_refusals(schedule, observation):
                            await self._github_target_current(schedule, observation)
                            return False
                        # The advance rides the trailing batched write below, since the refusing
                        # fire wrote its failed run row without a cursor advance; a crash here just
                        # re-offers the event.
                        continue
                    if not await self._clear_predispatch_refusals(schedule, observation):
                        await self._github_target_current(schedule, observation)
                        return False
                    # Tracked locally for the batched trailing write below, and idempotent if this
                    # event's own fire already persisted the same cursor value.
                    cursor = item.cursor
                finally:
                    if not admission_handed_off:
                        if rate_claim is not None:
                            rate_claim.release()
                        if max_runs_claim is not None:
                            max_runs_claim.release()
                        if slot_claim is not None:
                            slot_claim.release()

            if drop_reason and dropped_prs:
                _log.info(
                    "Schedule %s (%s): %d github event(s) not dispatched this "
                    "poll (%s); PR(s) %s %s",
                    schedule.get("name"),
                    sid,
                    len(dropped_prs),
                    drop_reason,
                    dropped_prs,
                    "held for the next free slot"
                    if held_back is not None
                    else "deferred to the next poll",
                )

            # Safety-net batched write: every dispatched event already advanced github_cursor
            # atomically with its own occurrence insert. This only still does work when the loop
            # ends on non-dispatched or filtered items, or when nothing fired at all, both no-
            # occurrence cases with nothing to be atomic with.
            if cursor != schedule.get("github_cursor"):
                # guard_cursor_forward: this value derives from the snapshot read at tick start, so
                # it must not undo a cursor an operator moved forward while the poll was in flight.
                updated = await self._svc.update_schedule(
                    sid,
                    github_cursor=cursor,
                    guard_cursor_forward=True,
                    **_target_generation_kwargs(observation.target_generation),
                )
                if updated is False and not await self._github_target_current(
                    schedule, observation
                ):
                    return False
            if held_back is not None:
                if not await self._github_target_current(schedule, observation):
                    return False
                # The events the cap held back compete again at this poll's own due instant, ahead
                # of every younger row, without a second poll.
                self._github_batches[sid] = _GithubBatch(
                    due_at=due_at,
                    items=held_back,
                    target=_github_poll_target(schedule) | {"github_cursor": cursor},
                    cycle_claimed=not unclaimed_poll_cycle,
                    target_generation=observation.target_generation,
                )
                observation.held = True
            if cap_deferred:
                await self._maybe_record_deferred(schedule, now)
                return True
        finally:
            if pre_rate_claim is not None:
                pre_rate_claim.release()
        return False

    async def _record_predispatch_refusal(
        self, schedule: dict, event_cursor: str, observation: _GithubPollObservation
    ) -> int | None:
        """Count one pre-dispatch refusal of the event at *event_cursor*; returns the new total."""
        prior = schedule.get("predispatch_refusal_count") or 0
        if schedule.get("predispatch_refusal_event") != event_cursor:
            prior = 0
        count = prior + 1
        updated = await self._svc.update_schedule(
            schedule["id"],
            predispatch_refusal_event=event_cursor,
            predispatch_refusal_count=count,
            **_target_generation_kwargs(observation.target_generation),
        )
        if updated is False:
            return None
        # Keep this tick's snapshot in step, so a second refusal within the
        # same poll counts from the value just written.
        schedule["predispatch_refusal_event"] = event_cursor
        schedule["predispatch_refusal_count"] = count
        return count

    async def _clear_predispatch_refusals(
        self, schedule: dict, observation: _GithubPollObservation
    ) -> bool:
        """Drop the pre-dispatch refusal streak once the cursor moves past the event."""
        if not schedule.get("predispatch_refusal_count") and not schedule.get(
            "predispatch_refusal_event"
        ):
            return True
        updated = await self._svc.update_schedule(
            schedule["id"],
            predispatch_refusal_event=None,
            predispatch_refusal_count=0,
            **_target_generation_kwargs(observation.target_generation),
        )
        if updated is False:
            return False
        schedule["predispatch_refusal_event"] = None
        schedule["predispatch_refusal_count"] = 0
        return True

    async def _reserve_max_runs_budget(self, schedule: dict) -> tuple[bool, _MaxRunsClaim | None]:
        """Atomically claim one top-level fire against ``max_runs``; returns (allowed, claim)."""
        max_runs = schedule.get("max_runs")
        if not max_runs:
            return True, None
        sid = schedule["id"]
        async with self._max_runs_lock:
            inflight = self._max_runs_inflight.get(sid, 0)
            # Persisted 'running' rows count budget alongside terminal ones, since a fire spends
            # budget when it fires rather than when it resolves. Claims cover only the pre-commit
            # window, so summing the two counts each fire exactly once.
            fired = await self._svc.count_schedule_runs(
                sid,
                chain_depth=0,
                statuses=("running", *TERMINAL_RUN_STATUSES),
            )
            if fired + inflight >= max_runs:
                return False, None
            self._max_runs_inflight[sid] = inflight + 1
            return True, _MaxRunsClaim(self, sid)

    def _release_max_runs_claim(self, schedule_id: str) -> None:
        remaining = self._max_runs_inflight.get(schedule_id, 0) - 1
        if remaining > 0:
            self._max_runs_inflight[schedule_id] = remaining
        else:
            self._max_runs_inflight.pop(schedule_id, None)

    async def _reserve_rate_limit(
        self, schedule: dict, *, now: float
    ) -> tuple[bool, _RateLimitClaim | None]:
        """Reserve one fire inside the schedule's rolling time window."""
        config = validate_rate_limit(schedule.get("rate_limit"))
        if config is None:
            return True, None
        max_fires, window_sec = config
        sid = schedule["id"]
        cutoff = now - window_sec
        async with self._rate_limit_lock:
            reservations = self._rate_limit_inflight.get(sid, {})
            active = {
                token: reserved_at
                for token, reserved_at in reservations.items()
                if reserved_at >= cutoff
            }
            if active:
                self._rate_limit_inflight[sid] = active
            else:
                self._rate_limit_inflight.pop(sid, None)
            inflight = len(active)
            used = await self._svc.count_schedule_runs(
                sid,
                chain_depth=0,
                statuses=("running", *TERMINAL_RUN_STATUSES),
                fired_after=cutoff,
            )
            if used + inflight >= max_fires:
                return False, None
            token = uuid.uuid4().hex
            active[token] = now
            self._rate_limit_inflight[sid] = active
            return True, _RateLimitClaim(self, sid, token)

    def _release_rate_limit_claim(self, schedule_id: str, token: str) -> None:
        reservations = self._rate_limit_inflight.get(schedule_id)
        if reservations is None:
            return
        reservations.pop(token, None)
        if not reservations:
            self._rate_limit_inflight.pop(schedule_id, None)

    @property
    def global_slot_holders(self) -> list[dict[str, Any]]:
        """Return a snapshot of the scheduled-fire claims currently holding capacity."""
        return [
            {
                "schedule_id": claim.schedule_id,
                "path": claim.path,
                "acquired_at": claim.acquired_at,
            }
            for claim in sorted(
                self._global_slot_claims,
                key=lambda claim: (claim.acquired_at, claim.schedule_id, claim.path),
            )
        ]

    async def _reserve_global_slot(
        self, schedule_id: str, *, path: str
    ) -> tuple[bool, _GlobalSlotClaim | None]:
        """Atomically claim one global concurrent-fire slot; returns (allowed, claim)."""
        from lionhub.orchestration.scheduler.settings import MAX_SCHEDULED_CONCURRENT

        if MAX_SCHEDULED_CONCURRENT <= 0:
            return True, None
        async with self._global_slot_lock:
            if self._global_inflight >= MAX_SCHEDULED_CONCURRENT:
                return False, None
            claim = _GlobalSlotClaim(self, schedule_id, path=path, acquired_at=time.time())
            self._global_slot_claims.add(claim)
            self._global_inflight += 1
            return True, claim

    def _release_global_slot(self, claim: _GlobalSlotClaim) -> None:
        if claim not in self._global_slot_claims:
            return
        self._global_slot_claims.remove(claim)
        self._global_inflight = max(0, self._global_inflight - 1)

    async def _reserve_adhoc_slot(self) -> tuple[bool, _AdhocSlotClaim | None]:
        """Atomically claim one ad-hoc worker slot from its own independent counter."""
        from lionhub.orchestration.scheduler.settings import MAX_ADHOC_CONCURRENT

        if MAX_ADHOC_CONCURRENT <= 0:
            return True, None
        async with self._adhoc_slot_lock:
            if self._adhoc_inflight >= MAX_ADHOC_CONCURRENT:
                return False, None
            self._adhoc_inflight += 1
            return True, _AdhocSlotClaim(self)

    def _release_adhoc_slot(self) -> None:
        self._adhoc_inflight = max(0, self._adhoc_inflight - 1)

    def _log_rate_limited(self, schedule: dict, outcome: str) -> None:
        """Log a schedule's rolling rate-limit episode once; the tick loop re-checks it every pass."""
        sid = schedule["id"]
        self._rate_limited_this_pass.add(sid)
        if sid in self._rate_limited_logged:
            return
        self._rate_limited_logged.add(sid)
        _log.info(
            "Schedule %s (%s) reached rolling rate limit %s; %s",
            schedule.get("name"),
            sid,
            schedule.get("rate_limit"),
            outcome,
        )

    def _end_rate_limit_pass(self, sid: str) -> None:
        """Close a due pass: a pass the rate limit did not refuse ends the schedule's episode."""
        if sid in self._rate_limited_this_pass:
            self._rate_limited_this_pass.discard(sid)
        else:
            self._rate_limited_logged.discard(sid)

    async def _maybe_record_deferred(self, schedule: dict, now: float) -> None:
        """Log each capacity-deferral episode once and throttle its skipped-run records."""
        sid = schedule["id"]
        count = self._deferred_log_counts.get(sid, 0) + 1
        self._deferred_log_counts[sid] = count
        if count == 1:
            from lionhub.orchestration.scheduler.settings import MAX_SCHEDULED_CONCURRENT

            _log.info(
                "Schedule %s (%s) deferred: global concurrent-fire cap reached "
                "(inflight=%d, cap=%d); will retry next tick",
                schedule.get("name"),
                sid,
                self._global_inflight,
                MAX_SCHEDULED_CONCURRENT,
            )
        if count % _DEFERRED_RECORD_EVERY != 1:
            return
        skipped_run_id = short_id(12)
        await create_skipped_run(
            self._svc,
            run_id=skipped_run_id,
            schedule=schedule,
            trigger_context={"deferred_capacity": True, "fired_at": now},
            now=now,
            reason_code=ScheduleReasons.DEFERRED_CAPACITY,
            reason_summary=(
                "Schedule fire deferred: global concurrent-fire cap reached; will retry next tick."
            ),
            metadata={"deferral_count": count},
        )

    async def _check_budget(self, schedule: dict) -> bool:
        """True if the schedule exhausted its spend budget: a pre-fire gate, not an interrupt."""
        budget_usd = schedule.get("budget_usd")
        budget_tokens = schedule.get("budget_tokens")
        if not budget_usd and not budget_tokens:
            return False
        spend = await self._svc.sum_schedule_spend(schedule["id"])
        if spend.get("unreported_sessions"):
            _log.warning(
                "Schedule %s (%s) budget check: %d spawned session(s) never reported "
                "cost; observed cost_usd=%.4f/tokens=%d may undercount actual spend.",
                schedule.get("name"),
                schedule["id"],
                spend["unreported_sessions"],
                spend["cost_usd"],
                spend["tokens"],
            )
        if budget_usd and spend["cost_usd"] >= budget_usd:
            return True
        if budget_tokens and spend["tokens"] >= budget_tokens:
            return True
        return False

    async def _disable_for_budget_exhausted(self, schedule: dict, now: float) -> None:
        """Auto-disable a schedule that exhausted its spend budget, recording why."""
        try:
            spend = await self._svc.sum_schedule_spend(schedule["id"])
        except Exception:
            _log.warning(
                "Could not re-read the spend rollup for schedule %s while "
                "disabling it for budget exhaustion; recording the "
                "unreported-session count as unknown",
                schedule["id"],
                exc_info=True,
            )
            spend = {}
        _log.info(
            "Schedule %s (%s) has exhausted its budget (budget_usd=%s, budget_tokens=%s); "
            "disabling instead of firing",
            schedule.get("name"),
            schedule["id"],
            schedule.get("budget_usd"),
            schedule.get("budget_tokens"),
        )
        skipped_run_id = short_id(12)
        await create_skipped_run(
            self._svc,
            run_id=skipped_run_id,
            schedule=schedule,
            trigger_context={"budget_exhausted": True, "fired_at": now},
            now=now,
            reason_code=ScheduleReasons.BUDGET_EXHAUSTED,
            reason_summary=(
                "Schedule fire refused and the schedule disabled because its "
                "configured spend budget is exhausted."
            ),
            metadata={
                "budget_usd": schedule.get("budget_usd"),
                "budget_tokens": schedule.get("budget_tokens"),
                "unreported_sessions": spend.get("unreported_sessions"),
            },
        )
        await self._svc.update_schedule(
            schedule["id"],
            enabled=0,
            audit_context=_scheduler_audit_context("scheduler:budget"),
            reason=ReasonRecord(
                ScheduleDefinitionReasons.DISABLED_BUDGET_EXHAUSTED,
                "The configured spend budget was exhausted.",
                metadata={
                    "disable_cause": "budget_exhausted",
                    "budget_usd": schedule.get("budget_usd"),
                    "budget_tokens": schedule.get("budget_tokens"),
                    "cost_usd": spend.get("cost_usd"),
                    "tokens": spend.get("tokens"),
                    "unreported_sessions": spend.get("unreported_sessions"),
                },
            ),
        )

    async def _evaluate_threshold_breach(self, schedule: dict, now: float) -> dict[str, Any] | None:
        """Evaluate ``threshold_config`` against live metrics; None when in bounds."""
        config = schedule.get("threshold_config")
        if not config:
            return None
        metric = config["metric"]
        op = config["op"]
        threshold_value = float(config["value"])
        window_minutes = int(config["window_minutes"])
        window_start = now - window_minutes * 60
        observed = await self._svc.metric_value(metric, window_start)
        if not _threshold.compare(op, observed, threshold_value):
            return None
        breach: dict[str, Any] = {
            "metric": metric,
            "op": op,
            "value": observed,
            "threshold": threshold_value,
            "window_minutes": window_minutes,
        }
        # total_cost_usd reads an unreported session as $0, so surface how many sessions in this
        # window carried no cost data at all, and a breach or its absence is not mistaken for a
        # complete reading.
        unreported = await self._svc.metric_unreported_sessions(metric, window_start)
        if unreported:
            breach["unreported_sessions"] = unreported
            breach["spend_is_partial"] = True
        return breach

    async def _record_evaluation_without_firing(self, schedule: dict, now: float) -> None:
        """Record a completed evaluation and advance next_fire_at, firing nothing."""
        next_at = self._compute_next_fire(schedule, now)
        fields: dict[str, float] = {"last_evaluated_at": now}
        if next_at:
            fields["next_fire_at"] = next_at
        await self._svc.update_schedule(schedule["id"], **fields)

    async def _mark_threshold_evaluated(self, schedule: dict, now: float) -> None:
        """Stamp the liveness watermark for an evaluation that found a breach."""
        await self._svc.update_schedule(schedule["id"], last_evaluated_at=now)

    async def _maybe_fire(self, schedule: dict, now: float) -> None:
        deferred = False
        try:
            deferred = await self._evaluate_due_fire(schedule, now)
        finally:
            # Any outcome of a due evaluation but a capacity deferral, a raise included, ends the
            # schedule's deferral episode, so the next deferral logs and records as a new one. A
            # manual trigger is not a due evaluation and leaves the episode where it is.
            if not deferred:
                self._deferred_log_counts.pop(schedule["id"], None)
            self._end_rate_limit_pass(schedule["id"])

    async def _evaluate_due_fire(self, schedule: dict, now: float) -> bool:
        """Run one due evaluation; True only when the fire cap deferred it."""
        threshold_extra: dict[str, Any] | None = None
        threshold_claim: _ThresholdCooldownClaim | None = None
        if schedule.get("threshold_config"):
            breach = await self._evaluate_threshold_breach(schedule, now)
            if breach is None:
                await self._record_evaluation_without_firing(schedule, now)
                return False
            # Cooldown: suppress refiring while still within the metric's own window of the last
            # alert, so a sustained breach does not fire every tick. The cadence advances
            # underneath, so the next tick re-checks once it lapses.
            cooldown_sec = breach["window_minutes"] * 60
            sid = schedule["id"]
            last_alert_at = schedule.get("last_alert_at")
            in_cooldown = last_alert_at is not None and now - last_alert_at < cooldown_sec
            # in_pending closes the race last_alert_at alone cannot: a fire reserved by an earlier
            # tick whose durable stamp has not landed still reads as out of cooldown. This gate and
            # the reservation below it are both synchronous, so no second tick can slip between
            # them.
            if in_cooldown or sid in self._threshold_pending:
                await self._record_evaluation_without_firing(schedule, now)
                return False
            self._threshold_pending.add(sid)
            threshold_claim = _ThresholdCooldownClaim(self, sid)
            threshold_extra = breach

        # Every await from here through _tracked_fire() must release threshold_claim, and the other
        # claims once reserved, on failure; a raise mid-gate would leak the reservation and mute the
        # alert until restart. handed_off flips True only once _tracked_fire() has launched and
        # taken ownership.
        rate_claim: _RateLimitClaim | None = None
        claim: _MaxRunsClaim | None = None
        slot_claim: _GlobalSlotClaim | None = None
        handed_off = False
        try:
            if threshold_extra is not None:
                # Every remaining outcome returns through a path of its own, so the watermark is
                # stamped here once, ahead of all of them. It sits inside the try because the
                # cooldown reservation is already held, and a failure writing the watermark has to
                # give that back.
                await self._mark_threshold_evaluated(schedule, now)

            if schedule.get("overlap_policy") == "skip" and schedule["id"] in self._running:
                _log.debug("Skipping overlapping fire for %s", schedule["name"])
                skipped_run_id = short_id(12)
                await create_skipped_run(
                    self._svc,
                    run_id=skipped_run_id,
                    schedule=schedule,
                    trigger_context={"skipped_overlap": True, "fired_at": now},
                    now=now,
                    reason_code=ScheduleReasons.SKIPPED_OVERLAP,
                    reason_summary="Schedule fire skipped because overlap_policy=skip and a prior run is still active.",
                    metadata={"overlap_policy": schedule.get("overlap_policy")},
                )
                next_at = self._compute_next_fire(schedule, now)
                fields = self._next_fire_field(schedule, next_at)
                if fields:
                    await self._svc.update_schedule(schedule["id"], **fields)
                return False

            if await self._check_budget(schedule):
                await self._disable_for_budget_exhausted(schedule, now)
                return False

            rate_allowed, rate_claim = await self._reserve_rate_limit(schedule, now=now)
            if not rate_allowed:
                self._log_rate_limited(
                    schedule, "deferring without disabling or advancing next_fire_at"
                )
                return False

            allowed, claim = await self._reserve_max_runs_budget(schedule)
            if not allowed:
                _log.info(
                    "Schedule %s (%s) has exhausted max_runs=%s; disabling instead of firing",
                    schedule.get("name"),
                    schedule["id"],
                    schedule.get("max_runs"),
                )
                await self._svc.update_schedule(
                    schedule["id"],
                    enabled=0,
                    audit_context=_scheduler_audit_context("scheduler:max-runs"),
                    reason=ReasonRecord(
                        ScheduleDefinitionReasons.DISABLED_MAX_RUNS,
                        f"Scheduled fire was refused at max_runs={schedule.get('max_runs')}.",
                        metadata={
                            "disable_cause": "scheduled_fire_max_runs",
                            "max_runs": schedule.get("max_runs"),
                        },
                    ),
                )
                return False

            slot_allowed, slot_claim = await self._reserve_global_slot(
                schedule["id"], path="scheduled"
            )
            if not slot_allowed:
                await self._maybe_record_deferred(schedule, now)
                # Leave next_fire_at untouched so the next tick retries this schedule rather than
                # skipping it. The claims are given back by the finally below: this defers the fire,
                # it does not consume a run or abandon the cooldown.
                return True

            run_id = short_id(12)
            ctx = {
                "scheduled": True,
                "fired_at": now,
                "next_fire_at": schedule.get("next_fire_at"),
            }
            if threshold_extra:
                ctx.update(threshold_extra)
                # last_alert_at is NOT stamped here. Every gate above has passed, but _fire_inner()
                # can still fail before persisting any schedule_run row, and stamping this early
                # would consume the cooldown with no durable record an alert was ever attempted, the
                # exact silent loss this feature prevents. The in-process threshold_claim closes the
                # duplicate-fire race meanwhile.
            self._tracked_fire(
                schedule,
                run_id,
                trigger_context=ctx,
                rate_limit_claim=rate_claim,
                max_runs_claim=claim,
                global_slot_claim=slot_claim,
                threshold_cooldown_claim=threshold_claim,
                expect_next_fire_at=schedule.get("next_fire_at"),
            )
            # Flipped only after _tracked_fire() returns, so even a synchronous task-launch failure
            # releases the claims below. Release is idempotent, so there is no double-free against
            # _fire()'s own finally.
            handed_off = True
        finally:
            if not handed_off:
                if rate_claim is not None:
                    rate_claim.release()
                if claim is not None:
                    claim.release()
                if slot_claim is not None:
                    slot_claim.release()
                if threshold_claim is not None:
                    threshold_claim.release()
        return False

    async def _guarded_terminal_status(
        self,
        entity_type: str,
        entity_id: str,
        *,
        new_status: str,
        reason_code: str,
        reason_summary: str,
        evidence_refs: list[dict],
        source: str,
        actor: str,
        metadata: dict | None = None,
        extra_fields: dict | None = None,
        record_chain_decision: bool = False,
    ) -> bool:
        """Write a terminal status guarded on the row still being ``running``."""
        written = await self._svc.update_status(
            entity_type,
            entity_id,
            new_status=new_status,
            reason_code=reason_code,
            reason_summary=reason_summary,
            evidence_refs=evidence_refs,
            source=source,
            actor=actor,
            metadata=metadata,
            expected_statuses={"running"},
            extra_fields=extra_fields,
            **({"record_chain_decision": True} if record_chain_decision else {}),
        )
        if not written:
            _log.debug(
                "%s %s already finalized; continuing scheduler side effects",
                entity_type,
                entity_id,
            )
        return written

    async def _write_result_file(
        self,
        target: _result_file.ResultTarget | None,
        *,
        run_id: str,
        status: str,
        ended_at: float,
        output: bytes | None = None,
        total: int = 0,
    ) -> bool | None:
        """Write the run's result file, called only after this fire wrote the terminal status.

        When another finalizer wrote it first, the outcome is not this fire's to report and no
        file is written. Returns None when the run keeps no result file, else whether the file
        was written. A failure to write is logged and never changes the run's outcome.
        """
        if target is None:
            return None
        try:
            await asyncio.to_thread(
                _result_file.write_result_file,
                target,
                run_id=run_id,
                status=status,
                ended_at=ended_at,
                output=output,
                total=total,
            )
        except Exception:
            _log.exception("Could not write the result file %s for run %s", target.path, run_id)
            return False
        return True

    async def _finish_result_notice(
        self,
        notice: _result_notice.NoticeRoute | None,
        target: _result_file.ResultTarget | None,
        *,
        file_written: bool | None,
        run_id: str,
        status: str,
        ended_at: float,
        shutting_down: bool = False,
    ) -> None:
        """Send the run's result notice and record on the run row how it went.

        Called once the run's invocation is written, so a slow delivery command never holds
        up the run's own records. The row's ``notice`` keeps the target, whether the notice
        went out, and why not when it did not. A file that could not be written is recorded as
        ``result_file_not_written``. A run ended by scheduler shutdown, or a delivery cut short
        by it, is recorded as ``scheduler_shutdown``, and shutdown never waits on the delivery
        command. None of this changes the run's outcome.
        """
        if notice is None or target is None or file_written is None:
            return
        if not file_written:
            outcome = _result_notice.NoticeOutcome(
                delivered=False, reason="result_file_not_written"
            )
        elif shutting_down:
            outcome = _result_notice.NoticeOutcome(delivered=False, reason="scheduler_shutdown")
        else:
            try:
                outcome = await _result_notice.send_result_notice(
                    notice.target,
                    target,
                    run_id=run_id,
                    status=status,
                    ended_at=ended_at,
                    notify_command=notice.notify_command,
                    project_dir=notice.project_dir,
                )
            except asyncio.CancelledError:
                await self._record_result_notice(
                    notice,
                    _result_notice.NoticeOutcome(delivered=False, reason="scheduler_shutdown"),
                    run_id,
                )
                raise
        await self._record_result_notice(notice, outcome, run_id)

    async def _record_result_notice(
        self,
        notice: _result_notice.NoticeRoute,
        outcome: _result_notice.NoticeOutcome,
        run_id: str,
    ) -> None:
        """Keep *outcome* as the run row's ``notice``; a failure to keep it is logged."""
        if not outcome.delivered:
            _log.warning(
                "The result notice for run %s was not delivered: %s", run_id, outcome.reason
            )
        record = {
            "target": notice.target,
            "delivered": outcome.delivered,
            "reason": outcome.reason,
            "exit_code": outcome.exit_code,
        }
        try:
            await self._svc.update_schedule_run(run_id, notice=record)
        except Exception:
            _log.exception("Could not record the result notice of run %s", run_id)

    async def _write_fired_invocation(
        self,
        invocation_id: str,
        outcome: tuple[str, str, str, list[dict], dict],
        *,
        ended_at: float,
        observe_cli_winner: bool = False,
    ) -> tuple[bool, tuple[str, str, str, list[dict], dict] | None]:
        status, reason, summary, evidence, metadata = outcome
        written = await self._guarded_terminal_status(
            "invocation",
            invocation_id,
            new_status=status,
            reason_code=reason,
            reason_summary=summary,
            evidence_refs=evidence,
            source="executor",
            actor=invocation_id,
            extra_fields={"ended_at": ended_at},
            metadata=metadata,
        )
        # Read the winner only after the invocation write loses the race.
        if observe_cli_winner and not written:
            return False, await self._recorded_operator_cancel(
                invocation_id, ended_at=ended_at, stopped=False
            )
        return written, None

    async def _recorded_operator_cancel(
        self, invocation_id: str, *, ended_at: float | None, stopped: bool
    ) -> tuple[str, str, str, list[dict], dict] | None:
        """Read an operator's cancel that ``li kill`` recorded on the invocation row.

        ``li kill`` marks the row before it signals the run's process and writes its reason
        after the process is gone. The process can end, and this scheduler can finalize the row,
        in between. The written reason counts when the row is cancelled with a kill reason. The
        mark counts only when *stopped* says the run was stopped rather than failed or completed,
        and only for a run that ended at *ended_at* inside the mark's bound
        (:func:`operator_cancel_mark_evidence`). The outcome's metadata carries the evidence ref
        that decided.
        """
        try:
            invocation = await self._svc.get_invocation(invocation_id)
        except Exception:
            _log.warning("Could not read the terminal outcome for invocation %s", invocation_id)
            return None
        if invocation is None:
            return None
        status = invocation.get("status")
        reason = invocation.get("status_reason_code")
        if status == "cancelled" and reason in (
            RunReasons.CANCELLED_MANUAL_KILL,
            RunReasons.CANCELLED_FORCE_KILL,
        ):
            summary = invocation.get("status_reason_summary") or "Scheduled run was cancelled."
            ref = operator_cancel_evidence(invocation, "invocation", ended_at=ended_at)
            return "cancelled", reason, summary, [], {"operator_cancel_evidence": [ref]}
        if not stopped:
            return None
        ref = operator_cancel_mark_evidence(invocation, "invocation", ended_at=ended_at)
        if ref is None:
            return None
        return (
            "cancelled",
            ref["reason_code"],
            "Scheduled run was cancelled with `li kill`.",
            [],
            {"operator_cancel_evidence": [ref]},
        )

    async def _dispatch_signal(self, signal: Any) -> None:
        """Emit *signal* on the scheduler's signal bus, recording handler failures."""
        try:
            await self._signal_bus.emit(signal)
        except ExceptionGroup as eg:
            _log.error("Scheduler signal handler(s) failed for %s: %s", type(signal).__name__, eg)
            await record_handler_failure(eg, signal)
        except SchedulerHandlerCancelled as exc:
            _log.error(
                "Scheduler signal handler raised CancelledError for %s",
                type(signal).__name__,
            )
            await record_handler_failure(exc, signal)

    async def _check_max_runs(self, schedule: dict, chain_depth: int) -> None:
        """Auto-disable a schedule once its top-level fired runs reach ``max_runs``."""
        if chain_depth != 0:
            return
        sid = schedule["id"]
        max_runs = schedule.get("max_runs")
        if not max_runs:
            return
        count = await self._svc.count_schedule_runs(sid, chain_depth=0)
        if count >= max_runs:
            _log.info(
                "Schedule %s (%s) reached max_runs=%d after %d run(s); auto-disabling",
                schedule.get("name"),
                sid,
                max_runs,
                count,
            )
            await self._svc.update_schedule(
                sid,
                enabled=0,
                audit_context=_scheduler_audit_context("scheduler:max-runs"),
                reason=ReasonRecord(
                    ScheduleDefinitionReasons.DISABLED_MAX_RUNS,
                    f"Top-level terminal runs ({count}) reached max_runs={max_runs}.",
                    metadata={
                        "disable_cause": "terminal_count_max_runs",
                        "max_runs": max_runs,
                        "terminal_runs": count,
                    },
                ),
            )

    async def _fire(
        self,
        schedule: dict,
        run_id: str,
        *,
        trigger_context: dict,
        chain_parent_id: str | None = None,
        chain_depth: int = 0,
        rate_limit_claim: _RateLimitClaim | None = None,
        max_runs_claim: _MaxRunsClaim | None = None,
        global_slot_claim: _GlobalSlotClaim | None = None,
        threshold_cooldown_claim: _ThresholdCooldownClaim | None = None,
        extra_schedule_fields: dict[str, Any] | None = None,
        supersedes_run_id: str | None = None,
        expect_next_fire_at: CursorClaim,
        expect_github_cursor: CursorClaim = NO_CURSOR_CLAIM,
        github_poll_observation: _GithubPollObservation | None = None,
    ) -> bool:
        """Thin wrapper that releases every admission claim on all exit paths.

        *expect_next_fire_at* is the due instant this fire claims, and it has no default: only
        the caller knows whether its schedule dict still holds the cursor it decided on, and a
        caller that already reserved the instant itself claims the value it reserved. Fires that
        do not stand for a due instant, such as chain children, pass ``NO_CURSOR_CLAIM``.
        """
        try:
            return await self._fire_inner(
                schedule,
                run_id,
                trigger_context=trigger_context,
                chain_parent_id=chain_parent_id,
                chain_depth=chain_depth,
                rate_limit_claim=rate_limit_claim,
                max_runs_claim=max_runs_claim,
                extra_schedule_fields=extra_schedule_fields,
                supersedes_run_id=supersedes_run_id,
                expect_next_fire_at=expect_next_fire_at,
                expect_github_cursor=expect_github_cursor,
                github_poll_observation=github_poll_observation,
            )
        finally:
            if rate_limit_claim is not None:
                rate_limit_claim.release()
            if max_runs_claim is not None:
                max_runs_claim.release()
            if global_slot_claim is not None:
                global_slot_claim.release()
            if threshold_cooldown_claim is not None:
                threshold_cooldown_claim.release()

    def _threshold_alert_update_fields(
        self, schedule: dict, chain_depth: int, now: float
    ) -> dict[str, Any]:
        """Extra ``update_schedule()`` fields stamping ``last_alert_at`` for a threshold fire."""
        if chain_depth != 0 or not schedule.get("threshold_config"):
            return {}
        return {"last_alert_at": now}

    async def _write_occurrence(
        self,
        run: dict[str, Any],
        *,
        schedule_id: str,
        schedule_fields: dict[str, Any],
        supersedes_run_id: str | None,
        expect_next_fire_at: CursorClaim,
        expect_github_cursor: CursorClaim = NO_CURSOR_CLAIM,
        github_poll_observation: _GithubPollObservation | None,
        setup_failed: bool = False,
    ) -> bool:
        """Durably record one occurrence row: the choke point both write sites take."""
        if supersedes_run_id is not None:
            replace_occurrence = (
                self._svc.tombstone_and_replace_failed_schedule_run
                if setup_failed
                else self._svc.tombstone_and_replace_schedule_run
            )
            return await replace_occurrence(
                supersedes_run_id,
                run,
                expected_orphan_status="running",
                reason_summary=(
                    "Scheduler crashed after committing this occurrence but "
                    "before confirming the external process launched."
                ),
                evidence_refs=[{"kind": "schedule_run", "id": run["id"]}],
            )
        # The cursor this fire was selected on is the claim: if another scheduler already advanced
        # it, that scheduler owns this occurrence and nothing is written here.
        create_occurrence = (
            self._svc.create_failed_schedule_run_and_advance
            if setup_failed
            else self._svc.create_schedule_run_and_advance
        )
        return await create_occurrence(
            run,
            schedule_id=schedule_id,
            schedule_fields=schedule_fields,
            expect_next_fire_at=expect_next_fire_at,
            expect_github_cursor=expect_github_cursor,
            **_target_generation_kwargs(
                github_poll_observation.target_generation if github_poll_observation else None
            ),
        )

    async def _abandon_refused_fire(
        self, inv_id: str, schedule_id: str, *, orphan_id: str | None, target_changed: bool = False
    ) -> None:
        """Route a refused occurrence write to the reason that actually refused it."""
        if orphan_id is not None:
            await self._abandon_superseded_recovery_fire(inv_id, orphan_id=orphan_id)
        elif target_changed:
            await self._guarded_terminal_status(
                "invocation",
                inv_id,
                new_status="cancelled",
                reason_code=RunReasons.CANCELLED_STALE_AUTO,
                reason_summary=f"Fire abandoned: schedule {schedule_id} changed its GitHub target.",
                evidence_refs=[{"kind": "schedule", "id": schedule_id}],
                source="system",
                actor="scheduler_target_claim",
                extra_fields={"ended_at": time.time()},
            )
        else:
            await self._abandon_lost_cursor_claim(inv_id, schedule_id=schedule_id)

    async def _abandon_lost_cursor_claim(self, inv_id: str, *, schedule_id: str) -> None:
        """Clean up a fire whose occurrence write lost the cursor claim to another scheduler."""
        _log.info(
            "Abandoning fire for invocation %s: schedule %s was already advanced past "
            "this occurrence by another scheduler",
            inv_id,
            schedule_id,
        )
        await self._guarded_terminal_status(
            "invocation",
            inv_id,
            new_status="cancelled",
            reason_code=RunReasons.CANCELLED_STALE_AUTO,
            reason_summary=(
                f"Fire abandoned: another scheduler advanced schedule {schedule_id} "
                "past this occurrence before this fire's own write landed, so that "
                "scheduler owns it."
            ),
            evidence_refs=[{"kind": "schedule", "id": schedule_id}],
            source="system",
            actor="scheduler_cursor_claim",
            extra_fields={"ended_at": time.time()},
        )

    async def _abandon_superseded_recovery_fire(self, inv_id: str, *, orphan_id: str) -> None:
        """Clean up a recovery re-fire whose occurrence write was refused."""
        _log.info(
            "Abandoning recovery re-fire for invocation %s: orphan %s was "
            "already resolved by something else",
            inv_id,
            orphan_id,
        )
        await self._guarded_terminal_status(
            "invocation",
            inv_id,
            new_status="cancelled",
            reason_code=RunReasons.CANCELLED_STALE_AUTO,
            reason_summary=(
                f"Recovery re-fire abandoned: the orphaned schedule_run "
                f"{orphan_id} it was meant to supersede was already resolved "
                "by something else before this re-fire's own write landed."
            ),
            evidence_refs=[{"kind": "schedule_run", "id": orphan_id}],
            source="system",
            actor="scheduler_startup_recovery",
            extra_fields={"ended_at": time.time()},
        )

    async def _fire_inner(
        self,
        schedule: dict,
        run_id: str,
        *,
        trigger_context: dict,
        chain_parent_id: str | None = None,
        chain_depth: int = 0,
        rate_limit_claim: _RateLimitClaim | None = None,
        max_runs_claim: _MaxRunsClaim | None = None,
        extra_schedule_fields: dict[str, Any] | None = None,
        supersedes_run_id: str | None = None,
        expect_next_fire_at: CursorClaim,
        expect_github_cursor: CursorClaim = NO_CURSOR_CLAIM,
        github_poll_observation: _GithubPollObservation | None = None,
    ) -> bool:
        """Fire one occurrence of *schedule*; False only if it refused before anything committed."""
        sid = schedule["id"]
        now = time.time()
        dispatched = False  # set by on_launched once the OS process is confirmed to exist
        occurrence_committed = False  # set once the occurrence transaction commits
        _tmp_path: str | None = None
        # Set just before the launch when the schedule keeps a result file for this fire.
        result_target: _result_file.ResultTarget | None = None
        result_notice: _result_notice.NoticeRoute | None = None
        # Named before anything can fail, so a run that never starts its program says it too.
        credential_refs = credential_entries(f"Schedule {schedule['name']!r}", schedule)

        inv_id = short_id(12)
        # Registered before the invocation can reach a terminal status and unregistered on every
        # exit path below, so a matching registration never outlives this fire.
        notify_scope = _register_schedule_notify(
            inv_id, schedule.get("notify_on"), schedule.get("notify_command")
        )
        try:
            # Record what was actually sent, not the raw {{var}} template: the
            # operator-facing invocation should show the substituted prompt.
            try:
                rendered_prompt = _subprocess.render_action_prompt(schedule, trigger_context)
            except ValueError:
                # build_argv below renders it again and meets the same refusal, where it is
                # recorded as a failed run and the timer moves on. Raised from here it would leave
                # the schedule due, to be refused again on every tick. Nothing was sent, so the
                # invocation keeps the template.
                rendered_prompt = schedule.get("action_prompt")
            await self._svc.create_invocation(
                {
                    "id": inv_id,
                    "skill": f"scheduled:{schedule['name']}",
                    "plugin": schedule["trigger_type"],
                    # An explicit None check, not `or`: a template can render to "", which
                    # build_argv sends to the child as-is, and falling back on an empty-but-rendered
                    # prompt would persist a value differing from what was sent.
                    "prompt": (
                        rendered_prompt
                        if rendered_prompt is not None
                        else schedule.get("action_playbook")
                    ),
                    "started_at": now,
                    "status": "running",
                    # The invocations table has no action_kind column, so the
                    # kind rides node_metadata. Without it every fire reads as
                    # the generic "invocation" in `li monitor`, which is what
                    # made a command-kind fire look unrecorded: the row was
                    # always written here, it just carried no kind.
                    "node_metadata": {"action_kind": schedule.get("action_kind")},
                    "status_evidence_refs": credential_refs,
                }
            )
        except BaseException:
            # No invocation row exists yet, so no terminal transition can
            # ever fire for this registration; drop it before propagating.
            _unregister_schedule_notify(notify_scope)
            raise

        try:
            # kind='command' spawns an allow-listed executable directly rather than through `li`, so
            # resolving `li` is unnecessary and would wrongly block such a fire on a host where `li`
            # is unresolvable.
            li_prefix: list[str] | None = None
            if schedule.get("action_kind") != "command":
                li_prefix, li_resolve_error = _subprocess.resolve_li_executable()
                if li_prefix is None:
                    raise RuntimeError(
                        "Cannot spawn scheduled action: unable to resolve an "
                        f"absolute path to the `li` executable ({li_resolve_error})"
                    )
            argv, _tmp_path = _subprocess.build_argv(
                schedule, trigger_context, executable_prefix=li_prefix
            )
            # Resolved ahead of the occurrence transaction precisely because it can refuse: a
            # schedule whose configured root no longer exists raises rather than run under a
            # substituted directory, and resolving it after the transaction would durably advance
            # the trigger past an event that never got a process. It is a read, so it is safe before
            # anything commits.
            action_cwd = await _resolve_action_cwd(schedule)
        except Exception as exc:
            if isinstance(exc, SchedulerCwdInheritRefusedError):
                # A deliberate fail-closed refusal, not an internal error: the message already names
                # the configured root and the daemon directory that would have been substituted, so
                # log it without a stack trace.
                _setup_reason = RunReasons.FAILED_CWD_INHERIT_REFUSED
                _log.warning("Schedule fire %s (run %s): %s", schedule.get("name"), run_id, exc)
            else:
                _setup_reason = RunReasons.FAILED_EXCEPTION
                _log.exception(
                    "Invalid schedule action for %s (run %s)", schedule.get("name"), run_id
                )
            # The notify unregister lives in this handler's own finally, so every exit drops the
            # registration and any terminal write that does land happens inside the try, before the
            # unregister.
            try:
                _end_time = time.time()
                next_at = self._compute_next_fire(schedule, now)
                failed_schedule_fields: dict[str, Any] = {"last_fired_at": now}
                failed_schedule_fields.update(self._next_fire_field(schedule, next_at))
                failed_schedule_fields.update(
                    self._threshold_alert_update_fields(schedule, chain_depth, now)
                )
                failed_schedule_fields.update(self._effective_timezone_fields(schedule))
                # *extra_schedule_fields*, the github_poll cursor advance, is deliberately NOT
                # folded in here. This handler runs only for refusals raised before anything was
                # dispatched, so advancing past the event would spend the trigger on a run that did
                # nothing. last_fired_at and next_fire_at still move, so a cron schedule does not
                # spin, and the next poll re-offers the event.
                written_occurrence = await self._write_occurrence(
                    {
                        "id": run_id,
                        "schedule_id": sid,
                        "invocation_id": inv_id,
                        "trigger_context": trigger_context,
                        "action_kind": schedule.get("action_kind"),
                        "action_args": [],
                        "status": "failed",
                        "chain_parent_id": chain_parent_id,
                        "chain_depth": chain_depth,
                        "fired_at": now,
                        "ended_at": _end_time,
                        "error_detail": str(exc),
                    },
                    schedule_id=sid,
                    schedule_fields=failed_schedule_fields,
                    supersedes_run_id=supersedes_run_id,
                    expect_next_fire_at=expect_next_fire_at,
                    expect_github_cursor=expect_github_cursor,
                    setup_failed=True,
                    github_poll_observation=github_poll_observation,
                )
                if not written_occurrence:
                    target_changed = False
                    if github_poll_observation is not None:
                        github_poll_observation.claim_lost = True
                        target_changed = not await self._github_target_current(
                            schedule, github_poll_observation
                        )
                    # Abandon writes the invocation's cancelled terminal status, and the finally
                    # unregisters only after it, so a declared notify still fires.
                    await self._abandon_refused_fire(
                        inv_id, sid, orphan_id=supersedes_run_id, target_changed=target_changed
                    )
                    return False
                if rate_limit_claim is not None:
                    # The durable row now accounts for this fire across process
                    # restarts; keeping the in-memory reservation would count it twice.
                    rate_limit_claim.release()
                if max_runs_claim is not None:
                    # Same transfer: the persisted row (counted via its fired
                    # status) now carries this fire's max_runs budget unit.
                    max_runs_claim.release()
                written = await self._svc.update_status(
                    "schedule_run",
                    run_id,
                    new_status="failed",
                    reason_code=_setup_reason,
                    reason_summary=f"{type(exc).__name__}: {exc}",
                    evidence_refs=[{"kind": "schedule", "id": sid}, *credential_refs],
                    source="executor",
                    actor=run_id,
                    metadata={"exception_class": type(exc).__name__},
                )
                if written:
                    await self._dispatch_signal(
                        build_schedule_run_signal(
                            entity_id=run_id,
                            new_status="failed",
                            reason_code=_setup_reason,
                            schedule_id=sid,
                            action_kind=schedule.get("action_kind", ""),
                            chain_depth=chain_depth,
                            trigger_context=trigger_context,
                            error_detail=f"{type(exc).__name__}: {exc}",
                        )
                    )
                inv_status, inv_rc, inv_rs, inv_ev, inv_meta = await resolve_invocation_terminal(
                    self._svc, inv_id, fallback_status="failed", exception=exc
                )
                inv_written = await self._guarded_terminal_status(
                    "invocation",
                    inv_id,
                    new_status=inv_status,
                    reason_code=inv_rc,
                    reason_summary=inv_rs,
                    evidence_refs=inv_ev,
                    source="executor",
                    actor=inv_id,
                    metadata=inv_meta,
                    extra_fields={"ended_at": _end_time},
                )
                if inv_written:
                    await flush_run_telemetry(
                        self._svc, self._signal_bus, run_id=run_id, invocation_id=inv_id
                    )
                else:
                    # Another finalizer already wrote this invocation's terminal status, so no flush
                    # happens here, but a schedule_run signal was still minted. Drop its counters
                    # rather than leaving them in the bus's per-run_id map forever.
                    self._signal_bus.pop_run_counters(run_id)
                # last_fired_at/next_fire_at already landed atomically with
                # the occurrence insert above.
                await self._check_max_runs(schedule, chain_depth)
                return False
            finally:
                _unregister_schedule_notify(notify_scope)
                self._discard_tmp_argv_file(_tmp_path)
        except BaseException:
            # Cancellation during action setup is not an invalid action, so propagate it untouched;
            # nothing is durable yet, so the trigger is too. This window sits before the main
            # try/finally, so the registration is dropped here.
            _unregister_schedule_notify(notify_scope)
            self._discard_tmp_argv_file(_tmp_path)
            raise

        # Ensure the flow_yaml tmp file is removed on any exception or
        # cancellation in the DB ops below, before spawn_and_wait() runs.
        try:
            next_at = self._compute_next_fire(schedule, now)
            update_fields: dict[str, Any] = {"last_fired_at": now}
            update_fields.update(self._next_fire_field(schedule, next_at))
            update_fields.update(self._threshold_alert_update_fields(schedule, chain_depth, now))
            update_fields.update(self._effective_timezone_fields(schedule))
            if extra_schedule_fields:
                update_fields.update(extra_schedule_fields)

            # Occurrence insert and cursor advance MUST land atomically: a crash between two
            # independently-committed writes is exactly what let a restart re-derive 'still due' for
            # an occurrence already durably recorded. spawn_and_wait() always runs after this
            # transaction commits, so a crash before it can at worst discard an occurrence that was
            # never recorded; a crash after the commit but before launch is the delivery contract's
            # second window, handled at the next startup.
            written_occurrence = await self._write_occurrence(
                {
                    "id": run_id,
                    "schedule_id": sid,
                    "invocation_id": inv_id,
                    "trigger_context": trigger_context,
                    "action_kind": schedule["action_kind"],
                    "action_args": argv,
                    "status": "running",
                    "chain_parent_id": chain_parent_id,
                    "chain_depth": chain_depth,
                    "fired_at": now,
                },
                schedule_id=sid,
                schedule_fields=update_fields,
                supersedes_run_id=supersedes_run_id,
                expect_next_fire_at=expect_next_fire_at,
                expect_github_cursor=expect_github_cursor,
                github_poll_observation=github_poll_observation,
            )
            if not written_occurrence:
                target_changed = False
                if github_poll_observation is not None:
                    github_poll_observation.claim_lost = True
                    target_changed = not await self._github_target_current(
                        schedule, github_poll_observation
                    )
                await self._abandon_refused_fire(
                    inv_id, sid, orphan_id=supersedes_run_id, target_changed=target_changed
                )
                return False
            occurrence_committed = True
            if rate_limit_claim is not None:
                # The durable running row now owns the rolling-window slot.
                rate_limit_claim.release()
            if max_runs_claim is not None:
                # The durable running row now owns this fire's max_runs unit.
                max_runs_claim.release()
            await self._svc.update_status(
                "schedule_run",
                run_id,
                new_status="running",
                reason_code=ScheduleReasons.FIRED_DUE,
                reason_summary="Schedule run fired because the trigger was due.",
                evidence_refs=[{"kind": "schedule", "id": sid}, *credential_refs],
                source="system",
                actor=sid,
                metadata={"trigger_context": trigger_context, "chain_depth": chain_depth},
            )

            if chain_depth == 0:
                self._running[sid] = run_id

            _log.info(
                "Firing schedule %s (run %s, chain_depth=%d)", schedule["name"], run_id, chain_depth
            )

            # A github_poll pass waits on each process it dispatches, so its stall clock stops
            # while the process runs; the store writes before and after it, the dispatched_at
            # stamp among them, stay timed.
            pass_sid = self._current_github_pass()
            pass_observation = github_poll_observation

            async def _on_launched() -> None:
                # Stamps dispatched_at the instant the OS process is confirmed to exist, the signal
                # that tells 'committed but never launched', safe to re-fire, apart from 'launched,
                # outcome merely lost'. The local flag is the same distinction in memory, for exit
                # paths running before a restart could read the column.
                nonlocal dispatched
                dispatched = True
                if pass_observation is not None:
                    pass_observation.launched = True
                self._github_pass_clock(pass_sid, running=True)
                try:
                    await self._mark_dispatched(run_id)
                finally:
                    self._github_pass_clock(pass_sid, running=False)

            async def _publish_command_process(identity: _RecordedWorkerIdentity) -> bool:
                self._github_pass_clock(pass_sid, running=True)
                try:
                    return await self._svc.merge_invocation_node_metadata_if_running(
                        inv_id, {"action_kind": "command", **asdict(identity)}
                    )
                finally:
                    self._github_pass_clock(pass_sid, running=False)

            action_kind = schedule.get("action_kind")
            spawn_options = (
                {"publish_command_process": _publish_command_process}
                if action_kind == "command"
                else {}
            )
            result_target = _result_target(schedule, run_id, trigger_context, chain_depth)
            notify_target = (schedule.get("github_filter") or {}).get("notify")
            if result_target is not None and notify_target:
                result_notice = _result_notice.NoticeRoute(
                    notify_target, schedule.get("notify_command"), action_cwd
                )
            result_output: list[tuple[bytes, int]] = []
            if result_target is not None:
                # Keeps the end of standard output for the result file, written once the run's
                # terminal status is. The sink is called at most once, after a normal exit, so
                # the list holds one (tail, total) pair or none.
                spawn_options["stdout_sink"] = lambda out, total: result_output.append((out, total))
                spawn_options["stdout_sink_bytes"] = _result_file.RESULT_CAP_BYTES
            self._github_pass_clock(pass_sid, running=False)
            try:
                exit_code, stderr_tail = await _subprocess.spawn_and_wait(
                    argv,
                    inv_id,
                    tmp_path=_tmp_path,
                    cwd=action_cwd,
                    action_kind=action_kind,
                    on_launched=_on_launched,
                    **spawn_options,
                )
            finally:
                self._github_pass_clock(pass_sid, running=True)
            # spawn_and_wait returns only once it has an exit code, so a process existed;
            # on_launched flips the flag earlier so a mid-run cancellation classifies the same.
            dispatched = True
            if pass_observation is not None:
                pass_observation.launched = True
            end_time = time.time()

            # Resolved BEFORE the schedule_run write, so that write and the signal, telemetry and
            # chain decisions after it all agree with the invocation's own resolved outcome rather
            # than the leader's raw exit_code. A clean exit whose child never independently reached
            # a terminal status resolves to 'completed_empty', which this scheduler treats as not
            # success, so it cannot pick the status, signal or chain action a genuine completion
            # would.
            exit_status = "completed" if exit_code == 0 else "failed"
            invocation_outcome = await resolve_invocation_terminal(
                self._svc, inv_id, fallback_status=exit_status, exit_code=exit_code
            )
            if invocation_outcome[0] != "completed":
                # `li kill <invocation>` records its request on the invocation row, not on the
                # children, so the row decides when it holds one. Its mark counts only for a run
                # that was stopped: cancelled or aborted, or a process a signal ended while no
                # child had failed on its own.
                stopped = invocation_outcome[0] in ("cancelled", "aborted") or (
                    invocation_outcome[1] == RunReasons.FAILED_EXIT_NONZERO
                    and exit_code in _SIGNAL_EXIT_CODES
                )
                recorded = await self._recorded_operator_cancel(
                    inv_id, ended_at=end_time, stopped=stopped
                )
                if recorded is not None:
                    invocation_outcome = _with_recorded_cancel(invocation_outcome, recorded)
            inv_written = None
            cli_cancellation = None
            if action_kind == "command":
                inv_written, cli_cancellation = await self._write_fired_invocation(
                    inv_id, invocation_outcome, ended_at=end_time, observe_cli_winner=True
                )
            inv_status, inv_rc, inv_rs, _, inv_meta = cli_cancellation or invocation_outcome
            success = inv_status == "completed"
            status = _SCHEDULE_RUN_STATUS_FROM_INVOCATION.get(inv_status, exit_status)
            operator_cancel = _operator_cancelled(inv_status, inv_rc)
            chain_action, selection = _fired_chain_selection(
                schedule, inv_status, inv_rc, chain_depth
            )
            if success:
                reason_code = RunReasons.COMPLETED_OK
                reason_summary = "Scheduled process completed successfully."
            else:
                reason_code = inv_rc
                reason_summary = inv_rs

            written = await self._guarded_terminal_status(
                "schedule_run",
                run_id,
                new_status=status,
                reason_code=reason_code,
                reason_summary=reason_summary,
                evidence_refs=[
                    {"kind": "invocation", "id": inv_id},
                    *_operator_cancel_refs(inv_meta, inv_status, inv_rc),
                    _chain_decision_ref(selection),
                ],
                source="executor",
                actor=run_id,
                metadata={"exit_code": exit_code, "invocation_status": inv_status},
                extra_fields={
                    "exit_code": exit_code,
                    "ended_at": end_time,
                    "error_detail": (
                        stderr_tail if exit_code != 0 and not operator_cancel else None
                    ),
                },
                record_chain_decision=True,
            )
            file_written: bool | None = None
            if written:
                await self._dispatch_signal(
                    build_schedule_run_signal(
                        entity_id=run_id,
                        new_status=status,
                        reason_code=reason_code,
                        schedule_id=sid,
                        action_kind=schedule.get("action_kind", ""),
                        chain_depth=chain_depth,
                        trigger_context=trigger_context,
                        error_detail=(
                            stderr_tail if exit_code != 0 and not operator_cancel else ""
                        ),
                    )
                )
                output, total = result_output[0] if result_output else (None, 0)
                file_written = await self._write_result_file(
                    result_target,
                    run_id=run_id,
                    status=status,
                    ended_at=end_time,
                    output=output,
                    total=total,
                )
            if inv_written is None:
                inv_written, _ = await self._write_fired_invocation(
                    inv_id, invocation_outcome, ended_at=end_time
                )
            if inv_written:
                await flush_run_telemetry(
                    self._svc, self._signal_bus, run_id=run_id, invocation_id=inv_id
                )
            else:
                # Another finalizer already wrote this invocation's terminal status, so no flush
                # happens here, but a schedule_run signal was still minted. Drop its counters rather
                # than leaving them in the bus's per-run_id map forever.
                self._signal_bus.pop_run_counters(run_id)
            await self._finish_result_notice(
                result_notice,
                result_target,
                file_written=file_written,
                run_id=run_id,
                status=status,
                ended_at=end_time,
            )
            await self._check_max_runs(schedule, chain_depth)

            if written and chain_action is not None:
                chain_schedule = _merge_chain_action(schedule, chain_action)
                chain_ctx = {
                    **trigger_context,
                    "chain_from": run_id,
                    "parent_exit_code": exit_code,
                    "parent_status": status,
                }
                chain_run_id = short_id(12)
                await self._fire(
                    chain_schedule,
                    chain_run_id,
                    trigger_context=chain_ctx,
                    chain_parent_id=run_id,
                    chain_depth=chain_depth + 1,
                    expect_next_fire_at=NO_CURSOR_CLAIM,
                )
            return dispatched

        except asyncio.CancelledError:
            _log.info("Schedule fire cancelled %s (run %s)", schedule.get("name"), run_id)
            if not dispatched:
                # Cancelled after the occurrence committed but before any process existed, byte-for-
                # byte the state a crash in that window leaves: 'running' with dispatched_at still
                # NULL. Writing a terminal 'cancelled' here would take the row out of the recovery
                # lane while the cursor has already advanced, so the trigger would be spent on a run
                # that never started anything.
                _log.info(
                    "Leaving run %s undispatched for startup recovery: cancelled "
                    "before its process was launched",
                    run_id,
                )
                raise
            _end_time = time.time()
            try:
                written = await self._guarded_terminal_status(
                    "schedule_run",
                    run_id,
                    new_status="cancelled",
                    reason_code=RunReasons.CANCELLED_SYSTEM,
                    reason_summary="Schedule run cancelled by scheduler shutdown.",
                    evidence_refs=[{"kind": "schedule", "id": sid}],
                    source="executor",
                    actor=run_id,
                    extra_fields={
                        "ended_at": _end_time,
                        "error_detail": "Scheduler shutdown",
                    },
                )
                if written:
                    await self._dispatch_signal(
                        build_schedule_run_signal(
                            entity_id=run_id,
                            new_status="cancelled",
                            reason_code=RunReasons.CANCELLED_SYSTEM,
                            schedule_id=sid,
                            action_kind=schedule.get("action_kind", ""),
                            chain_depth=chain_depth,
                            trigger_context=trigger_context,
                        )
                    )
                    file_written = await self._write_result_file(
                        result_target, run_id=run_id, status="cancelled", ended_at=_end_time
                    )
                    await self._finish_result_notice(
                        result_notice,
                        result_target,
                        file_written=file_written,
                        run_id=run_id,
                        status="cancelled",
                        ended_at=_end_time,
                        shutting_down=True,
                    )
                inv_status, inv_rc, inv_rs, inv_ev, inv_meta = await resolve_invocation_terminal(
                    self._svc, inv_id, fallback_status="cancelled"
                )
                inv_written = await self._guarded_terminal_status(
                    "invocation",
                    inv_id,
                    new_status=inv_status,
                    reason_code=inv_rc,
                    reason_summary=inv_rs,
                    evidence_refs=inv_ev,
                    source="executor",
                    actor=inv_id,
                    metadata=inv_meta,
                    extra_fields={"ended_at": _end_time},
                )
                if inv_written:
                    await flush_run_telemetry(
                        self._svc, self._signal_bus, run_id=run_id, invocation_id=inv_id
                    )
                else:
                    # Another finalizer already wrote this invocation's terminal status, so no flush
                    # happens here, but a schedule_run signal was still minted. Drop its counters
                    # rather than leaving them in the bus's per-run_id map forever.
                    self._signal_bus.pop_run_counters(run_id)
                await self._check_max_runs(schedule, chain_depth)
            except Exception:
                _log.exception("Failed to record cancellation for run %s during shutdown", run_id)
            raise
        except Exception as exc:
            if occurrence_committed and not dispatched:
                # Failed in the same window the cancellation branch above leaves alone, reachable by
                # any awaited call in it including the pre-launch running-status write. Finalizing
                # the row here would take it out of the undispatched-recovery lane while the trigger
                # is already spent, so nothing would ever run for this event. The caller is told the
                # trigger was consumed, because the cursor did advance and the work is queued for
                # recovery, not refused.
                _log.exception(
                    "Schedule fire %s (run %s) failed after its occurrence "
                    "committed but before its process was launched; leaving the "
                    "run undispatched for startup recovery",
                    schedule.get("name"),
                    run_id,
                )
                return True
            error_detail = f"{type(exc).__name__}: {exc}"
            publication_refused = isinstance(
                exc, _subprocess._CommandProcessPublicationRefusedError
            )
            if isinstance(exc, _subprocess.SubprocessDeadlineExceededError):
                _fire_terminal_status = "timed_out"
                _fire_exc_reason = RunReasons.TIMED_OUT_DEADLINE
                _fire_reason_summary = str(exc)
                _log.warning(
                    "Schedule fire %s (run %s) exceeded its execution deadline: %s",
                    schedule.get("name"),
                    run_id,
                    exc,
                )
            elif isinstance(exc, SchedulerCwdInheritRefusedError):
                # A deliberate fail-closed refusal, not an internal error: the message already names
                # the configured root and the daemon directory that would have been substituted, so
                # log it without a stack trace.
                _fire_terminal_status = "failed"
                _fire_exc_reason = RunReasons.FAILED_CWD_INHERIT_REFUSED
                _fire_reason_summary = f"{type(exc).__name__}: {exc}"
                _log.warning("Schedule fire %s (run %s): %s", schedule.get("name"), run_id, exc)
            else:
                _fire_terminal_status = "failed"
                _fire_exc_reason = RunReasons.FAILED_EXCEPTION
                _fire_reason_summary = f"{type(exc).__name__}: {exc}"
                if not publication_refused:
                    _log.exception(
                        "Error in schedule fire %s (run %s)", schedule.get("name"), run_id
                    )
            _end_time = time.time()
            inv_written = None
            file_written = None
            if schedule.get("action_kind") == "command":
                invocation_outcome = await resolve_invocation_terminal(
                    self._svc,
                    inv_id,
                    fallback_status=_fire_terminal_status,
                    exception=exc,
                )
                inv_written, cli_cancellation = await self._write_fired_invocation(
                    inv_id,
                    invocation_outcome,
                    ended_at=_end_time,
                    observe_cli_winner=publication_refused,
                )
                if cli_cancellation is not None:
                    _fire_terminal_status, _fire_exc_reason, _fire_reason_summary = (
                        cli_cancellation[:3]
                    )
                    error_detail = None
            written = await self._guarded_terminal_status(
                "schedule_run",
                run_id,
                new_status=_fire_terminal_status,
                reason_code=_fire_exc_reason,
                reason_summary=_fire_reason_summary,
                evidence_refs=[{"kind": "schedule", "id": sid}, _chain_decision_ref("none")],
                source="executor",
                actor=run_id,
                metadata={"exception_class": type(exc).__name__},
                extra_fields={
                    "ended_at": _end_time,
                    "error_detail": error_detail,
                },
                record_chain_decision=True,
            )
            if written:
                await self._dispatch_signal(
                    build_schedule_run_signal(
                        entity_id=run_id,
                        new_status=_fire_terminal_status,
                        reason_code=_fire_exc_reason,
                        schedule_id=sid,
                        action_kind=schedule.get("action_kind", ""),
                        chain_depth=chain_depth,
                        trigger_context=trigger_context,
                        error_detail=error_detail or "",
                    )
                )
                if dispatched:
                    # A run refused before its process started writes nothing, the line
                    # once_per_head draws: that head is offered again.
                    file_written = await self._write_result_file(
                        result_target,
                        run_id=run_id,
                        status=_fire_terminal_status,
                        ended_at=_end_time,
                    )
            if inv_written is None:
                invocation_outcome = await resolve_invocation_terminal(
                    self._svc,
                    inv_id,
                    fallback_status=_fire_terminal_status,
                    exception=exc,
                )
                inv_written, _ = await self._write_fired_invocation(
                    inv_id, invocation_outcome, ended_at=_end_time
                )
            if inv_written:
                await flush_run_telemetry(
                    self._svc, self._signal_bus, run_id=run_id, invocation_id=inv_id
                )
            else:
                # Another finalizer already wrote this invocation's terminal status, so no flush
                # happens here, but a schedule_run signal was still minted. Drop its counters rather
                # than leaving them in the bus's per-run_id map forever.
                self._signal_bus.pop_run_counters(run_id)
            await self._finish_result_notice(
                result_notice,
                result_target,
                file_written=file_written,
                run_id=run_id,
                status=_fire_terminal_status,
                ended_at=_end_time,
            )
            await self._check_max_runs(schedule, chain_depth)
            return dispatched
        finally:
            _unregister_schedule_notify(notify_scope)
            if chain_depth == 0:
                self._running.pop(sid, None)
            self._discard_tmp_argv_file(_tmp_path)

    @staticmethod
    def _discard_tmp_argv_file(tmp_path: str | None) -> None:
        """Remove the flow_yaml tmp file build_argv may have written."""
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)

    def _next_fire_field(self, schedule: dict, next_at: float | None) -> dict[str, float | None]:
        """Field(s) to merge into an ``update_schedule()`` call for *next_at*."""
        if next_at is not None:
            return {"next_fire_at": next_at}
        if schedule.get("trigger_type") == "at":
            return {"next_fire_at": None}
        return {}

    def _compute_next_fire(self, schedule: dict, ref_time: float) -> float | None:
        if schedule["trigger_type"] == "cron":
            expr = schedule.get("cron_expr")
            if not expr:
                return None
            try:
                from croniter import croniter

                # Resolve the cron expression's wall-clock fields in the schedule's own declared
                # timezone when it has one; legacy rows with no resolved_timezone keep resolving
                # against the process-wide default. croniter honors DST transitions given a tz-aware
                # start_time, and get_next(float) still returns an absolute UTC epoch.
                start = datetime.fromtimestamp(
                    ref_time, tz=resolve_schedule_timezone(schedule).tzinfo
                )
                return croniter(expr, start_time=start).get_next(float)
            except Exception:
                _log.exception("Invalid cron expression: %s", expr)
                return None
        elif schedule["trigger_type"] in ("interval", "github_poll"):
            cadence = resolve_schedule_cadence_seconds(schedule)
            if not cadence:
                return None
            return ref_time + cadence
        elif schedule["trigger_type"] == "at":
            # A point-in-time trigger fires exactly once, so there is no next occurrence to compute.
            # Callers use _next_fire_field() to turn this None into an explicit persisted None.
            return None
        return None


scheduler = SchedulerEngine(svc=_DBSchedulerStateService(persistent=True))
register_default_handlers(scheduler._signal_bus)
