# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""ADR-0071 Amendment 1, A3 and A4: the runs a task request records.

A request row's ``trigger_context.runs`` lists every run started for it, in order. The worker
appends an entry (run id and start time) before it launches the handler and writes the
child's process identity into that entry once the child exists. When the row's lease lapses,
the reaper reads the last entry to tell a run that is still going from one that ended or
never began.

Each write here is one UPDATE that sets its own key inside ``trigger_context`` and names the
row's id, its ``running`` status and the lease it holds. It changes no status and appends no
history row.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import text

from lionagi.ln._proc import _RecordedWorkerIdentity
from lionhub.orchestration import runs as _runs
from lionhub.orchestration.kill import inspect_recorded_group
from lionhub.state.db import StateDB
from lionhub.state.json_keys import append_sql, set_paths_sql
from lionhub.state.reasons import RunReasons

__all__ = (
    "RUN_RECORD_GRACE_SECONDS",
    "RecordedEnd",
    "RunObservation",
    "append_run_entry",
    "extend_lease",
    "last_run",
    "observe_run",
    "outcome_for_end",
    "read_run_manifest",
    "record_run_process",
    "recorded_end",
    "trigger_context",
)

# A4(b): a run whose entry has no process and whose run.json names none is treated as gone
# this long after the entry's start time. Before then it may still be starting.
RUN_RECORD_GRACE_SECONDS = 60.0

_IDENTITY_KEYS = (
    "pid",
    "pgid",
    "pid_create_time",
    "pid_host",
    "pid_boot_time",
    "process_identity_mode",
)

# The bound the MCP job reader applies to the same file.
_MAX_RUN_MANIFEST_BYTES = 1_048_576

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")

_LEASED_WRITE_SQL = (
    "UPDATE schedule_runs SET trigger_context = {expr}, updated_at = :lw_now "
    "WHERE id = :lw_id AND status = 'running' "
    "AND leased_by = :lw_leased_by AND lease_expires_at = :lw_held_expiry"
)

_EXTEND_LEASE_SQL = """
    UPDATE schedule_runs SET lease_expires_at = :new_expiry, updated_at = :now
    WHERE id = :id AND status = 'running' AND lease_expires_at = :observed_expiry
"""


def trigger_context(value: Any) -> dict[str, Any]:
    """A row's ``trigger_context`` as a dict, whichever form the driver returned it in."""
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value) if value else {}
        except ValueError:
            return {}
    return dict(value) if isinstance(value, Mapping) else {}


def last_run(context: Mapping[str, Any]) -> tuple[int, dict[str, Any]] | None:
    """The index and entry of the request's newest run, or None before its first."""
    runs = context.get("runs")
    if not isinstance(runs, list) or not runs:
        return None
    entry = runs[-1]
    return len(runs) - 1, dict(entry) if isinstance(entry, Mapping) else {}


async def _leased_write(
    db: StateDB,
    request_id: str,
    *,
    leased_by: str,
    held_expiry: float,
    expr: str,
    params: dict[str, Any],
) -> bool:
    bound = {
        **params,
        "lw_now": time.time(),
        "lw_id": request_id,
        "lw_leased_by": leased_by,
        "lw_held_expiry": held_expiry,
    }
    async with db._tx() as conn:
        result = await conn.execute(text(_LEASED_WRITE_SQL.format(expr=expr)), bound)
    return result.rowcount == 1


async def append_run_entry(
    db: StateDB,
    request_id: str,
    *,
    leased_by: str,
    held_expiry: float,
    run_id: str,
    started_at: float,
) -> bool:
    """Append a run to the request while *leased_by* holds it; False when it does not."""
    expr, params = append_sql(
        db.dialect,
        "trigger_context",
        ("runs",),
        {"run_id": run_id, "started_at": started_at},
        prefix="run",
    )
    return await _leased_write(
        db,
        request_id,
        leased_by=leased_by,
        held_expiry=held_expiry,
        expr=expr,
        params=params,
    )


async def record_run_process(
    db: StateDB,
    request_id: str,
    *,
    leased_by: str,
    held_expiry: float,
    index: int,
    identity: _RecordedWorkerIdentity,
) -> bool:
    """Write the launched child's identity into run *index*; False when the lease is gone."""
    expr, params = set_paths_sql(
        db.dialect,
        "trigger_context",
        {("runs", index, key): getattr(identity, key) for key in _IDENTITY_KEYS},
        prefix="proc",
    )
    return await _leased_write(
        db,
        request_id,
        leased_by=leased_by,
        held_expiry=held_expiry,
        expr=expr,
        params=params,
    )


async def extend_lease(
    db: StateDB, request_id: str, *, observed_expiry: float, new_expiry: float
) -> bool:
    """Move a lapsed lease forward while the row still holds the expiry the reaper read."""
    async with db._tx() as conn:
        result = await conn.execute(
            text(_EXTEND_LEASE_SQL),
            {
                "new_expiry": new_expiry,
                "now": time.time(),
                "id": request_id,
                "observed_expiry": observed_expiry,
            },
        )
    return result.rowcount == 1


def read_run_manifest(run_id: Any) -> dict[str, Any] | None:
    """*run_id*'s run.json, or None when it is absent, unreadable, too large or another run's."""
    if not isinstance(run_id, str) or _RUN_ID.match(run_id) is None:
        return None
    try:
        with (_runs.RUNS_ROOT / run_id / "run.json").open("rb") as handle:
            raw = handle.read(_MAX_RUN_MANIFEST_BYTES + 1)
        if len(raw) > _MAX_RUN_MANIFEST_BYTES:
            return None
        loaded = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict) or loaded.get("run_id", run_id) != run_id:
        return None
    return loaded


@dataclass(frozen=True)
class RecordedEnd:
    """The end a run wrote into its run.json: its status word and, when written, the time."""

    word: str
    ended_at: float | None


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def recorded_end(manifest: Mapping[str, Any] | None) -> RecordedEnd | None:
    """The end *manifest* records, or None while it still reads ``running`` or names none."""
    if not manifest:
        return None
    word = manifest.get("status")
    if not isinstance(word, str) or not word or word == "running":
        return None
    ended_at = manifest.get("ended_at")
    return RecordedEnd(word, float(ended_at) if _finite(ended_at) else None)


_SAME_WORD = {
    "completed": RunReasons.COMPLETED_RECORDED_END,
    "failed": RunReasons.FAILED_RECORDED_END,
    "timed_out": RunReasons.TIMED_OUT_RECORDED_END,
}


def outcome_for_end(
    end: RecordedEnd, *, cancel_requested_at: float | None
) -> tuple[str, str, str | None]:
    """The request's status, reason code and error detail for a run that recorded *end*.

    A run that recorded its end before a cancel landed keeps that end; one that ended at or
    after the cancel, or did not say when, was ended by it. ``completed``, ``failed`` and
    ``timed_out`` carry over as the same word. ``cancelled`` carries over only for a request
    that was cancelled. Any other word is a failure that names the word.
    """
    cancelled = _finite(cancel_requested_at)
    if cancelled and (end.ended_at is None or end.ended_at >= cancel_requested_at):
        return "cancelled", RunReasons.CANCELLED_REQUEST, None
    code = _SAME_WORD.get(end.word)
    if code is not None:
        detail = None if end.word == "completed" else f"the run recorded {end.word}"
        return end.word, code, detail
    if end.word == "cancelled" and cancelled:
        return "cancelled", RunReasons.CANCELLED_RECORDED_END, None
    return "failed", RunReasons.FAILED_RECORDED_END, f"the run recorded {end.word!r}"


@dataclass(frozen=True)
class RunObservation:
    """What the reaper can tell about a request's newest run.

    ``state`` is ``alive`` (its process group is verified live), ``gone`` (its leader has
    exited, or no process was ever recorded and the grace has passed), ``starting`` (no
    process recorded yet, within the grace) or ``unknown`` (a process was recorded and its
    liveness cannot be established either way).
    """

    state: Literal["alive", "gone", "starting", "unknown"]
    inspection: Any = None
    manifest: dict[str, Any] | None = None
    end: RecordedEnd | None = None
    detail: str | None = None


# Refusals that establish the recorded leader no longer exists: the pid now names another
# process, or the machine has restarted since it was recorded.
_GONE_REFUSALS = frozenset({"already_dead", "identity_mismatch", "boot_mismatch"})


def _identity(source: Mapping[str, Any]) -> dict[str, Any] | None:
    if source.get("pid") is None:
        return None
    return {key: source.get(key) for key in _IDENTITY_KEYS}


def observe_run(entry: Mapping[str, Any], *, now: float) -> RunObservation:
    """Read the newest run of a request: its process, else its run.json (A4)."""
    manifest = read_run_manifest(entry.get("run_id"))
    end = recorded_end(manifest)
    identity = _identity(entry)
    if identity is None and manifest is not None:
        block = manifest.get(_runs.REQUEST_FIELD)
        if isinstance(block, Mapping):
            identity = _identity(block)
    if identity is None:
        started_at = entry.get("started_at")
        if _finite(started_at) and now - started_at < RUN_RECORD_GRACE_SECONDS:
            return RunObservation("starting", manifest=manifest, end=end)
        return RunObservation("gone", manifest=manifest, end=end, detail="no process recorded")
    inspection = inspect_recorded_group(identity)
    if inspection.outcome == "verified":
        return RunObservation("alive", inspection=inspection, manifest=manifest, end=end)
    if inspection.outcome in _GONE_REFUSALS:
        return RunObservation("gone", manifest=manifest, end=end, detail=inspection.outcome)
    return RunObservation("unknown", manifest=manifest, end=end, detail=inspection.outcome)
