# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Reactive DAG flow: orchestrator plans TaskAssignments, self-expanding execution."""

from __future__ import annotations

import asyncio as _asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import statistics
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

from lionagi._errors import CLIInputRefusedError, EmptyOutgoingContentError, LionError
from lionagi._errors import TimeoutError as LionTimeoutError
from lionagi.ln import coerce_created_at
from lionagi.ln.concurrency import (
    CancelScope,
    cancelled_exc_classes,
    current_time,
    move_on_after,
    sleep,
)
from lionagi.ln.concurrency.errors import shield_quietly
from lionagi.session.exchange import Exchange
from lionhub.agent.casts.emission import SpawnRequest, TaskAssignment
from lionhub.agent.khive_actor import attribute_khive_servers, run_khive_actor
from lionhub.orchestration import _profile_mcp, normalize_dep_indices, plan, role_node_builder
from lionhub.orchestration.console import progress
from lionhub.orchestration.console import warn as _warn
from lionhub.orchestration.flow._deadline import _bounded_flow, _validate_grace
from lionhub.orchestration.flow.checkpoint import (
    FILES_SHA256_KEY,
    ITEM_EVENTS_KEY,
    ITEMS_KEY,
    MANIFEST_REVISION_KEY,
    RESPONSE_SHA256_KEY,
    SCOPE_WORKSPACES_KEY,
    CheckpointWriter,
    FlowResumeError,
    hold_run_lease,
    resolve_checkpoint_target,
    write_child_flows,
)
from lionhub.orchestration.flow.checkpoint_version import (
    CHECKPOINT_VERSION,
    GRAPH_V2_CHECKPOINT_VERSION,
)
from lionhub.orchestration.flow.command import (
    end_recorded_group,
    make_private_dirs,
    make_scope_workspace,
    make_workspace,
    open_private_dirs,
    recorded_group_gone,
    scope_workspace_path,
    uncertain_result,
    valid_command_record,
    workspace_replaced,
)
from lionhub.orchestration.flow.graph import (
    COMMAND_ASSIGNEE,
    FLOW_ASSIGNEE,
    LOOP_ASSIGNEE,
    SELECTOR_ASSIGNEE,
    FlowGraphError,
    GraphSource,
    load_graph_record,
    write_graph_copy,
)
from lionhub.orchestration.flow.workspace_files import (
    Collection,
    WorkspaceFileError,
    artifact_dir_digest,
    collect_artifacts,
    copy_seed,
    file_digest,
    read_seed_listing,
    replace_file,
    replace_file_in,
    seed_listing_record,
    valid_artifact_records,
    valid_seed_record,
    write_seed_listing,
)
from lionhub.orchestration.job import classify_exception
from lionhub.orchestration.runs import RunDir
from lionhub.orchestration.spawn import (
    _PROFILE_TOOL_FIELDS,
    _is_light_codex,
    parse_model_spec,
    strip_connector_grant,
)
from lionhub.state.lifecycle.notify_settings import check_correlation_id
from lionhub.tools.communication.messenger import LionMessenger

from .._agent_depth import stamp_worker_depth
from ._common import (
    _build_worker_operate_node,
    _create_fanout_team,
    _format_result_json,
    _format_result_text,
    _post_results_to_team,
    retarget_artifact_section,
)
from ._item_notify import ITEM_DELIVERY_WAIT_SECONDS, ItemSender
from ._notify import (
    notice_context_for_run,
    register_flow_notify_scope,
    unregister_flow_notify_scope,
)
from ._orchestration import (
    EFFORT_MAP,
    OrchestrationEnv,
    _check_orchestrator_clone_mcp_set,
    _check_orchestrator_clone_profile,
    _claude_worker_contained,
    _hand_mcp_servers,
    _resolve_worker_model_spec,
    _uncontainable_cli_provider,
    _worker_effort_sources,
    _worker_mcp_hand_off,
    attribute_worker_build_failure,
    available_roles,
    build_worker_branch,
    finalize_orchestration,
    make_help_coordinator,
    mode_roster,
    parse_orchestrator_provider,
    register_branch_hook,
    resolve_modes,
    role_config,
    role_roster,
    setup_orchestration,
    start_live_persist,
    stop_live_persist,
    team_guidance,
    team_history_context,
    worker_is_cli,
)

logger = logging.getLogger("lionagi.cli.orchestrate.flow")

_DescendantCpuSample = tuple[dict[int, float], bool]

# A working descendant must clear both the peer activity floor and a sublinear
# CPU-quantum guard, without assuming healthy totals grow linearly with the window.
_DESCENDANT_CPU_ACTIVITY_RATIO = 4.0
_DESCENDANT_CPU_FALLBACK_SECONDS = 0.10
_DESCENDANT_CPU_FALLBACK_INTERVAL_SECONDS = 60.0


def _sample_descendant_cpu(pid: int) -> _DescendantCpuSample:
    try:
        descendants = psutil.Process(pid).children(recursive=True)
    except (psutil.Error, OSError):
        return {}, False

    totals: dict[int, float] = {}
    for descendant in descendants:
        try:
            cpu_times = descendant.cpu_times()
        except (psutil.Error, OSError):
            return totals, False
        totals[descendant.pid] = cpu_times.user + cpu_times.system
    return totals, True


def _heartbeat_warning(
    segment: dict,
    *,
    now: float,
    max_idle_seconds: float,
    sample_interval_seconds: float,
    previous: _DescendantCpuSample | None,
    current: _DescendantCpuSample,
) -> str | None:
    elapsed = now - segment.get("started_at", now)
    if elapsed <= max_idle_seconds or previous is None:
        return None

    previous_cpu, previous_complete = previous
    current_cpu, current_complete = current
    if not previous_complete or not current_complete:
        return None
    if not current_cpu:
        return (
            f"  ⚠ NO DESCENDANTS: {segment['branch_name']} running {elapsed:.0f}s "
            "with no active descendants"
        )

    surviving_pids = previous_cpu.keys() & current_cpu.keys()
    deltas = [current_cpu[pid] - previous_cpu[pid] for pid in surviving_pids]
    new_pids = current_cpu.keys() - previous_cpu.keys()
    # A new PID has no baseline, but its accumulated CPU still proves activity.
    # Keep the maximum so many helper floor ticks cannot manufacture work.
    new_totals = [current_cpu[pid] for pid in new_pids]
    activity = [*deltas, *new_totals]
    if any(not math.isfinite(value) or value < 0 for value in activity):
        return None
    if not math.isfinite(sample_interval_seconds) or sample_interval_seconds <= 0:
        return None

    activity_rates = [value / sample_interval_seconds for value in activity]
    max_activity_rate = max(activity_rates)
    peer_rates = activity_rates.copy()
    peer_rates.remove(max_activity_rate)
    # Agent process trees contain many blocked infrastructure descendants.
    # Their exact-zero rates are not a working peer baseline; including them
    # drives the median to zero and makes this relative discriminator inert.
    active_peer_rates = [rate for rate in peer_rates if rate > 0]
    activity_floor = statistics.median(active_peer_rates) if active_peer_rates else 0.0
    ratio_activity_cutoff = activity_floor * _DESCENDANT_CPU_ACTIVITY_RATIO
    fallback_activity_seconds = _DESCENDANT_CPU_FALLBACK_SECONDS * math.sqrt(
        sample_interval_seconds / _DESCENDANT_CPU_FALLBACK_INTERVAL_SECONDS
    )
    fallback_activity_cutoff = fallback_activity_seconds / sample_interval_seconds
    activity_cutoff = max(ratio_activity_cutoff, fallback_activity_cutoff)
    if max_activity_rate > activity_cutoff or math.isclose(
        max_activity_rate,
        activity_cutoff,
        abs_tol=1e-9,
    ):
        return None

    if ratio_activity_cutoff >= fallback_activity_cutoff:
        warning_detail = (
            "no positive descendant CPU rate reached "
            f"{_DESCENDANT_CPU_ACTIVITY_RATIO:g}x the median peer rate"
        )
    else:
        warning_detail = (
            "descendant CPU activity stayed below the "
            f"{fallback_activity_seconds:.3g}s fallback cutoff"
        )

    return (
        f"  ⚠ IDLE STALL: {segment['branch_name']} running {elapsed:.0f}s; "
        f"{warning_detail} during the {sample_interval_seconds:g}s sample"
    )


def _surface_dropped_spawns(env: OrchestrationEnv, dropped_spawns: list[dict]) -> None:
    rejected = [item for item in dropped_spawns if item.get("reason") == "builder_error"]
    if rejected:
        evidence = []
        for item in rejected:
            assignee = item.get("assignee") or "unassigned"
            error = item.get("error") or "spawn routing failed"
            progress(f"  ⚠ SPAWN REJECTED: {assignee} — {error}")
            evidence.append({"kind": "unroutable_spawn", "id": assignee, "label": error})
        prior = getattr(env, "_failed_operation_evidence", None) or []
        env._failed_operation_evidence = [*prior, *evidence]

    refused = [item for item in dropped_spawns if item.get("reason") == "max_spawn_exceeded"]
    if refused:
        evidence = []
        for item in refused:
            assignee = item.get("assignee") or "unassigned"
            emitter_id = str(item.get("emitter_id") or item.get("op_id") or assignee)
            reason = str(item.get("reason"))
            progress(f"  ⚠ SPAWN REFUSED: {emitter_id} → {assignee} — {reason}")
            evidence.append(
                {
                    "kind": "refused_spawn",
                    "id": emitter_id,
                    "label": f"{assignee} ({reason})",
                }
            )
        prior = getattr(env, "_spawn_refusal_evidence", None) or []
        env._spawn_refusal_evidence = [*prior, *evidence]


class FlowPlanError(LionError):
    """Orchestrator failed to produce a usable plan."""


async def _validate_flow_invocation(invocation_id: str) -> None:
    """Reject a dangling invocation before setup can degrade persistence.

    Every way this check can fail to confirm the row is reported through
    :class:`FlowPlanError`: an unreadable store (a missing table, a locked or
    unopenable file) leaves the id just as unproven as an absent one, and
    letting the read error escape would surface a traceback where the caller
    expects a refusal it can act on.
    """
    from lionhub.state.db import StateDB, read_only_open_supported, state_db_known_absent

    registered = False
    if not state_db_known_absent():
        try:
            async with StateDB(readonly=read_only_open_supported()) as db:
                registered = await db.get_invocation(invocation_id) is not None
        except Exception as exc:  # noqa: BLE001 — an unreadable store is a refusal
            raise FlowPlanError(
                f"--invocation {invocation_id!r} could not be checked against the "
                f"recorded invocations: {exc}. Register one with `li invoke start` "
                "and use its exact ID, or repair the state store and retry"
            ) from exc
    if not registered:
        raise FlowPlanError(
            f"--invocation {invocation_id!r} is not a registered invocation ID; "
            "register one with `li invoke start` and use its exact ID"
        )


async def _persist_session_phase(env, phase: str | None) -> None:
    """Best-effort write of the live execution phase to the session row."""
    ctx = getattr(env, "_live_persist", None)
    if ctx and ctx.get("db"):
        with contextlib.suppress(Exception):
            await ctx["db"].update_session(ctx["session_id"], current_phase=phase)


async def _persist_node_metadata_patch(db, session_id: str, patch: dict) -> None:
    """Merge *patch* into the session's node_metadata rather than replacing
    the column outright, so fields written out-of-band by other callers
    (e.g. the kill-sweep's unverifiable-pid markers) survive ordinary flow
    progress writes instead of being reset by them.

    Delegates to StateDB.merge_session_node_metadata(), a single atomic
    UPDATE, rather than reading the row here and writing it back: two
    concurrent calls to this function both reading before either writes is
    exactly the race that used to lose one side's patch.
    """
    await db.merge_session_node_metadata(session_id, patch)


async def _persist_control_poller_state(env, state: str) -> None:
    """Publish flow/play consumer availability through existing scalar metadata."""
    ctx = getattr(env, "_live_persist", None)
    if ctx and ctx.get("db"):
        try:
            await _persist_node_metadata_patch(
                ctx["db"], ctx["session_id"], {"flow_control_poller": state}
            )
        except Exception as exc:  # noqa: BLE001 — metadata stays best-effort
            logger.debug("control poller state %s could not be persisted: %s", state, exc)


async def _cancel_poller_marker_write(write: _asyncio.Task, reason: str) -> None:
    """Cancel a still-running marker write and give it the drain's grace period.

    A marker write left running is not free: while it runs it holds the store
    when it is the writer, and teardown's own status write is queued behind
    that lock, so the write is cancelled here rather than left to run to its
    own end. Cancelling cuts a write that cooperates: one parked in a driver
    call (SQLite's busy wait, say) cannot be interrupted from Python, so it
    keeps the store until that call returns, up to the driver's own busy
    timeout. A write that ignores its cancel is abandoned after the grace
    period and reported, as one segment write would be. A cancellation that
    arrives from further out is left to propagate, so this never swallows one
    that was not its to take.
    """
    if write.done():
        return
    write.cancel()
    with move_on_after(_DRAIN_GRACE_SECONDS):
        await _asyncio.wait({write})
    if not write.done():
        _warn(
            f"control-poller marker write was abandoned {reason}; it still holds "
            "the store until its driver call returns, and whether the marker "
            "landed is not known from here"
        )
    else:
        # The write unwound, which does not say the merge committed: a cancel
        # delivered while the driver call ran can land here with the UPDATE
        # already applied. The helper cannot tell the two apart, so it does not
        # claim the marker is stale.
        _warn(
            f"control-poller marker write was cancelled {reason}; whether the "
            "marker landed is not known from here"
        )


async def _persist_control_poller_state_bounded(env, state: str) -> None:
    """Best-effort marker write, bounded so a wedged store cannot hold the caller.

    The marker is telemetry, like every other node_metadata write, so it gets
    the same budget the drain gives one segment-metadata write. A write still
    running at the budget is cancelled and given the drain's grace period to
    unwind, because leaving it running would let it go on holding the store's
    write lock, and teardown's own status write is queued behind it. The budget
    bounds the caller, not the store: a cooperative write is cut at the budget,
    while one parked in a driver call (SQLite's busy wait) keeps the lock until
    that call returns, which is when the driver gives up its busy wait. The
    driver's busy timeout (``LIONAGI_SQLITE_BUSY_TIMEOUT_MS``, 5 s by default)
    counts the sleeps SQLite asks for, not elapsed time, so on a loaded host the
    wait can run well past it. A write that ignores the cancel is abandoned and
    reported, not awaited.
    """
    write = _asyncio.ensure_future(_persist_control_poller_state(env, state))
    try:
        _done, pending = await _asyncio.wait({write}, timeout=_DRAIN_GRACE_SECONDS)
    except BaseException:
        # The caller is being cancelled with this write still in flight. The
        # write is cancelled so it cannot outlive the caller, but a write this
        # does not unwind (one parked in a driver call) keeps the store until
        # that call returns.
        await _cancel_poller_marker_write(write, "with its caller")
        raise
    if pending:
        await _cancel_poller_marker_write(write, "after its budget")
        return
    # The write swallows every error it can report itself; what escapes it is a
    # cancellation, and the caller asked for this write, so it is the caller's
    # to see.
    write.result()


# ── Artifact-contract text — shared by planned legs and spawned nodes ─────────
# Shared by _build_dag and _execute_dag's decorate_instruction closure so
# both use one namespacing rule instead of two copies drifting apart.


def _leg_artifact_entries(node_id: str, role_defaults: dict | None) -> list[dict]:
    """Namespace a role's declared artifact_defaults under *node_id*'s own subdirectory."""
    if not role_defaults:
        return []
    entries: list[dict] = []
    for entry in role_defaults.get("expected", []):
        eid = entry.get("id", "")
        epath = entry.get("path", "")
        entries.append(
            {
                **entry,
                "id": f"{node_id}__{eid}",
                "path": f"{node_id}/{epath}",
                "required": entry.get("required", True),
                "source": "role_default",
            }
        )
    return entries


def _retarget_spawn_prompt(
    branch,
    artifact_dir,
    *,
    workspace_assigned: bool = True,
) -> None:
    """Rewrite a spawned clone's artifact directive.

    Provider-aware wording avoids claiming an unassigned working directory.
    """
    msgs = getattr(branch, "msgs", None)
    if msgs is None:
        _warn(f"spawned worker prompt not retargeted to {artifact_dir}: branch has no messages")
        return
    sys_msg = msgs.system
    if sys_msg is None:
        return
    current = sys_msg.content.system_message or ""
    if not isinstance(current, str):
        _warn(f"spawned worker prompt not retargeted to {artifact_dir}: prompt is not text")
        return
    updated = retarget_artifact_section(
        current,
        artifact_dir,
        workspace_assigned=workspace_assigned,
    )
    if updated != current:
        msgs.set_system(msgs.create_system(system=updated))


def _artifact_directive(run, node_id: str, leg_expected: list[dict]) -> str:
    """Compose the artifact-directory (+ REQUIRED-file, when declared) instruction text."""
    note = f"Your artifact directory: {run.agent_artifact_dir(node_id)}/ — write output files here."
    if leg_expected:
        required_paths = ", ".join(e["path"].split("/", 1)[1] for e in leg_expected)
        note += (
            f" REQUIRED: write {required_paths} in that directory — the run "
            "is marked failed if it is missing at completion."
        )
    return note


def _prior_artifact_dirs(
    checkpoint_ops: dict[str, dict], source_run: RunDir | None
) -> dict[str, Path]:
    """Where each op a checkpoint completed keeps its files, keyed by agent id.

    The op's own recorded directory wins: a resume carries the entry over unchanged,
    so a chain of resumes still names the run that wrote the files. An entry from a
    checkpoint written before ops recorded their directory falls back to the run
    being resumed; a resume whose run being resumed was itself a resume is refused
    before this, by _refuse_an_unrecorded_resume_chain.
    """
    dirs: dict[str, Path] = {}
    for agent_id, entry in checkpoint_ops.items():
        if not isinstance(entry, dict) or entry.get("status") != "completed":
            continue
        recorded = entry.get("artifact_dir")
        if isinstance(recorded, str) and recorded:
            dirs[agent_id] = Path(recorded)
        elif source_run is not None:
            dirs[agent_id] = source_run.agent_artifact_dir(agent_id)
    return dirs


class _ResumeLinkUnknownError(Exception):
    """The records cannot say whether the run being resumed was itself a resume."""


async def _source_run_resumed_from(source_run: RunDir, session_id: object) -> str | None:
    """The run or session that the run being resumed itself resumed, or None when it resumed none.

    run.json names the run for a resume made since runs recorded that link; before that,
    only the session row's node_metadata named the session.

    Raises:
        _ResumeLinkUnknownError: run.json does not name the link and the session row cannot
            answer: the checkpoint names no session, there is no state store, the store
            cannot be read, or it holds no row for the session. None of these says the
            run was not a resume.
    """
    with contextlib.suppress(OSError, UnicodeError, json.JSONDecodeError, AttributeError):
        recorded = source_run.read_manifest().get("resumed_from_run")
        if isinstance(recorded, str) and recorded:
            return recorded
    if not isinstance(session_id, str) or not session_id:
        raise _ResumeLinkUnknownError("its checkpoint names no session")
    from lionhub.state.db import StateDB, read_only_open_supported, state_db_known_absent

    if state_db_known_absent():
        raise _ResumeLinkUnknownError("there is no state store to read its session record from")
    try:
        async with StateDB(readonly=read_only_open_supported()) as db:
            row = await db.get_session(session_id)
    except Exception as exc:  # noqa: BLE001 - any failure leaves the question open
        raise _ResumeLinkUnknownError(
            f"its session record could not be read from the state store "
            f"({type(exc).__name__}: {exc})"
        ) from exc
    if row is None:
        raise _ResumeLinkUnknownError(
            f"the state store holds no record of its session {session_id}"
        )
    node_metadata = row.get("node_metadata")
    earlier = node_metadata.get("resumed_from") if isinstance(node_metadata, dict) else None
    return earlier if isinstance(earlier, str) and earlier else None


async def _refuse_an_unrecorded_resume_chain(
    checkpoint: dict[str, Any], source_run: RunDir | None
) -> None:
    """Refuse a resume that cannot tell which run holds a completed op's files.

    A checkpoint entry with no recorded directory was written before ops recorded one,
    and _prior_artifact_dirs then takes the run being resumed as the run that wrote the
    op. When that run was itself a resume it carried the op over without running it,
    so the op's files are in an earlier run and its own directory for the op holds
    none of them. The workers downstream would read nothing, so the resume is refused.
    It is refused too when the records cannot say whether that run was a resume.
    """
    if source_run is None:
        return
    ops = checkpoint.get("ops")
    unrecorded = sorted(
        agent_id
        for agent_id, entry in (ops.items() if isinstance(ops, dict) else ())
        if isinstance(entry, dict)
        and entry.get("status") == "completed"
        and not (isinstance(entry.get("artifact_dir"), str) and entry["artifact_dir"])
    )
    if not unrecorded:
        return
    try:
        earlier = await _source_run_resumed_from(source_run, checkpoint.get("session_id"))
    except _ResumeLinkUnknownError as unknown:
        raise FlowResumeError(
            f"Resume refused: the checkpoint of run {source_run.run_id} does not record where "
            f"operation(s) {', '.join(unrecorded)} wrote their files, and whether that run was "
            f"itself a resume cannot be told: {unknown}. If it was, an earlier run holds those "
            "files. Start a fresh run."
        ) from unknown
    if earlier is None:
        return
    raise FlowResumeError(
        f"Resume refused: run {source_run.run_id} was itself a resume of {earlier}, and its "
        f"checkpoint does not record where operation(s) {', '.join(unrecorded)} wrote their "
        "files, which an earlier run holds. Start a fresh run."
    )


def _upstream_note(
    run,
    agent_ids: list[str],
    deps: list[int],
    prior_artifact_dirs: dict[str, Path],
    *,
    will_run: bool,
    without_dir: frozenset[str] | set[str] = frozenset(),
) -> str:
    """The upstream-deps pointer for one worker's artifact instructions.

    An upstream op an earlier run completed is pointed at that run's directory, named
    read-only in the worker's prompt. When the worker will run and such a directory is gone, the
    resume is refused here, before any worker starts, rather than handing over a
    directory that holds nothing. An upstream op in *without_dir* keeps no files (a
    repaired item's selector or loop node, a flow node's controller), so it is neither
    pointed at nor required.
    """
    parts = []
    earlier = False
    for j in deps:
        dep_id = agent_ids[j]
        if dep_id in without_dir:
            continue
        prior = prior_artifact_dirs.get(dep_id)
        if prior is None:
            parts.append(f"step {j + 1} ({dep_id}): {run.agent_artifact_dir(dep_id)}/")
            continue
        if will_run and not prior.is_dir():
            raise FlowResumeError(
                f"Resume refused: operation {dep_id} completed in an earlier run, but its "
                f"artifact directory {prior} is missing, so the operations that read its "
                "files cannot run. Restore that directory or start a fresh run."
            )
        earlier = True
        parts.append(f"step {j + 1} ({dep_id}): {prior}/ (earlier run, read-only)")
    if not parts:
        return ""
    note = f" Upstream deps: {'; '.join(parts)}."
    if earlier:
        note += (
            " A directory marked earlier run holds files an earlier run of this flow wrote;"
            " read them there and do not change them. Write your own files only in your"
            " artifact directory."
        )
    return note


def _refuse_changed_upstream_dirs(
    agent_ids: list[str],
    dep_indices: list[list[int]],
    prior_artifact_dirs: dict[str, Path],
    checkpoint_ops: dict[str, Any],
    *,
    without_dir: frozenset[str] | set[str] = frozenset(),
    commands: list[Any] | None = None,
) -> list[str]:
    """Refuse a resume whose earlier-run directory changed since its operation completed.

    An op's artifact directory is digested when the op completes in the run that runs it,
    and the response file the run writes there once the graph ends is digested on its own.
    For each upstream op an earlier run completed whose files a worker that will run reads,
    both are taken again here, before any worker starts. A difference refuses the resume
    with the operation and the directory named: a file there was changed, added or removed
    since. A response file found where the run recorded writing none is refused too, since
    nothing the run wrote put it there. A command node's directory holds no response file of
    the run's, so all of it is in its one digest. A directory that is gone is left to
    :func:`_upstream_note`, which refuses it, and an op in *without_dir* keeps no files.

    Returns, sorted, the ops whose entry holds no digest (a checkpoint written before ops
    recorded one); their directories are not checked. The digests stop an accident, and a
    worker that changes only artifact directories. A worker that can also rewrite the run's
    checkpoint can rewrite the digests with it.
    """
    commands = commands or [None] * len(agent_ids)
    read: dict[str, int] = {}
    for i, deps in enumerate(dep_indices):
        if agent_ids[i] in prior_artifact_dirs:
            continue
        for j in deps:
            dep_id = agent_ids[j]
            if dep_id in prior_artifact_dirs and dep_id not in without_dir:
                read.setdefault(dep_id, j)
    unchecked: list[str] = []
    for dep_id in sorted(read):
        directory = prior_artifact_dirs[dep_id]
        if not directory.is_dir():
            continue
        entry = checkpoint_ops.get(dep_id)
        entry = entry if isinstance(entry, dict) else {}
        if FILES_SHA256_KEY not in entry:
            unchecked.append(dep_id)
            continue
        response = None if commands[read[dep_id]] is not None else _response_file(dep_id)
        if artifact_dir_digest(directory, skip=response) != entry[FILES_SHA256_KEY]:
            raise FlowResumeError(
                f"Resume refused: operation {dep_id} completed in an earlier run, but its "
                f"artifact directory {directory} no longer holds what it held when the "
                "operation completed: a file there was changed, added or removed since. "
                "Restore that directory or start a fresh run."
            )
        if response is None:
            continue
        found = file_digest(directory, response)
        recorded = entry.get(RESPONSE_SHA256_KEY)
        if recorded is None and found is not None:
            raise FlowResumeError(
                f"Resume refused: operation {dep_id} completed in an earlier run, and its "
                f"artifact directory {directory} holds a response file {response} that the "
                "run did not record writing. Remove that file, restore the directory or "
                "start a fresh run."
            )
        if recorded is not None and found != recorded:
            raise FlowResumeError(
                f"Resume refused: operation {dep_id} completed in an earlier run, but the "
                f"response file {response} the run wrote in its artifact directory "
                f"{directory} was changed or removed since. Restore that directory or start "
                "a fresh run."
            )
    return unchecked


# ── Control poller (ADR-0069 D1–D3: session-control transport) ──────────────
# `li o ctl pause|resume|msg` enqueues a session_controls row from a separate
# process; this poller is the only consumer, verb-specific apply/stamp order.

_CONTROL_POLL_INTERVAL = 2.0

# Sentinel: apply ran but no finalize write landed. The poller must stop the
# tick here rather than let later controls overtake it in the DB.
_CONTROL_UNSTAMPED = "unstamped"

# ── Escalation mirror linking — attributes an escalated leg's CLI transcript
# back to this run instead of leaving it an unlinked, misattributed session.
# The transcript mirror may run in another process and lag behind this run's
# own completion, so the link write gets a few bounded retries rather than
# firing once and giving up.
_ESCALATION_LINK_RETRIES = 5
_ESCALATION_LINK_RETRY_INTERVAL = 1.0

# The grace period of a bounded drain of observer writes: added to the budget of a write that
# has one of its own, the whole budget of one that has none (segment and control-log
# metadata), and how long the writes it then cancels get to unwind.
_DRAIN_GRACE_SECONDS = 2.0
# How often, within that grace period, the drain repeats its cancel to an escalation link still
# running. A link that catches one cancellation unwinds on a later one, as it did when an expired
# cancel scope cancelled it again on every delivery, rather than being abandoned. The other writes
# are store writes, which need only one cancel: they unwind once the statement in flight returns.
# So they get that one and then the grace period; a further cancel would land in their cleanup,
# where, on a store that does not finish a write cancelled more than once, it can leave the
# write's pooled connection checked out. One cancelled while it holds SQLite's write lock can
# leave that lock held after it has unwound, until a full cyclic garbage collection runs
# (dropping the task is not enough), and writes after it wait out the busy timeout, then fail.
_DRAIN_RECANCEL_SECONDS = 0.1

# ── Team lifecycle (done-signal / wakeup rounds / quiescence) ───────────────
# Driven by ReactiveExecutor's on_op_complete hook, not a poll loop (which
# would race the executor's task-group teardown) — see TeamLifecycleCoordinator.


async def _persist_applied_control_phase(db, session_id: str, phase: str) -> None:
    """Retry one failed phase write without replaying the executor action."""
    for attempt in range(2):
        try:
            await db.update_session(session_id, current_phase=phase)
            return
        except Exception as exc:  # noqa: BLE001 — phase telemetry stays best-effort
            if attempt:
                logger.debug("control phase write failed after retry: %s", exc)


async def _apply_session_control(db, executor, row: dict) -> str | None:
    """Apply one session_controls row against *executor*. Returns the
    finalize result, or None if left untouched (mid-apply from a prior
    poller crash). Never raises — failures are recorded as rejected."""
    control_id = row["id"]
    verb = row["verb"]
    # Set only once this poller has actually claimed the row. Every finalize
    # below passes it, so a write from this function can never land on an
    # outcome somebody else recorded while the apply was in flight — including
    # a hand resolution, which is the one outcome here that nothing can rebuild.
    # It stays None for the idempotent verbs, which take no claim and want the
    # unconditional write.
    claim: str | None = None
    try:
        if verb == "pause":
            executor.pause()
            await _persist_applied_control_phase(db, row["session_id"], "paused")
            return await _finalize_applied(db, control_id)

        if verb == "resume":
            executor.resume()
            await _persist_applied_control_phase(db, row["session_id"], "executing")
            return await _finalize_applied(db, control_id)

        if verb == "message":
            if str(row.get("result") or "").startswith("applying"):
                # A consumer stamped this row and did not finish; leave it
                # untouched — re-attempting could double-inject the message.
                # Prefix rather than equality because a claim may name its
                # owner ('applying:<run id>'), and an equality check would stop
                # recognising exactly the claims that identify who holds them.
                return None
            claim = await db.mark_session_control_applying(control_id)
            if claim is None:
                # The row above said unclaimed; this says it is claimed now.
                # Only the stamp that actually wrote may go on to inject, since
                # the losing side proceeding is the double-injection the check
                # above exists to prevent, arrived at by a different route.
                return None

            from lionagi.operations.node import Operation as _Operation  # noqa: PLC0415
            from lionagi.protocols.types import EventStatus as _EventStatus  # noqa: PLC0415

            has_pending_op = any(
                isinstance(node, _Operation) and node.execution.status == _EventStatus.PENDING
                for node in executor.graph.internal_nodes.values()
            )
            if not has_pending_op:
                result = "rejected:no-pending-ops"
                if not await db.finalize_session_control(
                    control_id, result=result, expect_claim=claim
                ):
                    return None
                return result

            from lionagi.libs.nested import deep_update  # noqa: PLC0415

            payload = row.get("payload") or {}
            existing = executor.context.content.get("operator_messages", [])
            entry = {"ts": time.time(), "text": payload.get("text", "")}
            deep_update(executor.context.content, {"operator_messages": [*existing, entry]})
            return await _finalize_applied(db, control_id, claim)

        # 'stop' is schema-reserved for a later slice (checkpoint writer);
        # reject other verbs loudly instead of polling them forever.
        result = f"rejected:unsupported-verb:{verb}"
        await db.finalize_session_control(control_id, result=result, expect_claim=claim)
        return result
    except Exception as exc:  # noqa: BLE001 — the poller must never crash the run
        result = f"rejected:error:{exc}"[:500]
        logger.warning("control %s (%s) failed to apply: %s", control_id, verb, exc)
        try:
            if not await db.finalize_session_control(control_id, result=result, expect_claim=claim):
                # The claim moved while this apply was failing, so the row
                # already carries somebody else's outcome. Recording our error
                # over it would replace a settled answer with a worse one.
                return None
        except Exception:  # noqa: BLE001
            # Still pending: signal the poller to end the tick so a later
            # control isn't overtaken by this one re-applying next tick.
            return _CONTROL_UNSTAMPED
        return result


async def _finalize_applied(db, control_id: str, claim: str | None = None) -> str | None:
    """Stamp 'applied' after a successful apply; on finalize failure, retry
    once then return the unstamped sentinel for the next poller tick.

    Returns None when *claim* is given and the row no longer carries it: the
    apply happened, but somebody else has since recorded the outcome, and
    theirs stands. Callers read None as "left untouched by us"."""
    for _ in range(2):
        try:
            if await db.finalize_session_control(control_id, result="applied", expect_claim=claim):
                return "applied"
            return None
        except Exception as exc:  # noqa: BLE001 — the poller must never crash the run
            logger.warning("control %s applied but finalize failed: %s", control_id, exc)
    return _CONTROL_UNSTAMPED


_BUDGET_PREAMBLE_TEMPLATE = """\
[BUDGET]
You are op {op_index} of {num_ops} in this flow. Your share of the total \
budget is approximately {seconds} seconds (until {deadline_iso} UTC).
- Pace your reasoning accordingly.
- Prefer "good enough by the deadline" over "ideal but late".
- If you find yourself >70% through your budget and still in research, \
switch to writing the deliverable with what you have.
- Recording what you learned is part of finishing, not research. Memory and \
knowledge-base writes cost seconds, so the rule above is never a reason to \
skip them.
- You can check the current time: `date -Iseconds`.
[/BUDGET]

"""


def critical_path_depth(dep_indices: list[list[int]]) -> int:
    """Longest dependency chain in the plan, in ops — a lower bound on wall
    clock, not the bound `max_sequential_depth` computes. See
    ``docs/internals/cli.md`` (`flow.py` — dividing a time budget across a
    DAG). Dependencies point only backwards, so a single forward pass
    suffices; an out-of-range entry is ignored rather than raising.
    """
    if not dep_indices:
        return 0
    depths = [1] * len(dep_indices)
    for i, deps in enumerate(dep_indices):
        for j in deps:
            if 0 <= j < i:
                depths[i] = max(depths[i], depths[j] + 1)
    return max(depths)


def max_sequential_depth(dep_indices: list[list[int]], num_ops: int, max_concurrent: int) -> int:
    """The most ops that can end up running one after another.

    An upper bound, not an estimate — the error must undercount never, since
    undercounting hands every op more time than the flow can afford. See
    ``docs/internals/cli.md`` (`flow.py` — dividing a time budget across a
    DAG) for why a simulated schedule is wrong and how the two forcing
    mechanisms (dependencies, capacity) combine.

    `max_concurrent <= 0` means unbounded, matching how the executor reads
    it. A plan whose dependency data does not describe its ops gets
    `num_ops` (assume nothing overlaps).
    """
    if num_ops <= 0:
        return 0
    if len(dep_indices) != num_ops:
        return num_ops
    conc = max_concurrent if max_concurrent > 0 else num_ops

    # Unbounded capacity: each pass clears one level of the dependency graph,
    # so the pass count is exactly the longest chain.
    if conc >= num_ops:
        return critical_path_depth(dep_indices) or num_ops

    # Worse of: the dependency chain, and capacity's forced remainder
    # (num_ops - conc + 1), capped at the everything-serializes case.
    return min(num_ops, max(critical_path_depth(dep_indices), num_ops - conc + 1))


def op_budget_share(
    total_budget: int,
    dep_indices: list[list[int]],
    num_ops: int,
    max_concurrent: int = 0,
) -> int:
    """Seconds to offer one op out of the flow's total budget.

    Divided by how many ops can run in sequence rather than how many there are —
    see `max_sequential_depth`, which is where the subtlety lives.
    """
    divisor = max_sequential_depth(dep_indices, num_ops, max_concurrent)
    if divisor <= 0:
        return total_budget
    return int(total_budget / divisor)


def _build_budget_preambles(
    total_budget: int | None,
    dep_indices: list[list[int]],
    num_ops: int,
    max_concurrent: int,
    deadline_epoch: float | None,
) -> dict[int, str]:
    """The per-op budget preambles for one flow, keyed by op index.

    `deadline_epoch` is an instant the caller captured when the run's clock
    started, not a duration to add to now, and is deliberately not defaulted
    (see ``docs/internals/cli.md`` — the obvious `now + total_budget`
    fallback is silently wrong). Missing it means no preamble at all.
    """
    if total_budget and num_ops > 0 and deadline_epoch is None:
        _warn(
            "flow has a total budget but no recorded deadline instant; "
            "its ops will be given no budget guidance"
        )
    if not total_budget or num_ops <= 0 or deadline_epoch is None:
        return {}
    share = op_budget_share(total_budget, dep_indices, num_ops, max_concurrent)
    return {
        i: _format_budget_preamble(
            op_index=i + 1,
            num_ops=num_ops,
            op_budget_seconds=share,
            deadline_epoch=deadline_epoch,
        )
        for i in range(num_ops)
    }


def _format_budget_preamble(
    op_index: int,
    num_ops: int,
    op_budget_seconds: int,
    deadline_epoch: float,
) -> str:
    deadline_dt = coerce_created_at(deadline_epoch)
    deadline_iso = deadline_dt.strftime("%Y-%m-%dT%H:%M:%S")
    return _BUDGET_PREAMBLE_TEMPLATE.format(
        op_index=op_index,
        num_ops=num_ops,
        seconds=op_budget_seconds,
        deadline_iso=deadline_iso,
    )


async def _resolve_invocation_terminal_flow(
    invocation_id: str,
    *,
    fallback_status: str,
) -> tuple[str, str, str, list[dict], dict]:
    from lionhub.orchestration._invocation_terminal import (
        _child_evidence_refs,
        _child_outcome,
        _inspect_child_sessions,
    )
    from lionhub.state.db import StateDB
    from lionhub.state.reasons import RunReasons

    async with StateDB() as db:
        sessions = await db.list_sessions_for_invocation(invocation_id)
        status, evidence_refs, metadata = _inspect_child_sessions(sessions)

        if status == "completed":
            # These reasons can qualify a clean completion in this order.
            for reason, evidence_key, summary in (
                (
                    RunReasons.COMPLETED_SPAWN_REFUSED,
                    "spawn_refused_session_ids",
                    "Flow completed, but at least one child session refused "
                    "reactively requested work because its spawn capacity "
                    "was exhausted.",
                ),
                (
                    RunReasons.COMPLETED_GATE_REJECTED,
                    "gate_rejected_session_ids",
                    "Flow completed successfully, but a gate rejected "
                    "mid-DAG in at least one child session and its "
                    "dependent subtree was short-circuited instead of "
                    "running against the rejected baseline.",
                ),
                (
                    RunReasons.COMPLETED_FINALIZE_ERROR,
                    "finalize_error_session_ids",
                    "Flow completed successfully, but at least one child "
                    "session recorded a non-output finalize error (a "
                    "best-effort teardown step failed after that "
                    "child's own DAG already produced its result).",
                ),
            ):
                matching = [
                    session
                    for session in sessions
                    if str(session.get("status_reason_code") or "") == reason
                ]
                if matching:
                    matched_evidence = _child_evidence_refs(matching)
                    metadata[evidence_key] = [ref["id"] for ref in matched_evidence]
                    return ("completed", reason, summary, matched_evidence, metadata)

        if status == "aborted":
            outcome = (
                "aborted",
                RunReasons.CANCELLED_SIGINT,
                "Flow was aborted because at least one child session was aborted (SIGINT).",
            )
        elif status is not None:
            outcome = _child_outcome(status, "Flow")
        elif metadata["child_statuses"] and fallback_status == "completed":
            # A clean flow exit doesn't establish completion of an unfinished child.
            outcome = (
                "completed_empty",
                RunReasons.COMPLETED_EMPTY_NO_EVIDENCE,
                "Flow exited cleanly while at least one child session had not "
                "reached a terminal status; the flow's exit is not evidence that "
                "the child's work finished.",
            )
        elif fallback_status == "completed":
            outcome = ("completed", RunReasons.COMPLETED_OK, "Flow completed successfully.")
        elif fallback_status == "timed_out":
            outcome = (
                "timed_out",
                RunReasons.TIMED_OUT_DEADLINE,
                "Flow exceeded its configured timeout.",
            )
        elif fallback_status == "aborted":
            outcome = (
                "aborted",
                RunReasons.CANCELLED_SIGINT,
                "Flow was aborted by the user (SIGINT).",
            )
        elif fallback_status == "cancelled":
            outcome = (
                "cancelled",
                RunReasons.CANCELLED_SYSTEM,
                "Flow was cancelled by the runtime.",
            )
        else:
            outcome = ("failed", RunReasons.FAILED_EXCEPTION, "Flow failed.")
        return (*outcome, evidence_refs, metadata)


def _fallback_notify_reason(status: str) -> str:
    """Reason code for a best-effort terminal-notify envelope emitted when
    invocation finalization itself raised before resolving a reason (see
    `_run_flow`'s finally block) -- *status* here is the flow's own
    already-computed terminal status, not a value read back from the
    (never-committed) invocation row.

    The mapping deliberately matches what `_resolve_invocation_terminal_flow`
    would have returned for the same status, so a consumer sees the same cause
    for the same run whether or not finalization failed. In particular an
    aborted flow is a SIGINT cancellation."""
    from lionhub.state.reasons import RunReasons

    return {
        "completed": RunReasons.COMPLETED_OK,
        "completed_empty": RunReasons.COMPLETED_EMPTY_NO_EVIDENCE,
        "failed": RunReasons.FAILED_EXCEPTION,
        "timed_out": RunReasons.TIMED_OUT_DEADLINE,
        "aborted": RunReasons.CANCELLED_SIGINT,
        "cancelled": RunReasons.CANCELLED_SYSTEM,
    }.get(status, RunReasons.FAILED_EXCEPTION)


def _parse_reactive(spec: str | None) -> tuple[bool, set[str] | None]:
    """Parse --reactive into (reactive, spawn_roles)."""
    s = (spec or "all").strip().lower()
    if s in ("off", "none", "false", "no", "0"):
        return False, set()
    if s in ("all", "on", "true", "yes", "1", ""):
        return True, None
    roles = {r.strip() for r in spec.split(",") if r.strip()}
    return (True, roles) if roles else (True, None)


def _remaining_spawn_capacity(
    max_ops: int, planned_count: int, restored_spawn_count: int = 0
) -> int:
    """Return the remaining reactive-spawn budget for this execution attempt."""
    initial_capacity = max_ops - planned_count if max_ops > 0 else 20
    return max(0, initial_capacity - restored_spawn_count)


def _flow_header_fn(w: dict, i: int, n: int) -> list[str]:
    deps = w.get("depends_on") or []
    dep_str = f"  deps: {', '.join(deps)}" if deps else ""
    tag = "  [spawned]" if w.get("spawned") else ""
    status = w.get("status", "completed")
    if status != "completed":
        tag += f"  [{status}]"
    return [f"  {w['id']} ({w['name']}){tag}  [{w['model']}]{dep_str}"]


# ── Phase data containers ─────────────────────────────────────────────────────


@dataclass
class _PlanResult:
    """Planning output: resolved assignments and per-agent metadata."""

    assignments: list
    agent_ids: list[str]
    dep_indices: list[list[int]]
    pool: list[str]
    budget_preambles: dict[int, str]
    # Per assignment, the model, effort and workload its written graph node sets (H7).
    node_settings: list[dict[str, str]] = field(default_factory=list)
    # 2 for a version 2 written graph's run; its nodes then need every named node to have
    # completed and share no context (ADR-0069 Amendment 6 H2), and each node's start and
    # end are written to the checkpoint before it or a dependent runs (H9).
    graph_version: int | None = None
    # Per assignment, a command node's approval record, and None for an agent node (H3).
    node_commands: list[dict | None] = field(default_factory=list)
    # Per assignment, the expansion record of a written graph holding a flow node (H4, H9):
    # the node's scope and identity, the nodes it receives by their id in its file, its
    # scope's inputs and, for a scope controller, what it reports on. None for every node of
    # any other plan, whose nodes run as before.
    node_entries: list[dict | None] = field(default_factory=list)


@dataclass
class _DagState:
    """Graph construction output: wired builder nodes and worker metadata."""

    node_ids: list[str]
    known_nodes: set[str]
    deps_by_node: dict[str, list[str]]
    reactive: bool
    spawn_roles: set[str] | None
    role_base: dict[str, object]
    worker_models: list[str]
    max_spawn: int | None = None
    op_segments: list[dict] = field(default_factory=list)
    # role → its resolved artifact_defaults (profile first, else casts Role),
    # cached once per role in _build_dag so _execute_dag can register the same
    # contract for a reactively spawned node run under that role — spawned
    # nodes don't exist yet at DAG-build time so can't be folded in there.
    role_artifact_defaults: dict[str, dict | None] = field(default_factory=dict)
    # agent_id → its own worker branch (role_base is one-per-role and can't
    # address a specific named instance for team-lifecycle wakeup rounds)
    # and agent_id → messenger-bound, so a round-injected node mirrors its
    # planned leg's actions= wiring. Populated in _build_dag's per-leg loop.
    worker_branches: dict[str, object] = field(default_factory=dict)
    messenger_bound: dict[str, bool] = field(default_factory=dict)
    contained_worker_profiles: dict[str, str] = field(default_factory=dict)
    # agent_id → the earlier run's directory for each op a resumed checkpoint
    # completed; the op's checkpoint entry keeps naming it on every later resume.
    prior_artifact_dirs: dict[str, Path] = field(default_factory=dict)
    # A retry can leave no children to restore. None means no filtering was needed.
    retry_spawns: list[dict] | None = field(default=None, init=False, repr=False)
    replacements: dict = field(default_factory=dict, init=False, repr=False)
    spawn_sources: list = field(default_factory=list, init=False, repr=False)


@dataclass
class _ExecResult:
    """Execution output: collected agent responses and spawn count."""

    agent_results: list[dict]
    n_spawned: int
    t_exec_elapsed: float
    escalated_agent_ids: list[str] = field(default_factory=list)
    engine_run: Any | None = field(default=None, repr=False)
    # Op ids the checkpoint observer must ignore. The observer is registered
    # on the engine run, which later phases reuse, so it also sees nodes that
    # did not exist when it was built. A phase that adds such a node declares
    # it here before running. Named as what to SKIP rather than a set of
    # nodes to accept: an accept-list is a closed description of the graph
    # taken before the graph stopped changing, so anything arriving later is
    # misclassified by default, which is the failure this carries.
    checkpoint_skip_ids: set[str] = field(default_factory=set, repr=False)
    # The execution engine's lifecycle observers remain attached when the
    # same engine run is reused for synthesis.  Their async persistence work
    # therefore has two production boundaries to drain: once after the worker
    # DAG, and once after the later synthesis pass.  This callable closes over
    # the observer-owned task queues and is intentionally absent on synthetic
    # test results that never installed those observers.
    drain_observer_writes: Any | None = field(default=None, repr=False)


# ── Phase 1: build DAG ────────────────────────────────────────────────────────


def _deps_from_built_graph(builder, label_by_node: dict[str, str]) -> dict[str, list[str]]:
    """Read each node's incoming edges out of the graph the executor walks.

    Reads the graph itself, not the planner's declared deps, so the reported
    structure and the executed one are the same object — a re-derivation from
    what was declared could silently drift from what the builder actually
    wired. `label_by_node` names plan-time nodes by their 1-based ordinal; a
    head outside it (a node with no plan ordinal, spawned after plan time) is
    named by its stamped `spawn_id`, falling back to the raw node id so an
    edge is never dropped for want of a name.
    """
    graph = builder.get_graph()
    nodes = getattr(graph, "internal_nodes", None)
    mapping = getattr(graph, "node_edge_mapping", None) or {}

    def _name(head_id: str) -> str:
        known = label_by_node.get(head_id)
        if known is not None:
            return known
        node = nodes.get(head_id) if nodes is not None else None
        stamped = node.metadata.get("spawn_id") if node is not None else None
        return stamped or head_id

    deps: dict[str, list[str]] = {}
    for node_id, slots in mapping.items():
        names: list[str] = []
        for head_id in (slots.get("in") or {}).values():
            name = _name(str(head_id))
            if name not in names:
                names.append(name)
        deps[str(node_id)] = names
    return deps


_FLOW_COMMAND_OPERATION = "flow_command"


def _valid_workspace_record(record: Any) -> bool:
    """Whether *record* has the shape :func:`make_workspace` gives, as a checkpoint must."""
    return (
        isinstance(record, dict)
        and set(record) == {"path", "device", "inode"}
        and isinstance(record["path"], str)
        and Path(record["path"]).is_absolute()
        and type(record["device"]) is int
        and type(record["inode"]) is int
    )


# The reasons an item workspace failure records (ADR-0069 Amendment 6 H6).
_WORKSPACE_FAILURES = ("workspace.create_failed", "seed.changed")


def _valid_workspace_failure(record: Any) -> bool:
    """Whether *record* is an item workspace failure, as :func:`_scope_workspace` records one:
    its reason and message, and the workspace when it was made before the failure."""
    return (
        isinstance(record, dict)
        and set(record) in ({"error", "message"}, {"error", "message", "workspace"})
        and record["error"] in _WORKSPACE_FAILURES
        and isinstance(record["message"], str)
        and ("workspace" not in record or _valid_workspace_record(record["workspace"]))
    )


def _valid_scope(scope: Any) -> bool:
    if not isinstance(scope, str):
        return False
    try:
        scope_workspace_path(Path("/"), scope)
    except ValueError:
        return False
    return True


def _valid_strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(each, str) for each in value)


def _valid_exit_codes(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(type(code) is int and 1 <= code <= 255 for code in value)
    )


def _positive(value: Any) -> bool:
    return type(value) is int and value >= 1


def _valid_phase(phase: Any) -> bool:
    return (
        isinstance(phase, dict)
        and {"phase", "nodes", "output"}
        <= set(phase)
        <= {"phase", "nodes", "output", "attempt", "selector"}
        and isinstance(phase["phase"], str)
        and phase["phase"][:1] in ("G", "R")
        and _valid_strings(phase["nodes"])
        and isinstance(phase["output"], str)
        and ("attempt" not in phase or _positive(phase["attempt"]))
        and ("selector" not in phase or isinstance(phase["selector"], str))
    )


# What a node of a repaired item adds to its plan entry, and the shape of each (H5).
_EXPANSION_EXTRA_KEYS: dict[str, Any] = {
    "controller": lambda value: isinstance(value, dict),
    "verdict": lambda value: (
        isinstance(value, dict)
        and set(value) == {"reject_exit_codes"}
        and _valid_exit_codes(value["reject_exit_codes"])
    ),
    "repair": lambda value: (
        isinstance(value, dict)
        and set(value) == {"attempt", "max_attempts", "check"}
        and _positive(value["attempt"])
        and _positive(value["max_attempts"])
        and isinstance(value["check"], str)
    ),
    "selector": lambda value: (
        isinstance(value, dict) and set(value) == {"check"} and isinstance(value["check"], str)
    ),
    "loop": lambda value: (
        isinstance(value, dict)
        and set(value) == {"max_attempts", "reject_exit_codes", "waits", "phases"}
        and _positive(value["max_attempts"])
        and _valid_exit_codes(value["reject_exit_codes"])
        and _valid_strings(value["waits"])
        and isinstance(value["phases"], list)
        and bool(value["phases"])
        and all(_valid_phase(phase) for phase in value["phases"])
    ),
}


def _valid_expansion(record: Any) -> bool:
    """Whether *record* has the shape a plan entry's ``expansion`` has (H4, H9), each scope
    in it naming directories one id segment at a time."""
    keys = {"identity", "scope", "receives", "inputs"}
    if not isinstance(record, dict) or not keys <= set(record) <= keys | set(_EXPANSION_EXTRA_KEYS):
        return False
    if not all(_EXPANSION_EXTRA_KEYS[key](record[key]) for key in set(record) - keys):
        return False
    receives = record["receives"]
    if not (
        isinstance(record["identity"], dict)
        and _valid_scope(record["scope"])
        and isinstance(receives, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in receives.items())
        and (record["inputs"] is None or isinstance(record["inputs"], dict))
    ):
        return False
    if "controller" not in record:
        return True
    controller = record["controller"]
    item_keys = {"scope", "needs", "waits", "nodes", "output"}
    keys = {"flow", "waits", "items"}
    # A repaired item names its loop node (H5).
    loop_item_keys = item_keys | {"loop"}
    return (
        isinstance(controller, dict)
        and set(controller) in (keys, keys | {"seed"})
        and ("seed" not in controller or valid_seed_record(controller["seed"]))
        and isinstance(controller["flow"], str)
        and _valid_strings(controller["waits"])
        and isinstance(controller["items"], dict)
        and all(
            isinstance(item, dict)
            and set(item) in (item_keys, loop_item_keys)
            and ("loop" not in item or isinstance(item["loop"], str))
            and _valid_scope(item["scope"])
            and _valid_strings(item["needs"])
            and _valid_strings(item["waits"])
            and _valid_strings(item["nodes"])
            and isinstance(item["output"], str)
            for item in controller["items"].values()
        )
    )


def _seed_listings(
    env: OrchestrationEnv,
    node_entries: list[dict[str, Any] | None],
    fresh: GraphSource | None,
    source_run: RunDir | None,
) -> dict[str, Any]:
    """Each seed listing the flow nodes of *node_entries* name, by its sha256 (H6).

    A new run (*fresh* is its checked graph) keeps each listing its graph's flow nodes took
    in the run directory, under the digest the plan entry carries. A resume reads each back
    from the directory of the run it resumes, checked against that digest and the seed's
    path, and is refused when one is missing or differs; it then keeps the listing in its
    own run directory, which a resume of it reads.
    """
    records = [
        entry["controller"]["seed"]
        for entry in node_entries
        if entry is not None and "seed" in entry.get("controller", {})
    ]
    if not records:
        return {}
    root = (source_run or env.run).state_root
    listings: dict[str, Any] = {}
    if fresh is not None:
        for source in fresh.all_sources():
            for listing in source.seeds.values():
                try:
                    write_seed_listing(root, listing)
                except (OSError, WorkspaceFileError) as exc:
                    raise FlowPlanError(
                        f"the listing of the seed {listing['path']!r} cannot be kept in the "
                        f"run directory: {exc}"
                    ) from None
                listings[seed_listing_record(listing)["sha256"]] = listing
        return listings
    for record in records:
        try:
            listing = read_seed_listing(root, record)
        except WorkspaceFileError as exc:
            raise FlowResumeError(f"Cannot resume this written-graph run: {exc}") from None
        # A resume is a run of its own: it keeps the listing in its own directory, so a
        # resume of it reads the listing from there.
        try:
            write_seed_listing(env.run.state_root, listing)
        except (OSError, WorkspaceFileError) as exc:
            raise FlowResumeError(
                f"Cannot resume this written-graph run: the listing of the seed "
                f"{listing['path']!r} cannot be kept in the run directory: {exc}"
            ) from None
        listings[record["sha256"]] = listing
    return listings


# The checkpoint config key holding a written graph's top-level workspace record (H6).
COMMAND_WORKSPACE_KEY = "command_workspace"


def _command_operation(env: OrchestrationEnv):
    """The session operation a command node runs as (ADR-0069 Amendment 6 H3).

    It reads the results of the nodes the command names out of the context the executor
    gives it, takes the execution number the node's ``started`` transition wrote, and writes
    the process group to the checkpoint once the command has started. A result other than
    ``completed`` fails the node and is kept as its result (H2). The node's artifacts are
    collected before it ends (:func:`_with_artifacts`).
    """
    from lionagi._errors import ConfigurationError
    from lionagi.operations.flow import _ResultKeptError
    from lionhub.agent.child_sandbox import configured_deny_read
    from lionhub.orchestration.flow.command import not_run_result, run_command_node

    async def run_command_op(
        *,
        command_node: str,
        command: dict[str, Any],
        needs: dict[str, str],
        context: Any = None,
        scope: str = "",
        inputs: dict[str, Any] | None = None,
        verdict: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        results: dict[str, Any] = {}
        if isinstance(context, dict):
            for op_id, name in needs.items():
                if f"{op_id}_result" in context:
                    results[name] = context[f"{op_id}_result"]
        writer: CheckpointWriter | None = getattr(env, "command_checkpoint", None)
        entry = (writer.ops.get(command_node) if writer is not None else None) or {}
        execution = entry["execution"] if type(entry.get("execution")) is int else 1
        # A repair's inputs were filled when it started and kept on its entry (H5).
        if isinstance(entry.get("inputs"), dict):
            inputs = entry["inputs"]

        async def on_started(group: dict[str, Any]) -> None:
            if writer is not None:
                await writer.record_group(command_node, group)

        workspace = await _scope_workspace(env, scope)
        try:
            deny_read = configured_deny_read()
        except ConfigurationError as exc:
            result = not_run_result(command["deadline_seconds"], "command.launch_failed", str(exc))
        else:
            if "error" in workspace:
                result = not_run_result(
                    command["deadline_seconds"], workspace["error"], workspace["message"]
                )
            else:
                result = await run_command_node(
                    command,
                    node_id=command_node,
                    execution=execution,
                    results=results,
                    workspace=workspace,
                    output_dir=_make_output_dir(env, command_node),
                    executions_root=env.run.state_root / "commands",
                    deny_read=deny_read,
                    on_started=on_started,
                    inputs=inputs,
                )
        if result["status"] != "completed" and not _rejects(result, verdict):
            raise _ResultKeptError(
                f"command node {command_node!r} ended {result['status']}", result
            )
        return result

    async def flow_command(*, command_node: str, scope: str = "", **kwargs: Any) -> Any:
        return await _with_artifacts(
            env,
            command_node,
            scope,
            lambda: run_command_op(command_node=command_node, scope=scope, **kwargs),
        )

    return flow_command


def _rejects(result: dict[str, Any], verdict: dict[str, Any] | None) -> bool:
    """Whether the command *result* is a check's rejection under *verdict* (ADR-0069
    Amendment 6 H5): its process exited with a status the loop lists. A process ended by a
    signal, or never started, has no exit status. Such a result is the check's verdict, so
    its node completes with the result whole."""
    return (
        verdict is not None
        and result["status"] == "failed"
        and result.get("exit_code") in verdict["reject_exit_codes"]
    )


def _make_output_dir(env: OrchestrationEnv, node_id: str) -> Path:
    """The node's output directory, its id's segments made one owner-only directory at a
    time below the directory holding them (ADR-0069 Amendment 6 H4, H6)."""
    output_dir = env.run.agent_artifact_dir(node_id)
    segments = node_id.split("/")
    root = output_dir.parents[len(segments) - 1]
    root.mkdir(parents=True, exist_ok=True)
    return make_private_dirs(root, segments)


_FLOW_AGENT_OPERATION = "flow_agent"
_FLOW_CONTROLLER_OPERATION = "flow_controller"
_FLOW_OPERATE_OPERATION = "flow_operate"
_FLOW_SELECTOR_OPERATION = "flow_selector"
_FLOW_LOOP_OPERATION = "flow_loop"
# The plan entry keys of the nodes no worker stands behind (ADR-0069 Amendment 6 H4, H5).
_WORKERLESS_KEYS = frozenset({"controller", "selector", "loop"})

# A node of an item that ended so fails its item (ADR-0069 Amendment 6 H2, H4, H9).
_ITEM_FAILED_STATUSES = frozenset({"failed", "timed_out", "uncertain"})


def _pending_item_row(scope: str, item_id: str) -> dict[str, Any]:
    """An item's manifest row before its flow node's controller has run (ADR-0069 Amendment 6
    H8)."""
    return {
        "scope": scope,
        "item": item_id,
        "execution": 0,
        "status": "pending",
        "reason": None,
        "output": None,
        "failed": [],
        "artifacts": [],
        "artifacts_complete": True,
        "workspace": {"state": "not_created", "cleanup": "not_requested"},
    }


def _checkpoint_items(checkpoint: dict[str, Any] | None) -> dict[str, Any] | None:
    """The item rows, event outbox and manifest revision a resumed checkpoint holds (H8), as
    the checkpoint writer's fields, or None when it holds none. A record of another shape
    refuses the resume: a row is keyed by its own scope, and an event has its id, which is
    what keeps a resume from making it again."""
    keys = (ITEMS_KEY, ITEM_EVENTS_KEY, MANIFEST_REVISION_KEY)
    if checkpoint is None or not any(key in checkpoint for key in keys):
        return None
    items, events, revision = (checkpoint.get(key) for key in keys)
    if not (
        isinstance(items, dict)
        and all(
            _valid_scope(scope) and isinstance(row, dict) and row.get("scope") == scope
            for scope, row in items.items()
        )
        and isinstance(events, list)
        and all(
            isinstance(event, dict) and isinstance(event.get("event_id"), str) for event in events
        )
        and type(revision) is int
        and revision >= 0
    ):
        raise FlowResumeError("Checkpoint has an invalid item record.")
    return {"items": dict(items), "item_events": list(events), "manifest_revision": revision}


def _item_execution(
    writer: CheckpointWriter, scope: str, nodes: list[str]
) -> tuple[int, dict[str, int]]:
    """The execution of the item *scope* as the executions its *nodes* recorded stand now,
    and those executions by node (ADR-0069 Amendment 6 H8).

    An item's first execution is its nodes' latest. After that, an item whose nodes are at
    the executions its latest event recorded is still in that event's execution, and one with
    a node run since is in the next, or in its nodes' latest when that is higher: a node run
    again can leave the item's latest node unchanged, and the new execution still gets its
    own event. An item whose latest event records no node executions is in its nodes' latest.
    """
    executions: dict[str, int] = {}
    for node_id in nodes:
        entry = writer.ops.get(node_id)
        number = entry.get("execution") if isinstance(entry, dict) else None
        if type(number) is int:
            executions[node_id] = number
    latest = max(executions.values(), default=0)
    prior = next(
        (event for event in reversed(writer.item_events) if event.get("scope") == scope), None
    )
    if prior is None or "node_executions" not in prior:
        return latest, executions
    if prior["node_executions"] == executions:
        return prior["execution"], executions
    return max(latest, prior["execution"] + 1), executions


def _item_leftovers(
    env: OrchestrationEnv, writer: CheckpointWriter, scope: str, nodes: list[str]
) -> dict[str, Any]:
    """What the item *scope* left (H6): the artifacts its *nodes* left, whether no limit cut
    them, and its workspace's state, ``retained`` once it was made, even when seeding it
    failed."""
    workspace = env.scope_workspaces.get(scope)
    made = workspace is not None and ("error" not in workspace or "workspace" in workspace)
    artifacts: list[dict[str, Any]] = []
    complete = True
    for node_id in nodes:
        left, whole = _node_artifacts(env, writer, node_id)
        artifacts.extend(left)
        complete = complete and whole
    return {
        "artifacts": artifacts,
        "artifacts_complete": complete,
        "workspace": {
            "state": "retained" if made else "not_created",
            "cleanup": "not_requested",
        },
    }


def _item_event(
    env: OrchestrationEnv, row: dict[str, Any], node_executions: dict[str, int]
) -> dict[str, Any]:
    """An item's terminal event for the execution its manifest *row* records (ADR-0069
    Amendment 6 H8): the run's terminal notice payload with an ``item`` member, under an id
    every resume of that execution gives it again, the executions of the item's nodes it was
    made at, and its delivery. An event for the run's notifier is ``pending`` until its send
    ends; one for a python adapter, which is never called for an item event, is ``not_sent``,
    reason ``item_delivery_needs_exec_adapter``; without a notifier it is ``not_configured``.
    """
    from lionhub.state.lifecycle.notify_settings import (
        TerminalNoticeContext,
        build_terminal_notice_payload,
    )

    context = env.item_notice_context or TerminalNoticeContext(run_id=env.run.run_id)
    event_id = f"item:{context.run_id}:{row['scope']}:{row['execution']}"
    item = {
        "scope": row["scope"],
        "item": row["item"],
        "execution": row["execution"],
        "event_id": event_id,
    }
    if row.get("loop") is not None:
        # A repaired item's event carries its loop trace, as its row does (H5).
        item["loop"] = row["loop"]
    payload = build_terminal_notice_payload(
        status=row["status"],
        run_id=context.run_id,
        reason_code=row["reason"],
        label=context.label,
        sender=context.sender,
        cwd=context.cwd,
        output_dir=context.output_dir,
        correlation_id=context.correlation_id,
        extensions={"item": item},
    )
    sender: ItemSender | None = getattr(env, "item_sender", None)
    if sender is None:
        delivery = {"state": "not_configured"}
    elif sender.sends:
        delivery = {"state": "pending"}
    else:
        delivery = {"state": "not_sent", "reason": "item_delivery_needs_exec_adapter"}
    return {
        "event_id": event_id,
        "scope": row["scope"],
        "execution": row["execution"],
        "node_executions": dict(node_executions),
        "payload": payload,
        "delivery": delivery,
    }


def _start_item_sends(env: OrchestrationEnv, writer: CheckpointWriter, event_ids: set[str]) -> None:
    """Start sending each item event of *event_ids* through the run's notifier, when it has
    one that sends (H8). Each send records its delivery when it ends; the run waits for them
    before its own terminal notice (:func:`_settle_item_sends`)."""
    sender: ItemSender | None = getattr(env, "item_sender", None)
    if sender is None or not sender.sends:
        return
    for event in writer.item_events:
        if event["event_id"] in event_ids:
            task = _asyncio.ensure_future(_deliver_item_event(sender, writer, event))
            env.item_sends.add(task)
            task.add_done_callback(env.item_sends.discard)


async def _deliver_item_event(
    sender: ItemSender, writer: CheckpointWriter, event: dict[str, Any]
) -> None:
    """Send one item event and record its delivery. A send or a record that fails is logged
    and changes no item's or run's status (H8)."""
    try:
        delivery = await sender.send(event)
        await writer.record_delivery(event["event_id"], delivery)
    except Exception:
        logger.warning("item event %s: delivery not recorded", event["event_id"], exc_info=True)


async def _settle_item_sends(env: OrchestrationEnv, *, wait: float) -> None:
    """Wait up to *wait* seconds for the item events being sent, then end every send still
    running, each ending its adapter's process group. The record of an event whose send was
    ended stays as it was last written, never ``delivered`` (H8)."""
    sends = set(getattr(env, "item_sends", None) or ())
    if not sends:
        return
    try:
        await _asyncio.wait(sends, timeout=wait)
    finally:
        for task in sends:
            task.cancel()
        with CancelScope(shield=True):
            await _asyncio.wait(sends, timeout=_DRAIN_GRACE_SECONDS)


async def _resend_item_events(env: OrchestrationEnv, writer: CheckpointWriter) -> None:
    """Before any node of the run starts, send through the run's notifier every item event
    an earlier run recorded and did not deliver, whatever it was recorded as, and wait for
    those sends up to :data:`ITEM_DELIVERY_WAIT_SECONDS` (H8): an item's event goes out before
    its next execution starts. A run whose notifier is a python adapter is told once that its
    item events are not sent. A run with no notifier, or a python adapter, changes no record.
    """
    sender: ItemSender | None = getattr(env, "item_sender", None)
    if sender is None:
        return
    if not sender.sends:
        _warn(
            "the run's notifier is a python adapter, which is not called for an item event; "
            "each item event is recorded not_sent (item_delivery_needs_exec_adapter)"
        )
        return
    undelivered = {
        event["event_id"]
        for event in writer.item_events
        if event.get("delivery", {}).get("state") != "delivered"
    }
    _start_item_sends(env, writer, undelivered)
    await _settle_item_sends(env, wait=ITEM_DELIVERY_WAIT_SECONDS)


async def _record_cancelled_items(env: OrchestrationEnv, writer: CheckpointWriter) -> None:
    """Write each item a cancellation cut, one with a node started and not ended, as
    ``cancelled``, with its terminal event under that execution's own number, which a resume
    sends before the item runs again (H8). An item none of whose nodes started is left as it
    was."""
    rows: dict[str, dict[str, Any]] = {}
    events: list[dict[str, Any]] = []
    made_events = {event["event_id"] for event in writer.item_events}
    for scope, item_id in getattr(env, "flow_items", {}).items():
        nodes = env.scope_nodes.get(scope, [])
        if not any((writer.ops.get(node) or {}).get("status") == "started" for node in nodes):
            continue
        execution, executions = _item_execution(writer, scope, nodes)
        row = {
            "scope": scope,
            "item": item_id,
            "execution": execution,
            "status": "cancelled",
            "reason": None,
            "output": None,
            "failed": [],
            **_item_leftovers(env, writer, scope, nodes),
        }
        rows[scope] = row
        event = _item_event(env, row, executions)
        if event["event_id"] not in made_events:
            events.append(event)
    if rows:
        await writer.record_items(rows, events)
        _write_manifest(env, writer)


async def _cut_item_delivery(env: OrchestrationEnv, *, cancelled: bool) -> None:
    """A run cut short ends its item events' sends at once, and a cancelled one writes the
    items it cut as ``cancelled`` (:func:`_record_cancelled_items`), shielded from the
    cancellation in flight. A failure here is logged and never replaces the run's own."""
    with CancelScope(shield=True):
        await _settle_item_sends(env, wait=0)
        writer: CheckpointWriter | None = getattr(env, "command_checkpoint", None)
        if cancelled and writer is not None:
            try:
                await _record_cancelled_items(env, writer)
            except Exception:
                logger.warning("the items a cancellation cut were not recorded", exc_info=True)


def _write_manifest(env: OrchestrationEnv, writer: CheckpointWriter) -> None:
    """Write the run's ``child-flows.json`` from the checkpoint's item rows (H8). A write that
    fails is logged; the next one writes the whole file again from the rows."""
    try:
        write_child_flows(env.run.state_root, writer.items, writer.manifest_revision)
    except OSError:
        logger.warning("child-flows.json write failed", exc_info=True)


async def _scope_workspace(env: OrchestrationEnv, scope: str) -> dict[str, Any]:
    """The workspace record of *scope* (ADR-0069 Amendment 6 H6).

    The run's own scope (``""``) has the workspace the run made. An item's is made by the
    first of its nodes to start, under the item's lock, and written to the checkpoint before
    that node runs, so a resume finds it and never makes a second. When its flow node names
    a seed, the seed is copied in before that node runs, checked against the listing taken
    at submit (H6). A failed creation is recorded once, as ``{"error":
    "workspace.create_failed", "message": ...}``, or ``seed.changed`` for a seed that
    differs from its listing, with the workspace it made, and every node of the item ends
    with it; no node tries the creation again.
    """
    if not scope:
        return env.command_workspace
    lock = env.scope_locks.setdefault(scope, _asyncio.Lock())
    async with lock:
        record = env.scope_workspaces.get(scope)
        if record is None:
            try:
                record = make_scope_workspace(env.run.state_root, scope)
            except (OSError, ValueError) as exc:
                record = {
                    "error": "workspace.create_failed",
                    "message": f"the workspace of item {scope!r} could not be made: {exc}",
                }
            else:
                seed = env.scope_seeds.get(scope)
                if seed is not None:
                    record = await _seeded(record, seed, scope)
            env.scope_workspaces[scope] = record
            writer: CheckpointWriter | None = getattr(env, "command_checkpoint", None)
            if writer is not None:
                await writer.record_workspace(scope, record)
        return record


async def _seeded(workspace: dict[str, Any], seed: dict[str, Any], scope: str) -> dict[str, Any]:
    """*workspace* once the seed *seed* lists is copied into it, or the failure every node of
    the item *scope* then ends with, naming the workspace (ADR-0069 Amendment 6 H6)."""
    try:
        await _asyncio.to_thread(copy_seed, seed, Path(workspace["path"]))
    except WorkspaceFileError as exc:
        return {
            "error": "seed.changed",
            "message": f"the workspace of item {scope!r} was not seeded: {exc}",
            "workspace": workspace,
        }
    except OSError as exc:
        return {
            "error": "workspace.create_failed",
            "message": f"the workspace of item {scope!r} could not be seeded: {exc}",
            "workspace": workspace,
        }
    return workspace


def _node_artifacts(
    env: OrchestrationEnv, writer: CheckpointWriter | None, node_id: str
) -> tuple[list[dict[str, Any]], bool]:
    """What node *node_id* left in the artifact store, and whether no limit cut it: what this
    process collected, else what the node's checkpoint entry recorded (ADR-0069 Amendment 6
    H6)."""
    collected = env.node_artifacts.get(node_id)
    if collected is not None:
        return collected["artifacts"], collected["complete"]
    entry = writer.ops.get(node_id) if writer is not None else None
    if not isinstance(entry, dict):
        return [], True
    recorded = entry.get("artifacts")
    artifacts = recorded if valid_artifact_records(recorded) else []
    return artifacts, entry.get("artifacts_complete") is not False


def _response_file(node_id: str) -> str:
    """The name of the file the run writes agent node *node_id*'s response to in its output
    directory once the graph ends: a qualified id's file takes its last segment (ADR-0069
    Amendment 6 H4, H6)."""
    return f"{node_id.rsplit('/', 1)[-1]}.md"


async def _collect(
    env: OrchestrationEnv, node_id: str, scope: str, *, skip: str | None = None
) -> Collection:
    """Collect what the node *node_id* left in its output directory (ADR-0069 Amendment 6
    H6), keep it for the node's checkpoint entry, and return it. An entry named *skip*, an
    agent node's response file, is the run's and is left out.

    A node of an item, *scope* naming the item, counts against the item's limits what the
    item's other nodes left, read under the item's lock; a node outside any item has limits
    of its own. The store keeps it under the execution number its ``started`` transition
    wrote.
    """
    writer: CheckpointWriter | None = getattr(env, "command_checkpoint", None)
    entry = (writer.ops.get(node_id) if writer is not None else None) or {}
    execution = entry["execution"] if type(entry.get("execution")) is int else 1
    lock = env.scope_locks.setdefault(scope, _asyncio.Lock()) if scope else contextlib.nullcontext()
    async with lock:
        used_files = used_bytes = 0
        for other in env.scope_nodes.get(scope, ()) if scope else ():
            if other != node_id:
                artifacts, _ = _node_artifacts(env, writer, other)
                used_files += len(artifacts)
                used_bytes += sum(artifact["size"] for artifact in artifacts)
        collection = await _asyncio.to_thread(
            collect_artifacts,
            env.run.agent_artifact_dir(node_id),
            env.run.state_root,
            node=node_id,
            execution=execution,
            owner=f"item {scope!r}" if scope else f"node {node_id!r}",
            used_files=used_files,
            used_bytes=used_bytes,
            skip=skip,
        )
        env.node_artifacts[node_id] = {
            "artifacts": list(collection.artifacts),
            "complete": collection.reason != "artifact.limit",
        }
    return collection


async def _with_artifacts(
    env: OrchestrationEnv,
    node_id: str,
    scope: str,
    work: Callable[[], Awaitable[Any]],
    *,
    skip: str | None = None,
) -> Any:
    """Run a version 2 node's *work*, then collect its artifacts before it ends (ADR-0069
    Amendment 6 H6).

    A node whose work failed keeps its own failure, and what it left is still collected and
    recorded. A node whose work completed fails, its result kept beside the reason, when the
    collection stops with ``artifact.collection`` or ``artifact.limit``. A cancelled node
    collects nothing: a resume runs it again. *skip* names the entry collection leaves out.
    """
    from lionagi.operations.flow import _ResultKeptError

    try:
        result = await work()
    except Exception:
        # The node's own failure is what it ends with: a collection that raises after it is
        # logged, never raised in its place.
        try:
            await _collect(env, node_id, scope, skip=skip)
        except Exception:
            logger.warning("artifact collection of failed node %r failed", node_id, exc_info=True)
        raise
    collection = await _collect(env, node_id, scope, skip=skip)
    if collection.reason is None:
        return result
    raise _ResultKeptError(
        f"node {node_id!r} ended {collection.reason}: {collection.message}",
        {
            "status": "failed",
            "reason": collection.reason,
            "message": collection.message,
            "result": result,
        },
    )


def _workspace_refusal(record: dict[str, Any]) -> tuple[str, str] | None:
    """Why a node may not start in the workspace *record* names, as ``(reason, message)``."""
    if "error" in record:
        return record["error"], record["message"]
    replaced = workspace_replaced(record)
    return None if replaced is None else ("workspace.replaced", replaced)


def _agent_operation(env: OrchestrationEnv, planned_ops: set[str]):
    """The session operation an agent node runs as in a written graph that has a flow node
    (ADR-0069 Amendment 6 H4, H6).

    It takes its scope's workspace (:func:`_scope_workspace`) and fails, its reason kept,
    when that workspace could not be made or is not the directory made for it. Its context
    keeps, of the results the executor gives it, only those of the nodes it names, under
    ``results`` by their id in its file, and adds its scope's ``inputs``: what its scope
    waits for is waited for and never received. Then its worker's ``operate`` runs, and what
    it left in its output directory is collected before it ends (:func:`_with_artifacts`).
    *planned_ops* holds every planned node's operation id, whose result keys are dropped.
    """
    from lionagi.operations.flow import _ResultKeptError

    async def run_agent(
        *,
        agent_node: str,
        scope: str,
        receives: dict[str, str],
        inputs: dict[str, Any] | None,
        instruction: str,
        context: Any = None,
        actions: bool = False,
    ) -> Any:
        refusal = _workspace_refusal(await _scope_workspace(env, scope))
        if refusal is not None:
            reason, message = refusal
            raise _ResultKeptError(
                f"agent node {agent_node!r} did not start: {message}",
                {"status": "failed", "reason": reason, "message": message},
            )
        if isinstance(context, dict):
            given = {
                key: value
                for key, value in context.items()
                if not (key.endswith("_result") and key[: -len("_result")] in planned_ops)
            }
            results = {
                name: context[f"{op_id}_result"]
                for op_id, name in receives.items()
                if f"{op_id}_result" in context
            }
        else:
            given = {} if context is None else {"original_context": context}
            results = {}
        given["results"] = results
        # A repair's inputs were filled when it started and kept on its entry (H5).
        writer: CheckpointWriter | None = getattr(env, "command_checkpoint", None)
        entry = (writer.ops.get(agent_node) if writer is not None else None) or {}
        recorded = entry.get("inputs") if isinstance(entry, dict) else None
        given["inputs"] = dict(recorded if isinstance(recorded, dict) else inputs or {})
        branch = env.graph_workers[agent_node]
        return await branch.operate(
            instruction=instruction, context=given, **({"actions": True} if actions else {})
        )

    async def flow_agent(*, agent_node: str, scope: str, **kwargs: Any) -> Any:
        return await _with_artifacts(
            env,
            agent_node,
            scope,
            lambda: run_agent(agent_node=agent_node, scope=scope, **kwargs),
            skip=_response_file(agent_node),
        )

    return flow_agent


def _operate_operation(env: OrchestrationEnv):
    """The session operation an agent node runs as in a version 2 graph without a flow node
    (ADR-0069 Amendment 6 H6).

    Its worker's ``operate`` runs with the context the executor gives it, as the plain
    ``operate`` operation would, and what it left in its output directory is collected
    before it ends (:func:`_with_artifacts`), limited per node.
    """

    async def flow_operate(
        *, agent_node: str, instruction: str, context: Any = None, actions: bool = False
    ) -> Any:
        branch = env.graph_workers[agent_node]
        return await _with_artifacts(
            env,
            agent_node,
            "",
            lambda: branch.operate(
                instruction=instruction,
                context=context,
                **({"actions": True} if actions else {}),
            ),
            skip=_response_file(agent_node),
        )

    return flow_operate


def _controller_operation(env: OrchestrationEnv):
    """The session operation a flow node runs as: its scope controller (ADR-0069 Amendment 6 H4).

    The executor runs it once every node of its items has ended, whatever each ended with
    (operation metadata ``runs_on_any_outcome``), and it reads each node's outcome from the
    run's checkpoint, which holds every end before a dependent starts (H9). Its result maps
    each item id to the item's status, reason, output node result or None, the nodes its
    failure traces back to, its artifacts and its workspace state. An item is ``completed``
    when its output node completed; ``failed`` when one of its nodes failed, timed out or
    ended uncertain, the reason being that node's own reason or else its status; and
    ``skipped``, reason ``upstream_failed``, when nothing of it failed and what it waits for
    did not complete. An item lists the artifacts its nodes left (H6), and says whether no
    limit cut them; its workspace is ``retained`` once it was made, even when seeding it
    failed. A repaired item's status, reason, output, failed nodes and loop trace are its
    loop node's result (:func:`_loop_operation`, H5), never derived here. Each item's
    manifest row and, once per execution of the item, its terminal event are written to the
    checkpoint before the node ends (H8). The node fails, its result kept (H2), unless every
    item completed and every node it waits for did.
    """
    from lionagi.operations.flow import _ResultKeptError

    async def flow_controller(
        *, flow_node: str, controller: dict[str, Any], context: Any = None
    ) -> dict[str, Any]:
        writer: CheckpointWriter | None = getattr(env, "command_checkpoint", None)
        if writer is None:
            raise RuntimeError(
                f"flow node {flow_node!r} has no checkpoint to read its items' outcomes from"
            )

        def ended(node_id: str) -> dict[str, Any]:
            entry = writer.ops.get(node_id)
            return entry if isinstance(entry, dict) else {}

        report: dict[str, Any] = {}
        for item_id, item in controller["items"].items():
            if "loop" in item:
                # A repaired item's status and trace are its loop node's result (H5).
                report[item_id] = {
                    **_loop_row(ended(item["loop"])),
                    **_item_leftovers(env, writer, item["scope"], item["nodes"]),
                }
                continue
            output = ended(item["output"])
            failed = [n for n in item["nodes"] if ended(n).get("status") in _ITEM_FAILED_STATUSES]
            if output.get("status") == "completed":
                status, reason, traced = "completed", None, []
            elif failed:
                first = ended(failed[0])
                kept = first.get("response")
                own = kept.get("reason") if isinstance(kept, dict) else None
                status, traced = "failed", failed
                reason = own if isinstance(own, str) else first["status"]
            else:
                status, reason = "skipped", "upstream_failed"
                traced = [n for n in item["waits"] if ended(n).get("status") != "completed"]
            report[item_id] = {
                "status": status,
                "reason": reason,
                "output": output.get("response") if status == "completed" else None,
                "failed": traced,
                **_item_leftovers(env, writer, item["scope"], item["nodes"]),
            }
        # Each item's manifest row, and its terminal event unless this execution of the item
        # already has one, written before the node ends (H8); one none of whose nodes ran is
        # execution 0. Each new event is then sent through the run's notifier, if it has one,
        # without holding the node.
        rows: dict[str, dict[str, Any]] = {}
        events: list[dict[str, Any]] = []
        made_events = {event["event_id"] for event in writer.item_events}
        for item_id, item in controller["items"].items():
            execution, executions = _item_execution(writer, item["scope"], item["nodes"])
            row = {
                "scope": item["scope"],
                "item": item_id,
                "execution": execution,
                **report[item_id],
            }
            rows[item["scope"]] = row
            event = _item_event(env, row, executions)
            if event["event_id"] not in made_events:
                events.append(event)
        await writer.record_items(rows, events)
        _write_manifest(env, writer)
        _start_item_sends(env, writer, {event["event_id"] for event in events})
        blocked = [n for n in controller["waits"] if ended(n).get("status") != "completed"]
        if blocked or any(row["status"] != "completed" for row in report.values()):
            raise _ResultKeptError(f"flow node {flow_node!r} did not complete every item", report)
        return report

    return flow_controller


# The fields of a repaired item's row its loop node computes (ADR-0069 Amendment 6 H5).
_LOOP_ROW_KEYS = ("status", "reason", "output", "failed", "loop")


def _loop_row(entry: dict[str, Any]) -> dict[str, Any]:
    """A repaired item's row fields, read from its loop node's checkpoint *entry*: the
    report the node kept, or, for a node that ended without one, a failure under the
    status it ended with and no trace."""
    kept = entry.get("response")
    if isinstance(kept, dict) and all(key in kept for key in _LOOP_ROW_KEYS):
        return {key: kept[key] for key in _LOOP_ROW_KEYS}
    reason = entry.get("status") or "pending"
    return {"status": "failed", "reason": reason, "output": None, "failed": [], "loop": None}


def _selector_operation(env: OrchestrationEnv):
    """The session operation a repaired item's selector runs as (ADR-0069 Amendment 6 H5).

    Selector ``select-R<k>`` starts once check G(k-1)'s output command completed, which it
    does when the check passed or rejected, and reads that command's result from the run's
    checkpoint. It runs as a gate: after a pass it rejects with reason code
    ``not_selected``, so repair R<k> and every later phase is skipped under that code; after
    a rejection under the loop's exit codes (*verdict*, the check output's) it lets R<k>
    start. Any other recorded result, or none, raises: a repair changes the item's
    workspace, so it starts only on a rejection the selector has read. It has no worker, no
    output directory and no artifacts, and is never in an item's ``failed`` list.
    """
    from lionagi.operations.flow import (
        GATE_REASON_CODE_KEY,
        GATE_VERDICT_KEY,
        GATE_VERDICT_REJECT,
    )

    async def flow_selector(
        *,
        selector_node: str,
        check: str,
        verdict: dict[str, Any] | None,
        context: Any = None,
    ) -> dict[str, Any]:
        writer: CheckpointWriter | None = getattr(env, "command_checkpoint", None)
        if writer is None:
            raise RuntimeError(
                f"selector {selector_node!r} has no checkpoint to read its check's result from"
            )
        entry = writer.ops.get(check)
        result = entry.get("response") if isinstance(entry, dict) else None
        status = result.get("status") if isinstance(result, dict) else None
        if status == "completed":
            return {
                GATE_VERDICT_KEY: GATE_VERDICT_REJECT,
                GATE_REASON_CODE_KEY: "not_selected",
                "check": check,
                "verdict": "passed",
            }
        if status is not None and _rejects(result, verdict):
            return {GATE_VERDICT_KEY: "pass", "check": check, "verdict": "rejected"}
        raise RuntimeError(
            f"selector {selector_node!r} read no pass and no rejection of check {check!r} in "
            "the run's checkpoint, so it starts no repair"
        )

    return flow_selector


def _loop_operation(env: OrchestrationEnv):
    """The session operation a repaired item's loop node runs as (ADR-0069 Amendment 6 H5).

    The executor runs it once every node of the item's loop has ended, whatever each ended
    with (operation metadata ``runs_on_any_outcome``), and it reads their outcomes from the
    run's checkpoint (:func:`_loop_report`). It is the one place the item's status and
    trace are computed: the flow node's controller takes its result as the item's row, and
    an item that needs this one waits for it. It has no worker, no output directory and no
    artifacts, and is never in an item's ``failed`` list. It fails, its result kept (H2),
    unless the loop completed.
    """
    from lionagi.operations.flow import _ResultKeptError

    async def flow_loop(
        *, loop_node: str, loop: dict[str, Any], context: Any = None
    ) -> dict[str, Any]:
        writer: CheckpointWriter | None = getattr(env, "command_checkpoint", None)
        if writer is None:
            raise RuntimeError(f"loop node {loop_node!r} has no checkpoint to read its phases from")
        report = _loop_report(writer, loop)
        if report["status"] != "completed":
            raise _ResultKeptError(f"repair loop {loop_node!r} ended {report['reason']}", report)
        return report

    return flow_loop


def _loop_report(writer: CheckpointWriter, loop: dict[str, Any]) -> dict[str, Any]:
    """A repaired item's status, reason, output, failed nodes and loop trace, read from the
    ends *writer* holds for the phases *loop* plans (ADR-0069 Amendment 6 H5).

    A check reads ``passed`` when its output command exited 0, ``rejected`` when its output
    node completed with an exit status the loop lists, and ``error`` when one of its nodes
    failed, timed out or ended uncertain; a repair reads ``completed`` or ``failed``. After a
    pass every later phase reads ``not_selected``, and after an error or a failed repair
    ``pending``, as does a phase nothing of which ended. Each phase row shows the highest
    execution number its nodes recorded, and a check's row its output command's result.
    ``repairs_started`` counts the repairs any node of which started. The item completes
    with the passing check's result; fails with the first failing node's own reason, or else
    its status, on a check error or a failed repair; fails ``loop.exhausted``, naming the
    last check's output node, when every check rejected; and is skipped
    ``upstream_failed``, naming what it waits for that did not complete, when its first
    check never ran.
    """

    def ended(node_id: str) -> dict[str, Any]:
        entry = writer.ops.get(node_id)
        return entry if isinstance(entry, dict) else {}

    rows: list[dict[str, Any]] = []
    outcome: dict[str, Any] | None = None
    # The state every later phase reads once the loop is decided.
    then: str | None = None
    repairs_started = 0
    for phase in loop["phases"]:
        check = phase["phase"].startswith("G")
        entries = [ended(node_id) for node_id in phase["nodes"]]
        numbers = [e["execution"] for e in entries if type(e.get("execution")) is int]
        if numbers and not check:
            repairs_started += 1
        row: dict[str, Any] = {"phase": phase["phase"]}
        if "attempt" in phase:
            row["attempt"] = phase["attempt"]
        failed = [
            node_id
            for node_id, entry in zip(phase["nodes"], entries, strict=True)
            if entry.get("status") in _ITEM_FAILED_STATUSES
        ]
        output = ended(phase["output"])
        if then is not None:
            state = then
        elif failed:
            state = "error" if check else "failed"
            first = ended(failed[0])
            kept = first.get("response")
            own = kept.get("reason") if isinstance(kept, dict) else None
            reason = own if isinstance(own, str) else first["status"]
            outcome = {"status": "failed", "reason": reason, "output": None, "failed": failed}
            then = "pending"
        elif output.get("status") != "completed":
            state = then = "pending"
        elif not check:
            state = "completed"
        elif (
            isinstance(output.get("response"), dict)
            and output["response"].get("status") == "completed"
        ):
            state, then = "passed", "not_selected"
            outcome = {
                "status": "completed",
                "reason": None,
                "output": output["response"],
                "failed": [],
            }
        else:
            state = "rejected"
        row["state"] = state
        row["execution"] = max(numbers, default=None)
        if check and state in ("passed", "rejected", "error") and "response" in output:
            row["result"] = output["response"]
        rows.append(row)
    if outcome is None and rows and rows[-1]["state"] == "rejected":
        outcome = {
            "status": "failed",
            "reason": "loop.exhausted",
            "output": None,
            "failed": [loop["phases"][-1]["output"]],
        }
    elif outcome is None:
        waits = [n for n in loop["waits"] if ended(n).get("status") != "completed"]
        outcome = {
            "status": "skipped",
            "reason": "upstream_failed",
            "output": None,
            "failed": waits,
        }
    trace = {
        "max_attempts": loop["max_attempts"],
        "repairs_started": repairs_started,
        "phases": rows,
    }
    return {**outcome, "loop": trace}


async def _build_dag(
    env: OrchestrationEnv,
    prompt: str,
    plan_result: _PlanResult,
    *,
    reactive_spec: str,
    max_spawn: int,
    checkpoint_plan: list[dict] | None = None,
    prior_artifact_dirs: dict[str, Path] | None = None,
    checkpoint_ops: dict[str, Any] | None = None,
) -> _DagState:
    """Wire worker branches into the operation graph builder and snapshot to Studio.

    *prior_artifact_dirs* names, for each op a resumed checkpoint completed, the
    directory an earlier run wrote its files to. A worker that will run is pointed
    there for such an upstream op, and the resume is refused before any worker
    starts when that directory is gone, or when it no longer holds what the op's
    entry in *checkpoint_ops* recorded (:func:`_refuse_changed_upstream_dirs`).
    """
    prior_artifact_dirs = prior_artifact_dirs or {}
    assignments = plan_result.assignments
    agent_ids = plan_result.agent_ids
    dep_indices = plan_result.dep_indices
    pool = plan_result.pool
    budget_preambles = plan_result.budget_preambles

    reactive, spawn_roles = _parse_reactive(reactive_spec)

    def _may_spawn(role: str) -> bool:
        return max_spawn > 0 and reactive and (spawn_roles is None or role in spawn_roles)

    if reactive and max_spawn > 0:
        _check_orchestrator_clone_mcp_set(env)
        _check_orchestrator_clone_profile(env)

    worker_models: list[str] = []
    node_ids: list[str] = []
    role_base: dict[str, object] = {}
    role_artifact_entries: list[dict] = []
    role_artifact_defaults: dict[str, dict | None] = {}
    worker_branches: dict[str, object] = {}
    worker_messenger_bound: dict[str, bool] = {}
    contained_worker_profiles: dict[str, str] = {}
    spawn_assignees = sorted({ta.assignee for ta in assignments})

    commands = getattr(plan_result, "node_commands", None) or [None] * len(assignments)
    entries = getattr(plan_result, "node_entries", None) or [None] * len(assignments)
    graph_v2 = getattr(plan_result, "graph_version", None) == 2
    # Every planned node's operation id, filled once the graph is built: a graph agent
    # node's operation drops the results of those it does not name (H4).
    planned_ops: set[str] = set()

    # The plan is the run's own statement of which workers it will have, made
    # before any of them is built. Recording it here is what lets finalization
    # notice a worker that was launched without being given a directory. A command
    # node, a flow node's controller and a repaired item's selectors and loop node have
    # no worker.
    workerless = {
        agent_id
        for agent_id, entry in zip(agent_ids, entries, strict=True)
        if entry is not None and _WORKERLESS_KEYS & entry.keys()
    }
    if prior_artifact_dirs:
        # Hashed off the event loop: no size limit applies, so a directory can be large.
        unchecked = await _asyncio.to_thread(
            _refuse_changed_upstream_dirs,
            agent_ids,
            dep_indices,
            prior_artifact_dirs,
            checkpoint_ops or {},
            without_dir=workerless,
            commands=commands,
        )
        if unchecked:
            _warn(
                f"the checkpoint records no digest of the files of operation(s) "
                f"{', '.join(unchecked)}, written before it recorded one, so their "
                "earlier-run directories were not checked for changes before the workers "
                "that read them start."
            )
    for agent_id, command in zip(agent_ids, commands, strict=True):
        if command is None and agent_id not in workerless:
            env.expect_worker(agent_id)
    if any(command is not None for command in commands):
        env.session.register_operation(
            _FLOW_COMMAND_OPERATION, _command_operation(env), update=True
        )
    if any(entry is not None for entry in entries):
        env.session.register_operation(
            _FLOW_AGENT_OPERATION, _agent_operation(env, planned_ops), update=True
        )
        env.session.register_operation(
            _FLOW_CONTROLLER_OPERATION, _controller_operation(env), update=True
        )
    if graph_v2:
        env.session.register_operation(
            _FLOW_OPERATE_OPERATION, _operate_operation(env), update=True
        )
    if any(entry is not None and "loop" in entry for entry in entries):
        env.session.register_operation(
            _FLOW_SELECTOR_OPERATION, _selector_operation(env), update=True
        )
        env.session.register_operation(_FLOW_LOOP_OPERATION, _loop_operation(env), update=True)
    # Each item's nodes, whose artifacts count against the item's limits, and the seed its
    # workspace is copied from (H6).
    for entry in entries:
        if entry is None or "controller" not in entry:
            continue
        controller = entry["controller"]
        for item_id, item in controller["items"].items():
            env.flow_items[item["scope"]] = item_id
            env.scope_nodes[item["scope"]] = list(item["nodes"])
            if "seed" in controller:
                env.scope_seeds[item["scope"]] = env.seed_listings[controller["seed"]["sha256"]]

    for i, ta in enumerate(assignments):
        entry = entries[i]
        # What the node receives, by its id in its file; every other dependency is waited
        # for only (H4). Without a flow node in the graph, every dependency is received.
        receives = {
            str(node_ids[j]): (agent_ids[j] if entry is None else entry["receives"][agent_ids[j]])
            for j in dep_indices[i]
            if entry is None or agent_ids[j] in entry["receives"]
        }
        if entry is not None and "controller" in entry:
            # A flow node is its scope controller: it builds no worker, runs once every node
            # of its items has ended, and reports on each item (H4). It and a repaired item's
            # loop node are the operations the executor starts whatever their predecessors
            # ended with.
            controller_id = env.builder.add_operation(
                _FLOW_CONTROLLER_OPERATION,
                branch=env.session.default_branch,
                depends_on=[node_ids[j] for j in dep_indices[i]],
                node_id=agent_ids[i],
                flow_node=agent_ids[i],
                controller=entry["controller"],
            )
            env.builder.get_graph().internal_nodes[controller_id].metadata[
                "runs_on_any_outcome"
            ] = True
            node_ids.append(controller_id)
            worker_models.append(FLOW_ASSIGNEE)
            continue
        if entry is not None and "selector" in entry:
            # A repaired item's selector is a gate with no worker: it lets repair R<k> start
            # only when check G(k-1) rejected (H5).
            node_ids.append(
                env.builder.add_operation(
                    _FLOW_SELECTOR_OPERATION,
                    branch=env.session.default_branch,
                    depends_on=[node_ids[j] for j in dep_indices[i]],
                    node_id=agent_ids[i],
                    is_gate=True,
                    selector_node=agent_ids[i],
                    check=entry["selector"]["check"],
                    verdict=(entries[agent_ids.index(entry["selector"]["check"])] or {}).get(
                        "verdict"
                    ),
                )
            )
            worker_models.append(SELECTOR_ASSIGNEE)
            continue
        if entry is not None and "loop" in entry:
            # A repaired item's loop node has no worker and runs once every node of the loop
            # has ended, whatever each ended with, as a scope controller does (H4, H5).
            loop_id = env.builder.add_operation(
                _FLOW_LOOP_OPERATION,
                branch=env.session.default_branch,
                depends_on=[node_ids[j] for j in dep_indices[i]],
                node_id=agent_ids[i],
                loop_node=agent_ids[i],
                loop=entry["loop"],
            )
            env.builder.get_graph().internal_nodes[loop_id].metadata["runs_on_any_outcome"] = True
            node_ids.append(loop_id)
            worker_models.append(LOOP_ASSIGNEE)
            continue
        if commands[i] is not None:
            # A command node runs its approved argv and builds no worker (H3). It receives
            # the results of the nodes it names, by node id, in its input file.
            node_ids.append(
                env.builder.add_operation(
                    _FLOW_COMMAND_OPERATION,
                    branch=env.session.default_branch,
                    depends_on=[node_ids[j] for j in dep_indices[i]],
                    node_id=agent_ids[i],
                    command_node=agent_ids[i],
                    command=commands[i],
                    needs=receives,
                    **(
                        {"scope": entry["scope"], "inputs": entry["inputs"]}
                        if entry is not None
                        else {}
                    ),
                    # A check's output command: an exit status the loop lists is the check's
                    # rejection, its node completed with the result whole (H5).
                    **(
                        {"verdict": entry["verdict"]}
                        if entry is not None and "verdict" in entry
                        else {}
                    ),
                )
            )
            worker_models.append(COMMAND_ASSIGNEE)
            continue
        w_model_override = pool[i % len(pool)] if pool else None
        planned_settings = getattr(plan_result, "node_settings", None)
        node_settings = planned_settings[i] if planned_settings else {}
        try:
            plan_entry = checkpoint_plan[i] if checkpoint_plan is not None else {}
            recorded_profile_name = (
                plan_entry.get("profile_mcp_source")
                if plan_entry.get("profile_mcp_disabled")
                else None
            )
            w_branch, w_model, w_profile, messenger_bound = await build_worker_branch(
                env,
                agent_id=agent_ids[i],
                role=ta.assignee,
                model_override=w_model_override,
                explicit_name=agent_ids[i],
                grant_spawn=_may_spawn(ta.assignee),
                spawn_assignees=spawn_assignees,
                modes=ta.modes or None,
                **(
                    {"recorded_profile_mcp_source": recorded_profile_name}
                    if recorded_profile_name
                    else {}
                ),
                **({"node_settings": node_settings} if node_settings else {}),
                # A written graph's agent node works in its scope's workspace, and a node
                # outside any flow node in the run's own (H6).
                **(
                    {
                        "workspace": scope_workspace_path(env.run.state_root, entry["scope"])
                        if entry is not None and entry["scope"]
                        else (
                            Path(env.command_workspace["path"])
                            if env.command_workspace is not None
                            else None
                        )
                    }
                    if graph_v2
                    else {}
                ),
            )
        except BaseException as exc:
            attribute_worker_build_failure(exc, agent_id=agent_ids[i], role=ta.assignee)
            raise
        worker_branches[agent_ids[i]] = w_branch
        if entry is not None or graph_v2:
            env.graph_workers[agent_ids[i]] = w_branch
        worker_messenger_bound[agent_ids[i]] = messenger_bound
        if recorded_profile_name:
            contained_worker_profiles[agent_ids[i]] = recorded_profile_name
        elif not env.bare and getattr(w_profile, "mcp", None) == _profile_mcp.MCP_NONE:
            contained_worker_profiles[agent_ids[i]] = w_profile.name
        worker_models.append(w_model)
        role_base.setdefault(ta.assignee, w_branch)

        # Fold this leg's OWN declared artifact contract (profile first, else
        # the casts role's artifact_defaults) into the flow-wide contract,
        # namespaced under this leg's own artifact subdirectory (ADR-0064 D3).
        if ta.assignee in role_artifact_defaults:
            role_defaults = role_artifact_defaults[ta.assignee]
        else:
            role_defaults = w_profile.artifact_defaults if w_profile else None
            if not role_defaults:
                from lionhub.agent.casts.pattern import Role as _Role

                with contextlib.suppress(ValueError):
                    role_defaults = _Role.load(ta.assignee).artifact_defaults
            role_artifact_defaults[ta.assignee] = role_defaults
        leg_expected = _leg_artifact_entries(agent_ids[i], role_defaults)
        role_artifact_entries.extend(leg_expected)

        # A written graph may run with no prompt; each node's own prompt is its task.
        ctx: list = [{"original_task": prompt}] if prompt else []
        if ta.inputs:
            ctx.append({"assignment_inputs": list(ta.inputs)})
        artifact_note = _artifact_directive(env.run, agent_ids[i], leg_expected)
        if dep_indices[i]:
            artifact_note += _upstream_note(
                env.run,
                agent_ids,
                dep_indices[i],
                prior_artifact_dirs,
                will_run=agent_ids[i] not in prior_artifact_dirs,
                without_dir=workerless,
            )
        ctx.append({"artifact_instructions": artifact_note})
        if graph_v2:
            # Its output directory, beside the workspace it works in (H6).
            ctx.append({"output_dir": str(env.run.agent_artifact_dir(agent_ids[i]))})
        if env.team_data:
            ctx.append(
                {
                    "team": {
                        "id": env.team_data["id"],
                        "name": env.team_data["name"],
                        "your_name": agent_ids[i],
                    }
                }
            )
            # Attached-team history (if any) rides in operation context, not
            # the system prompt — see team_history_context's docstring for why.
            history_ctx = team_history_context(
                env.team_data, agent_ids[i], messenger_bound=messenger_bound
            )
            if history_ctx:
                ctx.append(history_ctx)
        # The effort the worker was built at, by the same order (ADR-0043 D2), so the
        # guidance never names an effort other than the one in force.
        effort_sources = _worker_effort_sources(
            env,
            model_override=w_model_override,
            model=w_model,
            profile=w_profile,
            pack_config=None if env.bare else role_config(ta.assignee, env.pack),
            node=node_settings,
        )
        if effort_sources:
            ctx.append({"effort_guidance": EFFORT_MAP.get(effort_sources[0][1], "")})

        instruction = budget_preambles.get(i, "") + ta.task
        if ta.exit_criteria:
            instruction += (
                f"\n\nExit criteria (must be satisfied before completion):\n{ta.exit_criteria}"
            )
        dep_nodes = [node_ids[j] for j in dep_indices[i]]
        if entry is not None:
            node = env.builder.add_operation(
                _FLOW_AGENT_OPERATION,
                branch=w_branch,
                depends_on=dep_nodes,
                node_id=agent_ids[i],
                agent_node=agent_ids[i],
                scope=entry["scope"],
                receives=receives,
                inputs=entry["inputs"],
                instruction=instruction,
                context=ctx,
                **({"actions": True} if messenger_bound else {}),
            )
        elif graph_v2:
            # A version 2 node outside any flow node collects its own artifacts (H6).
            node = env.builder.add_operation(
                _FLOW_OPERATE_OPERATION,
                branch=w_branch,
                depends_on=dep_nodes,
                node_id=agent_ids[i],
                agent_node=agent_ids[i],
                instruction=instruction,
                context=ctx,
                **({"actions": True} if messenger_bound else {}),
            )
        else:
            node = _build_worker_operate_node(
                env.builder,
                branch=w_branch,
                depends_on=dep_nodes,
                instruction=instruction,
                context=ctx,
                messenger_bound=messenger_bound,
                node_id=agent_ids[i],
            )
        node_ids.append(node)

    known_nodes = set(node_ids)
    planned_ops.update(str(node_id) for node_id in node_ids)
    # Observed from the graph just built, not re-derived from the plan that
    # asked for it — see _deps_from_built_graph.
    graph_deps = _deps_from_built_graph(
        env.builder, {str(node_ids[i]): str(i + 1) for i in range(len(assignments))}
    )
    deps_by_node = {
        node_ids[i]: graph_deps.get(str(node_ids[i]), []) for i in range(len(assignments))
    }

    # Early DAG snapshot for Studio.
    early_graph = {
        "reactive": reactive,
        "max_spawn": max_spawn,
        "agents": [
            {"id": agent_ids[i], "name": agent_ids[i], "model": worker_models[i]}
            for i in range(len(assignments))
        ],
        "operations": [
            {
                "id": agent_ids[i],
                "agent_id": agent_ids[i],
                "control": False,
                "depends_on": deps_by_node[node_ids[i]],
            }
            for i in range(len(assignments))
        ],
    }
    env._finalize_extras = early_graph
    ctx_lp = getattr(env, "_live_persist", None)
    if ctx_lp and ctx_lp.get("db"):
        with contextlib.suppress(Exception):
            _markers = ctx_lp.get("identity_markers") or {}
            await _persist_node_metadata_patch(
                ctx_lp["db"], ctx_lp["session_id"], {**early_graph, **_markers}
            )

    # Persist the per-leg role/profile artifact declarations (ADR-0064 D3),
    # validated eagerly; must reach the session row directly, not just
    # env._live_persist — see docs/internals/cli.md for the write-class split
    # with reactively spawned nodes' append-only write in _execute_dag.
    if role_artifact_entries and ctx_lp is not None:
        from lionhub.state.artifact_verifier import validate_artifact_contract

        existing = ctx_lp.get("artifact_contract") or {"expected": []}
        merged_contract = {"expected": [*existing.get("expected", []), *role_artifact_entries]}
        validate_artifact_contract(merged_contract)
        ctx_lp["artifact_contract"] = merged_contract
        if ctx_lp.get("db"):
            with contextlib.suppress(Exception):
                await ctx_lp["db"].update_session(
                    ctx_lp["session_id"], artifact_contract_json=json.dumps(merged_contract)
                )

    return _DagState(
        node_ids=node_ids,
        known_nodes=known_nodes,
        deps_by_node=deps_by_node,
        reactive=reactive,
        spawn_roles=spawn_roles,
        role_base=role_base,
        worker_models=worker_models,
        max_spawn=max_spawn,
        role_artifact_defaults=role_artifact_defaults,
        worker_branches=worker_branches,
        messenger_bound=worker_messenger_bound,
        contained_worker_profiles=contained_worker_profiles,
        prior_artifact_dirs=prior_artifact_dirs,
    )


# ── Resume: pre-mark checkpoint-completed nodes ───────────────────────────────


def _register_clone_khive_actor(env: Any, branch: Any, source: Any) -> None:
    actors = getattr(env, "khive_actors", None)
    source_id = getattr(source, "id", None)
    branch_id = getattr(branch, "id", None)
    if not isinstance(actors, dict) or source_id is None or branch_id is None:
        return
    actor = actors.get(str(source_id))
    if actor is not None:
        actors[str(branch_id)] = actor


def _runs_on_resume(row: dict, retry_failed: bool) -> bool:
    return row.get("status") == "pending" or (retry_failed and row.get("status") == "failed")


def _check_pending_spawn(entry: dict) -> None:
    """A pending row describes work to invoke, so omission cannot mean unrestricted."""
    from lionagi.protocols.flow_requests import SPAWN_ALLOWED_OPERATIONS

    if (
        "response" not in entry
        or entry["response"] is not None
        or not isinstance(entry.get("operation"), str)
        or entry["operation"] not in SPAWN_ALLOWED_OPERATIONS
        or not isinstance(entry.get("instruction"), str)
        or any(
            key not in entry
            or (
                entry[key] is not None
                and (not isinstance(entry[key], str) or not entry[key].strip())
            )
            for key in (
                "parent_id",
                "assignee",
                "spawn_id",
                "emitter_workload",
                "emitter_confinement",
            )
        )
        or (
            entry["spawn_id"] is not None
            and (
                Path(entry["spawn_id"]).name != entry["spawn_id"]
                or entry["spawn_id"] in (".", "..")
                or "\\" in entry["spawn_id"]
                or "\x00" in entry["spawn_id"]
            )
        )
        or type(entry.get("emitter_contains_user_settings")) is not bool
        or type(entry.get("profile_mcp_disabled")) is not bool
        or ("escalated_from" not in entry and not entry["spawn_id"])
    ):
        raise FlowResumeError(
            f"Pending spawn {entry.get('node_id', '?')} has a response or lacks reconstruction data."
        )


def _retry_order(
    rows: list[dict],
    terminal: set[str],
    known: set[str],
) -> list[dict]:
    """Verify the placement chains independently of the order outcomes were saved."""
    after = {}
    retries = set()
    for row in rows:
        anchor = row.get("parent_id")
        if anchor is not None and not isinstance(anchor, str):
            raise FlowResumeError(f"Invalid parent for {row['node_id']}.")
        if "escalated_from" not in row:
            if anchor is not None and anchor not in terminal:
                raise FlowResumeError(
                    f"Resume refused for {row['node_id']}: parent {anchor} has not reached a "
                    "checkpointed terminal state."
                )
            continue
        emitter = row["escalated_from"]
        if (
            not anchor
            or anchor in after
            or not isinstance(emitter, str)
            or emitter not in terminal
            or (anchor not in terminal and row["status"] != "pending")
        ):
            raise FlowResumeError(f"Unreplayable escalation at {row['node_id']}.")
        after[anchor] = row
        retries.add(row["node_id"])

    ordered = []
    for anchor in after:
        if anchor in retries:
            continue
        ancestors = set()
        if anchor not in known:
            raise FlowResumeError("Missing escalation anchor.")
        while anchor in after:
            row = after[anchor]
            ancestors.add(anchor)
            if row["escalated_from"] not in ancestors:
                raise FlowResumeError("Escalation emitter is outside its replacement chain.")
            ordered.append(row)
            anchor = row["node_id"]
    if len(ordered) != len(after):
        raise FlowResumeError("Cyclic escalation chain.")
    return ordered


def _reconstruct_spawned_nodes(
    env: OrchestrationEnv,
    plan_result: _PlanResult,
    dag_state: _DagState,
    checkpoint_ops: dict[str, dict],
    checkpoint_spawned: list[dict],
    *,
    retry_failed: bool = False,
) -> None:
    """Rebuild reactively spawned nodes from a checkpoint into the fresh
    graph, pre-completed like a planned node. See docs/internals/cli.md for
    the three soundness checks (operation field, parent-terminal, spawn_id)
    each entry must pass before any node is added to the graph.

    With retry_failed, an entry the checkpoint recorded as failed is rebuilt
    to run rather than rebuilt as already-failed, and a failed planned op is
    no longer terminal for the parent-terminal check: it is about to run
    again, so the spawn decision it recorded is not one this resume can
    replay. Children of such a parent are expected to have been dropped
    before this point; excluding it here means any that were not are refused
    by that check rather than kept against a superseded parent."""
    from lionagi.operations.node import create_operation
    from lionagi.protocols.graph.edge import Edge
    from lionagi.protocols.ids import to_uuid
    from lionagi.protocols.types import EventStatus

    for row in checkpoint_spawned:
        if row.get("status") == "pending":
            _check_pending_spawn(row)
    legacy = [e for e in checkpoint_spawned if not e.get("operation")]
    if legacy:
        ids = ", ".join(str(e.get("node_id", "?")) for e in legacy)
        raise FlowResumeError(
            f"Resume refused for reactively spawned node(s) [{ids}]: this "
            "checkpoint predates spawn-reconstruction support (no operation "
            "type recorded for them), so they cannot be rebuilt. Re-run the "
            "flow from scratch."
        )

    unrecognized = [
        e["node_id"]
        for e in checkpoint_spawned
        if e.get("status") not in ("completed", "failed", "pending")
    ]
    if unrecognized:
        raise FlowResumeError(
            "Resume refused for reactively spawned node(s) "
            f"[{', '.join(unrecognized)}]: checkpoint status cannot be replayed."
        )

    unstamped = [
        e["node_id"] for e in checkpoint_spawned if e.get("assignee") and not e.get("spawn_id")
    ]
    if unstamped:
        raise FlowResumeError(
            "Resume refused for reactively spawned node(s) "
            f"[{', '.join(unstamped)}]: recorded a role assignee but no "
            "spawn_id — role_node_builder stamps both together, so this "
            "checkpoint predates spawn_id capture (or is otherwise corrupt) "
            "and cannot be soundly rebuilt. Re-run the flow from scratch."
        )

    # A node naming no assignee is rebuilt on the orchestrator's branch, with the
    # orchestrator's class, and not with the class of the worker that asked for it,
    # or, for an escalation retry, of the node it retries.
    reclassed = [
        f"{e['node_id']} ({e.get('emitter_confinement') or e['emitter_workload']})"
        for e in checkpoint_spawned
        if _runs_on_resume(e, retry_failed)
        and not e.get("assignee")
        and (e.get("emitter_workload") is not None or e.get("emitter_confinement") is not None)
    ]
    if reclassed:
        raise FlowResumeError(
            "Resume refused for reactively spawned node(s) "
            f"[{', '.join(reclassed)}]: each ran at the class shown, asked for by a "
            "worker of that class naming no assignee or retrying a node of that class, "
            "and resume would run them with the orchestrator's class. Re-run the flow "
            "from scratch."
        )

    def rebuild_branch(assignee: str | None) -> Any:
        # A team round is recorded under its worker's id, a spawn under the role it
        # named; with neither the node runs on a copy of the orchestrator's branch.
        if not assignee:
            return None
        return dag_state.worker_branches.get(assignee) or dag_state.role_base.get(assignee)

    def reads_user_settings(branch: Any) -> bool:
        # The orchestrator's branch is not a worker's and keeps the settings it was built
        # with. A role's reads none when it is a contained Claude worker, a codex one (every
        # codex worker runs with --ignore-user-config) or a model that is not a CLI.
        model = getattr(branch, "chat_model", None)
        if model is None:
            return True
        if not getattr(model, "is_cli", False) or _claude_worker_contained(model):
            return False
        from lionhub.agent.factory import _canonical_provider

        kwargs = model.endpoint.config.kwargs
        return not (
            _canonical_provider(model.endpoint.config.provider) == "codex"
            and kwargs.get("ignore_user_config")
        )

    # Likewise for a contained worker: the orchestrator's branch, and a role's branch
    # that reads_user_settings, read settings files that worker ran without.
    uncontained = [
        e["node_id"]
        for e in checkpoint_spawned
        if _runs_on_resume(e, retry_failed)
        and e.get("emitter_contains_user_settings")
        and reads_user_settings(rebuild_branch(e.get("assignee")))
    ]
    if uncontained:
        raise FlowResumeError(
            "Resume refused for reactively spawned node(s) "
            f"[{', '.join(uncontained)}]: each was asked for by a worker that ran with no "
            "settings files read (contain_user_settings), or retries a node that ran so, "
            "and resume would run them on a branch that reads them: the "
            "orchestrator's, or the branch of a role that is neither a contained Claude "
            "worker, a codex worker nor a model that is not a CLI. Re-run the flow from "
            "scratch."
        )

    known_ids = {str(n) for n in dag_state.node_ids}
    candidate_ids = {e["node_id"] for e in checkpoint_spawned}
    replayable = ("completed",) if retry_failed else ("completed", "failed")
    terminal_planned_ids = {
        str(node_id)
        for agent_id, node_id in zip(plan_result.agent_ids, dag_state.node_ids, strict=True)
        if (checkpoint_ops.get(agent_id) or {}).get("status") in replayable
    }

    if len(candidate_ids) != len(checkpoint_spawned) or candidate_ids & known_ids:
        raise FlowResumeError("Duplicate spawned operation identity.")
    terminal = terminal_planned_ids | {
        row["node_id"] for row in checkpoint_spawned if row["status"] in replayable
    }
    for row in checkpoint_spawned:
        if (
            _runs_on_resume(row, retry_failed)
            and row.get("assignee")
            and (not isinstance(row["assignee"], str) or rebuild_branch(row["assignee"]) is None)
        ):
            raise FlowResumeError(f"Cannot reconstruct the assigned branch for {row['node_id']}.")
    retries = _retry_order(checkpoint_spawned, terminal, known_ids | candidate_ids)

    # Resolve the original branch by UUID, including a retry's logical emitter
    # when its placement anchor is a different retry.
    planned = dict(zip(map(str, dag_state.node_ids), plan_result.agent_ids, strict=True))
    by_id = {entry["node_id"]: entry for entry in checkpoint_spawned}

    def source_for(row: dict):
        seen = set()
        while not row.get("assignee"):
            parent = row.get("escalated_from", row.get("parent_id"))
            if parent is None:
                _check_orchestrator_clone_mcp_set(env)
                _check_orchestrator_clone_profile(env)
                return env.orc_branch, None
            if parent in planned:
                name = planned[parent]
                return dag_state.worker_branches.get(name), name
            if parent in seen:
                raise FlowResumeError(f"Cyclic spawned branch for {parent}.")
            seen.add(parent)
            row = by_id[parent]
        return rebuild_branch(row["assignee"]), row["assignee"]

    graph = env.builder.get_graph()
    built: dict[str, Any] = {}
    for entry in checkpoint_spawned:
        node_id = entry["node_id"]
        assignee = entry.get("assignee")
        spawn_id = entry.get("spawn_id")
        metadata = {
            key: entry[key]
            for key in (
                "parent_id",
                "escalated_from",
                "emitter_workload",
                "emitter_confinement",
                "emitter_contains_user_settings",
            )
            if entry.get(key) is not None
        }
        if "escalated_from" in metadata:
            metadata["reference_id"] = node_id
        profile_mcp_disabled = entry.get("profile_mcp_disabled") is True
        if profile_mcp_disabled:
            metadata["profile_mcp_disabled"] = True
        if assignee:
            metadata["assignee"] = assignee
        if spawn_id:
            metadata["spawn_id"] = spawn_id
            metadata["reference_id"] = spawn_id
        parameters: dict[str, Any] = {"instruction": entry.get("instruction") or ""}
        source = None
        if _runs_on_resume(entry, retry_failed) and (
            entry["status"] == "pending"
            or "escalated_from" in entry
            or "actions" in entry
            or ("emitter_contains_user_settings" in entry and "profile_mcp_disabled" in entry)
        ):
            source, worker = source_for(entry)
            if source is None:
                raise FlowResumeError(f"Missing source branch for {node_id}.")
            for key in ("workload", "confinement"):
                held = entry.get(f"emitter_{key}")
                model = getattr(source, "chat_model", None)
                if held is not None and (
                    model is None or model.endpoint.config.kwargs.get(key) != held
                ):
                    raise FlowResumeError(f"Cannot restore {key} for {node_id}.")
            if "actions" in entry:
                if entry["actions"] is not True or not dag_state.messenger_bound.get(worker):
                    raise FlowResumeError(f"Missing team messenger binding for {node_id}.")
                parameters["actions"] = True
        # context (e.g. a team round op's prior_team_messages) is optional —
        # only checkpoints written after CHECKPOINT_VERSION 2's context
        # capture carry it; older entries simply have none to restore.
        if entry.get("context") is not None:
            parameters["context"] = entry["context"]
        node = create_operation(
            entry["operation"],
            parameters=parameters,
            id=to_uuid(node_id),
            metadata=metadata,
        )
        if entry["status"] == "completed":
            node.execution.status = EventStatus.COMPLETED
            node.execution.response = entry.get("response")
        elif not _runs_on_resume(entry, retry_failed):
            node.execution.status = EventStatus.FAILED
            node.execution.response = entry.get("response")
        # else: rebuilt with its default pending status and no response, so the
        # executor runs it. The prior failure produced no result to carry, and
        # the node is fully reconstructible from its recorded operation,
        # instruction and context.
        role_branch = rebuild_branch(assignee)
        if source is not None and (spawn_id or not profile_mcp_disabled):
            dag_state.spawn_sources.append((node, source))
            role_branch = source
        elif profile_mcp_disabled and _runs_on_resume(entry, retry_failed):
            role_branch = source or role_branch
            _profile_mcp.check_config_for(
                CLIInputRefusedError, env.mcp_config_explicit, action="resume"
            )
            # Reconstructed nodes are already in the graph, so the reactive spawn
            # callback never runs. Give this retry its own contained branch rather
            # than reusing the (possibly unrestricted) role or orchestrator.
            cloned_orchestrator = role_branch is None
            source_branch = role_branch or env.orc_branch
            role_branch = source_branch.clone()
            _register_clone_khive_actor(env, role_branch, source_branch)
            if cloned_orchestrator:
                model = getattr(role_branch, "chat_model", None)
                if model is not None:
                    strip_connector_grant(model.endpoint.config.kwargs)
            _profile_mcp.record_on_branch(role_branch, env.mcp_launch_dir)
            model = getattr(role_branch, "chat_model", None)
            if model is not None and getattr(model, "is_cli", False):
                from ._orchestration import _isolate_worker_cli_config

                _isolate_worker_cli_config(
                    model,
                    contain_user_settings=bool(entry.get("emitter_contains_user_settings")),
                    mcp_server_names=(),
                    role=assignee,
                )
                _hand_mcp_servers(model, {}, label=spawn_id or node_id, exclusive=True)
            env.session.include_branches(role_branch)
            persisting = getattr(env, "_live_persist", None)
            if persisting:
                # The executor skips a node that already has a branch, so it never
                # registers this copy; without the hook its messages and usage go
                # unrecorded.
                register_branch_hook(persisting, role_branch)
        elif role_branch is None and node.execution.status == EventStatus.PENDING:
            orc_branch = getattr(env, "orc_branch", None)
            orc_model = getattr(orc_branch, "chat_model", None)
            if orc_model is not None and orc_model.endpoint.config.kwargs.get("account_connectors"):
                # With no branch the executor runs this node on a plain copy of the
                # orchestrator, which keeps the orchestrator's connector grant. Give it a
                # copy without the grant, contained as the other clones are.
                role_branch = orc_branch.clone()
                _register_clone_khive_actor(env, role_branch, orc_branch)
                strip_connector_grant(role_branch.chat_model.endpoint.config.kwargs)
                env.session.include_branches(role_branch)
                persisting = getattr(env, "_live_persist", None)
                if persisting:
                    register_branch_hook(persisting, role_branch)
        if role_branch is not None:
            node.branch_id = role_branch.id
        built[node_id] = node

    for row in checkpoint_spawned:
        if "escalated_from" not in row:
            graph.add_node(built[row["node_id"]])
    for row in retries:
        anchor = to_uuid(row["parent_id"])
        retry = built[row["node_id"]]
        edge = graph.splice_after(anchor, retry)[0]
        edge.label = ["escalation"]
        dag_state.replacements[anchor] = retry.id
    for row in checkpoint_spawned:
        if not row.get("parent_id") or "escalated_from" in row:
            continue
        parent = to_uuid(row["parent_id"])
        while parent in dag_state.replacements:
            parent = dag_state.replacements[parent]
        graph.add_edge(Edge(head=parent, tail=built[row["node_id"]].id, label=["spawn"]))


def _drop_spawns_under_rerun_parents(
    checkpoint_spawned: list[dict], rerun_node_ids: set[str]
) -> list[dict]:
    """Drop every recorded spawn descended from a node that is about to re-run.

    A re-running op decides its own reactive spawns, and there is no reason the
    second attempt makes the same ones. Keeping the first attempt's children
    would leave work attributed to a parent execution that no longer exists,
    and would double it the moment the re-run spawns its own. Dropping them is
    the re-derive half of "invalidate or re-derive": the parent produces its
    children again, or produces none.

    The walk is transitive, because a dropped spawn's own children are
    descended from the same superseded run.
    """
    dropped = set(rerun_node_ids)
    remaining = list(checkpoint_spawned)
    while True:
        # A retry may be placed behind a different retry that is about to run.
        # Only a new decision by its logical emitter supersedes it.
        keep = [e for e in remaining if e.get("escalated_from", e.get("parent_id")) not in dropped]
        if len(keep) == len(remaining):
            return keep
        dropped.update(
            e["node_id"]
            for e in remaining
            if e.get("escalated_from", e.get("parent_id")) in dropped
        )
        remaining = keep


# How a node a resume may rerun ended: ``timed_out`` and ``uncertain`` are a command's (H9).
_ENDED_UNFINISHED = ("failed", "timed_out", "uncertain")


def _still_uncertain(entry: dict) -> bool:
    """Whether *entry* is an uncertain command whose process group is not confirmed gone."""
    response = entry.get("response")
    return entry.get("status") == "uncertain" and not (
        isinstance(response, dict) and response.get("group_gone") is True
    )


def _held_command_refusal(agent_id: str, entry: dict) -> str:
    """Why --retry-failed leaves the uncertain command *agent_id* as it is (H9)."""
    group = entry.get("group") if isinstance(entry.get("group"), dict) else {}
    pgid = group.get("pgid")
    if pgid is None:
        return (
            f"--retry-failed does not reopen command node {agent_id!r}: it is uncertain and no "
            "process group was recorded for it, so nothing can show that a copy of it is no "
            "longer running; it stays uncertain and the nodes that need it stay skipped. Start "
            "a fresh run to run it again."
        )
    return (
        f"--retry-failed does not reopen command node {agent_id!r}: it is uncertain, and a live "
        f"process still holds its recorded process group id {pgid}, so a copy of it may still "
        "be running; it stays uncertain and the nodes that need it stay skipped. Wait for, or "
        f"end, the processes holding group id {pgid}, then resume again, or start a fresh run."
    )


def _loop_repair_nodes(entries: dict[str, dict | None], loop: dict[str, Any]) -> list[str]:
    """The nodes of a repair loop's repair phases, a flow node's among them with the nodes
    of its items."""
    nodes: list[str] = []
    pending = [n for phase in loop["phases"] if phase["phase"][:1] == "R" for n in phase["nodes"]]
    while pending:
        node = pending.pop(0)
        nodes.append(node)
        entry = entries.get(node)
        if entry is not None and "controller" in entry:
            for item in entry["controller"]["items"].values():
                pending.extend(item["nodes"])
    return nodes


def _held_repair_loops(
    entries: dict[str, dict | None], ops: dict[str, dict]
) -> tuple[set[str], list[str]]:
    """What ``--retry-failed`` leaves as it ended in each repair loop, and one warning per
    loop it holds (ADR-0069 Amendment 6 H5, H9).

    A repair node that ended failed, timed out or uncertain is never run again, so its loop
    goes on no further; a loop node that ended ``loop.exhausted`` or on a failed repair is
    final. A check that ended in error is not held: it runs again, and the loop goes on
    from its verdict.
    """
    held: set[str] = set()
    warnings: list[str] = []
    for loop_id, planned in entries.items():
        if planned is None or "loop" not in planned:
            continue
        repairs = [
            node
            for node in _loop_repair_nodes(entries, planned["loop"])
            if (ops.get(node) or {}).get("status") in _ENDED_UNFINISHED
        ]
        entry = ops.get(loop_id) or {}
        kept = entry.get("response") if isinstance(entry.get("response"), dict) else {}
        trace = kept.get("loop") if isinstance(kept.get("loop"), dict) else {}
        exhausted = kept.get("reason") == "loop.exhausted"
        repair_failed = any(
            isinstance(row, dict) and row.get("state") == "failed"
            for row in trace.get("phases") or ()
        )
        final = entry.get("status") in _ENDED_UNFINISHED and (exhausted or repair_failed)
        if not repairs and not final:
            continue
        held.update(repairs)
        if final:
            held.add(loop_id)
        why = (
            "every check rejected (loop.exhausted)"
            if exhausted
            else "a repair of it ended without completing"
        )
        warnings.append(
            f"--retry-failed does not reopen the repair loop of item {planned['scope']!r}: {why}. "
            "A loop that ended so is final and a repair that ended is never run again; "
            "start a fresh run to repair it again."
        )
    return held, warnings


async def _settle_interrupted_commands(
    ops: dict[str, dict], agent_ids: list[str], node_commands: list[dict | None]
) -> dict[str, dict]:
    """The ops of a resumed run once each unsettled command is settled (ADR-0069 Amendment 6 H9).

    A command found ``started`` and not ended has its recorded group ended, only while a live
    process has the recorded leader's pid and start time, and is recorded ``uncertain`` with
    ``group_gone`` saying whether the group is then confirmed empty, or null when it could not
    be shown to be the command's. An ``uncertain`` command whose group is not confirmed gone
    has the group looked at again, never signalled: when no live process holds its id,
    ``group_gone`` becomes true and ``--retry-failed`` can reopen it.
    """
    settled = dict(ops)
    for agent_id, command in zip(agent_ids, node_commands, strict=True):
        op = settled.get(agent_id)
        if command is None or not isinstance(op, dict):
            continue
        if op.get("status") == "started":
            gone = await end_recorded_group(op.get("group"))
            settled[agent_id] = {
                **op,
                "status": "uncertain",
                "response": uncertain_result(command["deadline_seconds"], gone),
            }
        elif _still_uncertain(op) and recorded_group_gone(op.get("group")):
            response = op.get("response") if isinstance(op.get("response"), dict) else {}
            settled[agent_id] = {**op, "response": {**response, "group_gone": True}}
    return settled


def _apply_checkpoint_precompletion(
    env: OrchestrationEnv,
    plan_result: _PlanResult,
    dag_state: _DagState,
    checkpoint_ops: dict[str, dict],
    *,
    allow_degraded_context: bool,
    retry_failed: bool = False,
    checkpoint_spawned: list[dict] | None = None,
) -> None:
    """Mark nodes the checkpoint recorded as terminal so the executor's
    pre-completed seam short-circuits them. A pending op with inherit_context
    is refused unless allow_degraded_context is passed (v1 resume restores
    results-context only). checkpoint_spawned is rebuilt the same way — see
    _reconstruct_spawned_nodes.

    A node the checkpoint recorded as failed, timed_out or uncertain refuses
    the resume unless retry_failed is passed, and the refusal names each node
    under the status it ended with. Replaying it as terminal is what the executor's
    pre-completed seam does with any terminal status, so the node is skipped
    and nothing downstream of it ever becomes runnable — a run that died on
    its deadline can never be finished by resuming it. Re-running it silently
    is the other way to be wrong, because it re-executes whatever side effects
    the first attempt already had, so the choice is the caller's to make."""
    from lionagi.protocols.types import EventStatus

    failed_agent_ids = []
    failed_node_ids = set()
    # The nodes that did not complete, by the status each one ended with.
    ended: dict[str, list[str]] = {}
    # Uncertain commands --retry-failed may not reopen: a copy may still be running (H9).
    held: dict[str, dict] = {}
    # The repairs that ended and the loops that are final, which --retry-failed leaves as
    # they ended (H5, H9).
    held_repairs, loop_warnings = (
        _held_repair_loops(
            dict(
                zip(
                    plan_result.agent_ids,
                    getattr(plan_result, "node_entries", None)
                    or [None] * len(plan_result.agent_ids),
                    strict=True,
                )
            ),
            checkpoint_ops,
        )
        if retry_failed
        else (set(), [])
    )
    for agent_id, node_id in zip(plan_result.agent_ids, dag_state.node_ids, strict=True):
        entry = checkpoint_ops.get(agent_id) or {}
        if entry.get("status") in _ENDED_UNFINISHED:
            failed_agent_ids.append(agent_id)
            ended.setdefault(entry["status"], []).append(agent_id)
            if _still_uncertain(entry) and agent_id not in held_repairs:
                held[agent_id] = entry
            elif agent_id not in held_repairs:
                failed_node_ids.add(str(node_id))
    failed_spawned_ids = [
        entry["node_id"] for entry in (checkpoint_spawned or []) if entry.get("status") == "failed"
    ]
    if (failed_agent_ids or failed_spawned_ids) and not retry_failed:
        if failed_spawned_ids:
            ended.setdefault("failed", []).extend(failed_spawned_ids)
        named = " and ".join(
            f"[{', '.join(ended[status])}] as {status}"
            for status in _ENDED_UNFINISHED
            if status in ended
        )
        raise FlowResumeError(
            f"Resume refused: the checkpoint recorded {named}. "
            "Replaying a node that did not complete as terminal skips it and everything "
            "downstream of it, so resuming would finish nothing. Pass "
            "--retry-failed to run them again instead, which re-executes any "
            "side effects their first attempt already had."
        )

    # A failed spawned node is rebuilt to run again exactly as a failed planned
    # one is, so it is a re-running parent by the same reasoning, and its own
    # recorded children are just as superseded. Leaving it out would keep them:
    # unlike a child of a re-running planned op, which the reconstruction's
    # parent-terminal check catches, a child of a spawned parent names a parent
    # that is still in the checkpoint's own list and so passes that check.
    rerun_node_ids = failed_node_ids | set(failed_spawned_ids)
    if checkpoint_spawned and rerun_node_ids:
        checkpoint_spawned = _drop_spawns_under_rerun_parents(checkpoint_spawned, rerun_node_ids)
        dag_state.retry_spawns = checkpoint_spawned
    if checkpoint_spawned:
        _reconstruct_spawned_nodes(
            env,
            plan_result,
            dag_state,
            checkpoint_ops,
            checkpoint_spawned,
            retry_failed=retry_failed,
        )

    graph = env.builder.get_graph()
    degraded: list[str] = []

    for agent_id, node_id in zip(plan_result.agent_ids, dag_state.node_ids, strict=True):
        node = graph.internal_nodes.get(node_id)
        if node is None:
            continue
        entry = checkpoint_ops.get(agent_id)
        if entry and entry.get("status") == "completed":
            node.execution.status = EventStatus.COMPLETED
            node.execution.response = entry.get("response")
        elif (
            entry
            and entry.get("status") in _ENDED_UNFINISHED
            and (not retry_failed or agent_id in held or agent_id in held_repairs)
        ):
            # Replayed as it ended, so the nodes that need it are skipped again.
            node.execution.status = EventStatus.FAILED
            node.execution.response = entry.get("response")
        elif node.metadata.get("inherit_context"):
            # A failed op being re-run reaches here too, and correctly: it is
            # about to run for real, so it needs the same context its first
            # attempt had and resume cannot restore it either.
            degraded.append(agent_id)

    if retry_failed:
        for agent_id, entry in held.items():
            _warn(_held_command_refusal(agent_id, entry))
        for warning in loop_warnings:
            _warn(warning)

    if degraded and not allow_degraded_context:
        raise FlowResumeError(
            "Resume refused: pending op(s) "
            f"{', '.join(degraded)} expect inherited conversational context "
            "that resume cannot restore (v1 restores results-context only). "
            "Pass --allow-degraded-context to run them against an empty "
            "branch instead."
        )


# ── Phase 2: execution ────────────────────────────────────────────────────────


async def _execute_dag(
    env: OrchestrationEnv,
    plan_result: _PlanResult,
    dag_state: _DagState,
    *,
    max_concurrent: int,
    max_ops: int,
    checkpoint_prompt: str = "",
    checkpoint_plan: list[dict] | None = None,
    checkpoint_config: dict | None = None,
    checkpoint_ops_seed: dict[str, dict] | None = None,
    checkpoint_flow_context: dict | None = None,
    checkpoint_spawned_seed: list[dict] | None = None,
    checkpoint_items_seed: dict[str, Any] | None = None,
    team_max_rounds: int = 2,
    checkpoint_skip_ids: set[str] | None = None,
    admission_deadline: float | None = None,
) -> _ExecResult:
    """Drive the planning engine over the DAG and collect per-agent results.
    checkpoint_config gates the checkpoint writer (opt-in); checkpoint_spawned_seed
    carries forward prior-checkpoint spawn entries so a flush before any NEW
    spawn doesn't overwrite `spawned` with `[]` and lose reconstructed work."""
    assignments = plan_result.assignments
    agent_ids = plan_result.agent_ids
    role_by_worker = {
        agent_id: assignment.assignee
        for agent_id, assignment in zip(agent_ids, assignments, strict=True)
    }

    reactive = dag_state.reactive
    spawn_roles = dag_state.spawn_roles
    node_ids = dag_state.node_ids
    known_nodes = dag_state.known_nodes
    known_node_strs = {str(n) for n in known_nodes}
    # A version 2 graph's nodes need every named node completed, take no shared context
    # from a result, and have their start and end written before they run and before
    # their dependents run (ADR-0069 Amendment 6 H2, H9).
    _graph_v2 = getattr(plan_result, "graph_version", None) == 2
    _agent_by_node = (
        {str(node_id): agent_id for node_id, agent_id in zip(node_ids, agent_ids, strict=True)}
        if _graph_v2
        else {}
    )
    # The planned nodes that are commands (H3): their output directory is their own, and one
    # that timed out is recorded so.
    _command_agents = {
        agent_id
        for agent_id, command in zip(
            agent_ids,
            getattr(plan_result, "node_commands", None) or [None] * len(agent_ids),
            strict=True,
        )
        if command is not None
    }
    # A flow node's scope controller: its result is its report on its items (H4), kept in the
    # checkpoint, and no directory is its own.
    _plan_entries = dict(
        zip(
            agent_ids,
            getattr(plan_result, "node_entries", None) or [None] * len(agent_ids),
            strict=True,
        )
    )
    # A flow node's scope controller and a repaired item's selectors and loop node: no
    # worker, no directory of their own, and their results stay in the checkpoint (H5).
    _controller_agents = {
        agent_id
        for agent_id, entry in _plan_entries.items()
        if entry is not None and _WORKERLESS_KEYS & entry.keys()
    }
    # The selectors, whose rejection says only that no repair is needed: the run records no
    # gate rejection for one (H5).
    _selector_agents = {
        agent_id
        for agent_id, entry in _plan_entries.items()
        if entry is not None and "selector" in entry
    }
    # Each repair node's mark and planned inputs; its inputs are filled from its check's
    # result when it starts (H5).
    _repairs = {
        agent_id: (entry["repair"], entry["inputs"])
        for agent_id, entry in _plan_entries.items()
        if entry is not None and "repair" in entry
    }
    deps_by_node = dag_state.deps_by_node
    worker_models = dag_state.worker_models
    role_base = dag_state.role_base
    _op_segments = dag_state.op_segments

    # Shared out-of-band handle for the live executor, populated by
    # DependencyAwareExecutor.__init__; both the control poller and the
    # checkpoint writer's per-completion hook read from it.
    from lionagi.operations.flow import _FlowAdmission

    _executor_ref = _FlowAdmission(admission_deadline, dag_state.replacements)
    wait = vars(env).get("_flow_wait")
    if wait:
        _executor_ref.invoke = wait.invoke
        wait.commands = {
            agent: node
            for agent, node in zip(agent_ids, node_ids, strict=True)
            if agent in _command_agents
        }
    _checkpoint_failures: list[BaseException] = []

    # Handed out on the result so a later phase sharing this engine run can
    # exclude its own node from checkpointing before that node runs. Accepted
    # as an argument so a caller can seed it, since the observer's writes are
    # drained inside this call and a later phase's additions have to be
    # visible to that drain.
    if checkpoint_skip_ids is None:
        checkpoint_skip_ids = set()
    _checkpoint_tasks: list = []
    _outcomes: dict[str, _asyncio.Future] = {}
    if wait:
        wait.saves = _outcomes
    _branch_status_tasks: list = []
    _escalation_link_tasks: list = []
    _segment_tasks: list = []
    _control_log_tasks: list = []

    async def _drain_tasks_bounded(
        tasks: list,
        label: str,
        budget: float,
        scopes: list | None = None,
        *,
        recancel: bool = False,
    ) -> None:
        # A write that never returns must not hold teardown forever. Give in-flight writes
        # *budget* seconds to land, then cancel the survivors once and give them the grace
        # period to unwind; with *recancel*, cancel those still running again every
        # _DRAIN_RECANCEL_SECONDS. Each wait is asyncio.wait under a deadline, which returns at
        # the deadline whatever the tasks do and never cancels them itself, so a write that
        # ignores its cancel is abandoned, not awaited.
        # The budget's scope goes into *scopes*, so a caller can shorten it while it runs.
        with move_on_after(budget) as scope:
            if scopes is not None:
                scopes.append(scope)
            await _asyncio.wait(tasks)
        survivors = [task for task in tasks if not task.done()]
        if survivors:
            for task in survivors:
                task.cancel()
            with move_on_after(_DRAIN_GRACE_SECONDS):
                if recancel:
                    while running := [task for task in survivors if not task.done()]:
                        await _asyncio.wait(running, timeout=_DRAIN_RECANCEL_SECONDS)
                        for task in running:
                            task.cancel()
                else:
                    await _asyncio.wait(survivors)
            abandoned = [task for task in survivors if not task.done()]
            if abandoned:
                _warn(
                    f"abandoned {len(abandoned)} {label} task(s) "
                    "still alive after cancellation grace period"
                )
        # A cancelled task is a lost write: the write body's own ``except Exception`` never
        # sees CancelledError, so without this check nothing records that it never landed.
        cancelled = [task for task in tasks if task.cancelled()]
        if cancelled:
            _warn(f"cancelled {len(cancelled)} {label} task(s) after timeout; write not durable")

    async def _drain_observer_writes(
        *,
        cancellation_in_flight: bool = False,
        in_flight_exc: BaseException | None = None,
    ) -> None:
        """Finish one snapshot of observer persistence work before its DB closes.

        The queues stay live after this call because synthesis reuses the same
        engine run and observer callbacks.  Taking and clearing a snapshot
        makes the drain repeatable without re-reporting an earlier cancelled
        task; work enqueued by a later phase remains visible to the next call.

        *in_flight_exc* is the exception the caller is unwinding with, if any.
        A cancellation that reaches the caller while the drain runs is held
        until the drain ends and raised then, unless the caller was already
        unwinding, in which case its own exception is raised instead.

        A direct ``cancel()`` held this way stays counted on the task
        (``Task.cancelling()``), also when *in_flight_exc* is raised in its
        place. A caller that catches that exception and goes on running calls
        ``uncancel()`` itself if it means to withdraw the request; the drain
        does not withdraw a request it did not make.
        """
        from lionhub.state import engine as _state_engine

        branch_status_tasks, _branch_status_tasks[:] = list(_branch_status_tasks), []
        checkpoint_tasks, _checkpoint_tasks[:] = list(_checkpoint_tasks), []
        segment_tasks, _segment_tasks[:] = list(_segment_tasks), []
        control_log_tasks, _control_log_tasks[:] = list(_control_log_tasks), []
        escalation_link_tasks, _escalation_link_tasks[:] = list(_escalation_link_tasks), []

        # How long one store write may wait for the writer before it fails by itself.
        write_wait = _state_engine.SQLITE_BUSY_TIMEOUT_MS / 1000
        # Set once a cancellation reaches the caller during the drain; from then on the
        # escalation links are under a cancellation too.
        late_cancel: BaseException | None = None
        link_scopes: list = []

        async def _drain() -> None:
            # Every wait here but the checkpoint one is bounded, so a write that never returns
            # cannot hold this drain, or the flow's own timeout, forever. A write abandoned while
            # it holds the store's write lock still holds it, and teardown's own writes wait for
            # that lock. A write still queued for the store when its budget runs out (behind the
            # store's write lock, or for a pooled connection) is cancelled with the rest and
            # reported as not durable.
            if branch_status_tasks:
                # Run data: each write gets as long as a store write may wait for the writer, once
                # for every store write of this drain still running, since each of those may hold
                # the store's write lock ahead of it. Writes made outside this drain are not
                # counted, so one queued behind them can still run out its budget.
                running = sum(
                    not task.done()
                    for task in (
                        *branch_status_tasks,
                        *segment_tasks,
                        *control_log_tasks,
                        *escalation_link_tasks,
                    )
                )
                await _drain_tasks_bounded(
                    branch_status_tasks,
                    "branch-status",
                    running * write_wait + _DRAIN_GRACE_SECONDS,
                )
            if checkpoint_tasks:
                # Not bounded, because it does not suspend: once a checkpoint write holds the
                # writer's lock it is synchronous file I/O, so each task finishes when it runs.
                # A stalled disk blocks the event loop itself there, which no bound could cut.
                outcomes = await _asyncio.gather(*checkpoint_tasks, return_exceptions=True)
                _checkpoint_failures.extend(x for x in outcomes if isinstance(x, BaseException))
            # Session metadata keeps the bound it had, the grace period to land and the grace
            # period to unwind, so one queued behind a link on the write lock can be cut short.
            if segment_tasks:
                await _drain_tasks_bounded(segment_tasks, "segment-metadata", _DRAIN_GRACE_SECONDS)
            if control_log_tasks:
                await _drain_tasks_bounded(
                    control_log_tasks, "control-log-metadata", _DRAIN_GRACE_SECONDS
                )
            if escalation_link_tasks:
                # A link is attribution, not run data. Outside a cancellation it gets its whole
                # retry budget, so that a late retry lands here rather than in a store teardown
                # is about to close; under one it gets the grace period.
                if cancellation_in_flight or late_cancel is not None:
                    budget = _DRAIN_GRACE_SECONDS
                else:
                    budget = (
                        (_ESCALATION_LINK_RETRIES - 1) * _ESCALATION_LINK_RETRY_INTERVAL
                        + _ESCALATION_LINK_RETRIES * write_wait
                        + _DRAIN_GRACE_SECONDS
                    )
                await _drain_tasks_bounded(
                    escalation_link_tasks, "escalation-link", budget, link_scopes, recancel=True
                )

        # The drain runs as a task of its own, so a cancellation of this task, from a cancel
        # scope or a direct cancel(), reaches only this await and not the drain.
        drain = _asyncio.ensure_future(_drain())
        try:
            await shield_quietly(drain)
        except _asyncio.CancelledError as exc:
            late_cancel = exc
            # Links already waiting out their retry budget get the grace period from now on.
            deadline = current_time() + _DRAIN_GRACE_SECONDS
            for scope in link_scopes:
                scope.deadline = min(scope.deadline, deadline)
            # Wait out the rest of the drain. The CancelScope stops a cancel scope from
            # delivering its cancellation again on every pass; a further direct cancel() is
            # absorbed here, and the first cancellation is raised below. A direct cancel()
            # still counts on the task (Task.cancelling()) whichever exception is raised. So an
            # asyncio.timeout() the caller entered before the cancel, whose own deadline then
            # fires, lets its cancellation out as CancelledError instead of TimeoutError; one
            # entered afterwards counts the cancel at entry and raises TimeoutError.
            with CancelScope(shield=True):
                while not drain.done():
                    with contextlib.suppress(_asyncio.CancelledError):
                        await shield_quietly(drain)
        if not drain.cancelled() and drain.exception() is not None:
            logger.warning("observer write drain failed", exc_info=drain.exception())
        if late_cancel is not None:
            if in_flight_exc is not None:
                raise in_flight_exc from late_cancel
            raise late_cancel

    # Restored spawns already consumed spawn budget and exist as completed/
    # failed work; both the budget below and spawn accounting must count them.
    restored_spawn_count = len(checkpoint_spawned_seed or [])
    max_spawn = dag_state.max_spawn
    if max_spawn is None:
        max_spawn = _remaining_spawn_capacity(max_ops, len(assignments), restored_spawn_count)

    _checkpoint_writer: CheckpointWriter | None = None
    if checkpoint_config is not None:
        _ctx_lp = getattr(env, "_live_persist", None)
        # Keep the incoming count and ordinals reserved for this run. Only the
        # spawns rebuilt into the graph belong in the next checkpoint.
        seed = dag_state.retry_spawns
        if seed is None:
            seed = checkpoint_spawned_seed or []
        _checkpoint_writer = CheckpointWriter(
            path=env.run.checkpoint_path,
            session_id=(_ctx_lp or {}).get("session_id") or "",
            prompt=checkpoint_prompt,
            plan=checkpoint_plan or [],
            config=checkpoint_config,
            max_spawn=max_spawn,
            # Seed with prior-checkpoint state (empty on a fresh run) so a
            # resume-of-a-resume can't silently lose context before the next flush.
            flow_context=dict(checkpoint_flow_context or {}),
            ops=dict(checkpoint_ops_seed or {}),
            spawned=list(seed),
            **(checkpoint_items_seed or {}),
        )
        if wait:
            wait.enter("first_checkpoint")
            _checkpoint_writer._deadline = wait
            wait.writer = _checkpoint_writer
        try:
            await _checkpoint_writer.flush()
            if wait:
                wait.enter("worker")
        except Exception as exc:
            if admission_deadline is not None or (not _graph_v2 and seed):
                raise FlowPlanError(f"Could not save the flow plan: {exc}") from exc
        # A fully restored plan may already have finished. Let the executor
        # distinguish restored results from assignments still needing admission.
        if (
            not checkpoint_ops_seed
            and admission_deadline is not None
            and current_time() >= admission_deadline
        ):
            raise LionTimeoutError(
                "Flow timed out before execution. The plan was saved for resume."
            )
    # A command node writes its process group through the run's writer once it starts (H3).
    env.command_checkpoint = _checkpoint_writer
    # Every item of a flow node is in the run's manifest from the start (H8): each item the
    # checkpoint does not hold yet is listed pending, and the manifest is written again.
    flow_items = getattr(env, "flow_items", None)
    if _checkpoint_writer is not None and flow_items:
        await _checkpoint_writer.record_items(
            {
                scope: _pending_item_row(scope, item_id)
                for scope, item_id in flow_items.items()
                if scope not in _checkpoint_writer.items
            }
        )
        _write_manifest(env, _checkpoint_writer)
        await _resend_item_events(env, _checkpoint_writer)

    await _persist_session_phase(env, "executing")
    if reactive:
        scope = "all workers" if spawn_roles is None else f"roles {sorted(spawn_roles)}"
        progress(f"Executing reactive DAG: {len(assignments)} assignments (spawn: {scope})...")
    else:
        progress(f"Executing DAG (reactive off): {len(assignments)} assignments...")
    conc = max_concurrent if max_concurrent > 0 else max(len(assignments), 1)
    # Resume must start the spawn-id ordinal sequence past whatever restored
    # spawns already used (MAX existing + 1, not count — crashes can leave
    # gaps) or a live spawn could reissue a restored spawn_id/artifact dir.
    _spawn_seq_start = 1
    for _entry in checkpoint_spawned_seed or []:
        _sid = _entry.get("spawn_id")
        if not _sid:
            continue
        _, _, _suffix = _sid.rpartition("-")
        if _suffix.isdigit():
            _spawn_seq_start = max(_spawn_seq_start, int(_suffix) + 1)

    heartbeat_interval = 60
    max_idle_seconds = 600
    heartbeat_pid = os.getpid()

    def _persist_segments():
        ctx = getattr(env, "_live_persist", None)
        if not ctx or not ctx.get("db"):
            return
        extras = getattr(env, "_finalize_extras", {}) or {}
        extras["segments"] = _op_segments
        env._finalize_extras = extras

        async def _do():
            try:
                # Merge kill-identity markers last so segment writes keep the PID.
                _markers = ctx.get("identity_markers") or {}
                await _persist_node_metadata_patch(
                    ctx["db"], ctx["session_id"], {**extras, **_markers}
                )
            except Exception:
                logger.warning(
                    "segment metadata write failed for session %s",
                    ctx["session_id"],
                    exc_info=True,
                )

        _segment_tasks.append(_asyncio.ensure_future(_do()))

    def _update_branch_status(branch_name: str, new_status: str):
        ctx = getattr(env, "_live_persist", None)
        if not ctx or not ctx.get("db"):
            return
        branch = next((b for b in env.session.branches if b.name == branch_name), None)
        if not branch:
            return

        async def _do():
            with contextlib.suppress(Exception):
                kw = {"status": new_status}
                if new_status == "running":
                    kw["started_at"] = time.time()
                elif new_status in ("completed", "failed"):
                    kw["ended_at"] = time.time()
                await ctx["db"].update_branch(str(branch.id), **kw)

        _branch_status_tasks.append(_asyncio.ensure_future(_do()))

    def _record_segment(op_id: str, branch_name: str, new_status: str):
        branch = next((b for b in env.session.branches if b.name == branch_name), None)
        branch_id = str(branch.id) if branch else ""
        now = time.time()
        if new_status == "running":
            _op_segments.append(
                {
                    "op_id": op_id,
                    "branch_id": branch_id,
                    "branch_name": branch_name,
                    "status": "running",
                    "started_at": now,
                    "ended_at": None,
                    "last_heartbeat_at": None,
                }
            )
        else:
            for seg in reversed(_op_segments):
                if seg["op_id"] == op_id:
                    seg["status"] = new_status
                    seg["ended_at"] = now
                    break
        _persist_segments()

    async def _record_planned(agent_id: str, *, status: str, **fields: Any) -> None:
        """Write one planned op's end to the checkpoint. An op that completed in this run
        has its artifact directory digested first, its response file left out when the run
        writes one there; an op an earlier run completed keeps the digest it recorded."""
        artifact_dir = dag_state.prior_artifact_dirs.get(agent_id) or env.run.agent_artifact_dir(
            agent_id
        )
        files_sha256 = None
        if status == "completed" and agent_id not in dag_state.prior_artifact_dirs:
            own = agent_id in _command_agents or agent_id in _controller_agents
            files_sha256 = await _asyncio.to_thread(
                artifact_dir_digest,
                artifact_dir,
                skip=None if own else _response_file(agent_id),
            )
        await _checkpoint_writer.record(
            agent_id,
            status=status,
            # A pre-completed op's files stay in the run that wrote them.
            artifact_dir=str(artifact_dir),
            files_sha256=files_sha256,
            **fields,
        )

    _restored_spawns = {
        row["node_id"] for row in checkpoint_spawned_seed or () if row.get("status") == "completed"
    }

    def _checkpoint_record(sig, status: str) -> None:
        """Fire-and-forget the checkpoint write for one op's outcome. sig.op_id
        (not sig.name, which a spawned clone can share with a planned node)
        routes to record() vs record_spawned() to avoid key collisions."""
        if _checkpoint_writer is None:
            return
        # A node a later phase adds to the graph is neither a planned op nor a
        # reactive spawn, and both branches below are wrong for it: record()
        # would write the planned `ops` keyspace under a name no plan entry
        # claims, and record_spawned() would hand resume something it rebuilds
        # into the fresh graph as pre-completed work. The spawn soundness
        # checks do not stop that, because they are written for role-spawned
        # nodes and such a node passes each one vacuously -- no assignee, so
        # the assignee/spawn_id pairing check does not apply, and no parent, so
        # the parent-terminal check does not apply. Not recording is the honest
        # answer: nothing about the phase needs restoring, since it is derived
        # from results the checkpoint already holds.
        if sig.op_id in checkpoint_skip_ids or sig.op_id in _restored_spawns:
            return
        if _graph_v2 and sig.op_id in known_node_strs:
            # A version 2 node's end is written by _on_operation_ended, awaited before any
            # dependent of it starts.
            return
        executor = _executor_ref.get("executor")
        response = None
        flow_ctx = None
        if executor is not None:
            with contextlib.suppress(Exception):
                from lionagi.protocols.ids import to_uuid

                response = executor.results.get(to_uuid(sig.op_id))
            with contextlib.suppress(Exception):
                flow_ctx = dict(executor.context.content)
        if sig.op_id in known_node_strs:
            write = _record_planned(
                sig.name, status=status, response=response, flow_context=flow_ctx
            )
        else:
            write = _save_spawn(sig.op_id, sig.parent_id, status, response, flow_ctx)
        task = _asyncio.ensure_future(write)
        _checkpoint_tasks.append(task)
        _outcomes[sig.op_id] = task

    def _spawn_row(
        op_id: str, parent_id: str | None, status: str, response: Any
    ) -> tuple[dict[str, Any], bool]:
        """Build one spawned node's checkpoint row from the graph edge and the restrictions
        of the actual branch, and say whether its save must also publish the planned node ids.

        Writes nothing; :func:`_save_spawn` orders the save behind the parent's outcome.
        """
        from lionagi.protocols.ids import to_uuid

        node = None
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            node = env.builder.get_graph().internal_nodes.get(to_uuid(op_id), None)
        if node is None and status == "pending":
            raise FlowPlanError("Cannot checkpoint missing deferred operation.")
        meta = node.metadata if node is not None else {}
        params = node.parameters if node is not None else {}

        def parameter(key: str) -> Any:
            return params.get(key) if isinstance(params, dict) else getattr(params, key, None)

        entry = {
            "node_id": op_id,
            "status": status,
            "response": response,
            "operation": node.operation if node is not None else None,
            "instruction": parameter("instruction"),
            "context": parameter("context"),
            "assignee": meta.get("assignee"),
            "spawn_id": meta.get("spawn_id"),
            # An observer can see the logical emitter before it sees NodeSpawned.
            "parent_id": meta.get("parent_id", parent_id),
            "emitter_workload": meta.get("emitter_workload"),
            "emitter_confinement": meta.get("emitter_confinement"),
            "emitter_contains_user_settings": bool(meta.get("emitter_contains_user_settings")),
            "profile_mcp_disabled": bool(meta.get("profile_mcp_disabled")),
        }
        if parameter("actions") is True and (status != "completed" or meta.get("escalated_from")):
            entry["actions"] = True
        if meta.get("escalated_from") is not None:
            entry["escalated_from"] = str(meta["escalated_from"])
        if "escalated_from" in entry or status == "pending":
            executor = _executor_ref.get("executor")
            for key in ("workload", "confinement"):
                value = _escalation_retry_workload(executor, node, key=key)
                if value is not _NO_RECORDED_BRANCH_MODEL and value is not None:
                    entry[f"emitter_{key}"] = value
            branch = executor.operation_branches.get(node.id)
            if _claude_worker_contained(getattr(branch, "chat_model", None)):
                entry["emitter_contains_user_settings"] = True
            if _profile_mcp.branch_disables_mcp(branch):
                entry["profile_mcp_disabled"] = True
        if status == "pending":
            _check_pending_spawn(entry)
        # Untimed and legacy runs must promote before the first splice, even when
        # that retry completed immediately and no pending intent was ever written.
        return entry, "escalated_from" in entry or status == "pending"

    async def _save_spawn(
        op_id: str, parent_id: str | None, status: str, response: Any, flow_context: dict | None
    ) -> None:
        """Save one spawned node's row once its parent's outcome is on disk."""
        entry, promote = _spawn_row(op_id, parent_id, status, response)
        # A planned emitter's digest may still be running in another thread.
        # Publish its outcome before exposing a dependent or a splice.
        anchor = _outcomes.get(entry["parent_id"])
        if anchor is not None and anchor is not _asyncio.current_task():
            await anchor
        await _checkpoint_writer._save_spawn(
            entry, flow_context, planned_ids=list(map(str, node_ids)) if promote else None
        )

    def _on_node_started(sig, _ctx):
        progress(f"  ▶ {sig.name} started")
        _update_branch_status(sig.name, "running")
        _record_segment(sig.op_id, sig.name, "running")

    def _on_node_completed(sig, _ctx):
        progress(f"  ✓ {sig.name} done ({sig.elapsed:.1f}s)")
        _update_branch_status(sig.name, "completed")
        _record_segment(sig.op_id, sig.name, "completed")
        _checkpoint_record(sig, "completed")

    def _on_node_failed(sig, _ctx):
        if wait and wait.stopped is None and current_time() < wait.cutoff:
            wait.failed = True
        progress(f"  ✗ {sig.name} FAILED ({sig.elapsed:.1f}s)")
        _update_branch_status(sig.name, "failed")
        _record_segment(sig.op_id, sig.name, "failed")
        _checkpoint_record(sig, "failed")

    def _planned_agent(operation) -> str | None:
        """The agent id of a planned node this run checkpoints, or None."""
        op_id = str(operation.id)
        if _checkpoint_writer is None or op_id in checkpoint_skip_ids:
            return None
        return _agent_by_node.get(op_id)

    async def _on_operation_starting(operation) -> None:
        # A version 2 node's start, with a new execution number and the settings its
        # worker resolved, is on disk before the node runs (ADR-0069 Amendment 6 H9).
        agent_id = _planned_agent(operation)
        if agent_id is not None:
            settings = getattr(env, "worker_settings", {}).get(agent_id)
            inputs = None
            if agent_id in _repairs:
                # Repair R<k> receives the result of check G(k-1), written with its start, so
                # a repair run again receives the same bytes (H5). An entry that already
                # holds inputs keeps them.
                mark, planned = _repairs[agent_id]
                check = _checkpoint_writer.ops.get(mark["check"])
                result = check.get("response") if isinstance(check, dict) else None
                inputs = {**(planned or {}), "check": result}
            await _checkpoint_writer.started(agent_id, settings=settings, inputs=inputs)

    async def _on_operation_ended(operation) -> None:
        # Its end is on disk before any dependent of it starts: the executor awaits this
        # before it releases them. A node skipped for a failed need is recorded skipped.
        from lionagi.protocols.types import EventStatus

        agent_id = _planned_agent(operation)
        if agent_id is None:
            return
        executor = _executor_ref.get("executor")
        status = operation.execution.status
        if status == EventStatus.CANCELLED:
            # A cancelled node keeps its start as the last word, so a resume runs it again
            # under a new execution number. One whose cancellation is raised never reaches
            # this hook; this is one whose call ended cancelled without raising.
            return
        if status == EventStatus.SKIPPED:
            outcome = "skipped"
        elif status == EventStatus.COMPLETED and operation.id not in executor.failed_operations:
            outcome = "completed"
        else:
            outcome = "failed"
            kept = executor.results.get(operation.id)
            if (
                agent_id in _command_agents
                and isinstance(kept, dict)
                and kept.get("status") == "timed_out"
            ):
                outcome = "timed_out"
        # What a version 2 node left goes on its entry, so a resume counts it (H6).
        collected = env.node_artifacts.get(agent_id)
        await _record_planned(
            agent_id,
            status=outcome,
            response=executor.results.get(operation.id),
            flow_context=dict(executor.context.content),
            **(
                {
                    "artifacts": collected["artifacts"],
                    "artifacts_complete": collected["complete"],
                }
                if collected is not None
                else {}
            ),
        )

    # ADR-0034 §4: run_dag drives the session bus; observers above consume the signals.
    async def _heartbeat_loop() -> None:
        previous_cpu_sample: _DescendantCpuSample | None = None
        while True:
            await sleep(heartbeat_interval)
            _now = time.time()
            current_cpu_sample = _sample_descendant_cpu(heartbeat_pid)
            for _seg in _op_segments:
                if _seg["status"] != "running":
                    continue
                _elapsed = _now - _seg.get("started_at", _now)
                _seg["last_heartbeat_at"] = _now
                progress(f"  · {_seg['branch_name']} heartbeat {_elapsed / 60:.0f}m")
                warning = _heartbeat_warning(
                    _seg,
                    now=_now,
                    max_idle_seconds=max_idle_seconds,
                    sample_interval_seconds=heartbeat_interval,
                    previous=previous_cpu_sample,
                    current=current_cpu_sample,
                )
                if warning is not None:
                    progress(warning)
            previous_cpu_sample = current_cpu_sample

    # ADR-0069 D1: control poller, the only consumer of session_controls rows.
    # _executor_ref is populated synchronously by DependencyAwareExecutor's
    # __init__, so the window below is at most one event-loop tick.
    _control_log: list[dict] = []

    def _persist_control_log() -> None:
        ctx = getattr(env, "_live_persist", None)
        if not ctx or not ctx.get("db"):
            return
        extras = getattr(env, "_finalize_extras", {}) or {}
        extras["controls"] = _control_log
        env._finalize_extras = extras

        async def _do():
            try:
                _markers = ctx.get("identity_markers") or {}
                await _persist_node_metadata_patch(
                    ctx["db"], ctx["session_id"], {**extras, **_markers}
                )
            except Exception:
                logger.warning(
                    "control-log metadata write failed for session %s",
                    ctx["session_id"],
                    exc_info=True,
                )

        _control_log_tasks.append(_asyncio.ensure_future(_do()))

    # Only wired when team messaging + reactive mode are on and at least
    # one worker got a branch built (nothing to inject otherwise).
    _team_coordinator: Any = None
    if (
        env.team_data
        and getattr(env, "messenger", None) is not None
        and dag_state.reactive
        and dag_state.worker_branches
    ):
        from ._orchestration import make_team_lifecycle_coordinator

        _team_coordinator = make_team_lifecycle_coordinator(
            env.team_data["id"],
            agent_ids,
            dag_state.worker_branches,
            messenger_bound=dag_state.messenger_bound,
            max_rounds=team_max_rounds,
            exchange=getattr(env, "exchange", None),
            # env.team_data is the snapshot `_load_team`/`_create_fanout_team`
            # returned when this run attached/created the team, before this
            # run posted anything — its message count is exactly this run's
            # history boundary (0 for a freshly created team).
            message_boundary=len(env.team_data.get("messages", [])),
        )
        env.messenger.on("done", _team_coordinator.on_done)
        env.messenger.on("finished", _team_coordinator.on_finished)

    def _artifact_defaults_for_assignee(assignee: str | None) -> dict | None:
        role = role_by_worker.get(assignee, assignee)
        return dag_state.role_artifact_defaults.get(role) if role else None

    def _decorate_team_round_artifacts(operation: Any) -> None:
        """Tell a stamped team round about the contract its result will register."""
        assignee = operation.metadata.get("assignee")
        spawn_id = operation.metadata.get("spawn_id")
        if not spawn_id:
            return
        leg_expected = _leg_artifact_entries(spawn_id, _artifact_defaults_for_assignee(assignee))
        artifact_note = _artifact_directive(env.run, spawn_id, leg_expected)
        params = operation.parameters
        if not isinstance(params, dict):
            raise TypeError("team round operation parameters must be a dictionary")
        context = params.setdefault("context", [])
        context.append({"artifact_instructions": artifact_note})
        env.expect_worker(spawn_id)

    def _on_team_op_complete(node: Any) -> None:
        """ReactiveExecutor.on_op_complete callback: race-free inject() for
        team wakeup rounds. Called for every completed node."""
        if _team_coordinator is None:
            return
        executor = _executor_ref.get("executor")
        if executor is None:
            return
        try:
            state = _team_coordinator.check_round()
        except FileNotFoundError:
            return  # team file transiently unavailable — next node retries
        except Exception as e:  # noqa: BLE001 — never let a coordinator bug kill the run
            logger.warning("team round: check_round() failed: %s", e)
            return
        if not state.should_continue:
            return
        batch_size = sum(
            worker in _team_coordinator.worker_branches for worker in state.pending_targets
        )
        if batch_size and not executor.can_inject(batch_size):
            logger.warning(
                "team round: wakeup batch of %d exceeds remaining operation capacity",
                batch_size,
            )
            return
        try:
            new_ops = _team_coordinator.build_round_operations(state, prompt=checkpoint_prompt)
        except Exception as e:  # noqa: BLE001
            logger.warning("team round: build_round_operations() failed: %s", e)
            return
        injected = []
        for op in new_ops:
            _decorate_team_round_artifacts(op)
            if executor.inject(op, independent=True):
                injected.append(op)
            else:
                logger.warning(
                    "team round: inject() rejected op %s (flow no longer running)",
                    str(getattr(op, "id", op))[:8],
                )
        if injected:
            progress(
                f"  ↻ team round {_team_coordinator.rounds_run}: "
                f"woke {', '.join(sorted(state.pending_targets))}"
            )

    def _link_escalation_mirror(node: Any) -> None:
        """Attribute an escalation child's CLI transcript to this run.

        No-ops for anything that isn't an escalation child (no ``escalated_from``
        metadata) or that didn't run on a CLI engine (``provider_session_id`` unset —
        API-provider retries have nothing for the transcript mirror to link). The
        session uid a CLI engine reports is the same one the mirror keys its session
        row by, so it is the only thing this run and a detached mirror sweep share.
        """
        metadata = getattr(node, "metadata", None)
        parent_op_id = metadata.get("escalated_from") if metadata else None
        if not parent_op_id:
            return
        chat_model = getattr(getattr(node, "_branch", None), "chat_model", None)
        session_uid = getattr(chat_model, "provider_session_id", None) if chat_model else None
        if not session_uid:
            return
        ctx = getattr(env, "_live_persist", None)
        db = ctx.get("db") if ctx else None
        if db is None:
            return
        escalated_label = metadata.get("escalated_from_name") or parent_op_id[:8]
        display_name = f"escalation of {escalated_label}"
        project = getattr(env, "_project", None)
        project_source = "escalation_parent" if project else None

        async def _do() -> None:
            from lionhub.state.claude_mirror import link_escalation_session

            for attempt in range(_ESCALATION_LINK_RETRIES):
                if attempt:
                    await sleep(_ESCALATION_LINK_RETRY_INTERVAL)
                try:
                    linked = await link_escalation_session(
                        db,
                        session_uid=session_uid,
                        run_id=env.run.run_id,
                        name=display_name,
                        project=project,
                        project_source=project_source,
                        parent_op_id=parent_op_id,
                    )
                except Exception:  # noqa: BLE001 — a link failure must not affect the run
                    logger.exception(
                        "escalation mirror link failed for session %s", session_uid[:8]
                    )
                    return
                if linked:
                    return
            logger.warning(
                "escalation mirror link: no mirrored session for %s after %d retries",
                session_uid[:8],
                _ESCALATION_LINK_RETRIES,
            )

        _escalation_link_tasks.append(_asyncio.ensure_future(_do()))

    def _on_op_complete(node: Any) -> None:
        """ReactiveExecutor.on_op_complete callback: called for every completed node."""
        _link_escalation_mirror(node)
        _on_team_op_complete(node)

    async def _control_poll_loop() -> None:
        while True:
            await sleep(_CONTROL_POLL_INTERVAL)
            ctx = getattr(env, "_live_persist", None)
            if not ctx or not ctx.get("db"):
                continue
            executor = _executor_ref.get("executor")
            if executor is None:
                continue
            try:
                pending = await ctx["db"].list_pending_session_controls(ctx["session_id"])
            except Exception as exc:  # noqa: BLE001 — transient DB hiccup, retry next tick
                logger.debug("control poll: transient error listing pending controls: %s", exc)
                continue
            for row in pending:
                applied_result = await _apply_session_control(ctx["db"], executor, row)
                if applied_result == _CONTROL_UNSTAMPED:
                    break
                if applied_result is not None:
                    _control_log.append(
                        {
                            "id": row["id"],
                            "verb": row["verb"],
                            "result": applied_result,
                            "ts": time.time(),
                        }
                    )
                    _persist_control_log()

    from lionagi.session.signal import NodeCompleted, NodeFailed, NodeStarted
    from lionhub.orchestration.engines import PlanningEngine

    env.session.observe(NodeStarted, handler=_on_node_started)
    env.session.observe(NodeCompleted, handler=_on_node_completed)
    env.session.observe(NodeFailed, handler=_on_node_failed)
    eng_run = PlanningEngine().new_run(session=env.session)

    def _decorate_spawn_instruction(req: SpawnRequest, spawn_id: str) -> str:
        """Give a reactively spawned node the same artifact-dir + REQUIRED
        text a planned leg gets, mirroring the block _build_dag composes."""
        role_defaults = _artifact_defaults_for_assignee(req.assignee)
        leg_expected = _leg_artifact_entries(spawn_id, role_defaults)
        note = _artifact_directive(env.run, spawn_id, leg_expected)
        # A node whose instruction has been composed is a worker this run
        # intends to have, whatever provider it turns out to run under.
        env.expect_worker(spawn_id)
        return f"{req.instruction}\n\n{note}"

    _role_spawn_node = (
        role_node_builder(
            role_base,
            decorate_instruction=_decorate_spawn_instruction,
            role_aliases=role_by_worker,
            start=_spawn_seq_start,
        )
        if reactive
        else None
    )

    def _build_spawn_node(req: SpawnRequest, emitter: Any) -> Any:
        # Whether the worker that emitted the request ran contained is recorded for
        # _spawn_branch_setup. A request naming no assignee can be cloned from the
        # orchestrator's branch (an independent one always is), so for it the class
        # of that worker is recorded too. A heavy worker carries no key, and nothing
        # is recorded for its spawn. The worker's confinement, when it differs from its
        # workload, is recorded beside it: the clone is confined as the worker was. Both
        # are read before the node is built, so a refused request leaves no expected worker.
        workload = None
        confinement = None
        contained = False
        executor = _executor_ref.get("executor")
        emitter_model = None
        emitter_branch = None
        if emitter is not None and executor is not None:
            emitter_branch = executor.operation_branches.get(emitter.id)
            if emitter_branch is not env.orc_branch:
                emitter_model = getattr(emitter_branch, "chat_model", None)
        if emitter_model is not None:
            # Recorded whatever role the request names, so a contained worker cannot
            # obtain an agent that reads the settings it does not: a named role's
            # branch reads them unless that role is contained too.
            contained = _claude_worker_contained(emitter_model)
            if not req.assignee:
                emitter_kwargs = emitter_model.endpoint.config.kwargs
                workload = emitter_kwargs.get("workload")
                confinement = emitter_kwargs.get("confinement")
                held = confinement or workload
                if held is not None:
                    # An independent one runs on the orchestrator's engine, and a class
                    # confines each engine differently, an API model's not at all: on
                    # another engine it would not be held as the worker that asked is. A
                    # dependent one is cloned from that worker's branch and runs on its engine.
                    orc_model = getattr(env.orc_branch, "chat_model", None)
                    from lionagi.service.connections.registry import EndpointRegistry

                    # Compared as the providers the spellings resolve to: "claude" and
                    # "claude_code" are one engine.
                    asked_on = EndpointRegistry.canonical_provider(
                        emitter_model.endpoint.config.provider
                    )
                    runs_on = (
                        EndpointRegistry.canonical_provider(orc_model.endpoint.config.provider)
                        if orc_model is not None
                        else None
                    )
                    if getattr(req, "independent", False) and runs_on != asked_on:
                        raise CLIInputRefusedError(
                            f"spawn refused: an independent agent naming no assignee runs on "
                            f"the orchestrator's engine ({runs_on}), and the {held} "
                            f"worker that asked for it runs on {asked_on}, where {held} "
                            "confines an agent differently. Name an assignee from the roster, "
                            "or ask for a dependent agent, which runs on the asking worker's "
                            "engine."
                        )
            if contained:
                # The branch the node will be cloned from, chosen as role_node_builder and
                # _assign_injected_branch choose it: a named role's (an exact key before a
                # team instance's alias), else the orchestrator's for an independent agent
                # and the asking worker's own for a dependent one.
                if req.assignee:
                    target = role_base.get(req.assignee) or role_base.get(
                        role_by_worker.get(req.assignee, req.assignee)
                    )
                elif getattr(req, "independent", False):
                    target = env.orc_branch
                else:
                    target = emitter_branch
                runs_on = _uncontainable_cli_provider(getattr(target, "chat_model", None))
                if runs_on is not None:
                    who = f"role {req.assignee!r}" if req.assignee else "the orchestrator"
                    raise CLIInputRefusedError(
                        "spawn refused: the worker that asked for it runs with no settings "
                        f"files read (contain_user_settings), and {who} runs on {runs_on}, "
                        "which would read its own user settings. Name a Claude or codex role, "
                        "or ask for a dependent agent, which runs on the asking worker's engine."
                    )
        target_branch = (
            role_base.get(req.assignee) or role_base.get(role_by_worker.get(req.assignee))
            if req.assignee
            else None
        )
        profile_mcp_disabled = _profile_mcp.branch_disables_mcp(
            emitter_branch
        ) or _profile_mcp.branch_disables_mcp(target_branch)
        if profile_mcp_disabled:
            _profile_mcp.check_config_for(
                CLIInputRefusedError, env.mcp_config_explicit, action="spawn"
            )
        node = _role_spawn_node(req, emitter)
        if getattr(req, "independent", False):
            node.metadata["parent_id"] = None
        if workload is not None:
            node.metadata["emitter_workload"] = workload
        if confinement is not None:
            node.metadata["emitter_confinement"] = confinement
        if contained:
            node.metadata["emitter_contains_user_settings"] = True
        if profile_mcp_disabled:
            node.metadata["profile_mcp_disabled"] = True
        return node

    def _spawn_branch_setup(operation: Any, branch: Any) -> None:
        """Assign a spawned node its artifact destination.

        CLI branches receive it as a workspace; other providers get output-only wording.
        """
        spawn_id = operation.metadata.get("spawn_id") if operation is not None else None
        if not spawn_id:
            return
        artifact_dir = env.run.agent_artifact_dir(spawn_id)
        artifact_dir.mkdir(parents=True, exist_ok=True)
        env.worker_artifact_dirs[spawn_id] = artifact_dir
        chat_model = getattr(branch, "chat_model", None)
        is_cli = bool(chat_model and getattr(chat_model, "is_cli", False))
        source_branch = getattr(branch, "metadata", {}).get("clone_from")
        orchestrator_clone = source_branch is env.orc_branch
        profile_mcp_disabled = (
            bool(operation.metadata.get("profile_mcp_disabled"))
            or _profile_mcp.branch_disables_mcp(source_branch)
            or env.mcp_disabled_by_profile
        )
        if profile_mcp_disabled:
            _profile_mcp.check_config_for(
                CLIInputRefusedError, env.mcp_config_explicit, action="spawn"
            )
            operation.metadata["profile_mcp_disabled"] = True
            _profile_mcp.record_on_branch(branch, env.mcp_launch_dir)
        # The clone inherits the emitter's prompt. Retarget its destination and
        # only describe that destination as a workspace when one is assigned.
        _retarget_spawn_prompt(
            branch,
            artifact_dir,
            workspace_assigned=is_cli,
        )

        if not is_cli:
            return
        if orchestrator_clone:
            # A copy of the orchestrator's model carries the tool settings of the
            # orchestrator's profile, which confine the orchestrator's own process. With
            # no role behind the request the spawn runs as a planned worker with no role
            # does: contained, it gets the contained tool set and the run's servers;
            # otherwise it has no tool settings. A class's denials (``workload: light``)
            # come from the workload, set below, not from these.
            for tool_field in _PROFILE_TOOL_FIELDS:
                chat_model.endpoint.config.kwargs.pop(tool_field, None)
        # A spawned node is a worker the run starts: a codex one keeps the user's
        # CLI config out, as a planned worker does. Its model is a copy (Branch.clone).
        # A copy of a contained Claude branch stays contained, its model a copy too. A
        # copy of the orchestrator's branch, or of a named role's that is not contained,
        # reads the settings files, so it is contained here when the worker that asked
        # for it was (recorded by _build_spawn_node).
        from ._orchestration import _isolate_worker_cli_config

        # A spawned node is a copy of the branch it was cloned from (the orchestrator's,
        # a named role's worker or the asking worker), so its khive servers act as that
        # branch's profile; a source the run did not build acts as the anonymous child.
        khive_actors = getattr(env, "khive_actors", None)
        if not isinstance(khive_actors, dict):
            khive_actors = {}
        source_id = getattr(source_branch, "id", None)
        spawn_khive_actor = khive_actors.get(str(source_id)) if source_id is not None else None
        if spawn_khive_actor is None:
            spawn_khive_actor = run_khive_actor(None)
        branch_id = getattr(branch, "id", None)
        if branch_id is not None:
            khive_actors[str(branch_id)] = spawn_khive_actor
        worker_mcp_servers = (
            {}
            if profile_mcp_disabled
            else attribute_khive_servers(
                getattr(env, "mcp_servers", None), spawn_khive_actor, cwd=artifact_dir
            )
        )
        assignee = operation.metadata.get("assignee")
        _isolate_worker_cli_config(
            chat_model,
            contain_user_settings=bool(operation.metadata.get("emitter_contains_user_settings")),
            mcp_server_names=worker_mcp_servers or (),
            role=role_by_worker.get(assignee, assignee),
        )
        contained = _claude_worker_contained(chat_model)
        if orchestrator_clone and not env.effort:
            # A copy of the orchestrator's model carries the effort that model was
            # built with, which a codex orchestrator derives from the user config
            # this node no longer loads. With no run-wide effort asked for, it runs
            # at what a planned worker with no role effort gets. An effort a codex
            # profile the orchestrator's spec names sets as an override stays, as it
            # does on a planned worker built from that spec.
            from lionhub.agent.factory import _canonical_provider
            from lionhub.providers.model_spec import PROVIDER_EFFORT_KWARG

            effort_kwarg = PROVIDER_EFFORT_KWARG.get(
                _canonical_provider(chat_model.endpoint.config.provider)
            )
            if effort_kwarg:
                chat_model.endpoint.config.kwargs.pop(effort_kwarg, None)
        # A clone of the orchestrator's branch would carry the run's whole set,
        # job control included. A spawned node is a leaf like a planned worker
        # and gets the worker set the same way, as its whole set; a contained one
        # gets it whole even when the run resolved none (_worker_mcp_hand_off).
        servers, exclusive = _worker_mcp_hand_off(worker_mcp_servers, contained=contained)
        _hand_mcp_servers(chat_model, servers, label=spawn_id, exclusive=exclusive)
        kwargs = chat_model.endpoint.config.kwargs
        strip_connector_grant(kwargs)
        # A clone of the orchestrator's branch takes the class of the worker that
        # asked for it, recorded by _build_spawn_node, so a light worker cannot
        # obtain a heavy agent. The orchestrator's own class confines only its own
        # process: with no worker behind the request, the spawn runs as a bare
        # worker does, heavy, the class an absent key means. The worker's
        # confinement is carried the same way, so the clone's sandbox is the one
        # the worker's profile declared and not its admission class.
        if orchestrator_clone:
            for key in ("workload", "confinement"):
                emitter_class = operation.metadata.get(f"emitter_{key}")
                if emitter_class is None:
                    kwargs.pop(key, None)
                else:
                    kwargs[key] = emitter_class
        kwargs["repo"] = artifact_dir
        project_root = str(Path(env.cwd).resolve()) if env.cwd else str(Path.cwd().resolve())
        add_dir = kwargs.setdefault("add_dir", [])
        if not _is_light_codex(chat_model) and project_root not in add_dir:
            add_dir.append(project_root)
        # The same team grant a planned worker gets: a codex spawn in team mode
        # needs the teams directory writable, and a light one is refused for it.
        # An alias ("openai-codex") is the same provider.
        from lionagi.service.connections.registry import EndpointRegistry

        if (
            getattr(env, "team_data", None)
            and EndpointRegistry.canonical_provider(chat_model.endpoint.config.provider) == "codex"
        ):
            from .. import team as _team_module

            teams_dir = str(_team_module.teams_root().resolve())
            if teams_dir not in add_dir:
                add_dir.append(teams_dir)

    # An initial graph node bypasses the executor's injected-branch hook. Apply
    # the same isolation, profile and artifact settings before admitting it.
    for operation, source in dag_state.spawn_sources:
        clone = source.clone(sender=env.session.id)
        _register_clone_khive_actor(env, clone, source)
        env.session.include_branches(clone)
        if env._live_persist:
            register_branch_hook(env._live_persist, clone)
        _spawn_branch_setup(operation, clone)
        operation.branch_id = clone.id

    t_exec = time.monotonic()
    # The run-start publish is bounded the same way as the stop marker, and has
    # the same limit: a cooperative write is cut at the budget, while one parked
    # in the store driver's busy wait keeps the writer lock until that call
    # returns, so run start can wait out the driver's busy wait on a stalled
    # store, which can run past the nominal busy timeout.
    await _persist_control_poller_state_bounded(env, "active")
    _hb_task = _asyncio.ensure_future(_heartbeat_loop())
    _ctl_task = _asyncio.ensure_future(_control_poll_loop())
    _exchange = getattr(env, "exchange", None)
    _exch_task = _asyncio.ensure_future(_exchange.run(0.5)) if _exchange is not None else None
    _dag_exc: BaseException | None = None
    try:
        dag_result = await eng_run.run_dag(
            env.builder.get_graph(),
            reactive=reactive,
            spawn_type=SpawnRequest if reactive else None,
            node_builder=_build_spawn_node if reactive else None,
            max_spawn=max_spawn,
            max_concurrent=conc,
            verbose=env.verbose,
            executor_ref=_executor_ref,
            context=checkpoint_flow_context,
            on_branch_created=lambda branch: (
                register_branch_hook(env._live_persist, branch) if env._live_persist else None
            ),
            spawn_branch_setup=_spawn_branch_setup if reactive else None,
            on_op_complete=_on_op_complete,
            **(
                {
                    "needs_all_success": True,
                    "merge_response_context": False,
                    "on_operation_starting": _on_operation_starting,
                    "on_operation_ended": _on_operation_ended,
                }
                if _graph_v2
                else {}
            ),
        )
        if wait:
            wait.enter("result_save")
    except BaseException as exc:
        _dag_exc = exc
        if wait and isinstance(exc, Exception) and current_time() < wait.cutoff:
            wait.failed = True
        raise
    finally:
        # What the teardown ends with, if anything, and whether a cancellation is in flight.
        _unwinding: BaseException | None = _dag_exc
        _cancelled = isinstance(_dag_exc, _asyncio.CancelledError)
        try:
            _hb_task.cancel()
            if _exch_task is not None:
                _exchange.stop()
            # Publish the stop, then cancel the poll loop. Once the marker commits,
            # admission refuses new controls. A control admitted before that -- while
            # this write runs, after the write outlives its budget, or after a native
            # cancellation interrupts the wait -- may never be applied once the loop is
            # gone; _run_flow's teardown closes every such control as rejected after the
            # session is terminal, so none is left pending. Ordered after the heartbeat
            # and exchange stops above so the write cannot delay or skip them, and
            # shielded against cooperative cancellation. The cancel runs in the finally
            # either way.
            try:
                with CancelScope(shield=True):
                    await _persist_control_poller_state_bounded(env, "stopped")
            finally:
                _ctl_task.cancel()
            # Waited, not awaited: awaiting a cancelled task under suppress(CancelledError)
            # would also swallow a cancellation of this task arriving meanwhile.
            await _asyncio.wait({_hb_task, _ctl_task})
            for _bg in (_hb_task, _ctl_task):
                with contextlib.suppress(_asyncio.CancelledError):
                    _bg.result()
            if _exch_task is not None:
                await _asyncio.wait({_exch_task})
                with contextlib.suppress(_asyncio.CancelledError):
                    _exch_task.result()
                # Route any final outbox sends left over after the last collect tick.
                await _exchange.collect_all()
        except BaseException as exc:
            _cancelled = _cancelled or isinstance(exc, _asyncio.CancelledError)
            if _dag_exc is not None and isinstance(exc, _asyncio.CancelledError):
                # As in the drain: a cancellation that lands while the run is already unwinding
                # with its own exception is raised as that exception's cause, not in its place.
                raise _dag_exc from exc
            _unwinding = exc
            raise
        finally:
            # Drained whatever the teardown above raised, so a failure there cannot skip it.
            try:
                await _drain_observer_writes(
                    cancellation_in_flight=_cancelled,
                    in_flight_exc=_unwinding,
                )
            finally:
                # A run cut short ends its item events' sends, and a cancelled one writes the
                # items it cut (H8).
                if _unwinding is not None:
                    await _cut_item_delivery(env, cancelled=_cancelled)
    # The run's item events go out before its own terminal notice: it waits for their sends
    # up to ITEM_DELIVERY_WAIT_SECONDS and ends any still running (H8).
    await _settle_item_sends(env, wait=ITEM_DELIVERY_WAIT_SECONDS)
    t_exec_elapsed = time.monotonic() - t_exec

    deferred = {str(key) for key in _executor_ref.deferred}
    if _checkpoint_writer is not None and not _graph_v2:
        if _checkpoint_failures and (admission_deadline is not None or dag_state.reactive):
            raise FlowPlanError("Could not save a flow operation.") from _checkpoint_failures[0]
        if deferred - known_node_strs:
            # Preserve graph order. A chain can contain two retries of the same
            # emitter, both accepted but still waiting when admission closed.
            # A withheld retry of a previously failed attempt still needs consent.
            failed = {row["node_id"] for row in seed if row.get("status") == "failed"}
            pending = deferred - known_node_strs - failed
            for node in env.builder.get_graph().internal_nodes.values():
                if str(node.id) in pending:
                    try:
                        await _save_spawn(str(node.id), None, "pending", None, None)
                    except Exception as exc:
                        raise FlowPlanError("Could not save a pending operation.") from exc

    _surface_dropped_spawns(env, list(dag_result.get("dropped_spawns") or []))
    op_results = dag_result.get("operation_results", {})
    # Includes restored spawns from a prior checkpoint generation, not just
    # this generation's — else a resume with zero NEW spawns would report
    # n_spawned=0 and skip the with_synthesis gate in _run_flow_inner.
    n_spawned = restored_spawn_count + dag_result.get("spawned_operations", 0)

    # Escalation backstop: an escalated leg (gave up via EscalationRequest
    # instead of producing a result) reads as a normal completed op_result
    # below without this — makes it loud at teardown. Spawned nodes aren't
    # in node_ids/agent_ids (fixed-size, plan-time only), so checked separately.
    graph_nodes = getattr(env.builder.get_graph(), "internal_nodes", {}) or {}
    # Re-read the edges now that the run is over: the durable record and the
    # Studio DAG outlive the terminal, so they get the final graph rather than
    # the plan-time one. Nodes absent from the graph (never built) keep their
    # plan-time entry — there is nothing to observe for them.
    final_deps = _deps_from_built_graph(
        env.builder, {str(node_ids[i]): str(i + 1) for i in range(len(assignments))}
    )
    escalated_op_ids = {str(x) for x in dag_result.get("escalated_operations", [])}
    escalated_evidence = [
        {"kind": "escalated_operation", "id": agent_ids[i], "label": assignments[i].assignee}
        for i in range(len(assignments))
        # node_ids holds Operation UUIDs, not strings, despite the `list[str]`
        # annotation -- compare on the string form so a planned (non-spawned)
        # escalated op is recognized here instead of falling through to the
        # spawned branch below and losing its assignee label.
        if str(node_ids[i]) in escalated_op_ids
    ]
    for spawned_nid in sorted(escalated_op_ids - known_node_strs):
        # Surface the stamped spawn_id (e.g. "spawn-3") instead of the
        # internal UUID, matching the artifact dirs/contract entries produced.
        graph_node = graph_nodes.get(spawned_nid)
        spawn_id = graph_node.metadata.get("spawn_id") if graph_node is not None else None
        evidence_id = spawn_id or spawned_nid
        escalated_evidence.append(
            {"kind": "escalated_operation", "id": evidence_id, "label": evidence_id}
        )
    escalated_agent_ids = [entry["id"] for entry in escalated_evidence]
    if escalated_evidence:
        # Merge, don't overwrite: a team-mode "blocked" help signal may
        # already have appended entries to env._escalated_evidence mid-run.
        prior_evidence = getattr(env, "_escalated_evidence", None) or []
        env._escalated_evidence = [*prior_evidence, *escalated_evidence]

    # Node-failure evidence: an operation's invoke() raised and
    # DependencyAwareExecutor recorded EventStatus.FAILED for it, but that
    # per-node failure was folded into completed_operations right alongside
    # genuine completions and never rolled up into the run's own status --
    # a run whose terminal (or any other) node died could still read as an
    # ordinary clean completion. Mirrors the escalation evidence above: name
    # the failed op(s) here, let stop_live_persist flip status/reason.
    failed_op_ids = {str(x) for x in dag_result.get("failed_operations", [])}
    failed_evidence = [
        {"kind": "failed_operation", "id": agent_ids[i], "label": assignments[i].assignee}
        for i in range(len(assignments))
        if str(node_ids[i]) in failed_op_ids
    ]
    for spawned_nid in sorted(failed_op_ids - known_node_strs):
        graph_node = graph_nodes.get(spawned_nid)
        spawn_id = graph_node.metadata.get("spawn_id") if graph_node is not None else None
        evidence_id = spawn_id or spawned_nid
        failed_evidence.append(
            {"kind": "failed_operation", "id": evidence_id, "label": evidence_id}
        )
    if failed_evidence:
        prior_failed_evidence = getattr(env, "_failed_operation_evidence", None) or []
        env._failed_operation_evidence = [*prior_failed_evidence, *failed_evidence]

    # Lost-node evidence: a planned node (node_ids/assignments, 1:1) whose
    # result never landed in operation_results, and whose absence isn't
    # already explained by skipped_operations (edge-condition skip),
    # escalated_operations (already handled above), or dropped_spawns (never
    # a planned node). A cancelled run never reaches this line at all. What's
    # left is a node the plan expected but never observed in any known way;
    # treat it as its own failure rather than rendering "(no response)" below.
    skipped_op_ids = {str(x) for x in dag_result.get("skipped_operations", [])}
    observed_op_ids = {str(k) for k in op_results}
    lost_evidence = [
        {"kind": "lost_operation", "id": agent_ids[i], "label": assignments[i].assignee}
        for i in range(len(assignments))
        if str(node_ids[i]) not in observed_op_ids
        and str(node_ids[i]) not in deferred
        and str(node_ids[i]) not in skipped_op_ids
        and str(node_ids[i]) not in escalated_op_ids
    ]
    if lost_evidence:
        prior_failed_evidence = getattr(env, "_failed_operation_evidence", None) or []
        env._failed_operation_evidence = [*prior_failed_evidence, *lost_evidence]

    # Lost-spawn evidence: mirrors the lost-node check above for the reactive
    # surface. spawned_ids is the roster _accept_node actually accepted
    # (spawned_operations is only a running count, not a roster). An accepted
    # spawn that reached a terminal EventStatus (e.g. CANCELLED) with no
    # result would otherwise be absent from every known-outcome set and read
    # as a clean completion. A spawn the executor refused (dropped_spawns)
    # never enters spawned_ids, so it stays excluded here too.
    spawned_ids = {str(x) for x in dag_result.get("spawned_ids", [])}
    lost_spawn_ids = (
        spawned_ids - observed_op_ids - skipped_op_ids - escalated_op_ids - failed_op_ids - deferred
    )
    lost_spawn_evidence = []
    for spawned_nid in sorted(lost_spawn_ids):
        graph_node = graph_nodes.get(spawned_nid)
        spawn_id = graph_node.metadata.get("spawn_id") if graph_node is not None else None
        evidence_id = spawn_id or spawned_nid
        lost_spawn_evidence.append(
            {"kind": "lost_operation", "id": evidence_id, "label": evidence_id}
        )
    if lost_spawn_evidence:
        prior_failed_evidence = getattr(env, "_failed_operation_evidence", None) or []
        env._failed_operation_evidence = [*prior_failed_evidence, *lost_spawn_evidence]

    # Gate-reject evidence: a mid-DAG gate node returned a
    # REJECT verdict and the executor short-circuited its dependent subtree
    # to skipped rather than let it run against the rejected baseline. This
    # names the rejecting gate(s), not the (possibly many) skipped
    # dependents, so `stop_live_persist` can record a "completed but gate
    # rejected" reason instead of a plain clean-pass one.
    gate_rejected_op_ids = {str(x) for x in dag_result.get("gate_rejected_operations", [])}
    gate_rejected_evidence = [
        {"kind": "gate_rejected_operation", "id": agent_ids[i], "label": assignments[i].assignee}
        for i in range(len(assignments))
        # node_ids holds Operation UUIDs, not strings, despite the `list[str]`
        # annotation -- compare on the string form so a planned (non-spawned)
        # gate is recognized here instead of falling through to the spawned
        # branch below and losing its assignee label.
        if str(node_ids[i]) in gate_rejected_op_ids and agent_ids[i] not in _selector_agents
    ]
    known_node_strs_for_gates = {str(n) for n in known_nodes}
    for spawned_nid in sorted(gate_rejected_op_ids - known_node_strs_for_gates):
        graph_node = graph_nodes.get(spawned_nid)
        spawn_id = graph_node.metadata.get("spawn_id") if graph_node is not None else None
        evidence_id = spawn_id or spawned_nid
        gate_rejected_evidence.append(
            {"kind": "gate_rejected_operation", "id": evidence_id, "label": evidence_id}
        )
    if gate_rejected_evidence:
        prior_gate_evidence = getattr(env, "_gate_rejected_evidence", None) or []
        env._gate_rejected_evidence = [*prior_gate_evidence, *gate_rejected_evidence]

    agent_results: list[dict] = []
    # The sha256 of each response file the run writes for an op that completed in this run,
    # by agent id, written on the ops' checkpoint entries once every file is written.
    response_digests: dict[str, str] = {}

    def _record_result(result: dict) -> None:
        agent_results.append(result)
        if result["agent_id"] in _command_agents or result["agent_id"] in _controller_agents:
            # A command's output directory is its own: the run writes nothing into it (H3).
            return
        try:
            # A qualified id's directory is its segments, each made and opened from the one
            # above without following a link, and the file takes its last (H4). The node can
            # write that directory, so what it left under the name is replaced, never written
            # through (H6). The id was checked when the worker was built.
            segments = result["agent_id"].split("/")
            agent_dir = env.run.agent_artifact_dir(result["agent_id"])
            agent_fd = open_private_dirs(agent_dir.parents[len(segments) - 1], segments)
            try:
                response = result["response"].encode()
                replace_file_in(agent_fd, _response_file(result["id"]), response)
            finally:
                os.close(agent_fd)
            if (
                not result["spawned"]
                and result["status"] == "completed"
                and result["agent_id"] not in dag_state.prior_artifact_dirs
            ):
                response_digests[result["agent_id"]] = hashlib.sha256(response).hexdigest()
        except (OSError, ValueError):
            # ValueError: the run's own check found the directory resolving outside the
            # artifact root, before any directory is opened.
            logger.warning("the response file of %s was not written", result["id"], exc_info=True)

    def _result_status(nid: str) -> str:
        # What the node's run came to. Only a completed node's response is output: a
        # failed node's is its error and a skipped node's is the skip payload.
        if nid in failed_op_ids:
            return "failed"
        if nid in skipped_op_ids:
            return "skipped"
        return "completed" if nid in observed_op_ids else "no_result"

    for i in range(len(assignments)):
        nid = node_ids[i]
        if str(nid) in deferred:
            continue
        res = op_results.get(nid)
        _record_result(
            {
                "id": agent_ids[i],
                "agent_id": agent_ids[i],
                "name": agent_ids[i],
                "model": worker_models[i],
                "depends_on": final_deps.get(str(nid), deps_by_node[nid]),
                "spawned": False,
                "status": _result_status(str(nid)),
                "response": str(res) if res is not None else "(no response)",
                "time_ms": t_exec_elapsed * 1000,
            }
        )

    # Reactively spawned nodes are in the result map but not in our plan —
    # recovered here from graph node metadata since plan-time arrays are
    # fixed-size and can't cover nodes injected mid-run via SpawnRequest.
    spawned_contract_entries: list[dict] = []

    # Pre-scan every builder-stamped spawn_id BEFORE assigning any fallback:
    # synthesis must never collide with an id role_node_builder already
    # allocated (completion order alone can't be trusted to hand out spawn-1).
    stamped_spawn_ids: set[str] = set()
    for nid in op_results:
        if nid in known_nodes:
            continue
        graph_node = graph_nodes.get(nid)
        stamped = graph_node.metadata.get("spawn_id") if graph_node is not None else None
        if stamped:
            stamped_spawn_ids.add(stamped)

    _fallback_seq = 0

    def _next_fallback_spawn_id() -> str:
        nonlocal _fallback_seq
        while True:
            _fallback_seq += 1
            candidate = f"spawn-{_fallback_seq}"
            if candidate not in stamped_spawn_ids:
                return candidate

    for nid, res in op_results.items():
        if nid in known_nodes:
            continue
        graph_node = graph_nodes.get(nid)
        assignee = graph_node.metadata.get("assignee") if graph_node is not None else None
        sid = graph_node.metadata.get("spawn_id") if graph_node is not None else None
        if not sid:
            if assignee:
                # role_node_builder stamps spawn_id unconditionally; reaching
                # here without one means that invariant broke upstream — fail
                # loudly rather than mint a fresh id that hides the defect.
                raise RuntimeError(
                    f"spawned node {nid!r} carries role assignee {assignee!r} "
                    "but no spawn_id — role_node_builder must stamp spawn_id "
                    "before the executor runs the node"
                )
            sid = _next_fallback_spawn_id()
        spawn_model = ""
        if graph_node is not None and graph_node.branch_id is not None:
            with contextlib.suppress(Exception):
                branch = env.session.branches[graph_node.branch_id]
                from lionhub.state import provenance as _provenance

                ep_cfg = branch.chat_model.endpoint.config
                spawn_model = _provenance.resolve_model_spec(
                    getattr(ep_cfg, "provider", None), (ep_cfg.kwargs or {}).get("model")
                )
        _record_result(
            {
                "id": sid,
                "agent_id": sid,
                "name": assignee or "spawned",
                "model": spawn_model,
                "assignee": assignee,
                # A node injected mid-run has real predecessors; read them off
                # the graph like every other node rather than reporting none.
                "depends_on": final_deps.get(str(nid), []),
                "spawned": True,
                "status": _result_status(str(nid)),
                "response": str(res) if res is not None else "(no response)",
                "time_ms": t_exec_elapsed * 1000,
            }
        )

        # Record the spawned node's role-declared artifacts in the session
        # contract, namespaced under its own subdir — required entries stay
        # enforceable, not just observability, since the node received its
        # artifact directive before it was injected.
        if assignee:
            role_defaults = _artifact_defaults_for_assignee(assignee)
            spawned_contract_entries.extend(_leg_artifact_entries(sid, role_defaults))

    if _checkpoint_writer is not None and response_digests:
        try:
            await _checkpoint_writer.record_response_digests(response_digests)
        except Exception as exc:
            if admission_deadline is not None:
                raise FlowPlanError("Could not save flow response digests.") from exc
            # The entries then hold no response digest, and a resume refuses a response
            # file it finds in their directories.
            logger.warning("the response file digests were not recorded", exc_info=True)

    ctx_lp = getattr(env, "_live_persist", None)
    if spawned_contract_entries and ctx_lp is not None:
        from lionhub.state.artifact_verifier import validate_artifact_contract

        existing = ctx_lp.get("artifact_contract") or {"expected": []}
        merged_contract = {"expected": [*existing.get("expected", []), *spawned_contract_entries]}
        validate_artifact_contract(merged_contract)
        ctx_lp["artifact_contract"] = merged_contract
        if ctx_lp.get("db"):
            with contextlib.suppress(Exception):
                await ctx_lp["db"].update_session(
                    ctx_lp["session_id"], artifact_contract_json=json.dumps(merged_contract)
                )

    spawn_note = f" (+{n_spawned} spawned)" if n_spawned else ""
    progress(f"DAG done ({t_exec_elapsed:.1f}s){spawn_note}.")

    # Once persistence has settled, only withheld work interrupts the run.
    if (
        admission_deadline is not None
        and getattr(env, "_failed_operation_evidence", None)
        and current_time() >= admission_deadline
    ):
        raise FlowPlanError("A flow operation failed while draining workers.")
    if deferred:
        raise LionTimeoutError("Flow timed out after saving worker progress.")

    return _ExecResult(
        agent_results=agent_results,
        n_spawned=n_spawned,
        t_exec_elapsed=t_exec_elapsed,
        escalated_agent_ids=escalated_agent_ids,
        engine_run=eng_run,
        checkpoint_skip_ids=checkpoint_skip_ids,
        drain_observer_writes=_drain_observer_writes,
    )


# ── Phase 3: synthesis ────────────────────────────────────────────────────────


async def _synthesize(
    env: OrchestrationEnv,
    prompt: str,
    plan_result: _PlanResult,
    dag_state: _DagState,
    exec_result: _ExecResult,
    *,
    synthesis_model: str | None,
    model_spec: str,
    admission_deadline: float | None = None,
) -> dict | None:
    """Synthesize leaf-node outputs via the orchestrator branch; returns result dict or None."""
    agent_results = exec_result.agent_results
    if not agent_results:
        return None

    assignments = plan_result.assignments
    dep_indices = plan_result.dep_indices
    node_ids = dag_state.node_ids

    # Only a worker that completed has output to synthesize: a failed worker's response is
    # its error and a skipped worker's is the skip payload. Those are named to the
    # synthesis as work not done and are never handed to it as output.
    delivered = [r for r in agent_results if r.get("status", "completed") == "completed"]
    not_delivered = [r for r in agent_results if r.get("status", "completed") != "completed"]

    # Leaf nodes = those nothing else depends on.
    depended: set[str] = set()
    for i in range(len(assignments)):
        for j in dep_indices[i]:
            depended.add(node_ids[j])
    leaf_nodes = [n for n in node_ids if n not in depended] or list(node_ids)

    # The synthesis node depends on the leaves and runs only through one that completed.
    # With none, the executor would skip it and its skip payload would be written out as
    # the synthesis, so no synthesis pass is made.
    status_by_agent = {r["id"]: r.get("status", "completed") for r in agent_results}
    leaf_set = set(leaf_nodes)
    if not delivered or (
        leaf_set
        and not any(
            status_by_agent.get(plan_result.agent_ids[i], "completed") == "completed"
            for i in range(len(assignments))
            if node_ids[i] in leaf_set
        )
    ):
        progress("Synthesis not run: no final worker completed.")
        return None

    synth_spec = synthesis_model or model_spec
    synth_label = str(parse_model_spec(synth_spec))
    await _persist_session_phase(env, "synthesizing")
    progress(f"Synthesis [{synth_label}]...")

    artifacts = [f"[{r['id']} via {r['name']}]: {r['response']}" for r in delivered]
    # Derived from agent_results, not the plan-time agent_ids array, so
    # reactively spawned nodes' own artifact dirs aren't omitted here.
    adirs = [str(env.run.agent_artifact_dir(r["agent_id"])) for r in delivered]
    not_done_note = ""
    if not_delivered:
        listed = ", ".join(f"{r['id']} ({r.get('status')})" for r in not_delivered)
        not_done_note = (
            f"\n\nNOT DONE: these ops produced no output, so their part of the task is not "
            f"done: {listed}. Name it as a gap; do not present it as covered."
        )
    team_synth_note = ""
    if env.team_data:
        team_synth_note = (
            f"\n\nTEAM MESSAGES: Review inter-agent messages (team {env.team_data['id']}) "
            "for coordination context not captured in artifacts."
        )

    synth_node = env.builder.add_operation(
        "operate",
        branch=env.orc_branch,
        depends_on=leaf_nodes,
        instruction=(
            f"Synthesize all op outputs into a final cohesive deliverable.\n\n"
            f"Original task: {prompt}\n\n"
            "Your synthesis must:\n"
            "1. RECONCILE: When ops disagree, present both views with evidence.\n"
            "2. FILL GAPS: Name what no op covered.\n"
            "3. TRACE: Show how work flowed through the DAG, including any "
            "reactively spawned follow-ups.\n"
            "4. RESUME: End with branch IDs so the user can follow up with any agent."
            f"\n\nARTIFACT CHAIN: Read ALL files in: {', '.join(adirs)}."
            f"{not_done_note}"
            f"{team_synth_note}"
        ),
        context=artifacts,
    )
    t_synth = time.monotonic()
    if exec_result.engine_run is None:
        raise RuntimeError("synthesis requires the engine run that executed the DAG")
    # The graph still carries every worker node, because synthesis depends on
    # them and the executor resolves those dependencies from it. They already
    # ran in the execution phase, though, so this pass must not signal them
    # again: that would write a second set of terminal events for work it did
    # not do, and a checkpointed resume rebuilt from those events treats the
    # replayed nodes as completed.
    synth_graph = env.builder.get_graph()
    already_ran = {str(n.id) for n in synth_graph.internal_nodes.values()} - {str(synth_node)}
    # The synthesis node's own signals stay audible, so the checkpoint
    # observer registered during execution sees a node that did not exist
    # when it was built and has no branch it belongs to. Exclude it before
    # the pass rather than after: the observer fires during run_dag.
    exec_result.checkpoint_skip_ids.add(str(synth_node))
    capture_response = getattr(env, "_capture_notify_response", False)
    # The orchestrator branch may already hold a planning response.
    previous_reply_id = (
        getattr(env.orc_branch.msgs.last_response, "id", None) if capture_response else None
    )
    # Phase setup can cross the deadline. Check at invocation too, using a
    # separate executor reference so worker observers keep their original one.
    admission = None
    if admission_deadline is not None:
        from lionagi.operations.flow import _FlowAdmission

        admission = _FlowAdmission(admission_deadline, {}, settled_inputs_for=synth_node)
        if (wait := vars(env).get("_flow_wait")) is not None:
            admission.invoke = wait.invoke
    synth_exc: BaseException | None = None
    try:
        synth_result_raw = await exec_result.engine_run.run_dag(
            synth_graph,
            verbose=env.verbose,
            skip_signal_ops=already_ran,
            **({"executor_ref": admission} if admission is not None else {}),
        )
    except BaseException as exc:
        synth_exc = exc
        raise
    finally:
        # Synthesis reuses the execution engine's lifecycle bridge, so its
        # node signals enqueue work into the same observer-owned persistence
        # queues.  Drain this second wave before finalization can close the
        # live database, including when synthesis fails or is cancelled.
        if exec_result.drain_observer_writes is not None:
            await exec_result.drain_observer_writes(
                cancellation_in_flight=isinstance(synth_exc, _asyncio.CancelledError),
                in_flight_exc=synth_exc,
            )
    if admission is not None and admission.deferred:
        raise LionTimeoutError("Flow timed out before synthesis.")
    if admission is not None and synth_node in synth_result_raw.get("failed_operations", ()):
        raise FlowPlanError("Synthesis failed.")
    t_synth_elapsed = time.monotonic() - t_synth
    if str(synth_node) in {str(x) for x in synth_result_raw.get("skipped_operations", ())}:
        # The executor skipped the synthesis node, as it does when a final worker is a gate
        # that rejected: the skip payload it left is not a synthesis.
        progress("Synthesis not run: the executor skipped it.")
        return None
    synth_res = synth_result_raw.get("operation_results", {}).get(synth_node)
    if capture_response and synth_res is not None:
        reply = env.orc_branch.msgs.last_response
        if reply is not None and reply.id != previous_reply_id:
            env._notify_final_response = reply.response
    synthesis_result = {
        "model": synth_label,
        "response": str(synth_res) if synth_res is not None else "(no response)",
        "time_ms": t_synth_elapsed * 1000,
    }
    progress(f"Synthesis done ({t_synth_elapsed:.1f}s).")
    return synthesis_result


# ── Phase 4: finalize ─────────────────────────────────────────────────────────


def _finalize_flow(
    env: OrchestrationEnv,
    prompt: str,
    plan_result: _PlanResult,
    dag_state: _DagState,
    exec_result: _ExecResult,
    synthesis_result: dict | None,
    *,
    output_format: str,
    show_graph: bool,
) -> str:
    """Format output, write the synthesis artifact, then run best-effort teardown.

    The synthesis artifact write runs first and unguarded — it IS the run's
    output, so its failure is a real run failure, stashed on
    ``env._artifact_write_error`` for teardown to flip the terminal status to
    "failed" over. Everything after (team inbox post, branch snapshots, resume
    pointer, DAG graph image) is best-effort telemetry whose failure is caught
    and stashed on ``env._finalize_error`` instead, so it can never mask or be
    conflated with the artifact-write outcome.
    """
    agent_results = exec_result.agent_results
    n_spawned = exec_result.n_spawned
    assignments = plan_result.assignments
    agent_ids = plan_result.agent_ids
    worker_models = dag_state.worker_models

    if output_format == "json":
        output = _format_result_json(agent_results, synthesis_result)
    else:
        output = _format_result_text(agent_results, synthesis_result, header_fn=_flow_header_fn)

    if synthesis_result:
        try:
            replace_file(env.run.synthesis_path, synthesis_result["response"].encode())
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "flow finalize: writing the synthesis artifact failed; the run "
                "produced no output and cannot be reported as completed: %s",
                exc,
                exc_info=True,
            )
            env._artifact_write_error = {"error_class": type(exc).__name__, "error": str(exc)}

    # Each best-effort side effect below is guarded independently: one
    # raising (e.g. a stuck team-inbox file lock) must not skip the ones
    # after it (snapshot, resume pointer, graph image).
    finalize_errors: list[dict] = []

    def _guard_finalize_step(label: str, fn) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "flow finalize step (%s) failed after the DAG already "
                "completed; DAG result is unaffected: %s",
                label,
                exc,
                exc_info=True,
            )
            finalize_errors.append(
                {"step": label, "error_class": type(exc).__name__, "error": str(exc)}
            )

    if env.team_data:
        _guard_finalize_step(
            "team_post",
            lambda: _post_results_to_team(
                env.team_data, agent_results, agent_ids, synthesis_result
            ),
        )

    def _snapshot_and_resume_pointer() -> None:
        # "agents" must cover every id "operations" (below) references, so it
        # walks agent_results (which includes spawned nodes), not just the
        # fixed-size plan-time assignments, or a spawned id resolves to nothing.
        agents_meta = [
            {
                "id": agent_ids[i],
                "name": agent_ids[i],
                "model": worker_models[i],
                "artifact_dir": str(env.run.agent_artifact_dir(agent_ids[i])),
                "spawned": False,
            }
            for i in range(len(assignments))
        ]
        agents_meta.extend(
            {
                "id": r["agent_id"],
                "name": r.get("assignee") or r["name"],
                "model": r.get("model", ""),
                "artifact_dir": str(env.run.agent_artifact_dir(r["agent_id"])),
                "spawned": True,
            }
            for r in agent_results
            if r.get("spawned")
        )

        finalize_orchestration(
            env,
            kind="flow",
            prompt=prompt,
            extras={
                "agents": agents_meta,
                "operations": [
                    {
                        "id": r["id"],
                        "agent_id": r["agent_id"],
                        "control": False,
                        "spawned": r.get("spawned", False),
                        "depends_on": r.get("depends_on") or [],
                    }
                    for r in agent_results
                ],
            },
        )

    _guard_finalize_step("snapshot", _snapshot_and_resume_pointer)

    if show_graph:

        def _write_graph_image() -> None:
            import io
            import tempfile

            from lionagi.operations._visualize_graph import visualize_graph

            # Drawn in a private directory, then put in place like the response files: the
            # artifact directory may be one a node can write.
            image = env.run.dag_image_path
            with tempfile.TemporaryDirectory() as scratch:
                drawn = Path(scratch) / image.name
                with contextlib.redirect_stdout(io.StringIO()):
                    visualize_graph(
                        env.builder,
                        title=f"Flow DAG — {len(assignments)} assignments (+{n_spawned} spawned)",
                        save_path=str(drawn),
                    )
                replace_file(image, drawn.read_bytes())
            print(f"Graph saved: {image}")

        _guard_finalize_step("graph", _write_graph_image)

    if finalize_errors:
        if len(finalize_errors) == 1:
            env._finalize_error = {k: v for k, v in finalize_errors[0].items() if k != "step"}
        else:
            env._finalize_error = {
                "error_class": "MultipleFinalizeErrors",
                "error": "; ".join(
                    f"{e['step']}: {e['error_class']}: {e['error']}" for e in finalize_errors
                ),
            }

    return output


def _canonical_mcp_config(mcp_config: str | None, *, base: str | None = None) -> str | None:
    """Freeze --mcp-config to the file this run actually resolved.

    ``resolve_spawn_mcp_servers`` resolves a relative path against the launching
    process's directory, deliberately ignoring --cwd. A checkpoint holding the
    raw string therefore has it resolved a second time, against whatever
    directory the resume is started from: the same run replayed elsewhere reads
    a different MCP configuration, or a file someone else placed on that path,
    and so can be handed command and URL transports the original never had.

    Resolving against *base* (the run's MCP launch directory, this process's
    own by default) uses the same base the resolver will use moments later,
    so the first run's behaviour is unchanged and only the persisted value
    becomes unambiguous. Existence is not asserted -- an
    unreadable path is the resolver's error to raise, with its own message.
    """
    if mcp_config is None:
        return None
    path = Path(mcp_config).expanduser()
    if path.is_absolute():
        # Already unambiguous, and the resolver takes an absolute path as given
        # rather than resolving it. Rewriting one here would round-trip a
        # different string than the caller supplied -- on a platform where the
        # temp directory is a symlink, a canonicalized path stops matching what
        # the run was asked for -- without closing anything.
        return str(path)
    return str((Path(base or os.getcwd()) / path).resolve())


# ── Public entry points ───────────────────────────────────────────────────────


async def _run_flow(
    model_spec: str,
    prompt: str,
    *,
    with_synthesis: bool = False,
    synthesis_model: str | None = None,
    max_concurrent: int = 0,
    yolo: bool = False,
    bypass: bool = False,
    verbose: bool = False,
    effort: str | None = None,
    theme: str | None = None,
    output_format: str = "text",
    save_dir: str | None = None,
    team_name: str | None = None,
    team_attach: str | None = None,
    team_max_rounds: int = 2,
    cwd: str | None = None,
    timeout: int | None = None,
    deadline_grace: float | None = None,
    agent_name: str | None = None,
    bare: bool = False,
    workers_str: str | None = None,
    max_ops: int = 0,
    dry_run: bool = False,
    show_graph: bool = False,
    reactive_spec: str = "all",
    fast: bool = False,
    playbook_name: str | None = None,
    playbook_artifacts: dict | None = None,
    playbook_resolution: dict | None = None,
    invocation_id: str | None = None,
    project: str | None = None,
    pack: str | None = None,
    resume_checkpoint: dict | None = None,
    resume_source_run: RunDir | None = None,
    allow_degraded_context: bool = False,
    retry_failed: bool = False,
    notify: str | None = None,
    notify_sender: str | None = None,
    correlation_id: str | None = None,
    mcp_config: str | None = None,
    no_mcp_config: bool = False,
    mcp_submit_snapshot: str | None = None,
    mcp_config_origin: str | None = None,
    reject_legacy_mcp_snapshot: bool = False,
    mcp_launch_dir_unrecorded: bool = False,
    no_mcp_config_source: str | None = None,
    mcp_launch_dir: str | None = None,
    mcp_config_named: str | None = None,
    graph_source: GraphSource | None = None,
    command_workspace: dict | None = None,
    scope_workspaces: dict | None = None,
    **legacy_kwargs,
) -> tuple[str, str]:
    """Returns (output, terminal_status).

    *graph_source*, a written graph already loaded and checked, replaces the planner: its
    bytes are copied into this run's directory and recorded in the checkpoint config.
    """
    from lionagi._provider_errors import _WorkerSpawnAdmissionError
    from lionhub.state.cli_worker_context import _bind_cli_worker_recorder

    _validate_grace(timeout, deadline_grace)
    with contextlib.ExitStack() as _worker_spawn_bindings:
        _worker_spawn_bindings.enter_context(_bind_cli_worker_recorder(None))
        stamp_worker_depth()

        if "max_agents" in legacy_kwargs and max_ops == 0:
            max_ops = legacy_kwargs.pop("max_agents")
        elif "max_agents" in legacy_kwargs:
            legacy_kwargs.pop("max_agents")
        if legacy_kwargs:
            raise TypeError(f"_run_flow() got unexpected keyword arguments: {list(legacy_kwargs)}")

        if invocation_id is not None:
            await _validate_flow_invocation(invocation_id)

        _started_at = time.time()
        _invocation_kind = "play" if playbook_name else "flow"
        # The directory this run resolves its MCP config from: the launching
        # process's on a first run, the persisted one on a resume, so a resume
        # started elsewhere searches where the original run searched.
        mcp_launch_dir = mcp_launch_dir or os.getcwd()

        # The checkpoint's own "config" replays THIS call's kwargs verbatim on
        # --resume (dry_run/show_graph excluded — presentation flags, not "what
        # happened"). Built unconditionally so a resumed run stays resumable.
        _checkpoint_config = {
            "model_spec": model_spec,
            "with_synthesis": with_synthesis,
            "synthesis_model": synthesis_model,
            "max_concurrent": max_concurrent,
            "yolo": yolo,
            "bypass": bypass,
            "verbose": verbose,
            "effort": effort,
            "theme": theme,
            "output_format": output_format,
            "save_dir": save_dir,
            "team_name": team_name,
            "team_attach": team_attach,
            "team_max_rounds": team_max_rounds,
            "cwd": cwd,
            "timeout": timeout,
            **({"deadline_grace": deadline_grace} if deadline_grace is not None else {}),
            "agent_name": agent_name,
            "bare": bare,
            "workers_str": workers_str,
            "max_ops": max_ops,
            "reactive_spec": reactive_spec,
            "fast": fast,
            "playbook_name": playbook_name,
            "playbook_artifacts": playbook_artifacts,
            "playbook_resolution": playbook_resolution,
            "invocation_id": invocation_id,
            "project": project,
            "pack": pack,
            "mcp_config": _canonical_mcp_config(mcp_config, base=mcp_launch_dir),
            "no_mcp_config": no_mcp_config,
            "mcp_launch_dir": mcp_launch_dir,
            "correlation_id": correlation_id,
        }
        if no_mcp_config_source is not None:
            _checkpoint_config["no_mcp_config_source"] = no_mcp_config_source
        if mcp_submit_snapshot is not None and not no_mcp_config:
            _checkpoint_config["mcp_submit_snapshot"] = _canonical_mcp_config(
                mcp_submit_snapshot, base=mcp_launch_dir
            )
            _checkpoint_config["mcp_config_origin"] = "submit_snapshot"
        elif mcp_config is not None and not no_mcp_config and not reject_legacy_mcp_snapshot:
            _checkpoint_config["mcp_config_origin"] = "explicit"

        env = await setup_orchestration(
            pattern_name="Flow",
            # `li play NAME` runs as a flow with the playbook named.
            command="play" if playbook_name else "orchestrate flow",
            model_spec=model_spec,
            agent_name=agent_name,
            save_dir=save_dir,
            cwd=cwd,
            yolo=yolo,
            bypass=bypass,
            verbose=verbose,
            effort=effort,
            theme=theme,
            bare=bare,
            fast=fast,
            total_budget=timeout,
            pack=pack,
            mcp_config=mcp_config,
            no_mcp_config=no_mcp_config,
            **({"reject_legacy_mcp_snapshot": True} if reject_legacy_mcp_snapshot else {}),
            **({"mcp_launch_dir_unrecorded": True} if mcp_launch_dir_unrecorded else {}),
            **(
                {"mcp_submit_snapshot": mcp_submit_snapshot}
                if mcp_submit_snapshot is not None
                else {}
            ),
            mcp_launch_dir=mcp_launch_dir,
            **(
                {"no_mcp_config_source": no_mcp_config_source}
                if no_mcp_config_source is not None
                else {}
            ),
        )
        if graph_source is not None and graph_source.version == 2 and not dry_run:
            # The run's execution lease, held while it runs, before it writes its sources
            # or its checkpoint (ADR-0069 Amendment 6 H9). A resume of this run takes it.
            _worker_spawn_bindings.enter_context(hold_run_lease(env.run.state_root))
        if env.mcp_disabled_by_profile:
            _checkpoint_config.update(_profile_mcp.recorded_choice())
            _checkpoint_config.pop("mcp_submit_snapshot", None)
            _checkpoint_config.pop("mcp_config_origin", None)
        if _checkpoint_config.get("mcp_config_origin") == "explicit" and (
            resume_checkpoint is None or mcp_config_named is not None
        ):
            # A named file can change, or sit where a worker can write: the checkpoint points
            # at the copy of the set this run was handed and keeps the name as provenance, and
            # a resume that replayed a copy copies it again into its own run directory
            # (ADR-0041 Amendment 8). A resume of a record from before the copy reads the named
            # file again, as it did.
            from lionhub.orchestration.mcp_config import (
                MCP_CONFIG_NAMED_KEY,
                write_mcp_config_copy,
            )

            _checkpoint_config[MCP_CONFIG_NAMED_KEY] = (
                mcp_config_named
                if mcp_config_named is not None
                else _checkpoint_config["mcp_config"]
            )
            _checkpoint_config["mcp_config"] = str(
                write_mcp_config_copy(
                    env.run.state_root,
                    env.mcp_servers_as_read,
                    snapshot_keys=env.mcp_snapshot_keys,
                )
            )

        # `--notify` is compatibility sugar over the terminal-callback registry:
        # registered against this run's own entity, unregistered in `finally`
        # below. The handler fires from the same guarded lifecycle transition
        # that persists the terminal status — no direct notify call at teardown.
        _notify_scope_name: str | None = None
        _notify_entity_kind = "invocation" if invocation_id else "session"
        _notify_entity_id = invocation_id if invocation_id else str(env.session.id)
        notice_context = notice_context_for_run(
            env.run, cwd=cwd, sender=notify_sender, correlation_id=correlation_id
        )
        # An item's terminal event carries the run's notice facts and goes to the run's own
        # notifier, built again from the spec its terminal notice is registered with (H8).
        env.item_notice_context = notice_context

        def _item_sender(legacy: bool) -> Callable[[Any], None]:
            def bind(resolved: Any) -> None:
                env.item_sender = ItemSender(resolved, legacy=legacy, invocation_id=invocation_id)

            return bind

        if notify:
            from lionhub.state.lifecycle.notify_settings import (
                record_notify_rejection_to_run,
            )

            def _notify_override_refused(reason: str) -> None:
                # This run explicitly asked for a notifier and will not get one.
                # Recording it here is what keeps a refusal distinguishable from
                # never having configured one; both otherwise register nothing.
                record_notify_rejection_to_run(env.run, reason)

            _notify_scope_name = register_flow_notify_scope(
                override=notify,
                entity_kind=_notify_entity_kind,
                entity_id=_notify_entity_id,
                invocation_id=invocation_id,
                flow_kind=_invocation_kind,
                playbook=playbook_name,
                save_dir=save_dir,
                cwd=cwd or os.getcwd(),
                started_at=_started_at,
                on_rejection=_notify_override_refused,
                run=env.run,
                final_response=lambda: getattr(env, "_notify_final_response", None),
                notice_context=notice_context,
                on_resolved=_item_sender(legacy=True),
            )
            env._capture_notify_response = _notify_scope_name is not None

        # Bind this run into the notify.on_terminal handler at registration time so
        # a late outcome lands here or nowhere, never on a later run. Skipped when
        # --notify already owns this entity (a second override would double-fire).
        from lionhub.state.lifecycle.notify_settings import (
            bind_terminal_notice_context,
            register_run_notify_outcome_scope,
            unregister_run_notify_outcome_scope,
        )

        _notify_outcome_scope_name = (
            None
            if notify
            else register_run_notify_outcome_scope(
                env.run,
                entity_kind=_notify_entity_kind,
                entity_id=_notify_entity_id,
                project_dir=cwd,
                notice_context=notice_context,
                on_resolved=_item_sender(legacy=False),
            )
        )

        _orc_model, _orc_provider = parse_orchestrator_provider(env.default_model_spec)

        artifact_contract = None
        if playbook_artifacts is not None or (
            agent_name is not None
            and getattr(env.orc_profile, "artifact_defaults", None) is not None
        ):
            from lionhub.state.artifact_verifier import resolve_artifact_contract

            agent_defaults = (
                getattr(env.orc_profile, "artifact_defaults", None)
                if agent_name is not None
                else None
            )
            artifact_contract = resolve_artifact_contract(
                playbook_artifacts=playbook_artifacts,
                agent_defaults=agent_defaults,
            )

        # Every flow run stamps its own run_id into node_metadata so a later
        # --resume can resolve this session back to a checkpoint; a resumed run
        # additionally links to the run it resumed from.
        _extra_node_metadata: dict = {
            "run_id": env.run.run_id,
            "flow_control_poller": "pending",
        }
        if resume_checkpoint is not None and resume_checkpoint.get("session_id"):
            _extra_node_metadata["resumed_from"] = resume_checkpoint["session_id"]
        # run.json names the run and session a resumed run continues, so the link
        # survives without the state database.
        _resume_manifest: dict = {}
        if resume_checkpoint is not None:
            if resume_source_run is not None:
                _resume_manifest["resumed_from_run"] = resume_source_run.run_id
            if resume_checkpoint.get("session_id"):
                _resume_manifest["resumed_from_session"] = resume_checkpoint["session_id"]
        # The playbook file that ran and, when it hid one, the user's global file of the
        # same name; a resume replays them from the checkpoint config.
        _extra_node_metadata.update(playbook_resolution or {})

        # start_live_persist resolves `project` (explicit arg, or detect_project()
        # fallback) and stashes the RESOLVED value on env._project — what the
        # session row actually gets — for _execute_dag's escalation-mirror-link
        # hook, which runs deeper in the call chain and must inherit the same
        # project the run itself was attributed, not re-guess from cwd.
        _terminal_status = "completed"
        result: str = ""
        _pending_worker_cancel = None
        try:
            await start_live_persist(
                env,
                invocation_kind=_invocation_kind,
                playbook_name=playbook_name,
                # The profile the run resolved, not the one this call named: a call that
                # named neither an agent nor a model named none, and recording that
                # `agent_name` would leave the record unable to say what it ran under.
                agent_name=env.orc_profile_name,
                artifacts_path=str(env.run.artifact_root),
                invocation_id=invocation_id,
                model=_orc_model,
                provider=_orc_provider,
                effort=getattr(env, "orc_effort", None),
                project=project,
                artifact_contract=artifact_contract,
                extra_node_metadata=_extra_node_metadata,
                run_manifest_extra=_resume_manifest,
            )

            _worker_owner = (env._live_persist or {}).get("worker_spawn_owner")
            if (
                env._live_persist is not None
                and _worker_owner is None
                and env._live_persist.get("worker_spawns_unrecorded") is not True
            ):
                raise _WorkerSpawnAdmissionError("persisted orchestration has no worker owner")
            _worker_spawn_bindings.enter_context(
                _worker_owner.bind()
                if _worker_owner is not None
                else _bind_cli_worker_recorder(None)
            )
            if env._live_persist is not None:
                from lionhub.orchestration.console import hint

                session_id = env._live_persist["session_id"]
                hint(f"Session: {session_id}  →  li o ctl status {session_id[:8]}")

            if graph_source is not None:
                # The run reads only this copy; its digest in the checkpoint config is what
                # a resume checks it against (ADR-0048 Amendment 1 H2 rule 6).
                write_graph_copy(env.run.state_root, graph_source)
                _checkpoint_config["graph"] = graph_source.record()
                if not dry_run and graph_source.version == 2:
                    # The top-level scope's workspace, every node's working directory: made
                    # once for the run, owner-only, and kept by every resume of it (H6).
                    if command_workspace is None:
                        command_workspace = make_workspace(env.run.state_root / "workspace")
                    elif not _valid_workspace_record(command_workspace):
                        raise FlowResumeError("Checkpoint has an invalid workspace record.")
                    env.command_workspace = command_workspace
                    _checkpoint_config[COMMAND_WORKSPACE_KEY] = command_workspace
                    # Each item workspace an earlier run made or failed to make, which its
                    # nodes keep using; an item none of whose nodes started has none yet.
                    if scope_workspaces is not None:
                        # A made workspace must be where its scope's workspace is, so a record
                        # never points a node at another directory; so must the one a failed
                        # seeding names.
                        if not isinstance(scope_workspaces, dict) or not all(
                            scope
                            and _valid_scope(scope)
                            and (
                                (
                                    _valid_workspace_failure(record)
                                    and (
                                        "workspace" not in record
                                        or record["workspace"]["path"]
                                        == str(scope_workspace_path(env.run.state_root, scope))
                                    )
                                )
                                or (
                                    _valid_workspace_record(record)
                                    and record["path"]
                                    == str(scope_workspace_path(env.run.state_root, scope))
                                )
                            )
                            for scope, record in scope_workspaces.items()
                        ):
                            raise FlowResumeError(
                                "Checkpoint has an invalid item workspace record."
                            )
                        env.scope_workspaces = dict(scope_workspaces)
                        _checkpoint_config[SCOPE_WORKSPACES_KEY] = dict(scope_workspaces)

            inner_kw = dict(
                env=env,
                graph_source=graph_source,
                with_synthesis=with_synthesis,
                synthesis_model=synthesis_model,
                max_concurrent=max_concurrent,
                output_format=output_format,
                team_name=team_name,
                team_attach=team_attach,
                team_max_rounds=team_max_rounds,
                workers_str=workers_str,
                max_ops=max_ops,
                dry_run=dry_run,
                show_graph=show_graph,
                reactive_spec=reactive_spec,
                resume_checkpoint=resume_checkpoint,
                resume_source_run=resume_source_run,
                allow_degraded_context=allow_degraded_context,
                retry_failed=retry_failed,
                checkpoint_config=_checkpoint_config,
            )
            if timeout:
                env.budget_deadline_epoch = time.time() + timeout
            if deadline_grace is not None:
                async with _bounded_flow(env, timeout, deadline_grace) as wait:
                    result = await _run_flow_inner(
                        model_spec, prompt, admission_deadline=wait.deadline, **inner_kw
                    )
            # Without explicit grace, keep H9's existing cancellation at the deadline.
            elif timeout and graph_source is not None and graph_source.version == 2:
                with move_on_after(timeout) as cancel_scope:
                    result = await _run_flow_inner(model_spec, prompt, **inner_kw)
                if cancel_scope.cancelled_caught:
                    _terminal_status = "timed_out"
                    raise LionTimeoutError(f"Flow timed out after {timeout}s")
            else:
                if timeout:
                    inner_kw["admission_deadline"] = current_time() + timeout
                result = await _run_flow_inner(model_spec, prompt, **inner_kw)
        except BaseException as exc:
            _terminal_status = classify_exception(exc)
            raise
        finally:
            with CancelScope(shield=True):
                # Teardown clears the live phase in its terminal status UPDATE.
                # This shield covers cooperative cancel scopes; native task.cancel
                # can still interrupt the existing teardown before that commit.
                _worker_stop_ctx = env._live_persist
                _control_session_id = (_worker_stop_ctx or {}).get("session_id")
                try:
                    try:
                        with bind_terminal_notice_context(
                            "session", _control_session_id or str(env.session.id), notice_context
                        ):
                            effective_status = await stop_live_persist(env, status=_terminal_status)
                    except cancelled_exc_classes() as exc:
                        _pending_worker_cancel = exc
                        effective_status = (_worker_stop_ctx or {}).get(
                            "worker_spawn_teardown_status"
                        )
                        if effective_status is None:
                            effective_status = "unknown"
                finally:
                    if _control_session_id is not None:
                        # The DAG poller is gone, so a control still queued and unclaimed
                        # will never be applied: close it, as the agent runner closes its
                        # undelivered steers. This runs even when the teardown above raised
                        # after its terminal commit, so a failure there cannot leave a
                        # control queued against a consumer that has already gone. The
                        # sweep refuses a session whose stored status is not terminal, and
                        # leaves a claimed row to whoever claimed it; teardown closed the
                        # live handle, so it gets a fresh one.
                        from lionhub.serve.cli.agent import _tombstone_pending_steers
                        from lionhub.state.db import (
                            SESSION_TERMINAL_STATUSES,
                            StateDB,
                            read_only_open_supported,
                            state_db_known_absent,
                        )

                        try:
                            # A read-only probe first, because the sweep needs a writable
                            # handle and the writable open takes the store's writer lock and
                            # re-runs the schema reconciliation. Most runs queue no control at
                            # all, and for a file store a read-only open skips both, so that
                            # common exit stays a read. Read-only is SQLite-only: a store with
                            # no file path (a server-backed URL) opens writable either way, so
                            # the probe is an optimisation for file stores, not for every
                            # store. The sweep re-checks the terminal precondition and the
                            # claim before it writes, so the probe is only an optimisation.
                            if not state_db_known_absent():
                                async with StateDB(
                                    readonly=read_only_open_supported()
                                ) as _probe_db:
                                    _probe_session = await _probe_db.get_session(
                                        _control_session_id
                                    )
                                    _probe_pending = await _probe_db.list_pending_session_controls(
                                        _control_session_id
                                    )
                                if (_probe_session or {}).get(
                                    "status"
                                ) in SESSION_TERMINAL_STATUSES and any(
                                    row.get("result") is None for row in _probe_pending
                                ):
                                    async with StateDB() as _sweep_db:
                                        await _tombstone_pending_steers(
                                            {"db": _sweep_db, "session_id": _control_session_id},
                                            result=(
                                                "rejected: run reached terminal status before its DAG "
                                                "poller applied the control"
                                            ),
                                        )
                        except Exception as _sweep_exc:  # noqa: BLE001 — teardown must not raise
                            logger.warning("control tombstone write failed: %r", _sweep_exc)
                if effective_status != _terminal_status:
                    _terminal_status = effective_status
                import time as _time

                # Terminal-notify no longer fires from a direct call here: the
                # session/invocation status writes below are guarded lifecycle
                # transitions that push through the terminal-callback registry.
                _ended_at = _time.time()
                if invocation_id:
                    from lionhub.state.db import StateDB

                    _invocation_previous_status = "unknown"
                    # Populated once resolution succeeds, so the fallback below can
                    # tell "resolution never produced an outcome" from "resolution
                    # produced one and only the write failed".
                    inv_status: str | None = None
                    inv_rc: str | None = None
                    try:
                        async with StateDB() as _status_db:
                            _invocation_row = await _status_db.get_invocation(invocation_id)
                        if _invocation_row and _invocation_row.get("status"):
                            _invocation_previous_status = str(_invocation_row["status"])
                        (
                            inv_status,
                            inv_rc,
                            inv_rs,
                            inv_ev,
                            inv_meta,
                        ) = await _resolve_invocation_terminal_flow(
                            invocation_id, fallback_status=_terminal_status
                        )
                        async with StateDB() as _inv_db:
                            # ended_at rides in extra_fields so it lands in the same
                            # atomic transition as the status write below -- a
                            # separate prior update_invocation() call could persist
                            # ended_at on a row this status write then fails to move.
                            # Guarded on the row still running, like every other
                            # invocation terminal writer: a run a kill (or any other
                            # finalizer) already closed keeps that outcome and its end
                            # time, instead of this later write replacing the reason on
                            # an already-terminal row.
                            _inv_written = await _inv_db.update_status(
                                "invocation",
                                invocation_id,
                                new_status=inv_status,
                                reason_code=inv_rc,
                                reason_summary=inv_rs,
                                evidence_refs=inv_ev,
                                source="executor",
                                actor=invocation_id,
                                metadata=inv_meta,
                                expected_statuses={"running"},
                                extra_fields={"ended_at": _ended_at},
                            )
                        if not _inv_written:
                            # The guarded write was refused: the row left running
                            # between the read above and here, so another writer owns
                            # its outcome and already fired that entity's terminal
                            # callbacks. Report the refusal rather than pretend this
                            # run's own terminal status was recorded.
                            logger.info(
                                "Refused terminal write for invocation %s: the row is no longer "
                                "running, so it keeps its stored outcome; requested %s.",
                                invocation_id,
                                inv_status,
                            )
                    except Exception:
                        import logging as _logging

                        _logging.getLogger("lionagi.cli").exception(
                            "Failed to finalize invocation %s", invocation_id
                        )
                        # The guarded update_status() above never committed, so the
                        # terminal-callback registry never fired for this entity;
                        # emit a best-effort envelope directly instead of silently
                        # dropping the notification. Prefer the invocation
                        # status/reason resolution already settled (it can differ
                        # from the flow's own coarser status, e.g. completed_empty)
                        # and fall back to the flow's own terminal status only when
                        # resolution never produced one.
                        try:
                            import uuid as _uuid

                            from lionhub.state.lifecycle.callbacks import (
                                DEFAULT_TERMINAL_CALLBACKS,
                                Correlation,
                                EntityRef,
                                RunTerminalEnvelope,
                            )

                            _notify_status = inv_status or _terminal_status
                            _notify_reason = inv_rc or _fallback_notify_reason(_notify_status)

                            await DEFAULT_TERMINAL_CALLBACKS.emit(
                                RunTerminalEnvelope(
                                    event_id=str(_uuid.uuid4()),
                                    entity=EntityRef(kind="invocation", id=invocation_id),
                                    previous_status=_invocation_previous_status,
                                    terminal_status=_notify_status,
                                    reason_code=_notify_reason,
                                    occurred_at=_ended_at,
                                    correlation=Correlation(invocation_id=invocation_id),
                                    durable=False,
                                )
                            )
                        except Exception:
                            _logging.getLogger("lionagi.cli").exception(
                                "Failed to emit fallback terminal notify for invocation %s",
                                invocation_id,
                            )

                unregister_flow_notify_scope(_notify_scope_name)
                unregister_run_notify_outcome_scope(_notify_outcome_scope_name)
                for _br in env.session.branches:
                    await _br.mdls.shutdown()
                if _pending_worker_cancel is not None:
                    raise _pending_worker_cancel

        return result, _terminal_status


def _read_planned_ids(plan: list[dict], spawned: list[dict]) -> list[str]:
    """Read the complete set of planned operation IDs before building a v2 graph."""
    from uuid import UUID

    marked = any("node_id" in entry for entry in plan)
    pending = any(row.get("status") == "pending" for row in spawned)
    if not marked and not pending:
        if any("escalated_from" in row for row in spawned):
            raise FlowResumeError("Checkpoint has an unguarded escalation retry.")
        return []

    seen: set[str] = set()
    for row in (*(plan if marked else ()), *spawned):
        value = row.get("node_id")
        try:
            valid = isinstance(value, str) and str(UUID(value)) == value and value not in seen
        except ValueError:
            valid = False
        if not valid:
            raise FlowResumeError("Checkpoint has a missing, invalid or duplicate operation UUID.")
        seen.add(value)
    for row in spawned:
        if row.get("status") == "pending":
            _check_pending_spawn(row)
        if "escalated_from" in row and (
            not isinstance(row["escalated_from"], str)
            or row["escalated_from"] not in seen
            or not isinstance(row.get("parent_id"), str)
            or row["parent_id"] not in seen
        ):
            raise FlowResumeError("Missing or unknown escalation emitter or anchor.")
    return [entry["node_id"] for entry in plan] if marked else []


async def _run_flow_inner(
    model_spec: str,
    prompt: str,
    *,
    env: OrchestrationEnv,
    with_synthesis: bool = False,
    synthesis_model: str | None = None,
    max_concurrent: int = 0,
    output_format: str = "text",
    team_name: str | None = None,
    team_attach: str | None = None,
    team_max_rounds: int = 2,
    workers_str: str | None = None,
    max_ops: int = 0,
    dry_run: bool = False,
    show_graph: bool = False,
    reactive_spec: str = "all",
    resume_checkpoint: dict | None = None,
    allow_degraded_context: bool = False,
    retry_failed: bool = False,
    checkpoint_config: dict | None = None,
    graph_source: GraphSource | None = None,
    resume_source_run: RunDir | None = None,
    admission_deadline: float | None = None,
) -> str:
    """Sequence the flow phases: plan → [dry-run] → build → execute → synthesize → finalize.

    With *graph_source* the plan is the written graph and the planner is never called; a
    resume still replays the checkpoint's plan, never the graph file.
    """
    t0 = time.monotonic()
    wait = vars(env).get("_flow_wait")
    # Written graphs have fixed topology even for direct calls and restored options.
    if graph_source is not None:
        reactive_spec = "off"
        if checkpoint_config is not None:
            checkpoint_config = {**checkpoint_config, "reactive_spec": reactive_spec}
    recorded_ids: list[str] = []
    spawned = (resume_checkpoint or {}).get("spawned")

    if resume_checkpoint is not None:
        # Resume: replay the persisted plan verbatim — no planner LLM call.
        # dep_indices are already 0-based positions (persisted, not the raw
        # depends_on ordinal refs), so normalization is skipped
        # entirely, not just its LLM-facing caller.
        plan_entries = [dict(entry) for entry in resume_checkpoint.get("plan") or []]
        if not plan_entries:
            raise FlowResumeError("Checkpoint has an empty plan — nothing to resume.")
        if (
            graph_source is None
            and resume_checkpoint.get("version") != CHECKPOINT_VERSION
            and any(
                row.get("status") == "pending" or "escalated_from" in row for row in spawned or ()
            )
        ):
            raise FlowResumeError("Deferred spawns and retries require checkpoint version 2.")
        if graph_source is None and resume_checkpoint.get("version") == CHECKPOINT_VERSION:
            recorded_ids = _read_planned_ids(plan_entries, spawned or [])
            if recorded_ids:
                for entry in plan_entries:
                    del entry["node_id"]
        for entry in plan_entries:
            disabled = entry.get("profile_mcp_disabled", False)
            source = entry.get("profile_mcp_source")
            if (
                type(disabled) is not bool
                or (disabled and (not isinstance(source, str) or not source.strip()))
                or (not disabled and "profile_mcp_source" in entry)
            ):
                raise FlowResumeError("Checkpoint has an invalid planned-worker MCP restriction.")
        assignments = [
            TaskAssignment(
                **{
                    k: v
                    for k, v in entry.items()
                    if k
                    not in (
                        "agent_id",
                        "dep_indices",
                        "profile_mcp_disabled",
                        "profile_mcp_source",
                        "node",
                        "settings",
                        "availability",
                        "command",
                        "expansion",
                    )
                }
            )
            for entry in plan_entries
        ]
        # A graph with a flow node records each node's expansion in its plan entry (H4, H9);
        # the resume runs that record, never the graph file.
        node_entries = [entry.get("expansion") for entry in plan_entries]
        if any(
            expansion is not None and not _valid_expansion(expansion) for expansion in node_entries
        ):
            raise FlowResumeError("Checkpoint has an invalid flow node expansion record.")
        # A command node's plan entry carries the approval it was given at submit, which every
        # launch uses (H3).
        node_commands = [entry.get("command") for entry in plan_entries]
        if any(
            command is not None and not valid_command_record(command) for command in node_commands
        ):
            raise FlowResumeError("Checkpoint has an invalid command node record.")
        # A version 2 graph's plan entry carries what its node sets; a resume builds the
        # worker from that record, never from the graph file.
        node_settings = [entry.get("node", {}) for entry in plan_entries]
        for settings in node_settings:
            if not isinstance(settings, dict) or any(
                key not in ("model", "effort", "workload")
                or not isinstance(value, str)
                or not value
                for key, value in settings.items()
            ):
                raise FlowResumeError("Checkpoint has an invalid planned-node setting.")
        agent_ids: list[str] = [entry["agent_id"] for entry in plan_entries]
        dep_indices = [list(entry.get("dep_indices") or []) for entry in plan_entries]
        # Replay the naming bookkeeping so a reactive spawn post-resume
        # doesn't collide with a name already used in the resumed run.
        for ta in assignments:
            env._name_counts[ta.assignee] = env._name_counts.get(ta.assignee, 0) + 1
        t_plan = 0.0
        progress(f"Resumed plan: {len(assignments)} assignments (planner skipped).")
    elif graph_source is not None:
        # A written graph enters where a resume does: the plan is given, so no planner
        # call, no truncation and no dependency normalization (ADR-0069 Amendment 4).
        graph_fields, agent_ids, dep_indices = graph_source.plan()
        assignments = [TaskAssignment(**fields) for fields in graph_fields]
        node_settings = graph_source.node_settings()
        node_commands = graph_source.node_commands()
        node_entries = graph_source.node_entries()
        unapproved = sorted(
            f"{node.id} ({source.path})" if source is not graph_source else node.id
            for source in graph_source.all_sources()
            for node in source.nodes
            if node.kind == "command" and node.id not in source.commands
        )
        if unapproved:
            # check_graph_commands runs at submit; a graph that skipped it never runs a command.
            raise FlowPlanError(
                f"command node(s) {', '.join(unapproved)} have no approval record; the graph "
                "was not checked against flow_commands"
            )
        unlisted = sorted(
            f"{node.id} ({source.path})" if source is not graph_source else node.id
            for source in graph_source.all_sources()
            for node in source.nodes
            if node.seed is not None and node.id not in source.seeds
        )
        if unlisted:
            # check_graph_seeds runs at submit; a graph that skipped it never copies a seed.
            raise FlowPlanError(
                f"flow node(s) {', '.join(unlisted)} have no listing of their seed; the graph "
                "was not checked against its seeds"
            )
        for ta in assignments:
            env._name_counts[ta.assignee] = env._name_counts.get(ta.assignee, 0) + 1
        t_plan = 0.0
        progress(f"Written graph: {len(assignments)} nodes (planner skipped).")
    else:
        roster = available_roles()
        budget_note = ""
        if max_ops > 0:
            budget_note = (
                f"BUDGET: at most {max_ops} ops total, INCLUDING any reactively "
                "spawned follow-ups — plan tightly. "
            )
        planning_guidance = (
            f"{role_roster(env.default_model_spec)}\n\n{mode_roster(env.pack)}\n\n"
            f"{budget_note}{team_guidance(team_attach or team_name)}"
        )

        progress("Planning DAG...")
        if wait:
            wait.enter("planning_write")
        await _persist_session_phase(env, "planning")
        if wait:
            wait.enter("planner")
        for retry in (False, True):
            if admission_deadline is not None and current_time() >= admission_deadline:
                raise LionTimeoutError(
                    "Flow timed out before a plan was ready. No resumable checkpoint exists."
                )
            if retry:
                _warn(
                    "Orchestrator returned no assignments; retrying once with a sharper instruction."
                )
            try:
                with wait.assignment("planner") if wait else contextlib.nullcontext() as attempt:
                    assignments = await plan(
                        env.orc_branch,
                        prompt,
                        roles=roster,
                        dag=True,
                        guidance=planning_guidance
                        if not retry
                        else planning_guidance
                        + " Return ONLY the assignments list — do not perform the task.",
                        max_tasks=max_ops,
                    )
                    if wait and not assignments:
                        wait.check()
                        attempt["outcome"] = "empty"
            except (TimeoutError, LionTimeoutError) as exc:
                if wait:
                    raise FlowPlanError("The planner reached an earlier call limit.") from exc
                raise
            except EmptyOutgoingContentError:
                raise
            except (ValueError, CLIInputRefusedError) as exc:
                raise FlowPlanError(str(exc)) from exc
            if assignments:
                break
        if not assignments:
            raise FlowPlanError(
                "Orchestrator produced no usable plan (an empty TaskAssignment list) after a "
                "retry. This commonly happens when the task prompt embeds imperative "
                "multi-section instructions that pull the model into executing the task "
                "instead of decomposing it — prefer a declarative task statement, and run "
                "with --verbose to inspect the raw response."
            )

        if wait:
            wait.enter("setup")
            if len(assignments) > 200 or (max_ops > 0 and len(assignments) > max_ops):
                raise FlowPlanError("The plan exceeds the assignment limit.")
        # Defensive cap: a runaway orchestrator emitting hundreds of assignments
        # would spawn hundreds of branches/iModels. Truncate (don't crash).
        if len(assignments) > 200:
            _warn(f"Plan has {len(assignments)} assignments; truncating to 200.")
            assignments = assignments[:200]

        t_plan = time.monotonic() - t0

        agent_ids = [env.assign_name(ta.assignee) for ta in assignments]

        try:
            dep_indices = normalize_dep_indices(assignments)
        except ValueError as exc:
            raise FlowPlanError(str(exc)) from exc
        node_settings = [{} for _ in assignments]
        node_commands = [None for _ in assignments]
        node_entries = [None for _ in assignments]

    # --workers overrides model only; --bare also drops profiles (distinct behaviors).
    pool = [s.strip() for s in workers_str.split(",")] if workers_str else []

    dag_lines = []
    for i, ta in enumerate(assignments):
        deps = f" ← {','.join(str(j + 1) for j in dep_indices[i])}" if dep_indices[i] else ""
        dag_lines.append(f"{i + 1}:{ta.assignee}{deps}")
    # Says "as declared" because that is all it can say: no node exists yet for
    # any of these assignments, so this line is the planner's input to the build
    # and not an observation of the graph that will run.
    declared_by = "the written graph" if graph_source is not None else "the planner"
    progress(
        f"Plan done ({t_plan:.1f}s): {len(assignments)} assignments, dependencies as declared "
        f"by {declared_by} (the run graph is not built yet) — {' | '.join(dag_lines)}"
    )

    if dry_run:
        lines = [
            f"Plan ({len(assignments)} assignments):",
            f"Dependencies below are the ones {declared_by} declared. A dry run builds no run",
            "graph, so nothing here has been checked against the structure that would run.",
            "",
        ]
        for i, ta in enumerate(assignments):
            deps = (
                f"  depends_on: {', '.join(str(j + 1) for j in dep_indices[i])}"
                if dep_indices[i]
                else ""
            )
            lines.append(f"  {i + 1}. [{ta.assignee}] {ta.task[:120]}")
            if deps:
                lines.append(deps)
            if ta.exit_criteria:
                lines.append(f"    exit: {ta.exit_criteria[:100]}")
        lines.append("")
        lines.append("Model + modes resolution:")
        for i, ta in enumerate(assignments):
            node_model = node_settings[i].get("model")
            if node_model:
                # A node's own model comes before the run's worker routing (H7).
                lines.append(f"  {agent_ids[i]}: {node_model} (node)")
                continue
            override = pool[i % len(pool)] if pool else None
            if override:
                modes = [] if env.bare else resolve_modes(ta.assignee, ta.modes or None, env.pack)
                mode_str = f"  modes={modes}" if modes else ""
                lines.append(f"  {agent_ids[i]}: {override} (workers){mode_str}")
                continue
            if env.bare:
                lines.append(f"  {agent_ids[i]}: {model_spec} (bare)")
                continue
            model, rp, cfg = _resolve_worker_model_spec(env, ta.assignee)
            if cfg and cfg.model:
                src = "pack"
                modes = [] if rp else resolve_modes(ta.assignee, ta.modes or None, env.pack)
            elif rp:
                # A user profile supplies its own body — casts modes don't apply
                # (profile shadows casts; ADR-0043 follow-up makes them compose).
                src, modes = "profile", []
            else:
                src = "default"
                modes = resolve_modes(ta.assignee, ta.modes or None, env.pack)
            mode_str = f"  modes={modes}" if modes else ""
            lines.append(f"  {agent_ids[i]}: {model} ({src}){mode_str}")
        return "\n".join(lines)

    if team_attach:
        from ..team import _load_team

        try:
            env.team_data = _load_team(team_attach)
            progress(
                f"Team '{team_attach}' attached ({env.team_data['id']}, "
                f"{len(env.team_data.get('messages', []))} prior msgs)"
            )
        except FileNotFoundError:
            env.team_data = _create_fanout_team(team_attach, agent_ids)
            progress(f"Team '{team_attach}' created ({env.team_data['id']})")
    elif team_name:
        env.team_data = _create_fanout_team(team_name, agent_ids)
        progress(f"Team '{team_name}' created ({env.team_data['id']})")

    if env.team_data:
        env.exchange = Exchange()
        env.messenger = LionMessenger(env.exchange)
        env.messenger.on("help", make_help_coordinator(env))
        env.roster = {}
        # Mixed-provider teams build one worker branch at a time, so which
        # teammates end up messenger-bound isn't known until _build_dag's
        # loop finishes. Resolve it here up front (worker_is_cli is a cheap,
        # side-effect-free pre-pass) so build order can't affect the prompt.
        env.messenger_names = frozenset(
            agent_ids[i]
            for i, ta in enumerate(assignments)
            if not worker_is_cli(env, ta.assignee, pool[i % len(pool)] if pool else None)
        )

    # Divide the budget by how many ops must run *one after another*, not by
    # how many there are. Dividing by the op count told every op in a wide
    # graph that it had a fraction of the wall clock it actually had, and ops
    # pace themselves against that number and drop whatever is not the
    # deliverable — which in practice means the parts that run last. Both
    # things that serialize ops are accounted for there: dependencies, and the
    # concurrency cap this run was given.
    budget_preambles = _build_budget_preambles(
        env.total_budget,
        dep_indices,
        len(assignments),
        max_concurrent,
        env.budget_deadline_epoch,
    )

    # Each flow node's seed listing, by the digest its plan entry carries (H6): a new run
    # keeps it in the run directory, and a resume reads it back from there and checks it.
    env.seed_listings = _seed_listings(
        env, node_entries, graph_source if resume_checkpoint is None else None, resume_source_run
    )

    plan_result = _PlanResult(
        assignments=assignments,
        agent_ids=agent_ids,
        dep_indices=dep_indices,
        pool=pool,
        budget_preambles=budget_preambles,
        node_settings=node_settings,
        graph_version=graph_source.version if graph_source is not None else None,
        node_commands=node_commands,
        node_entries=node_entries,
    )

    if resume_checkpoint is not None and any(command is not None for command in node_commands):
        # Each command found started and not ended is settled before anything is built (H9).
        resume_checkpoint = {
            **resume_checkpoint,
            "ops": await _settle_interrupted_commands(
                resume_checkpoint.get("ops") or {}, agent_ids, node_commands
            ),
        }

    restored_spawn_count = len(spawned or [])
    max_spawn = _remaining_spawn_capacity(max_ops, len(assignments), restored_spawn_count)
    dag_state = await _build_dag(
        env,
        prompt,
        plan_result,
        reactive_spec=reactive_spec,
        max_spawn=max_spawn,
        checkpoint_plan=plan_entries if resume_checkpoint is not None else None,
        prior_artifact_dirs=(
            _prior_artifact_dirs(resume_checkpoint.get("ops") or {}, resume_source_run)
            if resume_checkpoint is not None
            else None
        ),
        checkpoint_ops=(resume_checkpoint.get("ops") or {})
        if resume_checkpoint is not None
        else None,
    )

    if wait:
        wait.check()
    if resume_checkpoint is not None:
        if recorded_ids and spawned:
            # Remap before dropping descendants of retried parents. The next writer
            # must see these same references, including on an untimed resume.
            remap = dict(zip(recorded_ids, map(str, dag_state.node_ids), strict=True))
            spawned = [row.copy() for row in spawned]
            for row in spawned:
                for key in ("parent_id", "escalated_from"):
                    if isinstance(row.get(key), str) and row[key] in remap:
                        row[key] = remap[row[key]]
        _apply_checkpoint_precompletion(
            env,
            plan_result,
            dag_state,
            resume_checkpoint.get("ops") or {},
            allow_degraded_context=allow_degraded_context,
            retry_failed=retry_failed,
            checkpoint_spawned=spawned or None,
        )
        checkpoint_plan = plan_entries
    else:
        checkpoint_plan = [
            {**assignments[i].model_dump(), "agent_id": agent_ids[i], "dep_indices": dep_indices[i]}
            for i in range(len(assignments))
        ]
        if plan_result.graph_version == 2:
            availability = (
                graph_source.node_availability()
                if graph_source is not None
                else [None] * len(checkpoint_plan)
            )
            for i, entry in enumerate(checkpoint_plan):
                entry["node"] = node_settings[i]
                if node_commands[i] is not None:
                    entry["command"] = node_commands[i]
                if node_entries[i] is not None:
                    entry["expansion"] = node_entries[i]
                # What the node's account said at submit of the model the node names, or that
                # a node naming none was not checked (H7).
                if availability[i] is not None:
                    entry["availability"] = availability[i]
    if plan_result.graph_version == 2:
        # What each node asked for, resolved and sent, and the layer that gave each (H7). A
        # node a resume restores as completed keeps what its own run recorded: the worker
        # built for it now never runs.
        worker_settings = getattr(env, "worker_settings", {})
        restored = {
            agent_id
            for agent_id, op in ((resume_checkpoint or {}).get("ops") or {}).items()
            if (op or {}).get("status") == "completed"
        }
        for i, agent_id in enumerate(agent_ids):
            if agent_id not in restored:
                checkpoint_plan[i]["settings"] = worker_settings.get(agent_id)

    # Preserve each planned worker's profile-origin refusal and its source.
    # A current profile can tighten a resumed plan, never loosen one.
    publish_ids = graph_source is None and (
        recorded_ids
        or env.budget_deadline_epoch is not None
        or any(row.get("status") == "pending" or "escalated_from" in row for row in spawned or ())
    )
    for i, agent_id in enumerate(agent_ids):
        if publish_ids:
            checkpoint_plan[i]["node_id"] = str(dag_state.node_ids[i])
        source = dag_state.contained_worker_profiles.get(agent_id)
        if source is not None:
            checkpoint_plan[i]["profile_mcp_disabled"] = True
            checkpoint_plan[i]["profile_mcp_source"] = source

    exec_result = await _execute_dag(
        env,
        plan_result,
        dag_state,
        max_concurrent=max_concurrent,
        max_ops=max_ops,
        checkpoint_prompt=prompt,
        checkpoint_plan=checkpoint_plan,
        checkpoint_config=checkpoint_config,
        checkpoint_ops_seed=resume_checkpoint.get("ops") if resume_checkpoint is not None else None,
        checkpoint_flow_context=(
            resume_checkpoint.get("flow_context") if resume_checkpoint is not None else None
        ),
        checkpoint_spawned_seed=spawned,
        checkpoint_items_seed=_checkpoint_items(resume_checkpoint),
        team_max_rounds=team_max_rounds,
        admission_deadline=admission_deadline,
    )

    synthesis_result = None
    # A written graph's result is each node's output: it has no synthesis pass, and a
    # graph that wants a summary writes a node for it.
    if (
        graph_source is None
        and (with_synthesis or exec_result.n_spawned)
        and exec_result.agent_results
    ):
        if wait:
            wait.enter("synthesis")
        synthesis_result = await _synthesize(
            env,
            prompt,
            plan_result,
            dag_state,
            exec_result,
            synthesis_model=synthesis_model,
            model_spec=model_spec,
            admission_deadline=admission_deadline,
        )

    if wait:
        wait.enter("publication")
    output = _finalize_flow(
        env,
        prompt,
        plan_result,
        dag_state,
        exec_result,
        synthesis_result,
        output_format=output_format,
        show_graph=show_graph,
    )

    t_total = time.monotonic() - t0
    progress(f"\nTotal: {t_total:.1f}s")

    return output


async def _resume_flow(
    target: str,
    *,
    allow_degraded_context: bool = False,
    retry_failed: bool = False,
    dry_run: bool = False,
    show_graph: bool = False,
    notify: str | None = None,
    notify_sender: str | None = None,
    correlation_id: str | None = None,
) -> tuple[str, str]:
    """Resolve a checkpointed run/session id and replay it through _run_flow.
    dry_run/show_graph/notify/notify_sender come from the current invocation (presentation
    overrides). correlation_id replays the checkpointed value unless this invocation passes
    its own, which replaces it. Every other _run_flow kwarg replays the persisted config."""
    _run_dir, checkpoint = await resolve_checkpoint_target(target)
    await _refuse_an_unrecorded_resume_chain(checkpoint, _run_dir)
    config = dict(checkpoint.get("config") or {})
    try:
        _validate_grace(config.get("timeout"), config.get("deadline_grace"))
    except ValueError as exc:
        raise FlowResumeError(str(exc)) from None
    # A written graph's run: its plan is replayed from the checkpoint, and the copy of the
    # graph in the run's directory must still hold the bytes the checkpoint recorded.
    graph_source: GraphSource | None = None
    if "graph" in config:
        try:
            graph_source = load_graph_record(config.pop("graph"), _run_dir.state_root)
        except FlowGraphError as exc:
            raise FlowResumeError(f"Cannot resume this written-graph run: {exc}") from None
    # Internal replay controls are derived from stored fields, never trusted
    # as authorizations or provenance claims in the checkpoint itself.
    config.pop("reject_legacy_mcp_snapshot", None)
    config.pop("mcp_launch_dir_unrecorded", None)
    from lionhub.orchestration.mcp_config import (
        LegacyMcpReplayError,
        _format_recorded_mcp_path,
        _valid_recorded_mcp_origin,
        _valid_recorded_mcp_path,
    )

    def absolute(path: str) -> bool:
        return Path(path).is_absolute()

    origin = config.get("mcp_config_origin")
    snapshot = config.get("mcp_submit_snapshot")
    launch_dir = config.get("mcp_launch_dir")
    if "no_mcp_config" in config and not isinstance(config["no_mcp_config"], bool):
        raise FlowResumeError("The recorded MCP choice is invalid; start a fresh run.")
    if launch_dir is not None and not _valid_recorded_mcp_path(launch_dir, absolute):
        raise FlowResumeError("The recorded MCP launch directory is invalid; start a fresh run.")
    if "mcp_config_named" in config:
        # A checkpoint that names the config it was given points at the run directory's copy
        # of that set; the named path is provenance and is never read (ADR-0041 Amendment 8).
        named = config["mcp_config_named"]
        if origin != "explicit" or not _valid_recorded_mcp_path(named, absolute):
            raise FlowResumeError(
                "The checkpoint has an invalid record of the MCP config it was named; "
                "start a fresh run."
            )
        copy = config.get("mcp_config")
        if isinstance(copy, str) and Path(copy).is_absolute() and not Path(copy).is_file():
            raise FlowResumeError(
                f"This run was launched with the MCP config {_format_recorded_mcp_path(copy)}, "
                "which is no longer a readable file; start a fresh run with --mcp-config naming "
                "the config to use, or with --no-mcp-config."
            )
    if origin is not None or snapshot is not None:
        named_config = config.get("mcp_config")
        chosen, other = (
            (snapshot, named_config) if origin == "submit_snapshot" else (named_config, snapshot)
        )
        if not _valid_recorded_mcp_origin(
            origin, chosen, config.get("no_mcp_config"), other_path=other, is_absolute=absolute
        ):
            raise FlowResumeError(
                "Checkpoint has an invalid MCP config origin for recorded file "
                f"{_format_recorded_mcp_path(snapshot)}; start a fresh run."
            )
    if "no_mcp_config" not in config:
        # A checkpoint written before MCP containment was tracked carries no
        # record of the run's original --no-mcp-config decision. Replaying it
        # with today's default (ambient discovery) would silently hand a
        # resumed containment-refused run whatever `.mcp.json` this directory
        # has now. Fail closed instead: no MCP is always a safe replay of an
        # unknown decision, ambient discovery is not.
        _warn(
            "resuming a checkpoint written before MCP containment was tracked; "
            "treating it as --no-mcp-config rather than re-discovering ambient MCP servers"
        )
        config["no_mcp_config"] = True
        config.setdefault("mcp_config", None)
    if (
        launch_dir is None
        and config["no_mcp_config"] is False
        and config.get("mcp_config") is None
        and snapshot is None
    ):
        # Preserve legacy current-directory discovery, but make the loss of
        # provenance visible on the run rather than claiming an original path.
        config["mcp_launch_dir_unrecorded"] = True
    if origin is None and config.get("mcp_config") is not None:
        recorded_config = config["mcp_config"]
        if (
            not isinstance(recorded_config, str)
            or not recorded_config.strip()
            or not isinstance(config["no_mcp_config"], bool)
            or (not Path(recorded_config).is_absolute() and launch_dir is None)
        ):
            raise FlowResumeError(
                f"The recorded MCP configuration {_format_recorded_mcp_path(recorded_config)} "
                "is ambiguous or unreadable; start a fresh run."
            )
    if origin is None and config.get("mcp_config") is not None and config["no_mcp_config"] is False:
        # The old checkpoint did not say whether this path was caller-named or
        # submit-generated. The resolver may accept an unmarked named file but
        # must refuse ambiguous or unreadable bytes without trusting the marker.
        config["reject_legacy_mcp_snapshot"] = True
    config["dry_run"] = dry_run
    config["show_graph"] = show_graph
    if notify is not None:
        config["notify"] = notify
    config["notify_sender"] = notify_sender
    # The caller's id belongs to the run, so a resume without one keeps the id the
    # run started with; the checkpoint is a file, so its value is checked again.
    if correlation_id is not None:
        config["correlation_id"] = correlation_id
    elif config.get("correlation_id") is not None:
        try:
            config["correlation_id"] = check_correlation_id(config["correlation_id"])
        except ValueError as exc:
            raise FlowResumeError(
                f"The recorded correlation_id is unusable ({exc}); pass --correlation-id to replace it."
            ) from None
    # A version 5 run is resumed under its execution lease: refused while the run, or
    # another resume of it, still runs, and free the moment that process ends (H9).
    lease = (
        hold_run_lease(_run_dir.state_root)
        if checkpoint.get("version") == GRAPH_V2_CHECKPOINT_VERSION and not dry_run
        else contextlib.nullcontext()
    )
    try:
        with lease:
            if checkpoint.get("flow_deadline") is not None:
                _warn("An interrupted call may have acted. Resuming may repeat external effects.")
            return await _run_flow(
                prompt=checkpoint.get("prompt", ""),
                resume_checkpoint=checkpoint,
                resume_source_run=_run_dir,
                allow_degraded_context=allow_degraded_context,
                retry_failed=retry_failed,
                **({"graph_source": graph_source} if graph_source is not None else {}),
                **config,
            )
    except LegacyMcpReplayError as exc:
        raise FlowResumeError(str(exc)) from None


_NO_RECORDED_BRANCH_MODEL = object()


def _escalation_retry_workload(executor: Any, node: Any, *, key: str = "workload") -> Any:
    """The workload class *node* ran at, read off the branch it ran on.

    *key* ``"confinement"`` reads the sandbox class instead, which a branch carries
    only where it differs from its workload.

    An escalation retry is built with no class of its own and runs on a clone of the
    branch of the node it retries. A missing branch entry would record no class and let
    a resume accept a light retry as heavy, so it raises instead, naming the node.
    ``_NO_RECORDED_BRANCH_MODEL`` means the branch entry has no model to read.
    """
    operation_branches = getattr(executor, "operation_branches", None) or {}
    run_branch = operation_branches.get(node.id)
    if run_branch is None:
        raise RuntimeError(
            f"escalation retry {node.id} has no recorded branch, "
            "so the workload class it ran at cannot be recorded"
        )
    run_model = getattr(run_branch, "chat_model", None)
    if run_model is None:
        return _NO_RECORDED_BRANCH_MODEL
    return run_model.endpoint.config.kwargs.get(key)
