# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""ADR-0057: controlled vocabulary for status reason codes on Studio entities."""

from __future__ import annotations

from typing import Final

# Canonical singular entity types (ADR-0057); validated at write time in
# StateDB.update_status().
VALID_ENTITY_TYPES: Final[frozenset[str]] = frozenset(
    {
        "session",
        "show",
        "play",
        "invocation",
        "team",
        "schedule_run",
    }
)

# Frontend route alias: the /runs/<id> route renders the `session` entity.
ENTITY_ROUTE_ALIASES: Final[dict[str, str]] = {
    "run": "session",
}

# Plural table names, accepted in update_status() with a deprecation warning
# for older call sites; remove once all call sites use the canonical form.
ENTITY_TABLE_ALIASES: Final[dict[str, str]] = {
    "sessions": "session",
    "shows": "show",
    "plays": "play",
    "invocations": "invocation",
    "teams": "team",
    "schedule_runs": "schedule_run",
}


# The one allowed two-segment reason code; the three-segment linter skips it.
LEGACY_IMPORTED: Final[str] = "legacy.imported"


# Reason code format: <domain>.<status_or_outcome>.<cause>, three segments,
# lowercase/snake_case. Compound conditions go in reason_summary, not the code.


class RunReasons:
    """Outcomes of session execution (the CLI teardown's view)."""

    STARTED_OK = "run.started.ok"
    COMPLETED_OK = "run.completed.ok"
    FAILED_EXIT_NONZERO = "run.failed.exit_nonzero"
    FAILED_EXCEPTION = "run.failed.exception"
    # split by classify_provider_error's retryable classification -- see docs/internals/runtime.md
    FAILED_PROVIDER_INVALID_MODEL = "run.failed.provider_invalid_model"
    FAILED_PROVIDER_QUOTA_EXHAUSTED = "run.failed.provider_quota_exhausted"
    FAILED_PROVIDER_AUTH = "run.failed.provider_auth"
    FAILED_PROVIDER_RETRYABLE = "run.failed.provider_retryable"
    FAILED_PROVIDER_NONRETRYABLE = "run.failed.provider_nonretryable"
    # the CLI ended the turn cleanly with no assistant text, no tool call and no error event
    FAILED_EMPTY_TURN = "run.failed.empty_turn"
    # a blocking hook refused the prompt before any provider was started
    FAILED_HOOK_REFUSED = "run.failed.hook_refused"
    FAILED_MISSING_ARTIFACT = "run.failed.missing_artifact"  # ADR-0029
    FAILED_MISSING_CWD = (
        "run.failed.missing_cwd"  # legacy; superseded by FAILED_CWD_INHERIT_REFUSED
    )
    # fail-closed: an execution root that can't be resolved at fire time must
    # not silently fall back to the daemon's own cwd -- see docs/internals/runtime.md
    FAILED_CWD_INHERIT_REFUSED = "run.failed.cwd_inherit_refused"
    FAILED_ESCALATED = "run.failed.escalated"  # undeclared-artifact backstop
    # loop exited clean but no commits/artifacts were produced (completion-trust gate)
    COMPLETED_EMPTY_NO_EVIDENCE = "run.completed_empty.no_evidence"
    # DAG's own result stands even when a post-completion finalize step raised
    COMPLETED_FINALIZE_ERROR = "run.completed.finalize_error"
    # a gate node rejected mid-DAG and its dependent subtree was
    # short-circuited to skipped rather than run against the rejected
    # baseline -- the run genuinely completed, so status stays "completed",
    # but the reason distinguishes it from a clean pass
    COMPLETED_GATE_REJECTED = "run.completed.gate_rejected"
    # the planned DAG completed, but at least one reactive SpawnRequest was
    # refused because the run had no remaining spawn capacity
    COMPLETED_SPAWN_REFUSED = "run.completed.spawn_refused"
    # unlike COMPLETED_FINALIZE_ERROR, a raised write failure is a real failure
    # (status -> failed); distinct from FAILED_MISSING_ARTIFACT's post-hoc gap
    FAILED_ARTIFACT_WRITE = "run.failed.artifact_write"
    # a degraded engine run (budget or deadline) ended with no result text at all
    FAILED_DEGRADED_EMPTY = "run.failed.degraded_empty"
    TIMED_OUT_DEADLINE = "run.timed_out.deadline"
    ABORTED_USER = "run.aborted.user"
    CANCELLED_SIGINT = "run.cancelled.sigint"
    CANCELLED_SIGTERM = "run.cancelled.sigterm"  # externally delivered SIGTERM (exit 143)
    CANCELLED_SYSTEM = "run.cancelled.system"
    CANCELLED_ORCHESTRATOR = "run.cancelled.orchestrator"
    # `li kill` reason codes
    CANCELLED_MANUAL_KILL = "run.cancelled.manual_kill"
    CANCELLED_FORCE_KILL = "run.cancelled.force_kill"
    CANCELLED_STALE_AUTO = "run.cancelled.stale_auto"
    FAILED_IDENTITY_UNVERIFIED = "run.failed.identity_unverified"
    ABORTED_IDENTITY_UNVERIFIED = "run.aborted.identity_unverified"
    CANCELLED_IDENTITY_UNVERIFIED = "run.cancelled.identity_unverified"
    PAUSED_OPERATOR = "run.paused.operator"
    # ADR-0071 D4: task-application worker lease outcomes
    QUEUED_LEASE_EXPIRED = "run.queued.lease_expired"
    FAILED_LEASE_ATTEMPTS_EXHAUSTED = "run.failed.lease_attempts_exhausted"
    # committed but the scheduler crashed before confirming launch; startup
    # recovery tombstones the orphaned row and re-fires a fresh occurrence
    FAILED_NEVER_DISPATCHED = "run.failed.never_dispatched"
    # ADR-0071 D3: admit() seam claim-time terminal rejections
    SKIPPED_WAITER_CAP_EXCEEDED = "run.skipped.waiter_cap_exceeded"
    SKIPPED_DURATION_EXCEEDS_LEASE = "run.skipped.duration_exceeds_lease"
    # ADR-0071 Amendment 1: task requests. A profile handler that no longer
    # resolves when a run starts ends the request failed.
    FAILED_HANDLER_PROFILE_MISSING = "run.failed.handler_profile_missing"
    # The reaper found the run's process gone and took the end its run.json recorded.
    COMPLETED_RECORDED_END = "run.completed.recorded_end"
    FAILED_RECORDED_END = "run.failed.recorded_end"
    TIMED_OUT_RECORDED_END = "run.timed_out.recorded_end"
    CANCELLED_RECORDED_END = "run.cancelled.recorded_end"
    # A cancel of a running request ended its process group.
    CANCELLED_REQUEST = "run.cancelled.request"
    # A canceller took a running request's lease (running -> running) before ending its run.
    RUNNING_CANCEL_REQUESTED = "run.running.cancel_requested"


class SessionReasons:
    """Health-derived reason codes written by operator-initiated transitions (ADR-0057)."""

    HEALTH_STALE_NO_HEARTBEAT = "session.stale.no_heartbeat"
    HEALTH_ORPHANED_NO_PROCESS = "session.orphaned.no_process"
    HEALTH_ZOMBIE_STALE_LOCKS = "session.zombie.stale_locks"
    HEALTH_PHANTOM_PROCESS_DEAD = "session.phantom.process_dead"
    HEALTH_PHANTOM_MISSING_ARTIFACTS = "session.phantom.missing_artifacts"

    # the only sanctioned exit from a terminal status; carries an override so
    # the reopening is attributable rather than an ordinary write
    REOPENED_BY_RESUME = "session.reopened.by_resume"


class PlayReasons:
    """Show-play lifecycle reasons (ADR-0057 play vocabulary)."""

    PENDING_CREATED = "play.pending.created"
    PENDING_WAITING_DEPS = "play.pending.waiting_on_deps"
    PENDING_READY = "play.pending.ready"
    BLOCKED_INVALID_DEPS = "play.blocked.invalid_deps"
    BLOCKED_DEP_FAILED = "play.blocked.dep_failed"
    GATE_FAILED_VERDICT = "play.gate_failed.verdict"
    ESCALATED_GATE_TWICE = "play.escalated.gate_twice"
    MERGED_OK = "play.merged.ok"


class ShowReasons:
    """Show-level orchestration reasons."""

    ACTIVE_CREATED = "show.active.created"
    BLOCKED_NO_READY_PLAYS = "show.blocked.no_ready_plays"
    COMPLETED_FINAL_GATE = "show.completed.final_gate"
    ABORTED_OPERATOR = "show.aborted.operator"
    # no `_final_verdict.json` ever landed; derived by the reaper from every child play's status
    COMPLETED_ALL_PLAYS_MERGED = "show.completed.all_plays_merged"


class ScheduleReasons:
    """ADR-0070 schedule-fire outcomes. The ``schedule.skipped.`` prefix is
    NOT the full set of reasons a skipped ``schedule_run`` can carry --
    ``DEFERRED_CAPACITY``, ``BUDGET_EXHAUSTED``, and admission-path rejections
    (``RunReasons.SKIPPED_WAITER_CAP_EXCEEDED``) also land on skipped rows
    without that prefix, so a consumer filtering by prefix silently drops
    them. See docs/internals/runtime.md for the per-code caveats (missed-fire
    detection timing, the precondition-code default, deferral sampling)."""

    QUEUED_CREATED = "schedule.queued.created"
    FIRED_DUE = "schedule.fired.due"
    SKIPPED_PRECONDITION = "schedule.skipped.precondition"
    SKIPPED_OVERLAP = "schedule.skipped.overlap"
    SKIPPED_MISSED_FIRE = "schedule.skipped.missed_fire"
    DEFERRED_CAPACITY = "schedule.deferred.capacity"
    BUDGET_EXHAUSTED = "schedule.budget.exhausted"


class ScheduleDefinitionReasons:
    """Definition enablement and deletion, separate from schedule occurrences."""

    CREATED_OBSERVED = "schedule_definition.created.observed"
    ENABLED_OBSERVED = "schedule_definition.enabled.observed"
    DELETED_OBSERVED = "schedule_definition.deleted.observed"
    DISABLED_UNSPECIFIED = "schedule_definition.disabled.unspecified"
    DISABLED_MAX_RUNS = "schedule_definition.disabled.max_runs"
    DISABLED_BUDGET_EXHAUSTED = "schedule_definition.disabled.budget_exhausted"
    DISABLED_DECLARED = "schedule_definition.disabled.declared"
    DISABLED_OMITTED = "schedule_definition.disabled.omitted"
    DISABLED_MANUAL = "schedule_definition.disabled.manual"


class TeamReasons:
    """Team lifecycle outcomes (entity_type='team')."""

    ARCHIVED_OPERATOR = "team.archived.operator"


class DispatchReasons:
    """ADR-0059 dispatch_outbox transition outcomes (entity_type='dispatch')."""

    PENDING_ENQUEUED = "dispatch.pending.enqueued"
    DELIVERING_ATTEMPT = "dispatch.delivering.attempt"
    DELIVERED_TRANSPORT_OK = "dispatch.delivered.transport_ok"
    PENDING_RETRY_BACKOFF = "dispatch.pending.retry_backoff"
    DEAD_LETTER_MAX_ATTEMPTS = "dispatch.dead_letter.max_attempts"
    DEAD_LETTER_ACK_TIMEOUT = "dispatch.dead_letter.ack_timeout"
    EXPIRED_DEADLINE = "dispatch.expired.deadline"
    ACKED_CONSUMER = "dispatch.acked.consumer"


# Validator


def _collect(*classes: type) -> frozenset[str]:
    """Collect str-valued public attributes from reason classes into the controlled vocabulary."""
    out: set[str] = set()
    for cls in classes:
        for name, value in vars(cls).items():
            if name.startswith("_"):
                continue
            if isinstance(value, str):
                out.add(value)
    return frozenset(out)


VALID_REASON_CODES: Final[frozenset[str]] = _collect(
    RunReasons,
    SessionReasons,
    PlayReasons,
    ShowReasons,
    ScheduleReasons,
    ScheduleDefinitionReasons,
    TeamReasons,
    DispatchReasons,
) | {LEGACY_IMPORTED}


# Validation helpers


def validate_reason_code(code: str) -> str:
    """Return code if registered in VALID_REASON_CODES; raises ValueError otherwise."""
    if code not in VALID_REASON_CODES:
        raise ValueError(
            f"invalid reason_code: {code!r}. Must be one of "
            f"{sorted(VALID_REASON_CODES)} (defined in "
            "lionagi/state/reasons.py)"
        )
    return code


def validate_entity_type(entity_type: str) -> str:
    """Return the canonical entity_type (resolving route and table aliases); raises ValueError if unknown."""
    if entity_type in VALID_ENTITY_TYPES:
        return entity_type
    if entity_type in ENTITY_ROUTE_ALIASES:
        return ENTITY_ROUTE_ALIASES[entity_type]
    if entity_type in ENTITY_TABLE_ALIASES:
        return ENTITY_TABLE_ALIASES[entity_type]
    raise ValueError(
        f"invalid entity_type: {entity_type!r}. Must be one of "
        f"{sorted(VALID_ENTITY_TYPES)} (or a registered alias)"
    )


# Table mapping
# StateDB.update_status() uses this to resolve canonical entity_type
# → physical table name for the UPDATE statement.

ENTITY_TYPE_TO_TABLE: Final[dict[str, str]] = {
    "session": "sessions",
    "show": "shows",
    "play": "plays",
    "invocation": "invocations",
    "team": "teams",
    "schedule_run": "schedule_runs",
}


def entity_table(entity_type: str) -> str:
    """Resolve entity_type (including aliases) to its SQLite table name."""
    canonical = validate_entity_type(entity_type)
    return ENTITY_TYPE_TO_TABLE[canonical]
