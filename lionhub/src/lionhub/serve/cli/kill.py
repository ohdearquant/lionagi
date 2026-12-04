# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li kill` — terminate in-progress lionagi runs/sessions/plays/shows."""

from __future__ import annotations

import argparse
import socket
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import psutil

from lionagi.ln._proc import (
    _admit_recorded_worker_group,
    _finite_process_time,
    _RecordedGroupWitness,
    _RecordedWorkerIdentity,
    current_pid_markers,  # noqa: F401  (re-exported: the kill command's historical import path)
    group_member_pids,
    process_create_time,
)
from lionhub.orchestration._remote_names import REMOTE_SKILL
from lionhub.orchestration.console import log_error, warn
from lionhub.orchestration.job import _TABLE_TO_ENTITY_TYPE, BOOT_TIME_TOLERANCE, AmbiguousIdError
from lionhub.orchestration.job import pid_alive as _pid_alive
from lionhub.orchestration.job import resolve_entity as _resolve_entity
from lionhub.orchestration.kill import (
    _REFUSED_SIGNAL_REASONS,
    _STALE_SWEEP_ORDER,
    NOT_JUDGEABLE_HERE,
    NOT_STOPPED_SIGNALS,
    _CommandGroupInspection,
    _degraded_run,
    _degraded_termination_target,
    _imported_degraded_process_identity,
    _inspect_cancel_command_group,
    _kill_degraded_run,
    _persist_cancel,
    _pid_addressability,
    _prepare_cancel_attempt,
    _same_cleanup_session,
    _snapshot_cancel_target,
    _termination_identity,
    _TerminationTarget,
    _try_recorded_worker_cleanup,
    check_pid_identity,
    kill_one,
    list_running_children,
    read_pid_from_entity,
    unaddressable_pid_reason,
)
from lionhub.serve.cli.registration import CliDeclaration, auto_register
from lionhub.state._quarantine_identity import (
    QuarantineProbeError,
    _quarantine_status_label,
    is_current_quarantine,
    quarantine_identity,
    run_probe,
)
from lionhub.state.db import PLAY_ACTIVE_STATUSES as _PLAY_ACTIVE_STATUSES
from lionhub.state.db import (
    SESSION_TERMINAL_STATUSES,
    read_only_open_supported,
    state_db_known_absent,
)
from lionhub.state.db import StateDB as _StateDB


def _same_process_scope(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Only share a live observation when its host, mode, and boot evidence agree."""
    first = left.get("node_metadata")
    second = right.get("node_metadata")
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    for key in ("pid_host", "process_identity_mode", "pid_boot_time"):
        if (key in first) != (key in second):
            return False
        if key in first and (
            type(first[key]) is not type(second[key]) or first[key] != second[key]
        ):
            return False
    return True


def _bound_unverifiable_command_group(row: dict[str, Any], group: _CommandGroupInspection) -> bool:
    """Only track ambiguous groups with a complete identity for this host and boot."""
    if group.outcome != "identity_unverifiable" or group.pid is None or group.pgid != group.pid:
        return False

    metadata = row.get("node_metadata")
    identity = quarantine_identity(row)
    if (
        not isinstance(metadata, dict)
        or identity is None
        or identity[1] is None
        or not _finite_process_time(metadata.get("pid_create_time"))
        or not _finite_process_time(metadata.get("pid_boot_time"))
        or metadata.get("process_identity_mode") != "local"
    ):
        return False

    probed, scope = run_probe(lambda: (socket.gethostname(), psutil.boot_time()))
    if not probed or scope is None:
        return False
    host, boot = scope
    return (
        isinstance(host, str)
        and bool(host.strip())
        and metadata.get("pid_host") == host
        and _finite_process_time(boot)
        and abs(metadata["pid_boot_time"] - boot) <= BOOT_TIME_TOLERANCE
    )


def _quarantine_still_unverifiable(row: dict[str, Any], *, kind: str) -> bool:
    """Recheck the bound local process immediately before recording a disposition."""
    if (group := _inspect_cancel_command_group(kind, row)) is not None:
        return _bound_unverifiable_command_group(row, group)

    identity = quarantine_identity(row)
    metadata = row.get("node_metadata")
    if identity is None or not isinstance(metadata, dict):
        return False
    pid, created, _generation = identity
    reason = unaddressable_pid_reason(metadata)
    if reason in NOT_JUDGEABLE_HERE or reason == "boot_mismatch":
        return False
    _reason, alive = _pid_addressability(reason, pid)
    if alive is None:
        alive = _pid_alive(pid)
    if not alive:
        return False
    return (
        check_pid_identity(
            pid,
            "lionagi",
            expected_session_id=row["id"] if kind == "session" else None,
            expected_create_time=created,
        )
        == "unverifiable"
    )


async def _resolve_quarantine(id_or_short: str, *, target: str, reason: str) -> int:
    """Record an operator disposition without attempting to stop a process."""
    from lionhub.state.db import StateDB
    from lionhub.state.lifecycle import LifecycleNotFoundError

    if not reason.strip():
        log_error("a non-blank --reason is required to resolve quarantine")
        return 1
    async with StateDB() as db:
        try:
            resolved = await _resolve_entity(db, id_or_short)
        except AmbiguousIdError as exc:
            log_error(str(exc))
            return 1
        if resolved is None:
            log_error("quarantined entity not found")
            return 1
        _, kind, row = resolved
        if kind not in ("session", "invocation") or row.get("status") != "running":
            log_error("entity is not a running quarantined session or invocation")
            return 1
        try:
            current_quarantine = is_current_quarantine(row, raise_on_probe_error=True)
        except QuarantineProbeError:
            log_error("quarantine identity probe failed; no update made")
            return 1
        if not current_quarantine:
            log_error("entity is not quarantined for its current local process identity")
            return 1
        try:
            outcome = await db._lifecycle_service().guarded_quarantine_disposition(
                entity_type=kind,
                entity_id=row["id"],
                snapshot=row,
                target_status=target,
                operator_reason=reason.strip(),
                identity_unverifiable=lambda current: _quarantine_still_unverifiable(
                    current, kind=kind
                ),
            )
        except QuarantineProbeError:
            log_error("quarantine identity probe failed; no update made")
            return 1
        except LifecycleNotFoundError:
            log_error(
                "quarantine changed or identity can now be verified; no update made; use normal li kill"
            )
            return 1
        if outcome.result != "applied":
            log_error(
                "quarantine changed or identity can now be verified; no update made; use normal li kill"
            )
            return 1
        print(f"recorded {target} operator disposition for {kind} {row['id']}")
        return 0


async def _kill_children(
    db: Any, entity_type: str, entity_id: str, *, recursive: bool
) -> list[tuple[str, str, dict[str, Any]]]:
    if entity_type == "show":
        if recursive:
            warn(
                f"show {entity_id[:12]}: --recursive does not reap a show's "
                "plays or their workers (deferred per ADR-0104) — kill the "
                "play or session ids directly to stop a show's workers"
            )
        return []
    if entity_type == "play" or recursive:
        return await list_running_children(db, entity_type, entity_id)
    return []


def _killable_status(entity_type: str) -> str:
    return "active" if entity_type == "show" else "running"


async def _do_kill(
    id_or_short: str,
    *,
    user_reason: str = "",
    recursive: bool = False,
    grace_seconds: float = 5.0,
    verbose: bool = False,
) -> int:
    """Resolve entity, kill process, persist cancellation."""
    from lionhub.state.db import StateDB

    async with StateDB() as db:
        try:
            resolved = await _resolve_entity(db, id_or_short)
        except AmbiguousIdError as exc:
            # Killing "whichever row matched first" would signal a process the
            # caller never named — refuse and show the candidates instead.
            log_error(str(exc))
            return 1
        if resolved is None:
            degraded = _degraded_run(id_or_short)
            if degraded is not None:
                return _kill_degraded_run(*degraded, grace_seconds=grace_seconds)
            log_error(f"entity not found for id: {id_or_short!r}")
            return 1

        table, entity_type, row = resolved
        current_status = row.get("status")
        if entity_type == "session" and current_status in SESSION_TERMINAL_STATUSES:
            recorded_result = await _try_recorded_worker_cleanup(
                db, row, user_reason=user_reason, grace_seconds=grace_seconds
            )
            if recorded_result is not None:
                return recorded_result
        frozen_snapshot = None
        worker_records_unread = False
        if (
            entity_type == "session"
            and current_status == "running"
            and callable(getattr(db, "snapshot_cli_worker_spawns", None))
        ):
            from lionhub.state.compat import StateCompatibilityRefused

            try:
                frozen_snapshot = await db.snapshot_cli_worker_spawns(row["id"])
            except StateCompatibilityRefused:
                pass
            except Exception as exc:
                warn(f"  session {row['id'][:12]}: worker records could not be read ({exc})")
                worker_records_unread = True
            else:
                if frozen_snapshot is None or not _same_cleanup_session(
                    row, frozen_snapshot["session"]
                ):
                    log_error(f"session {row['id'][:12]} changed during cleanup")
                    return 1
        if current_status != _killable_status(entity_type):
            log_error(
                f"{entity_type} {row['id'][:12]} is already in terminal state: "
                f"{current_status!r} — nothing to kill"
            )
            return 1

        if entity_type == "invocation" and row.get("skill") == REMOTE_SKILL:
            # The run is on another machine: no process of it here to signal.
            from lionhub.serve.cli.remote import kill_remote_row

            return await kill_remote_row(db, row, user_reason=user_reason)

        results = []
        blocked = []

        children = await _kill_children(db, entity_type, row["id"], recursive=recursive)
        play_workers_unreachable = entity_type == "play" and not children

        if children:
            for _child_table, child_type, child_row in children:
                r = await kill_one(
                    db,
                    child_type,
                    child_row["id"],
                    child_row,
                    user_reason=user_reason,
                    grace_seconds=grace_seconds,
                    verbose=verbose,
                )
                results.append(r)
                if r.get("cancel_error"):
                    blocked.append(r)
                    log_error(
                        f"  child {child_type} {child_row['id'][:12]}: "
                        f"signal={r['signal']}, but cancellation was not recorded: "
                        f"{r['cancel_error']}"
                    )
                elif r["signal"] in NOT_STOPPED_SIGNALS:
                    blocked.append(r)
                else:
                    print(
                        f"  killed child {child_type} {child_row['id'][:12]} (signal={r['signal']})"
                    )

        if entity_type == "session" and not worker_records_unread:
            recorded_result = await _try_recorded_worker_cleanup(
                db,
                row,
                user_reason=user_reason,
                grace_seconds=grace_seconds,
                snapshot=frozen_snapshot,
            )
            if recorded_result is not None:
                return 1 if blocked else recorded_result

        r = await kill_one(
            db,
            entity_type,
            row["id"],
            row,
            user_reason=user_reason,
            grace_seconds=grace_seconds,
            verbose=verbose,
        )
        results.append(r)
        if r.get("cancel_error"):
            blocked.append(r)
            log_error(
                f"{entity_type} {row['id'][:12]}: signal={r['signal']}, "
                f"but cancellation was not recorded: {r['cancel_error']}"
            )
        elif r["signal"] in NOT_STOPPED_SIGNALS:
            blocked.append(r)
        else:
            group = f", pgid={r['pgid']}" if r.get("pgid") is not None else ""
            print(
                f"killed {entity_type} {row['id'][:12]} (signal={r['signal']}, pid={r['pid']}{group})"
            )

        if play_workers_unreachable:
            log_error(
                f"play {row['id'][:12]} is marked blocked, but no worker "
                "process was stopped: the row records no running session, so "
                "any workers it started cannot be resolved from the play id. "
                "Find the running sessions with `li monitor` and kill those "
                "ids directly."
            )
            return 1

        if worker_records_unread:
            log_error(
                f"session {row['id'][:12]}: its recorded worker groups were not handled, "
                "because the worker records could not be read"
            )
            return 1

    return 1 if blocked else 0


class _PreviewPostgresDB(_StateDB):
    """Reuse StateDB reads in PostgreSQL transactions without writable schema setup."""

    async def _open(self) -> None:
        from lionhub.state.engine import make_engine

        if self._engine is None:
            self._engine = make_engine(self.url)
            self._schema_applied = True

    @asynccontextmanager
    async def _read(self):
        async with self.read_snapshot() as connection:
            yield connection

    def _tx(self):
        raise RuntimeError("the kill preview cannot write to the state store")


@asynccontextmanager
async def _open_kill_preview_store() -> AsyncIterator[_StateDB | None]:
    if state_db_known_absent():
        yield None
        return
    db = _StateDB(readonly=True)
    if db.dialect == "postgresql":
        db = _PreviewPostgresDB(readonly=True)
    elif not read_only_open_supported():
        yield None
        return
    async with db:
        yield db


def _print_kill_preview(
    label: str,
    outcome: str,
    *,
    grace_seconds: float,
    pid: int | None = None,
    pgid: int | None = None,
) -> bool:
    targets = [
        f"{name}={value}" for name, value in (("pid", pid), ("pgid", pgid)) if value is not None
    ]
    target = f" ({', '.join(targets)})" if targets else ""
    if outcome == "verified":
        grace = max(0.0, grace_seconds)
        print(
            f"(dry-run) {label}{target}: would send SIGTERM, then SIGKILL if still live after {grace:g}s"
        )
        return True
    print(f"(dry-run) {label}{target}: no signal (signal={outcome})")
    return outcome in {"already_dead", "no_pid"}


def _preview_pid(process: _TerminationTarget) -> str:
    if process.pid <= 1:
        return "identity_unverifiable"
    state, _ = process_create_time(process.pid)
    if state == "gone":
        return "already_dead"
    if state != "found":
        return "identity_unverifiable"
    return _termination_identity(process, after_term=False) or "verified"


def _preview_degraded_run(path: Path, manifest: dict[str, Any], *, grace_seconds: float) -> int:
    label = f"run {path.parent.name}"
    status = manifest.get("status")
    if status != "running":
        log_error(f"{label} is already in terminal state: {status!r} — nothing to kill")
        return 1
    pid, refusal, process = _degraded_termination_target(manifest, observational=True)
    outcome = _preview_pid(process) if process is not None else refusal or "identity_unverifiable"
    return int(not _print_kill_preview(label, outcome, grace_seconds=grace_seconds, pid=pid))


def _preview_kill_target(kind: str, row: dict[str, Any], *, grace_seconds: float) -> int:
    entity_id = row["id"]
    label = f"{kind} {entity_id}"
    if (group := _inspect_cancel_command_group(kind, row)) is not None:
        return int(
            not _print_kill_preview(
                label, group.outcome, grace_seconds=grace_seconds, pid=group.pid, pgid=group.pgid
            )
        )
    snapshot = _snapshot_cancel_target(kind, entity_id, row)
    try:
        attempt = _prepare_cancel_attempt(snapshot, observational=True)
    except OverflowError:
        return int(
            not _print_kill_preview(label, "identity_unverifiable", grace_seconds=grace_seconds)
        )
    if attempt.degraded is not None:
        return _preview_degraded_run(*attempt.degraded, grace_seconds=grace_seconds)
    outcome = (
        _preview_pid(attempt.process) if attempt.process is not None else attempt.result.signal
    )
    return int(
        not _print_kill_preview(label, outcome, grace_seconds=grace_seconds, pid=attempt.result.pid)
    )


def _preview_worker_group(record: dict[str, Any]) -> str:
    identity = _RecordedWorkerIdentity(
        pid=record["pid"],
        pgid=record["pgid"],
        pid_create_time=record["pid_create_time"],
        pid_host=record["pid_host"],
        pid_boot_time=record["pid_boot_time"],
        process_identity_mode=record["process_identity_mode"],
    )
    admission = _admit_recorded_worker_group(identity, boot_time_tolerance=BOOT_TIME_TOLERANCE)
    if isinstance(admission, _RecordedGroupWitness):
        return "verified"
    if admission.reason == "leader_not_live":
        members, complete = group_member_pids(identity.pgid)
        return "already_dead" if complete and not members else "identity_unverifiable"
    return admission.reason


async def _preview_recorded_workers(
    db: _StateDB, row: dict[str, Any], *, grace_seconds: float
) -> int | None:
    from lionhub.state.compat import StateCompatibilityRefused

    session_id = row["id"]
    label = f"session {session_id}"
    try:
        snapshot = await db.snapshot_cli_worker_spawns(session_id)
    except StateCompatibilityRefused:
        return None
    except Exception as exc:
        log_error(f"{label}: worker records could not be read ({type(exc).__name__})")
        return 1
    if snapshot is None or not _same_cleanup_session(row, snapshot["session"]):
        log_error(f"{label} changed during preview")
        return 1
    records = snapshot["spawns"]
    if not records:
        return None

    if row["status"] == "running":
        metadata = row.get("node_metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        if unaddressable_pid_reason(metadata) is not None:
            return None
        raw_pid = metadata.get("pid")
        try:
            pid = int(raw_pid)
            if isinstance(raw_pid, bool) or (isinstance(raw_pid, float) and raw_pid != pid):
                raise ValueError("invalid runner PID")
            if not 1 < pid < 2**31:
                raise ValueError("invalid runner PID")
        except (TypeError, ValueError, OverflowError):
            log_error(f"{label}: recorded runner identity could not be verified")
            return 1
        state, _ = process_create_time(pid)
        if state == "found":
            return None
        if state != "gone":
            log_error(f"{label}: recorded runner identity could not be verified")
            return 1
        _print_kill_preview(label, "already_dead", grace_seconds=grace_seconds, pid=pid)

    refused = False
    for worker in records:
        visible = _print_kill_preview(
            f"{label} worker {worker['spawn_id']}",
            _preview_worker_group(worker),
            grace_seconds=grace_seconds,
            pid=worker["pid"],
            pgid=worker["pgid"],
        )
        refused |= not visible
    return int(refused)


async def _do_kill_preview(id_or_short: str, *, recursive: bool, grace_seconds: float) -> int:
    """Resolve the same targets as a kill without signalling or settling anything."""
    async with _open_kill_preview_store() as db:
        try:
            resolved = await _resolve_entity(db, id_or_short) if db is not None else None
        except AmbiguousIdError as exc:
            log_error(str(exc))
            return 1
        if resolved is None:
            if (degraded := _degraded_run(id_or_short)) is not None:
                return _preview_degraded_run(*degraded, grace_seconds=grace_seconds)
            log_error(f"entity not found for id: {id_or_short!r}")
            return 1

        _, kind, row = resolved
        status = row.get("status")
        if kind == "session" and status in SESSION_TERMINAL_STATUSES:
            recorded = await _preview_recorded_workers(db, row, grace_seconds=grace_seconds)
            if recorded is not None:
                return recorded
        if status != _killable_status(kind):
            log_error(
                f"{kind} {row['id'][:12]} is already in terminal state: {status!r} — nothing to kill"
            )
            return 1

        if kind == "invocation" and row.get("skill") == REMOTE_SKILL:
            from lionhub.serve.cli.remote import preview_remote_kill

            return preview_remote_kill(row)

        children = await _kill_children(db, kind, row["id"], recursive=recursive)
        refused = 0
        for _, child_kind, child in children:
            refused |= _preview_kill_target(child_kind, child, grace_seconds=grace_seconds)
        if kind == "session":
            recorded = await _preview_recorded_workers(db, row, grace_seconds=grace_seconds)
            if recorded is not None:
                return refused | recorded
        refused |= _preview_kill_target(kind, row, grace_seconds=grace_seconds)
        if kind == "play" and not children:
            log_error(
                f"play {row['id'][:12]} records no running session. Find workers with `li monitor`."
            )
            return 1
        return refused


async def _play_child_stale(db: Any, play_row: dict[str, Any]) -> bool | None:
    """Whether the play's linked session has terminated.

    ``None`` means the question could not be asked: the row records no session
    to look up, or it points at one that is no longer in the table. That is a
    different answer from "the session is still running", and the sweep reports
    it differently.
    """
    session_id = play_row.get("session_id")
    if not session_id:
        return None
    row = await db.fetch_one("SELECT status FROM sessions WHERE id = ?", (session_id,))
    if row is None:
        return None
    return row["status"] != "running"


async def _show_children_all_terminal(db: Any, show_id: str) -> bool:
    """True if the show has >= 1 child play and all are terminal."""
    rows = await db.fetch_all("SELECT status FROM plays WHERE show_id = ?", (show_id,))
    if not rows:
        return False
    return all(row["status"] not in _PLAY_ACTIVE_STATUSES for row in rows)


async def _do_kill_all_stale(
    *,
    threshold_seconds: int,
    user_reason: str = "",
    grace_seconds: float = 5.0,
    dry_run: bool = False,
    verbose: bool = False,
) -> int:
    """Sweep stale sessions/invocations with dead or absent process identities."""
    from lionhub.state.db import StateDB
    from lionhub.state.reasons import RunReasons

    cutoff = time.time() - threshold_seconds
    killed = 0
    skipped_live = 0
    skipped_recent = 0
    skipped_unverifiable = 0
    skipped_unjudgeable = 0
    skipped_unlinked_plays = 0
    skipped_remote = 0
    unverifiable_tracked = 0
    unknown_reasons = {
        "start_mismatch": 0,
        "boot_disagreement": 0,
        "permission_denied": 0,
        "identity_unknown": 0,
    }
    pending_observations: list[tuple[str, dict[str, Any], str | None]] = []
    verified_live: list[tuple[str, dict[str, Any]]] = []
    quarantined_ids: list[str] = []

    live_status_for: dict[str, str] = {
        "sessions": "running",
        "invocations": "running",
    }

    async with StateDB() as db:

        async def keep_unverifiable(
            entity_type: str,
            row: dict[str, Any],
            reason: str | None,
        ) -> None:
            nonlocal skipped_unverifiable
            skipped_unverifiable += 1
            if reason in unknown_reasons:
                unknown_reasons[reason] += 1
            pending_observations.append((entity_type, row, reason))
            if verbose:
                print(
                    f"  skip {entity_type} {row['id'][:12]}: process identity "
                    f"unverifiable ({reason or 'unknown'}) — retained"
                )

        async def settle_stale(
            entity_type: str,
            row: dict[str, Any],
            started: float,
            *,
            pid: int | None,
            pid_alive: bool,
            verdict: str | None,
            pgid: int | None = None,
        ) -> None:
            nonlocal killed
            entity_id = row["id"]
            target = f"pid={pid}" if pgid is None else f"pid={pid}, pgid={pgid}"
            if dry_run:
                print(
                    f"  (dry-run) would cancel {entity_type} {entity_id[:12]} "
                    f"({target}, started_at={started:.0f})"
                )
                killed += 1
                return

            # A launch may publish its identity after the sweep read a PID-less row.
            # Bind command-group settlement to the same invocation snapshot too.
            guard_version = entity_type == "invocation" and (pid is None or pgid is not None)
            version = row.get("updated_at") if guard_version else None
            if guard_version and version is None:
                return
            evidence: dict[str, Any] = {
                "kind": "stale_kill",
                "pid": pid,
                "pid_alive": pid_alive,
                "identity_verdict": verdict,
                "killed_at": time.time(),
                "threshold_seconds": threshold_seconds,
            }
            if pgid is not None:
                evidence["pgid"] = pgid
            if user_reason:
                evidence["user_reason"] = user_reason
            if verdict == "boot_mismatch":
                reason = "command group empty after boot disagreement"
            else:
                reason = "command group empty" if pgid is not None else "process dead or no PID"
            applied = await _persist_cancel(
                db,
                entity_type,
                entity_id,
                reason_code=RunReasons.CANCELLED_STALE_AUTO,
                reason_summary=f"Stale auto-cancel: {reason}. {user_reason}".strip(),
                evidence=evidence,
                expected_updated_at=version,
            )
            if not applied and guard_version:
                if verbose:
                    print(f"  skip {entity_type} {entity_id[:12]}: row changed during sweep")
                return
            killed += 1
            print(f"  cancelled stale {entity_type} {entity_id[:12]} ({target})")

        for table in _STALE_SWEEP_ORDER:
            entity_type = _TABLE_TO_ENTITY_TYPE[table]
            live_status = live_status_for[table]
            rows = await db.fetch_all(
                f"SELECT * FROM {table} WHERE status = ?",  # noqa: S608
                (live_status,),
            )

            for row_dict in (db._row_to_dict(r) for r in rows):
                entity_id = row_dict["id"]
                if entity_type == "invocation" and row_dict.get("skill") == REMOTE_SKILL:
                    # Its process is on another machine: the row closes from that
                    # machine's record, never from a process check here.
                    skipped_remote += 1
                    if verbose:
                        print(f"  skip invocation {entity_id[:12]}: a run on a remote host")
                    continue
                if label := _quarantine_status_label(row_dict):
                    warn(f"{entity_type} {entity_id[:12]}: {label}")

                started = (
                    row_dict.get("started_at")
                    or row_dict.get("updated_at")
                    or row_dict.get("created_at")
                    or 0
                )
                if started > cutoff:
                    skipped_recent += 1
                    if verbose:
                        print(
                            f"  skip {entity_type} {entity_id[:12]}: "
                            f"started recently (< {threshold_seconds}s ago)"
                        )
                    continue

                if (group := _inspect_cancel_command_group(entity_type, row_dict)) is not None:
                    empty_after_boot_disagreement = False
                    if group.outcome == "boot_mismatch" and group.pgid is not None:
                        # The reported boot epoch can advance while a group stays live.
                        _, current_boot = run_probe(psutil.boot_time)
                        recorded_boot = row_dict["node_metadata"]["pid_boot_time"]
                        if (
                            _finite_process_time(current_boot)
                            and current_boot - recorded_boot > BOOT_TIME_TOLERANCE
                        ):
                            _, census = run_probe(lambda pgid=group.pgid: group_member_pids(pgid))
                            if census is not None:
                                members, complete = census
                                empty_after_boot_disagreement = complete and not members
                    if empty_after_boot_disagreement or group.outcome in ("no_pid", "already_dead"):
                        await settle_stale(
                            entity_type,
                            row_dict,
                            started,
                            pid=group.pid,
                            pgid=group.pgid,
                            pid_alive=False,
                            verdict=group.outcome if group.outcome != "no_pid" else None,
                        )
                    elif group.outcome == "verified":
                        skipped_live += 1
                        verified_live.append((entity_type, row_dict))
                        if verbose:
                            print(
                                f"  skip {entity_type} {entity_id[:12]}: "
                                f"command group {group.pgid} is still alive"
                            )
                    elif _bound_unverifiable_command_group(row_dict, group):
                        await keep_unverifiable(entity_type, row_dict, "identity_unknown")
                    else:
                        if group.outcome in NOT_JUDGEABLE_HERE:
                            skipped_unjudgeable += 1
                        else:
                            skipped_unverifiable += 1
                        if verbose:
                            print(
                                f"  skip {entity_type} {entity_id[:12]}: "
                                f"command group retained ({group.outcome})"
                            )
                    continue

                row_meta_for_host = (
                    row_dict.get("node_metadata")
                    if isinstance(row_dict.get("node_metadata"), dict)
                    else {}
                )
                unjudgeable = unaddressable_pid_reason(row_meta_for_host)
                if unjudgeable in NOT_JUDGEABLE_HERE:
                    # Another host or unmanaged runtime cannot be judged here.
                    skipped_unjudgeable += 1
                    if verbose:
                        print(
                            f"  skip {entity_type} {entity_id[:12]}: "
                            f"{_REFUSED_SIGNAL_REASONS[unjudgeable]} — not judgeable from here"
                        )
                    continue
                pid = read_pid_from_entity(row_dict)
                unjudgeable, pid_alive_now = _pid_addressability(unjudgeable, pid)
                if unjudgeable == "boot_unverifiable":
                    await keep_unverifiable(entity_type, row_dict, "boot_disagreement")
                    continue

                if (
                    entity_type == "session"
                    and pid is None
                    and row_dict.get("source_kind") == "imported_fs"
                ):
                    imported_verdict, imported_reason = _imported_degraded_process_identity(
                        entity_id
                    )
                    if imported_verdict == "ours":
                        skipped_live += 1
                        verified_live.append((entity_type, row_dict))
                        if verbose:
                            print(
                                f"  skip {entity_type} {entity_id[:12]}: "
                                "process recorded in run.json is still alive"
                            )
                        continue
                    if imported_verdict == "unverifiable":
                        await keep_unverifiable(entity_type, row_dict, imported_reason)
                        continue
                # A live pid alone isn't enough — the OS may have reused it. Correlate against
                # the row's own session id/create_time, same as the direct-kill path.
                if pid_alive_now is None:
                    pid_alive_now = pid is not None and _pid_alive(pid)
                verdict: str | None = None
                if pid_alive_now:
                    meta = (
                        row_dict.get("node_metadata")
                        if isinstance(row_dict.get("node_metadata"), dict)
                        else {}
                    )
                    expected_session_id = entity_id if entity_type == "session" else None
                    raw_ct = meta.get("pid_create_time")
                    try:
                        expected_create_time = float(raw_ct) if raw_ct is not None else None
                    except (TypeError, ValueError):
                        expected_create_time = None

                    reasons: list[str] = []
                    verdict = check_pid_identity(
                        pid,
                        "lionagi",
                        expected_session_id=expected_session_id,
                        expected_create_time=expected_create_time,
                        _reason_out=reasons,
                    )
                    if verdict == "ours":
                        skipped_live += 1
                        verified_live.append((entity_type, row_dict))
                        if verbose:
                            print(
                                f"  skip {entity_type} {entity_id[:12]}: "
                                f"process {pid} is still alive"
                            )
                        continue
                    if verdict == "unverifiable":
                        await keep_unverifiable(
                            entity_type, row_dict, reasons[0] if reasons else None
                        )
                        continue
                    # "not_ours" (the pid was recycled by an unrelated process)
                    # and "zombie" (our process exited and nobody reaped it)
                    # both mean the recorded run is gone: fall through and
                    # sweep the row.

                await settle_stale(
                    entity_type,
                    row_dict,
                    started,
                    pid=pid,
                    pid_alive=pid_alive_now,
                    verdict=verdict,
                )

        # Resolve all probes before writing: if this sweep found the same
        # process both live and unverifiable, the live result wins.
        live_rows = [
            (kind, row) for kind, row in verified_live if quarantine_identity(row) is not None
        ]

        def live_match(kind: str, row: dict[str, Any], identity: tuple) -> bool:
            for live_kind, live in live_rows:
                live_identity = quarantine_identity(live)
                if live_identity is None or live_identity[:2] != identity[:2]:
                    continue
                if kind == live_kind == "session" and live_identity[2] != identity[2]:
                    continue
                if _same_process_scope(live, row):
                    return True
            return False

        for entity_type, row, _reason in pending_observations:
            identity = quarantine_identity(row)
            if identity is None:
                warn(
                    f"  {entity_type} {row['id'][:12]}: process identity not bound in the row; "
                    "quarantine not recorded"
                )
            elif dry_run and not live_match(entity_type, row, identity):
                if is_current_quarantine(row):
                    quarantined_ids.append(row["id"])
        if not dry_run:
            for entity_type, row in verified_live:
                if quarantine_identity(row) is not None:
                    await db.clear_unverifiable_pid(entity_type, row["id"], snapshot=row)
            for entity_type, row, _reason in pending_observations:
                identity = quarantine_identity(row)
                if identity is None:
                    continue
                if live_match(entity_type, row, identity):
                    await db.clear_unverifiable_pid(entity_type, row["id"], snapshot=row)
                    continue
                pid, create_time, _generation = identity
                result = await db.observe_unverifiable_pid(
                    entity_type,
                    row["id"],
                    snapshot=row,
                    pid=pid,
                    create_time=create_time,
                    observed_at=time.time(),
                )
                if result.get("applied"):
                    unverifiable_tracked += 1
                    if result.get("unverifiable_quarantined") is True:
                        quarantined_ids.append(row["id"])

        play_rows = await db.fetch_all("SELECT * FROM plays WHERE status = 'running'", ())
        for row_dict in (db._row_to_dict(r) for r in play_rows):
            play_id = row_dict["id"]

            started = row_dict.get("started_at") or row_dict.get("created_at") or 0
            if started > cutoff:
                skipped_recent += 1
                if verbose:
                    print(
                        f"  skip play {play_id[:12]}: started recently (< {threshold_seconds}s ago)"
                    )
                continue

            child_stale = await _play_child_stale(db, row_dict)
            if child_stale is None:
                # No session to check. Age alone would not distinguish a play
                # whose workers are gone from one still doing hours of work, so
                # the row is left alone and counted for the closing summary.
                skipped_unlinked_plays += 1
                if verbose:
                    print(
                        f"  skip play {play_id[:12]}: row records no worker session, "
                        "so staleness cannot be determined"
                    )
                continue
            if not child_stale:
                if verbose:
                    print(f"  skip play {play_id[:12]}: worker session still running")
                continue

            if dry_run:
                print(f"  (dry-run) would cancel stale play {play_id[:12]} (child-derived)")
                killed += 1
                continue

            evidence = {
                "kind": "child_stale_kill",
                "reason": "child_session_terminal",
                "killed_at": time.time(),
                "threshold_seconds": threshold_seconds,
            }
            if user_reason:
                evidence["user_reason"] = user_reason
            await _persist_cancel(
                db,
                "play",
                play_id,
                reason_code=RunReasons.CANCELLED_STALE_AUTO,
                reason_summary=(
                    f"Stale auto-cancel: child session terminated. {user_reason}".strip()
                ),
                evidence=evidence,
            )
            killed += 1
            print(f"  cancelled stale play {play_id[:12]} (child-derived)")

        show_rows = await db.fetch_all("SELECT * FROM shows WHERE status = 'active'", ())
        for row_dict in (db._row_to_dict(r) for r in show_rows):
            show_id = row_dict["id"]

            started = (
                row_dict.get("started_at")
                or row_dict.get("updated_at")
                or row_dict.get("created_at")
                or 0
            )
            if started > cutoff:
                skipped_recent += 1
                if verbose:
                    print(
                        f"  skip show {show_id[:12]}: started recently (< {threshold_seconds}s ago)"
                    )
                continue

            if not await _show_children_all_terminal(db, show_id):
                if verbose:
                    print(f"  skip show {show_id[:12]}: has active child plays or no plays")
                continue

            if dry_run:
                print(f"  (dry-run) would cancel stale show {show_id[:12]} (child-derived)")
                killed += 1
                continue

            evidence = {
                "kind": "child_stale_kill",
                "reason": "all_child_plays_terminal",
                "killed_at": time.time(),
                "threshold_seconds": threshold_seconds,
            }
            if user_reason:
                evidence["user_reason"] = user_reason
            await _persist_cancel(
                db,
                "show",
                show_id,
                reason_code=RunReasons.CANCELLED_STALE_AUTO,
                reason_summary=(
                    f"Stale auto-cancel: all child plays terminated. {user_reason}".strip()
                ),
                evidence=evidence,
            )
            killed += 1
            print(f"  cancelled stale show {show_id[:12]} (child-derived)")

    prefix = "(dry-run) would cancel" if dry_run else "cancelled"
    print(
        f"\n{prefix} {killed} stale entities "
        f"[skipped_recent={skipped_recent}, skipped_live_pid={skipped_live}, "
        f"skipped_unverifiable_pid={skipped_unverifiable}, "
        f"skipped_linux_start_mismatch={unknown_reasons['start_mismatch']}, "
        f"skipped_linux_boot_disagreement={unknown_reasons['boot_disagreement']}, "
        f"skipped_permission_denied={unknown_reasons['permission_denied']}, "
        f"skipped_identity_unknown={unknown_reasons['identity_unknown']}, "
        f"skipped_unjudgeable={skipped_unjudgeable}, "
        f"skipped_unlinked_plays={skipped_unlinked_plays}]"
    )
    if unverifiable_tracked:
        warn(
            f"{unverifiable_tracked} running row(s) recorded "
            "unverifiable-pid evidence this sweep (node_metadata.unverifiable_since / "
            "unverifiable_count); inspect "
            "with `li status` and resolve manually."
        )
    print(
        f"quarantined identity-unverified rows ({len(quarantined_ids)}): {', '.join(quarantined_ids)}"
    )
    if skipped_unlinked_plays:
        # One line per sweep, not one per row: a play created by a live run
        # never records the sessions it started, so this is a property of how
        # plays are written rather than an observation about these rows.
        warn(
            f"{skipped_unlinked_plays} running play row(s) were not swept: "
            "plays created by live runs record no link to the sessions they started, "
            "so their worker state cannot be determined. Sweep the worker session ids instead "
            "(`li monitor` lists them)."
        )
    if skipped_remote:
        warn(
            f"{skipped_remote} running remote run row(s) were not swept: each closes from its "
            "remote host's own record when a `li remote` command for that host next runs, "
            "and `li kill <id>` cancels one there."
        )
    return 0


def add_kill_subparser(subparsers: argparse._SubParsersAction) -> None:
    kill = subparsers.add_parser(
        "kill",
        help="Terminate a running entity (run/session/play/show).",
        description=(
            "Kill a running lionagi entity by id, or sweep all stale running "
            "entities whose underlying OS process is dead.\n\n"
            "The entity's status is set to 'cancelled' (sessions/invocations), "
            "'blocked' (plays), or 'aborted' (shows) with reason tracking per "
            "ADR-0028.\n\n"
            "Recursion boundary: --recursive kills a session's or invocation's "
            "direct children, which are the PID-bearing workers. A PLAY kill "
            "reaches the play's worker chain only when the row records the "
            "session it started; a play created by a live run does not, so that "
            "kill marks the row terminal and exits non-zero to say no worker was "
            "stopped. A SHOW kill only marks the show row terminal. To stop work "
            "either one cannot reach, kill the session ids directly; --all-stale "
            "marks a play 'blocked' only when the row records a worker session "
            "that has gone terminal, and leaves an unlinked play running.\n\n"
            "Examples:\n"
            "  li kill abc123                        # kill by id prefix\n"
            "  li kill <session-id>                  # stop a worker process\n"
            "  li kill abc123 --reason 'stuck'\n"
            "  li kill abc123 --recursive            # kill + direct children\n"
            "  li kill --all-stale                   # sweep dead-PID rows\n"
            "  li kill --all-stale --threshold 3600  # only rows older than 1h\n"
            "  li kill --all-stale --dry-run\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    kill.add_argument(
        "id",
        nargs="?",
        help=(
            "Entity id to kill: session_id / invocation_id / play_id / show_id. "
            "Accepts a full UUID, or an id prefix, which is refused when it "
            "matches more than one row rather than resolved to one of them. "
            "A run_id can reach a degraded run when persistence setup failed. It "
            "stops the process only when run.json records a process identity. "
            "`li agent` writes that identity and prints its run id when it starts. "
            "`li state import` rows have no pid; `li kill` uses a matching degraded "
            "run.json when it can identify a process and otherwise refuses. Use "
            "`li monitor` for the session ids a run started."
        ),
    )
    kill.add_argument(
        "--reason",
        default="",
        help="Optional human-readable reason recorded in status_transitions.",
    )
    kill.add_argument(
        "--resolve-quarantine",
        choices=("failed", "aborted", "cancelled"),
        help="Record an operator disposition for a quarantined row without signalling its PID; requires --reason.",
    )
    kill.add_argument(
        "--recursive",
        action="store_true",
        help=(
            "Also kill direct child entities (e.g. invocations spawned by a session). "
            "Has no effect on a play kill, which already reaps whatever worker chain "
            "the row records, or on a show kill, which cannot reach one -- kill the "
            "session ids directly to stop a show's workers."
        ),
    )
    kill.add_argument(
        "--all-stale",
        action="store_true",
        help=(
            "Sweep stale sessions and invocations with dead PIDs older than --threshold. "
            "A play older than --threshold whose recorded worker session has gone "
            "terminal is marked 'blocked'; a play that records no worker session is "
            "left running, because age alone cannot tell it apart from one still "
            "working. A show is marked 'aborted' only once it is older than --threshold "
            "and ALL of its plays are terminal."
        ),
    )
    kill.add_argument(
        "--threshold",
        type=int,
        default=3600,
        help=(
            "Stale threshold in seconds (default 3600 = 1h). Only entities "
            "started more than this many seconds ago are swept."
        ),
    )
    kill.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be killed/cancelled without making any changes.",
    )
    kill.add_argument(
        "--grace",
        type=float,
        default=5.0,
        help="Seconds to wait after SIGTERM before escalating to SIGKILL (default 5).",
    )


@auto_register(area="kill", cli=CliDeclaration(seed="kill", parser_factory=add_kill_subparser))
def run_kill(args: argparse.Namespace) -> int:
    from lionagi.ln.concurrency import run_async

    verbose = getattr(args, "verbose", False)

    disposition = getattr(args, "resolve_quarantine", None)
    if disposition is not None:
        if not args.id or args.all_stale or args.dry_run or args.recursive:
            log_error(
                "--resolve-quarantine requires one id and cannot be combined with sweep, dry-run or recursion"
            )
            return 1
        return run_async(_resolve_quarantine(args.id, target=disposition, reason=args.reason))

    if args.all_stale:
        return run_async(
            _do_kill_all_stale(
                threshold_seconds=args.threshold,
                user_reason=args.reason,
                grace_seconds=args.grace,
                dry_run=args.dry_run,
                verbose=verbose,
            )
        )

    if not args.id:
        log_error("specify an entity id or use --all-stale")
        return 1

    if args.dry_run:
        return run_async(
            _do_kill_preview(args.id, recursive=args.recursive, grace_seconds=args.grace)
        )

    return run_async(
        _do_kill(
            args.id,
            user_reason=args.reason,
            recursive=args.recursive,
            grace_seconds=args.grace,
            verbose=verbose,
        )
    )
