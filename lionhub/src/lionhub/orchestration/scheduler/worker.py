# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""ADR-0071 D4/D5: the local (host-only) worker/claim loop with capability
matching.

v1 ships ONE worker (the Studio daemon engine itself). A claim is one
guarded CAS via ``lionhub.state.transitions.transition()`` (``queued ->
running``) that also sets ``leased_by``/``lease_expires_at``/
``lease_attempts`` in the same UPDATE; the worker then renews the lease while
the claimed run executes. Execution resolves through
``lionhub.orchestration.scheduler.subprocess``; this module never spawns a process
itself.

D4's ``workers`` registry heartbeats before every claim pass and matches a
queued row's ``required_capabilities``/``execution_target`` against this
worker's advertised ones; a row this worker can't serve is left ``queued``.
D3's per-row admission predicate lives in
``lionhub.orchestration.scheduler.admit.admit()`` -- a terminal
``AdmissionDecision`` transitions ``queued -> skipped`` and, if a notify
request was declared, emits a ``dispatch_outbox`` notification.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.types import JSON

from lionagi.ln import short_id
from lionhub.orchestration.dispatch.outbox import enqueue_dispatch
from lionhub.orchestration.scheduler import capabilities
from lionhub.orchestration.scheduler import subprocess as _subprocess
from lionhub.orchestration.scheduler.admit import (
    DEFAULT_KEY_CONCURRENCY,
    DEFAULT_WAITER_CAP_MULTIPLIER,
    AdmissionDecision,
    WorkerCaps,
    _normalize_json_list,
    admit,
    declared_max_duration_seconds,
    normalize_action_args,
    notify_request,
)
from lionhub.orchestration.scheduler.command_credentials import credential_entries
from lionhub.state.db import StateDB
from lionhub.state.reasons import RunReasons
from lionhub.state.transitions import Actor, StateReason, TransitionRequest, transition

_log = logging.getLogger("lionagi.studio.scheduler.worker")

__all__ = (
    "DEFAULT_HEARTBEAT_TTL_SECONDS",
    "DEFAULT_KEY_CONCURRENCY",
    "DEFAULT_LEASE_TTL_SECONDS",
    "DEFAULT_WAITER_CAP_MULTIPLIER",
    "MAX_LEASE_ATTEMPTS",
    "TASK_WORKER_ENABLED",
    "claim_and_execute",
    "default_execute",
    "reap_expired_leases",
    "register_heartbeat",
    "worker_tick",
)

# Module-level enable flag (ADR-0071 D4 host worker), default ON. The Studio
# daemon's scheduler tick checks this before running a worker_tick pass.
TASK_WORKER_ENABLED = True

DEFAULT_LEASE_TTL_SECONDS = 300.0

# D4: a worker whose heartbeat is older than this is ineligible for NEW
# claims (assignment eligibility only). In-flight leases still recover
# solely via schedule_runs.lease_expires_at -- unrelated to this TTL.
DEFAULT_HEARTBEAT_TTL_SECONDS = 90.0

# D3 v1 default: the local worker serves 'host'-targeted rows only. Callers
# that advertise a worker via register_heartbeat/worker_tick without an
# explicit execution_targets list get this default, preserving D3 behavior.
_DEFAULT_EXECUTION_TARGETS: tuple[str, ...] = ("host",)

# D3 R1: a running lease that lapses this many times without completing goes
# terminal instead of re-queuing forever. Deliberately conservative — policy
# tuning (backoff curves, per-capability bounds) belongs to the
# capability-matching slice, not this one.
MAX_LEASE_ATTEMPTS = 3

# A claimed run renews its lease at this fraction of the TTL, so a run that
# outlasts the TTL keeps its claim while its worker is alive (ADR-0071 delta 5).
# Two renewals in a row can fail before the lease lapses.
_LEASE_RENEW_FRACTION = 1 / 3

# Moves the expiry only while the row still holds the lease this worker last
# wrote: a reaped or reclaimed row matches nothing, and the renewal reports the
# loss instead of taking the row back.
#
# A renewal is written here and not through transition(): it moves no status,
# so it is no edge of the schedule-run graph transition() guards and has no
# transition fact to record. Its WHERE clause is the guard instead, on the
# columns the claim wrote and the terminal write's guard names (status,
# leased_by, lease_expires_at), and it writes no other column.
_RENEW_LEASE_SQL = """
    UPDATE schedule_runs SET lease_expires_at = :new_expiry, updated_at = :now
    WHERE id = :id AND status = 'running'
      AND leased_by = :leased_by AND lease_expires_at = :held_expiry
"""

_LEASE_HOLDER_SQL = """
    SELECT status, leased_by, lease_expires_at, lease_attempts
    FROM schedule_runs WHERE id = :id
"""

# CLAIM CANDIDATES (D4): non-workflow, ad-hoc (schedule_id IS NULL) queued
# rows, oldest first, (queued_at, id) tie-break for determinism. SQL only
# narrows to rows any worker could conceivably serve; capability/target
# matching happens in Python (see claim_and_execute docstring for the full
# keyset-paging rationale). Scheduler-fired rows (schedule_id NOT NULL) are
# never touched here -- governed by SchedulerEngine._fire instead.
#
# First page has no cursor params (separate statement): a nullable
# ":cursor IS NULL OR ..." bind can't be typed by asyncpg on Postgres.
_CLAIM_FIRST_PAGE_SQL = """
    SELECT id, action_kind, action_args, lease_attempts, required_capabilities,
           execution_target, concurrency_key, queued_at
    FROM schedule_runs
    WHERE status = 'queued'
      AND schedule_id IS NULL
      AND action_kind != 'workflow'
    ORDER BY queued_at ASC, id ASC
    LIMIT :page_size
"""

_CLAIM_NEXT_PAGE_SQL = """
    SELECT id, action_kind, action_args, lease_attempts, required_capabilities,
           execution_target, concurrency_key, queued_at
    FROM schedule_runs
    WHERE status = 'queued'
      AND schedule_id IS NULL
      AND action_kind != 'workflow'
      AND (
        queued_at > :after_queued_at
        OR (queued_at = :after_queued_at AND id > :after_id)
      )
    ORDER BY queued_at ASC, id ASC
    LIMIT :page_size
"""

# Rows scanned per page while paging for eligible candidates.
_CLAIM_PAGE_SIZE = 50

# Fairness/latency bound, not a correctness cap: rows scanned across pages
# per claim_and_execute pass before giving up for this tick. A deep queue
# of ineligible rows is still scanned to completion over bounded ticks.
_MAX_CLAIM_SCAN_ROWS = 5000

# D4: same-concurrency_key rows currently 'running' block admission of a new
# claim sharing that key -- advisory ordering only; the worker-side host lock
# stays authoritative over the resource itself (ADR-0071 scope fence).
_RUNNING_CONCURRENCY_KEYS_SQL = """
    SELECT DISTINCT concurrency_key FROM schedule_runs
    WHERE status = 'running' AND concurrency_key IS NOT NULL
"""

_REAP_SELECT_SQL = """
    SELECT id, lease_attempts, lease_expires_at
    FROM schedule_runs
    WHERE status = 'running'
      AND lease_expires_at IS NOT NULL
      AND lease_expires_at < :now
"""

_WORKER_HEARTBEAT_SQL = "SELECT last_heartbeat_at FROM workers WHERE worker_id = :worker_id"

_HEARTBEAT_UPSERT_SQL = """
    INSERT INTO workers (worker_id, advertised_capabilities, execution_targets, last_heartbeat_at)
    VALUES (:worker_id, :advertised_capabilities, :execution_targets, :now)
    ON CONFLICT(worker_id) DO UPDATE SET
        advertised_capabilities = excluded.advertised_capabilities,
        execution_targets       = excluded.execution_targets,
        last_heartbeat_at       = excluded.last_heartbeat_at
"""

ExecuteFn = Callable[[dict[str, Any]], Awaitable[tuple[int, str]]]

# Optional global-concurrency-slot hooks (see claim_and_execute/worker_tick).
# The default of None means "unlimited" -- this module stays engine-agnostic
# and fully backward compatible for standalone callers/tests that never wire
# a daemon-wide cap.
ReserveSlotFn = Callable[[], Awaitable[tuple[bool, Any]]]
ReleaseSlotFn = Callable[[Any], None]


def _matching_candidates(
    page: Any, *, advertised: list[str], targets: set[str]
) -> list[tuple[Any, list[str]]]:
    """Filter one page of queued rows to those this worker can serve (subset-match
    on ``required_capabilities`` + ``execution_target`` membership)."""
    candidates: list[tuple[Any, list[str]]] = []
    for row in page:
        required = _normalize_json_list(row["required_capabilities"])
        if not capabilities.worker_can_serve(required, advertised):
            continue
        target = row["execution_target"]
        if target and target not in targets:
            continue
        candidates.append((row, required))
    return candidates


async def register_heartbeat(
    db: StateDB,
    *,
    worker_id: str,
    advertised_capabilities: list[str] | None = None,
    execution_targets: list[str] | None = None,
    now: float | None = None,
) -> None:
    """Upsert *worker_id*'s ``workers`` row and bump ``last_heartbeat_at``. A worker
    that stops calling this falls behind ``DEFAULT_HEARTBEAT_TTL_SECONDS`` and
    becomes ineligible for new claims until it heartbeats again."""
    now = now if now is not None else time.time()
    async with db._tx() as conn:
        await conn.execute(
            text(_HEARTBEAT_UPSERT_SQL).bindparams(
                bindparam("advertised_capabilities", type_=JSON),
                bindparam("execution_targets", type_=JSON),
            ),
            {
                "worker_id": worker_id,
                "advertised_capabilities": list(advertised_capabilities or ()),
                "execution_targets": list(execution_targets or _DEFAULT_EXECUTION_TARGETS),
                "now": now,
            },
        )


async def _worker_is_stale(
    db: StateDB, *, worker_id: str, now: float, heartbeat_ttl: float
) -> bool:
    """True iff *worker_id*'s heartbeat is older than *heartbeat_ttl*. A worker
    with no row yet (never heartbeated) is treated as not-stale."""
    async with db._read() as conn:
        row = (
            (await conn.execute(text(_WORKER_HEARTBEAT_SQL), {"worker_id": worker_id}))
            .mappings()
            .first()
        )
    if row is None or row["last_heartbeat_at"] is None:
        return False
    return (now - row["last_heartbeat_at"]) > heartbeat_ttl


async def default_execute(row: dict[str, Any]) -> tuple[int, str]:
    """Resolve *row*'s action_kind through the existing subprocess launcher. The
    task's ``action_args`` payload carries the same ``action_*``-named keys a
    schedule dict would (``action_model``/``action_prompt``/``action_agent``/...)."""
    action_args = row.get("action_args") or {}
    schedule_like = {"action_kind": row["action_kind"], **action_args}
    # kind='command' spawns an allow-listed executable directly, never
    # through `li` -- resolving the `li` executable is unnecessary.
    li_prefix: list[str] | None = None
    if schedule_like["action_kind"] != "command":
        li_prefix, li_resolve_error = _subprocess.resolve_li_executable()
        if li_prefix is None:
            return 1, f"cannot resolve li executable: {li_resolve_error}"
    try:
        argv, tmp_path = _subprocess.build_argv(schedule_like, {}, executable_prefix=li_prefix)
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"
    invocation_id = short_id(12)
    return await _subprocess.spawn_and_wait(
        argv, invocation_id, tmp_path=tmp_path, action_kind=schedule_like.get("action_kind")
    )


class _Lease:
    """The lease this worker holds on one claimed row, as the row last recorded it.

    *attempts* is the row's ``lease_attempts`` as this claim set it, which tells this
    claim from a later claim of the same row by the same worker.
    """

    __slots__ = ("attempts", "expires_at", "worker_id")

    def __init__(self, worker_id: str, expires_at: float, attempts: int) -> None:
        self.worker_id = worker_id
        self.expires_at = expires_at
        self.attempts = attempts

    def guard(self) -> dict[str, Any]:
        """The terminal write's guard: it applies only while this lease is the row's."""
        return {"leased_by": self.worker_id, "lease_expires_at": self.expires_at}


async def _renew_lease(db: StateDB, run_id: str, lease: _Lease, *, lease_ttl: float) -> bool:
    """Move *lease* to *lease_ttl* seconds from now; False when the row no longer holds it."""
    now = time.time()
    new_expiry = now + lease_ttl
    async with db._tx() as conn:
        result = await conn.execute(
            text(_RENEW_LEASE_SQL),
            {
                "new_expiry": new_expiry,
                "now": now,
                "id": run_id,
                "leased_by": lease.worker_id,
                "held_expiry": lease.expires_at,
            },
        )
    if result.rowcount != 1:
        return False
    lease.expires_at = new_expiry
    return True


async def _reread_lease(db: StateDB, run_id: str, lease: _Lease) -> None:
    """Take the expiry the row holds into *lease* while the row is still this claim's.

    A renewal can commit its UPDATE and still raise to its caller. The expiry it
    wrote is then on the row and not in *lease*, so the next renewal and the
    terminal write's guard would name a value the row no longer holds.
    """
    async with db._read() as conn:
        row = (await conn.execute(text(_LEASE_HOLDER_SQL), {"id": run_id})).mappings().first()
    if (
        row is not None
        and row["status"] == "running"
        and row["leased_by"] == lease.worker_id
        and row["lease_attempts"] == lease.attempts
        and row["lease_expires_at"] is not None
    ):
        lease.expires_at = row["lease_expires_at"]


def _execution_deadline(action_kind: str | None) -> float:
    """The execution deadline ``default_execute`` gives a run of *action_kind*."""
    from lionhub.orchestration.scheduler.settings import (
        INVOCATION_DEADLINE_SECONDS,
        invocation_deadline_seconds,
    )

    try:
        return invocation_deadline_seconds(action_kind)
    except ValueError:
        # A malformed per-kind override fails the run at spawn; the renewal
        # limit still needs a bound, so it takes the global one.
        return INVOCATION_DEADLINE_SECONDS


async def _keep_lease(
    db: StateDB,
    run_id: str,
    lease: _Lease,
    *,
    lease_ttl: float,
    renew_until: float,
    stop: asyncio.Event,
) -> None:
    """Renew *lease* every ``lease_ttl * _LEASE_RENEW_FRACTION`` seconds until *stop* is set.

    A renewal that raises is logged, the row's expiry is read back in case the
    renewal committed, and renewal is tried again at the next interval. A renewal
    that finds the lease gone ends the loop: the row belongs to the reaper or to
    another worker now, and this worker's terminal write will be dropped by its
    guard. No renewal starts at or after *renew_until*: a run still executing
    then has outlived its execution deadline, and its lease lapses so the reaper
    requeues or fails the row as it did before renewal existed.
    """
    interval = lease_ttl * _LEASE_RENEW_FRACTION
    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass
        else:
            return
        if time.time() >= renew_until:
            _log.warning(
                "schedule_run %s is still running past its execution deadline; "
                "its lease is no longer renewed",
                run_id,
            )
            return
        try:
            renewed = await _renew_lease(db, run_id, lease, lease_ttl=lease_ttl)
        except Exception:
            _log.exception("lease renewal for schedule_run %s failed; trying again", run_id)
            try:
                await _reread_lease(db, run_id, lease)
            except Exception:
                _log.exception("schedule_run %s: the lease could not be read back", run_id)
            continue
        if not renewed:
            _log.warning("schedule_run %s: this worker no longer holds its lease", run_id)
            return


async def reap_expired_leases(db: StateDB, *, now: float | None = None) -> dict[str, int]:
    """Recover or fail rows whose lease has lapsed. A row under
    ``MAX_LEASE_ATTEMPTS`` goes back to ``queued`` (lease columns cleared); at
    or beyond the bound it goes to ``failed`` (terminal). A live (unexpired)
    lease is never touched — the guard on ``lease_expires_at`` closes the race
    between this pass's read and its own guarded write."""
    now = now if now is not None else time.time()
    counts = {"requeued": 0, "failed": 0}

    async with db._read() as conn:
        rows = (await conn.execute(text(_REAP_SELECT_SQL), {"now": now})).mappings().all()

    for row in rows:
        run_id = row["id"]
        if row["lease_attempts"] >= MAX_LEASE_ATTEMPTS:
            summary = (
                f"lease expired {row['lease_attempts']} time(s); "
                f"bound ({MAX_LEASE_ATTEMPTS}) reached"
            )
            result = await transition(
                db,
                TransitionRequest(
                    entity_type="schedule_run",
                    entity_id=run_id,
                    from_state="running",
                    to_state="failed",
                    reason=StateReason(
                        code=RunReasons.FAILED_LEASE_ATTEMPTS_EXHAUSTED, summary=summary
                    ),
                    actor=Actor(type="system", id="task_worker_reaper"),
                    idempotency_key=f"lease_exhausted:{run_id}:{row['lease_attempts']}",
                ),
                guard={"lease_expires_at": row["lease_expires_at"]},
                # No process reported an exit, so the row records no exit code.
                patch={"ended_at": now, "exit_code": None, "error_detail": summary},
            )
            if result.applied:
                counts["failed"] += 1
        else:
            result = await transition(
                db,
                TransitionRequest(
                    entity_type="schedule_run",
                    entity_id=run_id,
                    from_state="running",
                    to_state="queued",
                    reason=StateReason(
                        code=RunReasons.QUEUED_LEASE_EXPIRED,
                        summary="lease expired before completion; recovered for re-claim",
                    ),
                    actor=Actor(type="system", id="task_worker_reaper"),
                    idempotency_key=f"lease_expired:{run_id}:{row['lease_attempts']}",
                ),
                guard={"lease_expires_at": row["lease_expires_at"]},
                patch={"leased_by": None, "lease_expires_at": None},
            )
            if result.applied:
                counts["requeued"] += 1

    return counts


async def claim_and_execute(
    db: StateDB,
    *,
    worker_id: str,
    execute: ExecuteFn | None = None,
    now: float | None = None,
    lease_ttl: float = DEFAULT_LEASE_TTL_SECONDS,
    limit: int = 20,
    advertised_capabilities: list[str] | None = None,
    execution_targets: list[str] | None = None,
    heartbeat_ttl: float = DEFAULT_HEARTBEAT_TTL_SECONDS,
    waiter_cap_multiplier: int = DEFAULT_WAITER_CAP_MULTIPLIER,
    key_concurrency: int = DEFAULT_KEY_CONCURRENCY,
    reserve_slot: ReserveSlotFn | None = None,
    release_slot: ReleaseSlotFn | None = None,
) -> int:
    """Claim every eligible queued row this worker can serve, then execute each.

    Each candidate routes through ``lionhub.orchestration.scheduler.admit.admit()``
    (capability match, concurrency-key block, per-key waiter cap, duration
    guard). A deferred decision is left ``queued`` for the next tick; a
    terminal decision transitions to ``skipped`` (see ``_reject_claim``). See
    docs/internals/studio.md#lionhubsrclionhuborchestrationschedulerworkerpy for the paging,
    staleness, and return-count contract.

    *reserve_slot*/*release_slot* let a caller enforce a top-level
    concurrency cap around each execution. The Studio scheduler passes its
    own ``MAX_ADHOC_CONCURRENT``-backed reservation here (``_reserve_adhoc_
    slot``) — a pool deliberately independent of ``MAX_SCHEDULED_CONCURRENT``,
    so ad-hoc executions have their own guaranteed capacity instead of
    competing with scheduled fires for one shared ceiling. When
    *reserve_slot* is supplied and refuses for a candidate, that row is left
    ``queued`` for the next tick rather than claimed — the same deferral
    posture ``admit()`` already uses for other capacity refusals. Omitted
    (``None``), this module imposes no concurrency limit of its own,
    matching prior behavior.
    """
    execute = execute if execute is not None else default_execute
    now = now if now is not None else time.time()
    advertised = list(advertised_capabilities or ())
    targets = set(execution_targets or _DEFAULT_EXECUTION_TARGETS)

    if await _worker_is_stale(db, worker_id=worker_id, now=now, heartbeat_ttl=heartbeat_ttl):
        return 0

    candidates: list[tuple[Any, list[str]]] = []
    async with db._read() as conn:
        running_keys = {
            r["concurrency_key"]
            for r in (await conn.execute(text(_RUNNING_CONCURRENCY_KEYS_SQL))).mappings().all()
        }

        after_queued_at: float | None = None
        after_id: str = ""
        scanned = 0
        while len(candidates) < limit and scanned < _MAX_CLAIM_SCAN_ROWS:
            if after_queued_at is None:
                stmt = text(_CLAIM_FIRST_PAGE_SQL)
                params: dict[str, Any] = {"page_size": _CLAIM_PAGE_SIZE}
            else:
                stmt = text(_CLAIM_NEXT_PAGE_SQL)
                params = {
                    "after_queued_at": after_queued_at,
                    "after_id": after_id,
                    "page_size": _CLAIM_PAGE_SIZE,
                }
            page = (await conn.execute(stmt, params)).mappings().all()
            if not page:
                break
            scanned += len(page)
            candidates.extend(_matching_candidates(page, advertised=advertised, targets=targets))
            last = page[-1]
            after_queued_at = last["queued_at"]
            after_id = last["id"]
            if len(page) < _CLAIM_PAGE_SIZE:
                break  # queue exhausted

    # Static duration-invalid rows must be terminalized before waiter-cap
    # decisions: otherwise an affinity-preferred valid row can count an older
    # invalid row as a waiter and be rejected before that invalid row is
    # removed. Within each duration class, preserve affinity-first ordering
    # and the SQL's queued_at order for ties.
    def candidate_order(item: tuple[Any, list[str]]) -> tuple[bool, int]:
        row, required = item
        max_duration = declared_max_duration_seconds(normalize_action_args(row["action_args"]))
        duration_valid = max_duration is None or max_duration < lease_ttl
        return duration_valid, -capabilities.affinity_score(required, advertised)

    candidates.sort(key=candidate_order)
    # `limit` caps claim attempts, applied after duration/affinity reordering.
    candidates = candidates[:limit]

    # `running_keys` seeds admit()'s pass-local `claimed_keys`: a key claimed
    # earlier in this same pass stays treated as an active holder even after
    # its row goes terminal, before later candidates are examined (unchanged
    # from the pre-extraction behavior).
    worker_caps = WorkerCaps(
        advertised_capabilities=advertised,
        lease_ttl=lease_ttl,
        waiter_cap_multiplier=waiter_cap_multiplier,
        key_concurrency=key_concurrency,
        claimed_keys=running_keys,
    )

    claimed = 0
    for row, _required in candidates:
        decision = await admit(row, worker_caps, db, now=now)
        if not decision.admitted:
            if decision.terminal:
                await _reject_claim(db, row, decision)
            continue

        slot_claim: Any = None
        if reserve_slot is not None:
            slot_allowed, slot_claim = await reserve_slot()
            if not slot_allowed:
                # No global capacity right now -- leave this row queued for
                # the next tick, same deferral posture as an admit() refusal.
                continue

        concurrency_key = row["concurrency_key"]
        run_id = row["id"]
        # Everything from here through execution runs under this one
        # try/finally so a reserved slot is always released on every exit --
        # including an exception or cancellation raised by the
        # queued->running transition itself, not just by execution.
        try:
            result = await transition(
                db,
                TransitionRequest(
                    entity_type="schedule_run",
                    entity_id=run_id,
                    from_state="queued",
                    to_state="running",
                    reason=StateReason(
                        code=RunReasons.STARTED_OK,
                        summary=f"claimed by host worker {worker_id}",
                    ),
                    actor=Actor(type="system", id=worker_id),
                    idempotency_key=f"claim:{run_id}:{worker_id}:{now}",
                ),
                patch={
                    "leased_by": worker_id,
                    "lease_expires_at": now + lease_ttl,
                    "lease_attempts": row["lease_attempts"] + 1,
                },
            )
            if not result.applied:
                continue
            claimed += 1
            if concurrency_key is not None:
                # Advisory: nothing else in this same pass may claim a row
                # sharing this key, even after this row finishes executing.
                worker_caps.claimed_keys.add(concurrency_key)
            # Lease identity travels to the terminal write: if it lapses
            # mid-run and the reaper reassigns the row, this write's guard
            # mismatches and is dropped instead of clobbering the live lease.
            # Renewals move the expiry that guard names.
            lease = _Lease(worker_id, now + lease_ttl, row["lease_attempts"] + 1)
            await _execute_claimed(db, run_id, row, execute, lease, lease_ttl=lease_ttl)
        finally:
            if release_slot is not None:
                release_slot(slot_claim)

    return claimed


async def _reject_claim(db: StateDB, row: Any, decision: AdmissionDecision) -> None:
    """Surface a terminal admission rejection: ``queued -> skipped`` carrying
    the reason on the row's own status_reason_code/status_reason_summary
    columns, plus a ``dispatch_outbox`` notification if the submission
    declared a notify request (the submitter is no longer on the wire by
    claim time).

    Uses ``StateDB.update_status()`` rather than
    ``lionhub.state.transitions.transition()`` (every other transition in
    this module): the legacy surface hardcodes ``write_reason_columns=False``,
    but this rejection needs the row's own reason columns written.
    """
    run_id = row["id"]
    reason_code = decision.reason_code or RunReasons.SKIPPED_WAITER_CAP_EXCEEDED
    applied = await db.update_status(
        "schedule_run",
        run_id,
        new_status="skipped",
        reason_code=reason_code,
        reason_summary=decision.reason_summary or "",
        source="system",
        actor="task_admission",
        expected_statuses={"queued"},
    )
    if not applied:
        # Lost the race (the row was cancelled or otherwise moved
        # concurrently) -- nothing further to surface.
        return

    action_args = normalize_action_args(row.get("action_args"))
    notify = notify_request(action_args)
    if notify is not None:
        # The row is already correctly skipped above; an optional
        # notification failing (e.g. an outbox/DB hiccup) must never abort
        # the claim pass -- other queued rows still need to be claimed this
        # tick. Contain and log instead of letting it propagate.
        try:
            await enqueue_dispatch(
                db,
                kind=notify.get("kind", "terminal_notify"),
                deliver_to=notify["deliver_to"],
                body={
                    "schedule_run_id": run_id,
                    "reason_code": decision.reason_code,
                    "reason_summary": decision.reason_summary,
                },
                dedup_key=notify.get("dedup_key"),
                schedule_run_id=run_id,
            )
        except Exception:
            _log.exception(
                "terminal-rejection notify dispatch failed for schedule_run %s",
                run_id,
            )


async def _run_claimed(
    execute: ExecuteFn, task_row: dict[str, Any]
) -> tuple[str, str, str, int | None, str | None]:
    """Run one claimed task and name how it ended.

    Returns the terminal status, its reason code and summary, and the
    ``exit_code`` and ``error_detail`` the row records: no exit code for a run
    cut off at its deadline, no error detail for one that completed.
    """
    try:
        exit_code, error_detail = await execute(task_row)
    except _subprocess.SubprocessDeadlineExceededError as exc:
        return "timed_out", RunReasons.TIMED_OUT_DEADLINE, str(exc), None, str(exc)
    except Exception as exc:  # noqa: BLE001
        exit_code, error_detail = 1, f"{type(exc).__name__}: {exc}"
    if exit_code == 0:
        return "completed", RunReasons.COMPLETED_OK, "task execution completed", 0, None
    detail = error_detail or f"exit code {exit_code}"
    return "failed", RunReasons.FAILED_EXIT_NONZERO, detail, exit_code, detail


async def _record_credentials(db: StateDB, run_id: str, task_row: dict[str, Any]) -> None:
    """Put the credentials a queued command does not list on its record.

    Written before the program starts, so a task that fails earlier says it too. The terminal
    write leaves the row's evidence as it is. A failure here is logged and stops nothing.
    """
    action = {"action_kind": task_row.get("action_kind"), **(task_row.get("action_args") or {})}
    entries = credential_entries(f"Queued command {action.get('action_command')!r}", action)
    if not entries:
        return
    try:
        await db.update_status(
            "schedule_run",
            run_id,
            new_status="running",
            reason_code=RunReasons.STARTED_OK,
            reason_summary="The daemon's environment holds credentials the command does not list."
            if entries[0]["kind"] == "unlisted_credentials"
            else "Which credentials the command does not list could not be checked.",
            evidence_refs=entries,
            source="system",
            actor="task_worker",
            expected_statuses={"running"},
        )
    except Exception:
        _log.exception("schedule_run %s: its credentials could not be recorded", run_id)


async def _execute_claimed(
    db: StateDB,
    run_id: str,
    row: Any,
    execute: ExecuteFn,
    lease: _Lease,
    *,
    lease_ttl: float,
) -> None:
    task_row = dict(row)
    action_args = task_row.get("action_args")
    if isinstance(action_args, str):
        task_row["action_args"] = json.loads(action_args) if action_args else {}
    await _record_credentials(db, run_id, task_row)

    stop = asyncio.Event()
    # Renewal stops one lease after the deadline default_execute enforces, so a
    # run whose execution never returns still loses its lease.
    renew_until = time.time() + _execution_deadline(task_row.get("action_kind")) + lease_ttl
    keeper = asyncio.create_task(
        _keep_lease(db, run_id, lease, lease_ttl=lease_ttl, renew_until=renew_until, stop=stop)
    )
    try:
        to_state, code, summary, exit_code, error_detail = await _run_claimed(execute, task_row)
    finally:
        stop.set()
        # A renewal already in flight lands first, so the guard below names the
        # expiry the row holds. Cancelled here, the keeper still ends by itself.
        await asyncio.wait({keeper})

    # A last renewal that raised may still have committed.
    try:
        await _reread_lease(db, run_id, lease)
    except Exception:
        _log.exception("schedule_run %s: the lease could not be read back", run_id)

    completion_time = time.time()
    # The outcome columns ride the terminal transition, so the status, its
    # transition fact and the outcome cannot disagree after a crash (ADR-0071
    # delta 6).
    await transition(
        db,
        TransitionRequest(
            entity_type="schedule_run",
            entity_id=run_id,
            from_state="running",
            to_state=to_state,
            reason=StateReason(code=code, summary=summary[:500]),
            actor=Actor(type="system", id="task_worker"),
            idempotency_key=f"{to_state}:{run_id}:{completion_time}",
        ),
        guard=lease.guard(),
        patch={"ended_at": completion_time, "exit_code": exit_code, "error_detail": error_detail},
    )


async def worker_tick(
    db: StateDB,
    *,
    worker_id: str,
    execute: ExecuteFn | None = None,
    now: float | None = None,
    lease_ttl: float = DEFAULT_LEASE_TTL_SECONDS,
    advertised_capabilities: list[str] | None = None,
    execution_targets: list[str] | None = None,
    heartbeat_ttl: float = DEFAULT_HEARTBEAT_TTL_SECONDS,
    waiter_cap_multiplier: int = DEFAULT_WAITER_CAP_MULTIPLIER,
    key_concurrency: int = DEFAULT_KEY_CONCURRENCY,
    reserve_slot: ReserveSlotFn | None = None,
    release_slot: ReleaseSlotFn | None = None,
) -> dict[str, int]:
    """One worker tick: heartbeat, then reaper pass, then claim pass. Split from
    any sleep loop so tests (and the Studio daemon's own tick) can drive a
    single pass directly without a timer.

    See ``claim_and_execute`` for *reserve_slot*/*release_slot*.
    """
    now = now if now is not None else time.time()
    await register_heartbeat(
        db,
        worker_id=worker_id,
        advertised_capabilities=advertised_capabilities,
        execution_targets=execution_targets,
        now=now,
    )
    reaped = await reap_expired_leases(db, now=now)
    claimed = await claim_and_execute(
        db,
        worker_id=worker_id,
        execute=execute,
        now=now,
        lease_ttl=lease_ttl,
        advertised_capabilities=advertised_capabilities,
        execution_targets=execution_targets,
        heartbeat_ttl=heartbeat_ttl,
        waiter_cap_multiplier=waiter_cap_multiplier,
        key_concurrency=key_concurrency,
        reserve_slot=reserve_slot,
        release_slot=release_slot,
    )
    return {**reaped, "claimed": claimed}
