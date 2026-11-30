# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Child-session terminal status and evidence shared by invocation finalizers."""

from __future__ import annotations

from typing import Any

from lionhub.state.reasons import RunReasons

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
