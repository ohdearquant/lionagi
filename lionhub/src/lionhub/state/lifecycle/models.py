# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Immutable command/result/policy dataclasses for the unified lifecycle service."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

JsonValue = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]

ActorType = Literal["executor", "agent", "admin", "system", "scheduler", "operator", "webhook"]
TransitionResultKind = Literal["applied", "conflict", "rejected"]
TransitionRejectionReason = Literal["no_override", "terminal_floor", "decision_conflict"]
SameStatusRule = Literal["append", "noop", "reject"]

ScheduleOrigin = Literal[
    "programmatic", "cli", "mcp", "http", "browser", "declaration", "scheduler", "unavailable"
]
ProvenanceStatus = Literal["available", "unavailable"]
ScheduleAssurance = Literal["client_resolved", "client_reported", "system", "unavailable"]
ScheduleFailureCategory = Literal[
    "not_provided",
    "resolver_unavailable",
    "resolver_failed",
    "cwd_unavailable",
    "browser_unavailable",
]


def _is_chain_decision_ref(value: object) -> bool:
    return isinstance(value, Mapping) and value.get("kind") == "chain_decision"


def _is_credential_entry(value: object) -> bool:
    """Whether an evidence entry says what credentials a command received unlisted."""
    return isinstance(value, Mapping) and value.get("kind") in (
        "unlisted_credentials",
        "credentials_unchecked",
    )


def _chain_decision_selection(value: object) -> str | None:
    """Return the selected branch of a usable v1 schedule-run decision."""
    if not isinstance(value, dict) or not _is_chain_decision_ref(value):
        return None
    version = value.get("v")
    selection = value.get("ref")
    if (
        type(version) is int
        and version == 1
        and isinstance(selection, str)
        and selection in ("on_success", "on_fail", "none")
    ):
        return selection
    return None


@dataclass(frozen=True)
class ScheduleAuditContext:
    """Observed submitter provenance, independent of execution identity and cwd.

    The defaults describe a write that carried no context: nothing about its entry
    point was observed, so origin and source are unavailable rather than a guess.
    """

    actor: str | None = None
    submitting_cwd: str | None = None
    origin: ScheduleOrigin = "unavailable"
    source: str = "unavailable"
    assurance: ScheduleAssurance = "unavailable"
    actor_status: ProvenanceStatus = "unavailable"
    cwd_status: ProvenanceStatus = "unavailable"
    failure_category: ScheduleFailureCategory | None = "not_provided"


@dataclass(frozen=True)
class ActorRecord:
    type: ActorType
    id: str


@dataclass(frozen=True)
class ReasonRecord:
    code: str
    summary: str = ""
    evidence_refs: tuple[Mapping[str, JsonValue], ...] = ()
    metadata: Mapping[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True)
class OverrideRecord:
    actor: str
    justification: str


@dataclass(frozen=True)
class InitialStateCommand:
    entity_type: str
    entity_id: str
    status: str
    reason: ReasonRecord
    actor: ActorRecord


@dataclass(frozen=True)
class TransitionCommand:
    entity_type: str
    entity_id: str
    to_status: str
    reason: ReasonRecord
    actor: ActorRecord
    expected_statuses: frozenset[str | None] | None = None
    expected_version: float | None = None
    patch: Mapping[str, JsonValue] = field(default_factory=dict)
    override: OverrideRecord | None = None
    record_chain_decision: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class TransitionOutcome:
    result: TransitionResultKind
    previous_status: str | None
    current_status: str
    transition_id: str | None
    rejection_reason: TransitionRejectionReason | None = None


@dataclass(frozen=True)
class EdgePolicy:
    to_status: str
    actor_types: frozenset[ActorType] | None = None
    required_patch_fields: frozenset[str] = frozenset()
    # columns a race guard must cover for this edge; see docs/internals/runtime.md
    required_guard_fields: frozenset[str] = frozenset()


@dataclass(frozen=True)
class LifecyclePolicy:
    entity_type: str
    table: str
    statuses: frozenset[str]
    initial_statuses: frozenset[str]
    terminal_statuses: frozenset[str]
    edges: Mapping[str, tuple[EdgePolicy, ...]]
    same_status: SameStatusRule
    patch_fields: frozenset[str]
    reason_prefixes: frozenset[str]
    # False for tables without status_reason_* columns (e.g. dispatch_outbox)
    reason_columns: bool = True
