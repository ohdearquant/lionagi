# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Service layer for SchedulerEngine StateDB access.

All direct StateDB I/O from the scheduler engine is routed here so _fire()
and friends can be unit-tested by injecting a mock implementation of
SchedulerStateService.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import Any, Protocol

from lionhub.orchestration._invocation_terminal import (
    OPERATOR_CANCEL_REASONS,
    _child_outcome,
    _inspect_child_sessions,
    operator_cancel_evidence,
    row_ended_at,
)
from lionhub.orchestration.scheduler import coordination as _coordination
from lionhub.state.db import (
    NO_CURSOR_CLAIM,
    TERMINAL_RUN_STATUSES,
    CursorClaim,
    StateDB,
)
from lionhub.state.lifecycle import ReasonRecord, ScheduleAuditContext
from lionhub.state.reasons import RunReasons

_log = logging.getLogger("lionagi.studio.services.scheduler_state")


def _target_generation_kwargs(generation: int | None) -> dict[str, int]:
    """Keep generation zero fenced and omit the optional claim for legacy unfenced writes."""
    return {} if generation is None else {"expect_target_generation": generation}


class SchedulerStateService(Protocol):
    """Protocol satisfied by both the real DB-backed service and test mocks."""

    async def get_schedule(self, schedule_id: str) -> dict[str, Any] | None: ...

    async def list_schedules(self, *, enabled: bool | None = None) -> list[dict[str, Any]]: ...

    async def update_schedule(
        self,
        schedule_id: str,
        *,
        guard_cursor_forward: bool = False,
        expect_next_fire_at: CursorClaim = NO_CURSOR_CLAIM,
        expect_github_cursor: CursorClaim = NO_CURSOR_CLAIM,
        expect_target_generation: int | None = None,
        audit_context: ScheduleAuditContext | None = None,
        reason: ReasonRecord | None = None,
        **fields: Any,
    ) -> bool: ...

    async def record_github_poll_stagnation(
        self,
        schedule_id: str,
        *,
        reset: bool,
        page_limit: int | None = None,
        expected_target_generation: int | None = None,
    ) -> bool: ...

    async def count_schedule_runs(
        self,
        schedule_id: str,
        *,
        chain_depth: int = 0,
        statuses: tuple[str, ...] = TERMINAL_RUN_STATUSES,
        fired_after: float | None = None,
    ) -> int: ...

    async def sum_schedule_spend(self, schedule_id: str) -> dict[str, Any]: ...

    async def metric_value(self, metric: str, window_start: float) -> float: ...

    async def metric_unreported_sessions(self, metric: str, window_start: float) -> int: ...

    async def create_schedule_run(self, run: dict[str, Any]) -> None: ...

    async def create_skipped_schedule_run(self, run: dict[str, Any]) -> None: ...

    async def create_schedule_run_and_advance(
        self,
        run: dict[str, Any],
        *,
        schedule_id: str,
        schedule_fields: dict[str, Any],
        expect_next_fire_at: CursorClaim,
        expect_github_cursor: CursorClaim = NO_CURSOR_CLAIM,
        expect_target_generation: int | None = None,
        audit_context: ScheduleAuditContext | None = None,
        reason: ReasonRecord | None = None,
    ) -> bool: ...

    async def schedule_run_exists_since(self, schedule_id: str, since: float) -> bool: ...

    async def dispatched_github_heads(
        self, schedule_id: str, heads: Iterable[tuple[Any, Any]]
    ) -> set[tuple[int, str]]: ...

    async def record_github_result_heads(
        self,
        schedule_id: str,
        repo: str,
        heads: Iterable[tuple[Any, Any]],
        *,
        seen_at: float,
    ) -> None: ...

    async def due_github_result_heads(
        self, schedule_id: str, *, seen_before: float
    ) -> list[dict[str, Any]]: ...

    async def claim_github_result_alert(
        self,
        schedule_id: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        alerted_at: float,
    ) -> bool: ...

    async def settle_github_result_head(
        self,
        schedule_id: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        settled_at: float,
    ) -> bool: ...

    async def delete_github_result_heads(
        self,
        schedule_id: str,
        repo: str,
        pr_number: int,
        *,
        head_sha: str | None = None,
    ) -> int: ...

    async def create_failed_schedule_run_and_advance(
        self,
        run: dict[str, Any],
        *,
        schedule_id: str,
        schedule_fields: dict[str, Any],
        expect_next_fire_at: CursorClaim,
        expect_github_cursor: CursorClaim = NO_CURSOR_CLAIM,
        expect_target_generation: int | None = None,
    ) -> bool: ...

    async def list_undispatched_schedule_runs(self) -> list[dict[str, Any]]: ...

    async def list_dispatched_running_schedule_runs(self) -> list[dict[str, Any]]: ...

    async def tombstone_and_replace_schedule_run(
        self,
        orphan_id: str,
        replacement_run: dict[str, Any],
        *,
        expected_orphan_status: str = "running",
        reason_summary: str = "undispatched schedule run replaced during recovery",
        evidence_refs: list[dict[str, Any]] | None = None,
    ) -> bool: ...

    async def update_schedule_run(self, run_id: str, **fields: Any) -> None: ...

    async def tombstone_and_replace_failed_schedule_run(
        self,
        orphan_id: str,
        replacement_run: dict[str, Any],
        *,
        expected_orphan_status: str = "running",
        reason_summary: str = "undispatched schedule run replaced during recovery",
        evidence_refs: list[dict[str, Any]] | None = None,
    ) -> bool: ...

    async def create_invocation(self, invocation: dict[str, Any]) -> None: ...

    async def update_invocation(self, inv_id: str, **fields: Any) -> None: ...

    async def merge_invocation_node_metadata(self, inv_id: str, patch: dict[str, Any]) -> None: ...

    async def merge_invocation_node_metadata_if_running(
        self, inv_id: str, patch: dict[str, Any]
    ) -> bool: ...

    async def get_invocation(self, invocation_id: str) -> dict[str, Any] | None: ...

    async def compute_files_overlap(
        self, invocation_id: str, *, top_n: int = 5
    ) -> dict[str, Any]: ...

    async def update_status(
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
        expected_statuses: set[str | None] | frozenset[str | None] | None = None,
        extra_fields: dict[str, Any] | None = None,
        record_chain_decision: bool = False,
    ) -> bool: ...

    async def list_sessions_for_invocation(self, invocation_id: str) -> list[dict[str, Any]]: ...


class _DBSchedulerStateService:
    """Real implementation with optional daemon-lifetime DB reuse."""

    def __init__(self, *, persistent: bool = False) -> None:
        self.persistent = persistent
        self._db: StateDB | None = None
        self._open_lock = asyncio.Lock()

    async def open(self) -> None:
        if not self.persistent:
            return
        # Resolve the configured store on every call instead of binding it once.
        # A daemon keeps one database for its whole life, but the store is
        # selectable per process, and a connection held under the previous URL
        # would keep answering reads and writes against a database nobody asked
        # for -- silently, since both the stale and the current one are real.
        url = StateDB().url
        if self._db is not None and self._db.url == url:
            return
        async with self._open_lock:
            if self._db is not None and self._db.url == url:
                return
            stale, self._db = self._db, None
            if stale is not None:
                await stale.close()
            db = StateDB(url=url)
            try:
                await db.open()
            except BaseException:
                await db.close()
                raise
            self._db = db

    async def close(self) -> None:
        async with self._open_lock:
            db, self._db = self._db, None
        if db is not None:
            await db.close()

    @asynccontextmanager
    async def _db_context(self) -> AsyncIterator[StateDB]:
        if self.persistent:
            await self.open()
            assert self._db is not None
            yield self._db
            return
        async with StateDB() as db:
            yield db

    async def get_schedule(self, schedule_id: str) -> dict[str, Any] | None:
        async with self._db_context() as db:
            return await db.get_schedule(schedule_id)

    async def list_schedules(self, *, enabled: bool | None = None) -> list[dict[str, Any]]:
        async with self._db_context() as db:
            # Scheduler correctness cannot inherit StateDB's public 100-row
            # page default: an omitted enabled row would never be evaluated.
            # The unbounded per-tick scan is the accepted cost. Paging cannot
            # replace it: the page orders by updated_at, and firing writes it.
            return await db.list_schedules(enabled=enabled, limit=None)

    async def update_schedule(
        self,
        schedule_id: str,
        *,
        guard_cursor_forward: bool = False,
        expect_next_fire_at: CursorClaim = NO_CURSOR_CLAIM,
        expect_github_cursor: CursorClaim = NO_CURSOR_CLAIM,
        expect_target_generation: int | None = None,
        audit_context: ScheduleAuditContext | None = None,
        reason: ReasonRecord | None = None,
        **fields: Any,
    ) -> bool:
        async with self._db_context() as db:
            return await db.update_schedule(
                schedule_id,
                guard_cursor_forward=guard_cursor_forward,
                expect_next_fire_at=expect_next_fire_at,
                expect_github_cursor=expect_github_cursor,
                **_target_generation_kwargs(expect_target_generation),
                audit_context=audit_context,
                reason=reason,
                **fields,
            )

    async def record_github_poll_stagnation(
        self,
        schedule_id: str,
        *,
        reset: bool,
        page_limit: int | None = None,
        expected_target_generation: int | None = None,
    ) -> bool:
        async with self._db_context() as db:
            return await db.record_github_poll_stagnation(
                schedule_id,
                reset=reset,
                page_limit=page_limit,
                expected_target_generation=expected_target_generation,
            )

    async def count_schedule_runs(
        self,
        schedule_id: str,
        *,
        chain_depth: int = 0,
        statuses: tuple[str, ...] = TERMINAL_RUN_STATUSES,
        fired_after: float | None = None,
    ) -> int:
        async with self._db_context() as db:
            return await db.count_schedule_runs(
                schedule_id,
                chain_depth=chain_depth,
                statuses=statuses,
                fired_after=fired_after,
            )

    async def sum_schedule_spend(self, schedule_id: str) -> dict[str, Any]:
        async with self._db_context() as db:
            return await db.sum_schedule_spend(schedule_id)

    async def metric_value(self, metric: str, window_start: float) -> float:
        async with self._db_context() as db:
            return await db.metric_value(metric, window_start)

    async def metric_unreported_sessions(self, metric: str, window_start: float) -> int:
        async with self._db_context() as db:
            return await db.metric_unreported_sessions(metric, window_start)

    async def create_schedule_run(self, run: dict[str, Any]) -> None:
        async with self._db_context() as db:
            await db.create_schedule_run(run)

    async def create_skipped_schedule_run(self, run: dict[str, Any]) -> None:
        async with self._db_context() as db:
            await db._create_schedule_run(run, seed_chain_decision=True)

    async def create_schedule_run_and_advance(
        self,
        run: dict[str, Any],
        *,
        schedule_id: str,
        schedule_fields: dict[str, Any],
        expect_next_fire_at: CursorClaim,
        expect_github_cursor: CursorClaim = NO_CURSOR_CLAIM,
        expect_target_generation: int | None = None,
        audit_context: ScheduleAuditContext | None = None,
        reason: ReasonRecord | None = None,
    ) -> bool:
        async with self._db_context() as db:
            return await db.create_schedule_run_and_advance(
                run,
                schedule_id=schedule_id,
                schedule_fields=schedule_fields,
                expect_next_fire_at=expect_next_fire_at,
                expect_github_cursor=expect_github_cursor,
                **_target_generation_kwargs(expect_target_generation),
                audit_context=audit_context,
                reason=reason,
            )

    async def create_failed_schedule_run_and_advance(
        self,
        run: dict[str, Any],
        *,
        schedule_id: str,
        schedule_fields: dict[str, Any],
        expect_next_fire_at: CursorClaim,
        expect_github_cursor: CursorClaim = NO_CURSOR_CLAIM,
        expect_target_generation: int | None = None,
    ) -> bool:
        async with self._db_context() as db:
            return await db._create_schedule_run_and_advance(
                run,
                schedule_id=schedule_id,
                schedule_fields=schedule_fields,
                expect_next_fire_at=expect_next_fire_at,
                expect_github_cursor=expect_github_cursor,
                **_target_generation_kwargs(expect_target_generation),
                seed_chain_decision=True,
            )

    async def schedule_run_exists_since(self, schedule_id: str, since: float) -> bool:
        async with self._db_context() as db:
            return await db.schedule_run_exists_since(schedule_id, since)

    async def dispatched_github_heads(
        self, schedule_id: str, heads: Iterable[tuple[Any, Any]]
    ) -> set[tuple[int, str]]:
        async with self._db_context() as db:
            return await db.dispatched_github_heads(schedule_id, heads)

    async def record_github_result_heads(
        self,
        schedule_id: str,
        repo: str,
        heads: Iterable[tuple[Any, Any]],
        *,
        seen_at: float,
    ) -> None:
        async with self._db_context() as db:
            await db.record_github_result_heads(schedule_id, repo, heads, seen_at=seen_at)

    async def due_github_result_heads(
        self, schedule_id: str, *, seen_before: float
    ) -> list[dict[str, Any]]:
        async with self._db_context() as db:
            return await db.due_github_result_heads(schedule_id, seen_before=seen_before)

    async def claim_github_result_alert(
        self,
        schedule_id: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        alerted_at: float,
    ) -> bool:
        async with self._db_context() as db:
            return await db.claim_github_result_alert(
                schedule_id, repo, pr_number, head_sha, alerted_at=alerted_at
            )

    async def settle_github_result_head(
        self,
        schedule_id: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        settled_at: float,
    ) -> bool:
        async with self._db_context() as db:
            return await db.settle_github_result_head(
                schedule_id, repo, pr_number, head_sha, settled_at=settled_at
            )

    async def delete_github_result_heads(
        self,
        schedule_id: str,
        repo: str,
        pr_number: int,
        *,
        head_sha: str | None = None,
    ) -> int:
        async with self._db_context() as db:
            return await db.delete_github_result_heads(
                schedule_id, repo, pr_number, head_sha=head_sha
            )

    async def list_undispatched_schedule_runs(self) -> list[dict[str, Any]]:
        async with self._db_context() as db:
            return await db.list_undispatched_schedule_runs()

    async def list_dispatched_running_schedule_runs(self) -> list[dict[str, Any]]:
        async with self._db_context() as db:
            return await db.list_dispatched_running_schedule_runs()

    async def tombstone_and_replace_schedule_run(
        self,
        orphan_id: str,
        replacement_run: dict[str, Any],
        *,
        expected_orphan_status: str = "running",
        reason_summary: str = "undispatched schedule run replaced during recovery",
        evidence_refs: list[dict[str, Any]] | None = None,
    ) -> bool:
        async with self._db_context() as db:
            return await db.tombstone_and_replace_schedule_run(
                orphan_id,
                replacement_run,
                expected_orphan_status=expected_orphan_status,
                reason_summary=reason_summary,
                evidence_refs=evidence_refs,
            )

    async def update_schedule_run(self, run_id: str, **fields: Any) -> None:
        async with self._db_context() as db:
            await db.update_schedule_run(run_id, **fields)

    async def tombstone_and_replace_failed_schedule_run(
        self,
        orphan_id: str,
        replacement_run: dict[str, Any],
        *,
        expected_orphan_status: str = "running",
        reason_summary: str = "undispatched schedule run replaced during recovery",
        evidence_refs: list[dict[str, Any]] | None = None,
    ) -> bool:
        async with self._db_context() as db:
            return await db._tombstone_and_replace_schedule_run(
                orphan_id,
                replacement_run,
                expected_orphan_status=expected_orphan_status,
                reason_summary=reason_summary,
                evidence_refs=evidence_refs,
                seed_chain_decision=True,
            )

    async def create_invocation(self, invocation: dict[str, Any]) -> None:
        async with self._db_context() as db:
            await db.create_invocation(invocation)

    async def update_invocation(self, inv_id: str, **fields: Any) -> None:
        async with self._db_context() as db:
            await db.update_invocation(inv_id, **fields)

    async def merge_invocation_node_metadata(self, inv_id: str, patch: dict[str, Any]) -> None:
        async with self._db_context() as db:
            await db.merge_invocation_node_metadata(inv_id, patch)

    async def merge_invocation_node_metadata_if_running(
        self, inv_id: str, patch: dict[str, Any]
    ) -> bool:
        async with self._db_context() as db:
            return await db.merge_invocation_node_metadata_if_running(inv_id, patch)

    async def get_invocation(self, invocation_id: str) -> dict[str, Any] | None:
        async with self._db_context() as db:
            return await db.get_invocation(invocation_id)

    async def compute_files_overlap(self, invocation_id: str, *, top_n: int = 5) -> dict[str, Any]:
        async with self._db_context() as db:
            return await _coordination.compute_files_overlap(db, invocation_id, top_n=top_n)

    async def update_status(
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
        expected_statuses: set[str | None] | frozenset[str | None] | None = None,
        extra_fields: dict[str, Any] | None = None,
        record_chain_decision: bool = False,
    ) -> bool:
        async with self._db_context() as db:
            return await db.update_status(
                entity_type,
                entity_id,
                new_status=new_status,
                reason_code=reason_code,
                reason_summary=reason_summary,
                evidence_refs=evidence_refs,
                source=source,
                actor=actor,
                metadata=metadata,
                expected_statuses=expected_statuses,
                extra_fields=extra_fields,
                **({"record_chain_decision": True} if record_chain_decision else {}),
            )

    async def list_sessions_for_invocation(self, invocation_id: str) -> list[dict[str, Any]]:
        async with self._db_context() as db:
            return await db.list_sessions_for_invocation(invocation_id)


# ---------------------------------------------------------------------------
# Batched write helpers — group related DB ops that must be atomic per caller
# ---------------------------------------------------------------------------


async def create_skipped_run(
    svc: SchedulerStateService,
    *,
    run_id: str,
    schedule: dict[str, Any],
    trigger_context: dict[str, Any],
    now: float,
    reason_code: str,
    reason_summary: str,
    metadata: dict[str, Any],
) -> None:
    """Create a skipped schedule_run record and its status event."""
    sid = schedule["id"]
    await svc.create_skipped_schedule_run(
        {
            "id": run_id,
            "schedule_id": sid,
            "trigger_context": trigger_context,
            "action_kind": schedule["action_kind"],
            "action_args": [],
            "status": "skipped",
            "fired_at": now,
        }
    )
    await svc.update_status(
        "schedule_run",
        run_id,
        new_status="skipped",
        reason_code=reason_code,
        reason_summary=reason_summary,
        evidence_refs=[{"kind": "schedule", "id": sid}],
        source="system",
        actor=sid,
        metadata=metadata,
    )


async def resolve_invocation_terminal(
    svc: SchedulerStateService,
    invocation_id: str,
    *,
    fallback_status: str,
    exit_code: int | None = None,
    exception: BaseException | None = None,
) -> tuple[str, str, str, list[dict], dict]:
    """Resolve terminal invocation status from child sessions."""
    sessions = await svc.list_sessions_for_invocation(invocation_id)
    status, evidence_refs, metadata = _inspect_child_sessions(sessions)
    if exit_code is not None:
        metadata["exit_code"] = exit_code
    if exception is not None:
        metadata["exception_class"] = type(exception).__name__

    if status in ("aborted", "cancelled"):
        # The children with the deciding status decide the reason. An operator's reason is kept
        # only when every one of them was stopped by an operator; one stop the operator did not
        # ask for (a sigterm, a reaper, an admin abort) gives the run that stop's reason.
        deciding = [session for session in sessions if session.get("status") == status]
        operator = [
            operator_cancel_evidence(session, "session", ended_at=row_ended_at(session))
            for session in deciding
        ]
        if deciding and all(operator):
            codes = {ref["reason_code"] for ref in operator}
            reason = next(code for code in OPERATOR_CANCEL_REASONS if code in codes)
            # Which evidence decided, per child: its own reason code, or the `li kill` mark and
            # the time it was written. The schedule run records these beside its decision.
            metadata["operator_cancel_evidence"] = operator
            if reason == RunReasons.CANCELLED_SIGINT:
                summary = "Invocation was interrupted (SIGINT) because every aborted child was."
            else:
                summary = f"Invocation was cancelled by an operator: every {status} child was."
            outcome = (status, reason, summary)
        elif status == "aborted":
            outcome = (
                "aborted",
                RunReasons.ABORTED_USER,
                "Invocation was aborted because at least one child session was aborted.",
            )
        else:
            outcome = _child_outcome(status, "Invocation")
    elif status is not None:
        outcome = _child_outcome(status, "Invocation")
    elif metadata["child_statuses"] and fallback_status == "completed":
        # A clean leader exit doesn't establish completion of an unfinished child.
        outcome = (
            "completed_empty",
            RunReasons.COMPLETED_EMPTY_NO_EVIDENCE,
            "Invocation's leader process exited 0 while at least one "
            "child session had not reached a terminal status; the "
            "leader's exit is not evidence that the child's work finished.",
        )
    elif fallback_status == "completed":
        outcome = (
            "completed",
            RunReasons.COMPLETED_OK,
            "Invocation process completed successfully.",
        )
    elif fallback_status == "timed_out":
        outcome = (
            "timed_out",
            RunReasons.TIMED_OUT_DEADLINE,
            "Invocation process exceeded its deadline.",
        )
    elif fallback_status == "aborted":
        outcome = ("aborted", RunReasons.ABORTED_USER, "Invocation process was aborted.")
    elif fallback_status == "cancelled":
        outcome = (
            "cancelled",
            RunReasons.CANCELLED_SYSTEM,
            "Invocation process was cancelled by the runtime.",
        )
    elif exception is not None:
        outcome = (
            "failed",
            RunReasons.FAILED_EXCEPTION,
            f"{type(exception).__name__}: {exception}",
        )
    elif exit_code is not None and exit_code != 0:
        outcome = (
            "failed",
            RunReasons.FAILED_EXIT_NONZERO,
            f"Invocation process failed with exit code {exit_code}.",
        )
    else:
        outcome = ("failed", RunReasons.FAILED_EXCEPTION, "Invocation process failed.")
    return (*outcome, evidence_refs, metadata)


async def flush_run_telemetry(
    svc: SchedulerStateService,
    bus: Any,
    *,
    run_id: str,
    invocation_id: str,
    top_n: int = 5,
) -> dict[str, Any] | None:
    """Compute and persist one run's coordination telemetry exactly once,
    riding the invocation's own terminal write (engine.py calls this only
    after its own terminal-status guard returns True). Pops the bus's
    accumulated signal counters for *run_id* and merges them with the
    invocation's files-read overlap under a ``"coordination"`` key in
    ``invocations.node_metadata``. Returns `None` (and leaves node_metadata
    untouched) when there's nothing to report. Best-effort: a failure
    computing/persisting is logged and swallowed, never propagated or
    retried; `CancelledError` still propagates."""
    signals = bus.pop_run_counters(run_id)
    try:
        overlap = await svc.compute_files_overlap(invocation_id, top_n=top_n)
        if signals is None and not overlap.get("count"):
            return None

        telemetry = {
            "signals": signals or {"emitted": {}, "received": 0, "acted_on": 0},
            "files_overlap": overlap,
        }

        await svc.merge_invocation_node_metadata(invocation_id, {"coordination": telemetry})
        return telemetry
    except Exception:
        _log.warning(
            "Failed to flush coordination telemetry for run %s (invocation %s)",
            run_id,
            invocation_id,
            exc_info=True,
        )
        return None


# Singleton for production use
default_scheduler_state: SchedulerStateService = _DBSchedulerStateService()
