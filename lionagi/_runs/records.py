# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Immutable Run records and the Run lifecycle table (ADR-0123 D2, D3).

The lifecycle table is kept once, here, as data. Every lifecycle that writes Run status
reads it from this module; a durable store builds its policy from these values rather than
from a second copy.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Literal

from lionagi.ln.types import Params

__all__ = (
    "ACCEPTANCES",
    "INITIAL_RUN_STATUS",
    "QUALITIES",
    "RUN_EDGES",
    "RUN_STATUSES",
    "TERMINAL_RUN_STATUSES",
    "RunCreate",
    "RunRecord",
    "RunTerminalOutcome",
    "RunTransition",
)

RunStatus = Literal[
    "preparing", "queued", "running", "paused", "completed", "failed", "cancelled", "timed_out"
]
Acceptance = Literal["accepted", "rejected", "not_applicable", "unknown"]
Quality = Literal["full", "degraded", "partial", "indeterminate"]

INITIAL_RUN_STATUS = "preparing"
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled", "timed_out"})
# preparing -> queued -> running <-> paused, and every nonterminal status may end in any
# terminal status. A terminal status has no way out.
RUN_EDGES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "preparing": frozenset({"queued"}) | TERMINAL_RUN_STATUSES,
        "queued": frozenset({"running"}) | TERMINAL_RUN_STATUSES,
        "running": frozenset({"paused"}) | TERMINAL_RUN_STATUSES,
        "paused": frozenset({"running"}) | TERMINAL_RUN_STATUSES,
        **{status: frozenset() for status in TERMINAL_RUN_STATUSES},
    }
)
RUN_STATUSES = frozenset(RUN_EDGES)
ACCEPTANCES = frozenset({"accepted", "rejected", "not_applicable", "unknown"})
QUALITIES = frozenset({"full", "degraded", "partial", "indeterminate"})


def _text(value: Any, name: str) -> None:
    if type(value) is not str or not value:
        raise TypeError(f"{name} must be a non-empty str, got {value!r}")


def _member(value: Any, allowed: frozenset[str], name: str) -> None:
    if type(value) is not str or value not in allowed:
        raise ValueError(f"{name} must be one of {sorted(allowed)}, got {value!r}")


def _moment(value: Any, name: str, *, optional: bool = False) -> None:
    if value is None and optional:
        return
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise TypeError(f"{name} must be a timezone-aware datetime, got {value!r}")


@dataclass(frozen=True, slots=True, init=False, eq=False)
class RunCreate(Params):
    """What a caller supplies to create a Run; the repository mints the Run ID."""

    invocation_id: str

    def _validate(self) -> None:
        _text(self.invocation_id, "invocation_id")


@dataclass(frozen=True, slots=True, init=False, eq=False)
class RunTransition(Params):
    """A move between nonterminal statuses; ending a Run takes a RunTerminalOutcome.

    ``expected_status`` makes the move conditional: when the Run is no longer in that
    status, nothing changes and the caller learns the status it is in.
    """

    run_id: str
    to_status: RunStatus
    expected_status: RunStatus | None = None

    def _validate(self) -> None:
        _text(self.run_id, "run_id")
        _member(self.to_status, RUN_STATUSES - TERMINAL_RUN_STATUSES, "to_status")
        if self.expected_status is not None:
            _member(self.expected_status, RUN_STATUSES, "expected_status")


@dataclass(frozen=True, slots=True, init=False, eq=False)
class RunTerminalOutcome(Params):
    """How a Run ended: its terminal status, kept apart from acceptance and quality."""

    run_id: str
    status: RunStatus
    acceptance: Acceptance
    quality: Quality
    reason_code: str
    evidence_refs: tuple[str, ...] = ()

    def _validate(self) -> None:
        _text(self.run_id, "run_id")
        _member(self.status, TERMINAL_RUN_STATUSES, "status")
        _member(self.acceptance, ACCEPTANCES, "acceptance")
        _member(self.quality, QUALITIES, "quality")
        _text(self.reason_code, "reason_code")
        if type(self.evidence_refs) is not tuple:
            raise TypeError(f"evidence_refs must be a tuple, got {self.evidence_refs!r}")
        for index, ref in enumerate(self.evidence_refs):
            _text(ref, f"evidence_refs[{index}]")


@dataclass(frozen=True, slots=True, init=False, eq=False)
class RunRecord(Params):
    """One Run as a repository holds it.

    A record that breaks a D2 invariant cannot be built: ``created_at <= started_at <=
    ended_at``; ``ended_at``, ``terminalized_at`` and ``outcome`` are present exactly when
    the status is terminal; the outcome names this Run and its status. ``version`` counts
    the lifecycle writes the record has had, starting at 1.
    """

    run_id: str
    invocation_id: str
    status: RunStatus
    created_at: datetime
    version: int
    started_at: datetime | None = None
    ended_at: datetime | None = None
    terminalized_at: datetime | None = None
    outcome: RunTerminalOutcome | None = None

    def _validate(self) -> None:
        _text(self.run_id, "run_id")
        _text(self.invocation_id, "invocation_id")
        _member(self.status, RUN_STATUSES, "status")
        if type(self.version) is not int or self.version < 1:
            raise TypeError(f"version must be an int of at least 1, got {self.version!r}")
        _moment(self.created_at, "created_at")
        _moment(self.started_at, "started_at", optional=True)
        _moment(self.ended_at, "ended_at", optional=True)
        _moment(self.terminalized_at, "terminalized_at", optional=True)
        # Ordered as UTC instants: two times that share one zone compare by wall clock and
        # ignore fold, so the repeated hour after a DST rollback would sort the wrong way.
        moments = [
            m.astimezone(UTC)
            for m in (self.created_at, self.started_at, self.ended_at)
            if m is not None
        ]
        if moments != sorted(moments):
            raise ValueError("a Run's created_at, started_at and ended_at must not go backwards")
        terminal = self.status in TERMINAL_RUN_STATUSES
        for name in ("ended_at", "terminalized_at", "outcome"):
            if (getattr(self, name) is not None) is not terminal:
                state = "terminal" if terminal else "nonterminal"
                raise ValueError(f"{name} must be {'set' if terminal else 'None'} on a {state} Run")
        if self.outcome is not None:
            if type(self.outcome) is not RunTerminalOutcome:
                raise TypeError("outcome must be a RunTerminalOutcome")
            if self.outcome.run_id != self.run_id or self.outcome.status != self.status:
                raise ValueError("the outcome must name this Run and its status")
