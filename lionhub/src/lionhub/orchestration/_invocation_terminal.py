# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Child-session terminal status and evidence shared by invocation finalizers."""

from __future__ import annotations

import json
from typing import Any

from lionhub.state.reasons import RunReasons

#: Reasons an operator's own action records: ``li kill`` (manual or forced) and Ctrl-C. A run
#: stopped for one of them was cancelled by an operator; every other cancelled or aborted reason
#: is a stop the run's operator did not ask for. Listed in the order a mixed set reports.
OPERATOR_CANCEL_REASONS = (
    RunReasons.CANCELLED_MANUAL_KILL,
    RunReasons.CANCELLED_FORCE_KILL,
    RunReasons.CANCELLED_SIGINT,
)

#: The ``node_metadata`` key ``li kill`` sets on a session or invocation before it signals the
#: row's process. The process can record its own end first (``run.cancelled.sigterm``), and that
#: end stands, so the request is kept on the row beside it.
OPERATOR_CANCEL_MARK = "operator_cancel"

#: A mark counts only for a row that ended between the mark's time and that time plus the
#: kill's grace period and this margin. A mark left by a ``li kill`` that died before removing
#: it is older than that when a later stop ends the run, so that stop is judged on its own.
OPERATOR_CANCEL_MARGIN_SECONDS = 30.0

#: The grace period ``li kill`` waits after SIGTERM, assumed for a mark that does not record one.
DEFAULT_KILL_GRACE_SECONDS = 5.0

_CHILD_FAILURE_ORDER = ("timed_out", "failed", "aborted", "cancelled")
_CHILD_COMPLETIONS = frozenset({"completed", "completed_empty"})
_CHILD_OUTCOMES = {
    "timed_out": (
        RunReasons.TIMED_OUT_DEADLINE,
        "{subject} timed out because at least one child session timed out.",
    ),
    "failed": (
        RunReasons.FAILED_EXCEPTION,
        "{subject} failed because at least one child session failed.",
    ),
    "cancelled": (
        RunReasons.CANCELLED_SYSTEM,
        "{subject} was cancelled because at least one child session was cancelled.",
    ),
    "completed_empty": (
        RunReasons.COMPLETED_EMPTY_NO_EVIDENCE,
        "{subject} exited clean but at least one child session produced no "
        "commits ahead of base and no artifacts.",
    ),
    "completed": (RunReasons.COMPLETED_OK, "All child sessions completed successfully."),
}


def _child_evidence_refs(sessions: list[dict[str, Any]]) -> list[dict]:
    return [{"kind": "session", "id": session["id"]} for session in sessions if session.get("id")]


def _inspect_child_sessions(
    sessions: list[dict[str, Any]],
) -> tuple[str | None, list[dict], dict]:
    """Choose a child status and retain the original evidence order."""
    statuses = [str(session.get("status") or "") for session in sessions]
    observed = set(statuses)
    status = next((item for item in _CHILD_FAILURE_ORDER if item in observed), None)
    # A clean child can settle the invocation only once every child is complete.
    # An empty completion then outranks a completion with evidence.
    if status is None and observed and observed <= _CHILD_COMPLETIONS:
        status = "completed_empty" if "completed_empty" in observed else "completed"
    return status, _child_evidence_refs(sessions), {"child_statuses": statuses}


def _child_outcome(status: str, subject: str) -> tuple[str, str, str]:
    """Format a shared outcome. The caller supplies its own aborted reason."""
    reason, summary = _CHILD_OUTCOMES[status]
    return status, reason, summary.format(subject=subject)


def _row_metadata(row: dict[str, Any]) -> dict[str, Any]:
    raw = row.get("node_metadata")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _finite_number(value: object) -> float | None:
    if type(value) not in (int, float) or value != value or value in (float("inf"), float("-inf")):
        return None
    return float(value)


def row_ended_at(row: dict[str, Any]) -> float | None:
    """When a terminal row was written: its ``ended_at``, else its ``updated_at``."""
    for key in ("ended_at", "updated_at"):
        value = _finite_number(row.get(key))
        if value is not None:
            return value
    return None


def operator_cancel_mark_evidence(
    row: dict[str, Any], entity_type: str, *, ended_at: float | None
) -> dict[str, Any] | None:
    """Return the evidence ref for a ``li kill`` mark that counts for a row ending at *ended_at*.

    The mark counts when it names an operator reason and the row ended no earlier than the mark
    and no later than its grace period plus :data:`OPERATOR_CANCEL_MARGIN_SECONDS` after it.
    """
    mark = _row_metadata(row).get(OPERATOR_CANCEL_MARK)
    if not isinstance(mark, dict) or mark.get("reason_code") not in OPERATOR_CANCEL_REASONS:
        return None
    requested_at = _finite_number(mark.get("requested_at"))
    grace = _finite_number(mark.get("grace_seconds", DEFAULT_KILL_GRACE_SECONDS))
    if requested_at is None or grace is None or grace < 0 or ended_at is None:
        return None
    if not requested_at <= ended_at <= requested_at + grace + OPERATOR_CANCEL_MARGIN_SECONDS:
        return None
    return {
        "kind": "operator_cancel",
        "v": 1,
        "evidence": "mark",
        "reason_code": mark["reason_code"],
        "requested_at": requested_at,
        "entity_type": entity_type,
        "id": row.get("id"),
    }


def operator_cancel_evidence(
    row: dict[str, Any], entity_type: str, *, ended_at: float | None
) -> dict[str, Any] | None:
    """Return the evidence ref showing an operator stopped this row, or ``None``.

    The row's own reason counts when it is one of :data:`OPERATOR_CANCEL_REASONS`. Otherwise a
    ``li kill`` mark counts under :func:`operator_cancel_mark_evidence`. The ref records which of
    the two decided. The caller decides which rows are stops; this reads only the row.
    """
    reason = str(row.get("status_reason_code") or "")
    if reason in OPERATOR_CANCEL_REASONS:
        return {
            "kind": "operator_cancel",
            "v": 1,
            "evidence": "reason_code",
            "reason_code": reason,
            "entity_type": entity_type,
            "id": row.get("id"),
        }
    return operator_cancel_mark_evidence(row, entity_type, ended_at=ended_at)
