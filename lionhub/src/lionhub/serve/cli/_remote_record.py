# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The caller's record of a remote run (ADR-0041 Amendment 12 D5).

`li remote run` records a run it starts on a remote host twice on this machine: a run
directory, whose ``run.json`` names the remote run and whose artifacts directory receives the
fetched outputs, and a row in the state database's invocations table with skill ``remote``.
Both stay ``running`` until the remote run's own terminal status has been read from the
remote, so neither reads as ended while the run goes on there. The row names the calling
process under ``caller``, never under the keys the local kill and sweep paths signal, and no
credential is written to either record.
"""

from __future__ import annotations

import socket
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lionagi.ln._proc import (
    _finite_process_time,
    current_pid_markers,
    process_create_time,
    start_time_matches,
)
from lionhub.orchestration._remote_names import REMOTE_SKILL
from lionhub.state.log_channels import warn
from lionhub.state.reasons import RunReasons

__all__ = (
    "RemoteRecord",
    "caller_gone",
    "close_manifest",
    "close_row",
    "create_row",
    "note_manifest",
    "reason_for",
    "running_rows",
    "start_run",
)

_REASONS = {
    "completed": RunReasons.COMPLETED_OK,
    "failed": RunReasons.FAILED_EXIT_NONZERO,
    "timed_out": RunReasons.TIMED_OUT_DEADLINE,
    "cancelled": RunReasons.CANCELLED_SYSTEM,
}


@dataclass(frozen=True)
class RemoteRecord:
    """The local run a remote run is recorded under, and its invocations row once opened."""

    run_id: str
    artifact_root: Path
    fields: dict[str, Any]
    invocation_id: str | None = None


def reason_for(status: str) -> str:
    """The reason code recorded for a remote run that ended *status*."""
    return _REASONS.get(status, RunReasons.FAILED_EXCEPTION)


def start_run(fields: dict[str, Any]) -> RemoteRecord:
    """Allocate the local run for a remote run about to start; its run.json names *fields*."""
    from lionhub.orchestration.runs import allocate_run

    run = allocate_run()
    run.write_manifest(
        {
            "kind": REMOTE_SKILL,
            "status": "running",
            "started_at": time.time(),
            "ended_at": None,
            **fields,
        }
    )
    return RemoteRecord(run_id=run.run_id, artifact_root=run.artifact_root, fields=dict(fields))


async def create_row(record: RemoteRecord, *, prompt: str) -> RemoteRecord:
    """Open the invocations row for *record*, whose ``fields`` now name the remote run."""
    from lionhub.state.db import StateDB

    invocation_id = uuid.uuid4().hex
    async with StateDB() as db:
        await db.create_invocation(
            {
                "id": invocation_id,
                "skill": REMOTE_SKILL,
                "prompt": prompt,
                "started_at": time.time(),
                "status": "running",
                "node_metadata": {
                    "action_kind": "agent",
                    "run_id": record.run_id,
                    **record.fields,
                    "caller": current_pid_markers(),
                },
            }
        )
    return RemoteRecord(
        run_id=record.run_id,
        artifact_root=record.artifact_root,
        fields=record.fields,
        invocation_id=invocation_id,
    )


def _run_dir(run_id: str) -> Any:
    from lionhub.orchestration.runs import RunDir, _resolved_run_state_dir

    state_root = _resolved_run_state_dir(run_id)
    if state_root is None:
        raise ValueError(f"run id {run_id!r} does not name a run directory")
    return RunDir(run_id=run_id, state_root=state_root, artifact_root=state_root / "artifacts")


def note_manifest(run_id: str, **fields: Any) -> bool:
    """Add *fields* to the run.json of *run_id* while it still reads running."""
    from lionhub.orchestration.runs import _run_manifest_lock

    run = _run_dir(run_id)
    with _run_manifest_lock(run.state_root, required=False):
        manifest = run.read_manifest()
        if manifest.get("status") != "running":
            return False
        manifest.update(fields)
        run._write_manifest_holding_lock(manifest)
    return True


def close_manifest(
    run_id: str, status: str, *, outputs: Any = None, error: str | None = None, **fields: Any
) -> bool:
    """Record *status* on the run.json of *run_id* while it still reads running.

    Returns whether it was written. *fields* are added first, so a caller can name the
    remote run on a record that did not yet carry it.
    """
    from lionhub.orchestration.runs import _run_manifest_lock

    run = _run_dir(run_id)
    with _run_manifest_lock(run.state_root, required=False):
        manifest = run.read_manifest()
        if manifest.get("status") != "running":
            return False
        manifest.update(fields)
        manifest["status"] = status
        manifest["ended_at"] = time.time()
        if outputs is not None:
            manifest["outputs"] = outputs
        if error is not None:
            manifest["error"] = error
        run._write_manifest_holding_lock(manifest)
    return True


async def close_row(
    db: Any,
    row: dict[str, Any],
    status: str,
    *,
    actor: str,
    reason_code: str | None = None,
    summary: str = "",
    outputs: Any = None,
    error: str | None = None,
) -> bool:
    """Move remote *row* to *status*, read from the remote, unless it has already left running.

    The row's run.json is closed with the status the row ends up holding, and with *outputs*
    and *error* when they are given: *status* when the row moved, and the row's own status,
    read back, when another path had already closed it. A row that did not move and holds no
    terminal status leaves its run.json open. A run.json left open or not written is
    named in a warning when it was to carry *outputs* or *error*, which the row does not hold.
    Returns whether the row moved.
    """
    metadata = row.get("node_metadata") if isinstance(row.get("node_metadata"), dict) else {}
    remote_id = metadata.get("remote_invocation_id")
    moved = await db.update_status(
        "invocation",
        row["id"],
        new_status=status,
        reason_code=reason_code or reason_for(status),
        reason_summary=summary or f"remote run ended {status}",
        evidence_refs=[{"kind": "remote_invocation", "id": str(remote_id)}],
        source="system",
        actor=actor,
        metadata={"remote": metadata.get("remote"), "remote_invocation_id": remote_id},
        expected_statuses={"running"},
        extra_fields={"ended_at": time.time()},
    )
    run_id = metadata.get("run_id")
    if not isinstance(run_id, str):
        return bool(moved)
    held = status
    if not moved:
        from lionhub.state.db import INVOCATION_TERMINAL_STATUSES

        current = await db.get_invocation(row["id"])
        held = current.get("status") if current else None
        if held not in INVOCATION_TERMINAL_STATUSES:
            if outputs is not None or error is not None:
                warn(f"run {run_id}: run.json was not closed (the row reads {held!r})")
            return False
    try:
        close_manifest(run_id, held, outputs=outputs, error=error)
    except (OSError, ValueError) as exc:
        # The row holds the outcome; a run directory that is gone or unreadable
        # costs the listing only, unless the run.json was to carry what the row does not.
        if outputs is not None or error is not None:
            warn(f"run {run_id}: run.json was not closed ({exc})")
    return bool(moved)


async def running_rows(db: Any, remote: str | None = None) -> list[dict[str, Any]]:
    """The running remote rows in *db*, only those for *remote* when it is named."""
    rows = await db.fetch_all(
        "SELECT * FROM invocations WHERE status = ? AND skill = ?", ("running", REMOTE_SKILL)
    )
    found = []
    for row in (db._row_to_dict(r) for r in rows):
        metadata = row.get("node_metadata")
        if isinstance(metadata, dict) and (remote is None or metadata.get("remote") == remote):
            found.append(row)
    return found


def caller_gone(metadata: Any) -> bool | None:
    """Whether the process that recorded a remote row has ended.

    True when its pid is gone or now names a process started at another time; False when the
    process that recorded the row is still alive; None when this machine cannot tell (the row
    names no complete identity, another host, or the probe failed). Only True lets a sweep act.
    """
    caller = metadata.get("caller") if isinstance(metadata, dict) else None
    if not isinstance(caller, dict):
        return None
    pid = caller.get("pid")
    created = caller.get("pid_create_time")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if not _finite_process_time(created):
        return None
    try:
        if caller.get("pid_host") != socket.gethostname():
            return None
    except OSError:
        return None
    state, observed = process_create_time(pid)
    if state == "gone":
        return True
    if state != "found" or observed is None:
        return None
    return not start_time_matches(observed, created)
