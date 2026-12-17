# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The one writer of Run status for Runs held in memory (ADR-0123 D2)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from lionagi._errors import ExistsError, NotFoundError

from .records import (
    INITIAL_RUN_STATUS,
    RUN_EDGES,
    TERMINAL_RUN_STATUSES,
    RunRecord,
    RunStatus,
    RunTerminalOutcome,
    RunTransition,
)

__all__ = ("RunLifecycle", "RunLifecycleOutcome")

LifecycleResult = Literal["applied", "conflict", "rejected"]


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class RunLifecycleOutcome:
    """What one lifecycle command did.

    ``applied``: the record moved. ``conflict``: the Run was not in the expected status, or
    had already ended, so another writer got there first. ``rejected``: the lifecycle table
    has no edge from the Run's status to the requested one. ``record`` is the Run as it
    stands after the command; on ``conflict`` or ``rejected`` it is unchanged.
    """

    result: LifecycleResult
    previous_status: RunStatus
    current_status: RunStatus
    record: RunRecord


class RunLifecycle:
    """Holds Run records in memory and is the only code that writes their status.

    Each command checks and writes under one lock, so concurrent commands against a Run
    (from tasks or threads) are applied one at a time and exactly one terminal outcome
    wins. Timestamps come from ``clock``, are stored in UTC, and are never earlier than the
    Run's previous timestamp, so a clock that steps back, or a zone that repeats an hour,
    cannot break the D2 time order.
    """

    def __init__(self, *, clock: Callable[[], datetime] = _utc_now) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._records: dict[str, RunRecord] = {}

    def initialize(self, *, run_id: str, invocation_id: str) -> RunRecord:
        """Record a new Run in the initial status; an ID already held is refused."""
        with self._lock:
            if run_id in self._records:
                raise ExistsError(f"a Run with id {run_id!r} already exists")
            record = RunRecord(
                run_id=run_id,
                invocation_id=invocation_id,
                status=INITIAL_RUN_STATUS,
                created_at=self._now(None),
                version=1,
            )
            self._records[run_id] = record
            return record

    def get(self, run_id: str) -> RunRecord | None:
        return self._records.get(run_id)

    def transition(self, command: RunTransition) -> RunLifecycleOutcome:
        """Move a Run between nonterminal statuses along an edge of the lifecycle table."""
        if type(command) is not RunTransition:
            raise TypeError(f"expected a RunTransition, got {type(command).__name__}")
        with self._lock:
            current = self._current(command.run_id)
            refusal = self._refusal(current, command.to_status, command.expected_status)
            if refusal is not None:
                return refusal
            now = self._now(current)
            started_at = current.started_at
            if started_at is None and command.to_status == "running":
                started_at = now
            return self._apply(
                current,
                current.with_updates(
                    status=command.to_status, started_at=started_at, version=current.version + 1
                ),
            )

    def terminalize(self, outcome: RunTerminalOutcome) -> RunLifecycleOutcome:
        """End a Run; status, end time and outcome are written together, once."""
        if type(outcome) is not RunTerminalOutcome:
            raise TypeError(f"expected a RunTerminalOutcome, got {type(outcome).__name__}")
        with self._lock:
            current = self._current(outcome.run_id)
            refusal = self._refusal(current, outcome.status, None)
            if refusal is not None:
                return refusal
            now = self._now(current)
            return self._apply(
                current,
                current.with_updates(
                    status=outcome.status,
                    ended_at=now,
                    terminalized_at=now,
                    outcome=outcome,
                    version=current.version + 1,
                ),
            )

    def _current(self, run_id: str) -> RunRecord:
        record = self._records.get(run_id)
        if record is None:
            raise NotFoundError(f"no Run with id {run_id!r}")
        return record

    @staticmethod
    def _refusal(
        current: RunRecord, to_status: str, expected_status: str | None
    ) -> RunLifecycleOutcome | None:
        if current.status in TERMINAL_RUN_STATUSES or (
            expected_status is not None and current.status != expected_status
        ):
            result: LifecycleResult = "conflict"
        elif to_status not in RUN_EDGES[current.status]:
            result = "rejected"
        else:
            return None
        return RunLifecycleOutcome(
            result=result,
            previous_status=current.status,
            current_status=current.status,
            record=current,
        )

    def _apply(self, current: RunRecord, updated: RunRecord) -> RunLifecycleOutcome:
        self._records[updated.run_id] = updated
        return RunLifecycleOutcome(
            result="applied",
            previous_status=current.status,
            current_status=updated.status,
            record=updated,
        )

    def _now(self, current: RunRecord | None) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise TypeError(f"the clock must return a timezone-aware datetime, got {now!r}")
        # Compare instants, not wall clocks: times sharing one zone compare by wall clock and
        # ignore fold, so a clock in a zone that repeats an hour could otherwise step back.
        now = now.astimezone(UTC)
        if current is None:
            return now
        latest = max(m for m in (current.created_at, current.started_at) if m is not None)
        return max(now, latest)
