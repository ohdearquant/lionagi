# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""ADR-0071 D1: the task-application submit surface. ``TaskApplication`` is
the frozen submit shape every binding (in-process, CLI, HTTP) shares. See
``docs/internals/studio.md`` ("Task applications") for the D3 synchronous
admission pre-check and how it relates to the worker's authoritative gate.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import socket
import time
import unicodedata
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.types import JSON

from lionhub.orchestration.kill import end_recorded_group
from lionhub.orchestration.scheduler import capabilities, task_runs
from lionhub.orchestration.scheduler.admit import (
    DEFAULT_KEY_CONCURRENCY,
    DEFAULT_WAITER_CAP_MULTIPLIER,
    allows_deferred_over_cap,
    holder_is_running,
    waiter_ahead_count,
)
from lionhub.orchestration.scheduler.subprocess import (
    _ALIAS_ACTION_KINDS,
    _VALID_ACTION_KINDS,
    build_argv,
    unfilled_template_vars,
)
from lionhub.orchestration.scheduler.worker import DEFAULT_LEASE_TTL_SECONDS
from lionhub.serve.daemon.services._io import parse_json_col
from lionhub.state.db import StateDB
from lionhub.state.reasons import RunReasons
from lionhub.state.transitions import Actor, StateReason, TransitionRequest, transition

__all__ = (
    "AdmissionRejectedError",
    "TaskApplication",
    "TaskRequest",
    "TaskRequestConflictError",
    "TaskRequestNotFoundError",
    "TaskRequestRefusedError",
    "cancel_request",
    "cancel_task",
    "list_tasks",
    "post_task",
    "retry_task",
    "show_task",
    "submit_task",
)


class AdmissionRejectedError(ValueError):
    """Typed rejection for a ``TaskApplication`` that admission policy would
    reject (the waiter cap) -- raised at submit time so the
    caller gets an immediate typed error rather than a silent later vanish
    at claim time. Mirrors the terminal branch of
    ``admit.AdmissionDecision`` (ADR-0071 D3/D-Reject). Subclasses
    ``ValueError`` so existing ``pytest.raises(ValueError, ...)``-shaped
    callers are unaffected."""

    def __init__(self, reason_code: str, reason_summary: str) -> None:
        self.reason_code = reason_code
        self.reason_summary = reason_summary
        super().__init__(reason_summary)


# ADR-0071 D1: adds "workflow" (ADR-0073) to the launcher vocabulary as a CHECK widen,
# not a rename -- reuses the launcher's own closed set + "playbook" alias.
_TASK_APPLICATION_ACTION_KINDS: frozenset[str] = _VALID_ACTION_KINDS | {"workflow"}

_VALID_EXECUTION_TARGETS: frozenset[str] = frozenset(
    {"host", "local_worktree", "daytona", "remote_agent", "process"}
)


@dataclass(frozen=True)
class TaskApplication:
    """D1's frozen submit shape."""

    action_kind: str
    args: dict[str, Any]
    execution_target: str
    required_capabilities: list[str] = field(default_factory=list)
    library_ref: str | None = None
    library_content_hash: str | None = None
    # Part of the ADR-0072 dedup contract, but not built yet -- submit_task rejects a
    # non-None value rather than silently double-enqueueing a retried application.
    idempotency_key: str | None = None


def _validate(app: TaskApplication) -> str:
    """Validate *app*; return the normalized (alias-resolved) action_kind."""
    if app.idempotency_key is not None:
        raise ValueError(
            "idempotency_key is not supported yet: submit-level deduplication "
            "is unimplemented, and accepting the key would silently enqueue a "
            "duplicate task on retry instead of returning the existing one"
        )
    normalized_kind = _ALIAS_ACTION_KINDS.get(app.action_kind, app.action_kind)
    if normalized_kind not in _TASK_APPLICATION_ACTION_KINDS:
        valid = sorted(_TASK_APPLICATION_ACTION_KINDS | set(_ALIAS_ACTION_KINDS))
        raise ValueError(f"unknown action_kind {app.action_kind!r}. Valid kinds: {valid}")
    if app.execution_target not in _VALID_EXECUTION_TARGETS:
        raise ValueError(
            f"unknown execution_target {app.execution_target!r}. "
            f"Valid targets: {sorted(_VALID_EXECUTION_TARGETS)}"
        )
    if not isinstance(app.required_capabilities, list) or not all(
        isinstance(tok, str) and tok for tok in app.required_capabilities
    ):
        raise ValueError(
            "required_capabilities must be a list of non-empty strings, got "
            f"{app.required_capabilities!r}"
        )
    if not isinstance(app.args, dict):
        raise ValueError(f"args must be a dict, got {type(app.args).__name__}")
    return normalized_kind


def _derive_concurrency_key(required_capabilities: list[str]) -> str | None:
    """D4's host-scoped rule: only serialization-class tokens fold into a host-scoped concurrency_key; eligibility/affinity-only tasks get none."""
    return capabilities.host_scoped_concurrency_key(socket.gethostname(), required_capabilities)


async def submit_task(db: StateDB, app: TaskApplication) -> str:
    """Validate *app* and write a durable ``queued`` row. Returns the new
    ``schedule_runs.id``.

    Raises ``AdmissionRejectedError`` (D-Reject) when the waiter cap for an
    already-running holder of the derived ``concurrency_key`` is already
    reached -- see the module docstring for why this is a best-effort
    pre-check, not the authoritative gate.
    """
    return await _submit(db, app, context={})


async def _submit(db: StateDB, app: TaskApplication, *, context: Mapping[str, Any]) -> str:
    """:func:`submit_task` with *context* as the new row's ``trigger_context``.

    Raises ``AdmissionRejectedError`` (D-Reject) when the waiter cap for an
    already-running holder of the derived ``concurrency_key`` is already
    reached -- see the module docstring for why this is a best-effort
    pre-check, not the authoritative gate.
    """
    normalized_kind = _validate(app)
    now = time.time()
    concurrency_key = _derive_concurrency_key(app.required_capabilities)

    if (
        concurrency_key is not None
        and not allows_deferred_over_cap(app.args)
        and await holder_is_running(db, concurrency_key)
    ):
        cap = DEFAULT_KEY_CONCURRENCY * DEFAULT_WAITER_CAP_MULTIPLIER
        ahead = await waiter_ahead_count(db, concurrency_key, before_queued_at=now)
        if ahead >= cap:
            raise AdmissionRejectedError(
                RunReasons.SKIPPED_WAITER_CAP_EXCEEDED,
                f"waiter cap ({cap}) exceeded for concurrency_key={concurrency_key!r}: "
                f"{ahead} job(s) already waiting behind the running holder",
            )

    run_id = str(uuid.uuid4())

    async with db._tx() as conn:
        await conn.execute(
            text(
                """INSERT INTO schedule_runs
                   (id, schedule_id, invocation_id, trigger_context,
                    action_kind, action_args, status, chain_depth,
                    fired_at, created_at, queued_at, concurrency_key,
                    required_capabilities, execution_target,
                    library_ref, library_content_hash)
                   VALUES (:id, NULL, NULL, :trigger_context,
                           :action_kind, :action_args, 'queued', 0,
                           :fired_at, :created_at, :queued_at, :concurrency_key,
                           :required_capabilities, :execution_target,
                           :library_ref, :library_content_hash)"""
            ).bindparams(
                bindparam("trigger_context", type_=JSON),
                bindparam("action_args", type_=JSON),
                bindparam("required_capabilities", type_=JSON),
            ),
            {
                "id": run_id,
                "trigger_context": dict(context),
                "action_kind": normalized_kind,
                "action_args": app.args,
                "fired_at": now,
                "created_at": now,
                "queued_at": now,
                "concurrency_key": concurrency_key,
                "required_capabilities": app.required_capabilities,
                "execution_target": app.execution_target,
                "library_ref": app.library_ref,
                "library_content_hash": app.library_content_hash,
            },
        )
    return run_id


async def cancel_task(db: StateDB, run_id: str, *, actor: Actor) -> bool:
    """Cancel a still-``queued`` task application via the CAS transition store. Only ``queued -> cancelled`` is permitted in this slice."""
    result = await transition(
        db,
        TransitionRequest(
            entity_type="schedule_run",
            entity_id=run_id,
            from_state="queued",
            to_state="cancelled",
            reason=StateReason(
                code=RunReasons.CANCELLED_ORCHESTRATOR,
                summary="task application cancelled before lease",
            ),
            actor=actor,
            idempotency_key=str(uuid.uuid4()),
        ),
    )
    return result.applied


# ADR-0071 Amendment 1: task requests. A request is an ad-hoc row whose
# trigger_context names the handler that serves it; every surface (li task, the
# task.* MCP verbs, /api/tasks) calls one function below.

_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "timed_out", "skipped", "cancelled"}
)
_HANDLER_KINDS: tuple[str, ...] = ("profile", "schedule")
_MAX_HANDLER_NAME_CHARS = 200
_MAX_PAYLOAD_BYTES = 262_144
_STATUS_WORD = re.compile(r"[a-z_]{1,32}\Z")
MAX_LIST_LIMIT = 500
_ENDED_BY_SIGNAL = frozenset({"sigterm", "sigkill", "already_dead"})


class TaskRequestRefusedError(ValueError):
    """A post, cancel or retry that the request's input or its current state does not allow."""


class TaskRequestNotFoundError(LookupError):
    """No task request has this id."""


class TaskRequestConflictError(RuntimeError):
    """The request's row changed while it was being written; the same call may be made again."""


@dataclass(frozen=True)
class TaskRequest:
    """What ``li task post`` and ``task.post`` send (ADR-0071 Amendment 1, A1 and A2).

    ``handler`` is ``profile:<name>`` or ``schedule:<name>``. A profile handler's
    ``payload`` is its prompt text; a schedule handler's ``payload`` is an object with
    string keys that the schedule's ``{{key}}`` templates render from. ``submit_cwd`` is
    the directory the poster runs in: a ``notify_sender`` is checked against it and the
    notice is delivered from it, as for ``agent.submit``.
    """

    handler: str
    payload: Any = None
    required_capabilities: list[str] = field(default_factory=list)
    execution_target: str = "host"
    notify_seat: str | None = None
    notify_sender: str | None = None
    notify_command: str | None = None
    submit_cwd: str | None = None


def _parse_handler(handler: Any) -> tuple[str, str]:
    """``(kind, name)`` of a ``profile:<name>`` or ``schedule:<name>`` handler."""
    if not isinstance(handler, str) or ":" not in handler:
        raise TaskRequestRefusedError(
            f"handler {handler!r} must be 'profile:<name>' or 'schedule:<name>'"
        )
    kind, _, name = handler.partition(":")
    if kind not in _HANDLER_KINDS:
        raise TaskRequestRefusedError(f"handler kind {kind!r} is not one of {list(_HANDLER_KINDS)}")
    if (
        not name
        or len(name) > _MAX_HANDLER_NAME_CHARS
        or any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf") for ch in name)
    ):
        raise TaskRequestRefusedError(
            f"handler name {name!r} must be 1 to {_MAX_HANDLER_NAME_CHARS} characters with no "
            "whitespace, control or format character"
        )
    return kind, name


def _check_launch(schedule_like: Mapping[str, Any], context: Mapping[str, Any]) -> None:
    """Render the launch the way a run will, refusing what the launcher would refuse."""
    try:
        _argv, tmp_path = build_argv(dict(schedule_like), dict(context), executable_prefix=["li"])
    except Exception as exc:  # noqa: BLE001 -- every launcher refusal refuses the post
        raise TaskRequestRefusedError(
            f"the handler's launch is refused: {type(exc).__name__}: {exc}"
        ) from None
    if tmp_path:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


async def _profile_action(name: str, payload: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """A2: a profile handler runs an ``agent`` action with the payload as its prompt. Only the
    name is stored; the worker resolves it again when each run starts."""
    from lionhub.orchestration.spawn import load_agent_profile

    if not isinstance(payload, str) or not payload.strip():
        raise TaskRequestRefusedError(
            "a profile handler's payload is its prompt and must be a non-empty string"
        )
    try:
        await asyncio.to_thread(load_agent_profile, name)
    except Exception as exc:  # noqa: BLE001 -- a profile that does not load refuses the post
        raise TaskRequestRefusedError(f"profile {name!r} does not resolve: {exc}") from None
    action_args = {"action_agent": name, "action_prompt": payload}
    _check_launch({"action_kind": "agent", **action_args}, {})
    return "agent", action_args, {"kind": "profile", "name": name}


async def _schedule_action(
    db: StateDB, name: str, payload: Any, now: float
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    """A2: a schedule handler copies the schedule's action into the request when it is
    posted, and the payload is the trigger context its templates render from."""
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping) or not all(isinstance(key, str) for key in payload):
        raise TaskRequestRefusedError(
            "a schedule handler's payload must be an object with string keys"
        )
    schedule = await db.get_schedule_by_name(name)
    if schedule is None:
        raise TaskRequestRefusedError(f"no schedule is named {name!r}")
    if not schedule.get("enabled"):
        raise TaskRequestRefusedError(f"schedule {name!r} is disabled")
    action_kind = schedule.get("action_kind")
    action_args = {
        key: value
        for key, value in schedule.items()
        if key.startswith("action_") and key != "action_kind"
    }
    schedule_like = {"action_kind": action_kind, **action_args}
    context = dict(payload)
    missing = unfilled_template_vars(schedule_like, context)
    if missing:
        raise TaskRequestRefusedError(
            f"schedule {name!r} renders {missing} and the payload has no value for them"
        )
    _check_launch(schedule_like, context)
    handler = {
        "kind": "schedule",
        "name": name,
        "schedule_id": schedule.get("id"),
        "copied_at": now,
    }
    return action_kind, action_args, handler, context


async def _checked_notify(request: TaskRequest) -> dict[str, Any] | None:
    """A5: the notice fields with the checks ``agent.submit`` gives them, or None."""
    values = {
        "seat": request.notify_seat,
        "sender": request.notify_sender,
        "command": request.notify_command,
    }
    for key, value in values.items():
        if value is not None and not isinstance(value, str):
            raise TaskRequestRefusedError(f"notify_{key} must be a string")
    values = {key: value or None for key, value in values.items()}
    if not any(values.values()):
        return None
    from lionhub.serve.mcp import jobs as _jobs

    try:
        _jobs._refuse_unsafe_notify_target(values["seat"])
        await asyncio.to_thread(_jobs._validate_notify_sender, values["sender"], request.submit_cwd)
    except (ValueError, RuntimeError) as exc:
        raise TaskRequestRefusedError(str(exc)) from None
    if request.submit_cwd:
        values["cwd"] = request.submit_cwd
    return values


async def post_task(db: StateDB, request: TaskRequest) -> str:
    """Validate *request*, resolve its handler and write a ``queued`` row. Returns its id.

    Raises :class:`TaskRequestRefusedError` for a request that cannot be served as posted,
    and ``AdmissionRejectedError`` when the waiter cap refuses it.
    """
    kind, name = _parse_handler(request.handler)
    if request.submit_cwd is not None and (
        not isinstance(request.submit_cwd, str) or not os.path.isabs(request.submit_cwd)
    ):
        raise TaskRequestRefusedError("submit_cwd must be an absolute path")
    try:
        encoded = json.dumps(request.payload)
    except (TypeError, ValueError):
        raise TaskRequestRefusedError("the payload must be JSON") from None
    if len(encoded.encode()) > _MAX_PAYLOAD_BYTES:
        raise TaskRequestRefusedError(f"the payload is over {_MAX_PAYLOAD_BYTES} bytes")
    now = time.time()
    if kind == "profile":
        action_kind, action_args, handler = await _profile_action(name, request.payload)
        payload: Any = request.payload
    else:
        action_kind, action_args, handler, payload = await _schedule_action(
            db, name, request.payload, now
        )
    notify = await _checked_notify(request)
    context: dict[str, Any] = {"handler": handler, "payload": payload}
    if notify is not None:
        context["notify"] = notify
    app = TaskApplication(
        action_kind=action_kind,
        args=action_args,
        execution_target=request.execution_target,
        required_capabilities=request.required_capabilities,
    )
    return await _submit(db, app, context=context)


async def _read_request(db: StateDB, request_id: Any) -> dict[str, Any]:
    if not isinstance(request_id, str) or not request_id:
        raise TaskRequestNotFoundError(f"no task request {request_id!r}")
    async with db._read() as conn:
        row = (
            (
                await conn.execute(
                    text("SELECT * FROM schedule_runs WHERE id = :id AND schedule_id IS NULL"),
                    {"id": request_id},
                )
            )
            .mappings()
            .first()
        )
    if row is None:
        raise TaskRequestNotFoundError(f"no task request {request_id!r}")
    return dict(row)


def _mapping(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, Mapping) else None


def _handler_text(handler: Mapping[str, Any] | None) -> str | None:
    if handler is None:
        return None
    return f"{handler.get('kind')}:{handler.get('name')}"


def _summary(row: Mapping[str, Any]) -> dict[str, Any]:
    context = task_runs.trigger_context(row.get("trigger_context"))
    runs = context.get("runs") if isinstance(context.get("runs"), list) else []
    last = runs[-1] if runs and isinstance(runs[-1], Mapping) else {}
    return {
        "id": row["id"],
        "status": row["status"],
        "handler": _handler_text(_mapping(context.get("handler"))),
        "queued_at": row.get("queued_at"),
        "ended_at": row.get("ended_at"),
        "run_count": len(runs),
        "last_run_id": last.get("run_id"),
        "retry_of": context.get("retry_of"),
    }


def _view(row: Mapping[str, Any]) -> dict[str, Any]:
    context = task_runs.trigger_context(row.get("trigger_context"))
    handler = _mapping(context.get("handler"))
    notify = _mapping(context.get("notify"))
    return {
        **_summary(row),
        "handler_record": handler,
        "payload": context.get("payload"),
        "action_kind": row.get("action_kind"),
        "execution_target": row.get("execution_target"),
        "required_capabilities": parse_json_col(row.get("required_capabilities")) or [],
        "runs": context.get("runs") if isinstance(context.get("runs"), list) else [],
        "notify": (
            {key: notify.get(key) for key in ("seat", "sender", "command")} if notify else None
        ),
        "notice": context.get("notice"),
        "cancel_requested_at": context.get("cancel_requested_at"),
        "exit_code": row.get("exit_code"),
        "error_detail": row.get("error_detail"),
        "lease_attempts": row.get("lease_attempts"),
    }


async def show_task(db: StateDB, request_id: str) -> dict[str, Any]:
    """A7: the request with its handler, its runs, its notice and its ``retry_of``."""
    return _view(await _read_request(db, request_id))


def _json_text_sql(dialect: str, *path: str) -> str:
    if dialect == "postgresql":
        return f"(CAST(trigger_context AS jsonb) #>> '{{{','.join(path)}}}')"
    return f"json_extract(trigger_context, '$.{'.'.join(path)}')"


async def list_tasks(
    db: StateDB, *, status: str | None = None, handler: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    """A7: requests, newest first, filtered by status and by handler."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIST_LIMIT:
        raise TaskRequestRefusedError(f"limit must be an integer from 1 to {MAX_LIST_LIMIT}")
    clauses = ["schedule_id IS NULL"]
    params: dict[str, Any] = {"limit": limit}
    if status is not None:
        if not isinstance(status, str) or not _STATUS_WORD.match(status):
            raise TaskRequestRefusedError(f"status {status!r} is not a status word")
        clauses.append("status = :status")
        params["status"] = status
    if handler is not None:
        kind, name = _parse_handler(handler)
        clauses.append(f"{_json_text_sql(db.dialect, 'handler', 'kind')} = :handler_kind")
        clauses.append(f"{_json_text_sql(db.dialect, 'handler', 'name')} = :handler_name")
        params["handler_kind"], params["handler_name"] = kind, name
    sql = (
        f"SELECT * FROM schedule_runs WHERE {' AND '.join(clauses)} "  # noqa: S608 -- fixed clauses, bound values
        "ORDER BY queued_at DESC, id DESC LIMIT :limit"
    )
    async with db._read() as conn:
        rows = (await conn.execute(text(sql), params)).mappings().all()
    return [_summary(row) for row in rows]


async def retry_task(db: StateDB, request_id: str) -> str:
    """A6: post an ended request again as a new row naming it in ``retry_of``.

    The new row takes the old one's action, arguments, target, capabilities, notice fields
    and handler record as they are; a schedule handler is not resolved again.
    """
    row = await _read_request(db, request_id)
    if row["status"] not in _TERMINAL_STATUSES:
        raise TaskRequestRefusedError(
            f"request {request_id} is {row['status']}; only an ended request can be retried"
        )
    context = task_runs.trigger_context(row.get("trigger_context"))
    carried = {key: context[key] for key in ("handler", "payload", "notify") if key in context}
    carried["retry_of"] = request_id
    app = TaskApplication(
        action_kind=row["action_kind"],
        args=dict(parse_json_col(row.get("action_args")) or {}),
        execution_target=row.get("execution_target") or "host",
        required_capabilities=list(parse_json_col(row.get("required_capabilities")) or []),
        library_ref=row.get("library_ref"),
        library_content_hash=row.get("library_content_hash"),
    )
    return await _submit(db, app, context=carried)


async def cancel_request(
    db: StateDB, request_id: str, *, actor: Actor, lease_ttl: float = DEFAULT_LEASE_TTL_SECONDS
) -> dict[str, Any]:
    """A6: cancel a queued or running request.

    A queued request goes straight to ``cancelled``. A running one is taken from its worker
    first: a ``running -> running`` transition guarded on the lease it read sets the lease to
    this canceller and records ``cancel_requested_at``, so the worker's renewals and its end
    write stop matching. The run's process group is then ended through the path ``li kill``
    uses, and the request closes only after that returns. A run whose process cannot be
    reached yet is left with the cancel recorded (``outcome: cancel_requested``); the reaper
    finishes it once the canceller's lease lapses. A lease that moved under the cancel raises
    :class:`TaskRequestConflictError`, and the cancel may be repeated.
    """
    row = await _read_request(db, request_id)
    status = row["status"]
    if status == "queued":
        if await cancel_task(db, request_id, actor=actor):
            return {"id": request_id, "status": "cancelled", "outcome": "cancelled", "detail": None}
        raise TaskRequestConflictError(
            f"request {request_id} left the queue while it was being cancelled; cancel again"
        )
    if status != "running":
        raise TaskRequestRefusedError(
            f"request {request_id} is {status}; only a queued or running request can be cancelled"
        )
    return await _cancel_running(db, row, actor=actor, lease_ttl=lease_ttl)


async def _cancel_running(
    db: StateDB, row: Mapping[str, Any], *, actor: Actor, lease_ttl: float
) -> dict[str, Any]:
    request_id = row["id"]
    now = time.time()
    context = task_runs.trigger_context(row.get("trigger_context"))
    cancel_at = context.get("cancel_requested_at")
    if isinstance(cancel_at, bool) or not isinstance(cancel_at, (int, float)):
        cancel_at = now
    canceller = f"cancel:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"
    held_expiry = now + lease_ttl
    taken = await transition(
        db,
        TransitionRequest(
            entity_type="schedule_run",
            entity_id=request_id,
            from_state="running",
            to_state="running",
            reason=StateReason(
                code=RunReasons.RUNNING_CANCEL_REQUESTED,
                summary="cancel requested; the canceller holds the lease",
            ),
            actor=actor,
            idempotency_key=f"cancel-lease:{request_id}:{canceller}",
        ),
        guard={"leased_by": row["leased_by"], "lease_expires_at": row["lease_expires_at"]},
        patch={
            "leased_by": canceller,
            "lease_expires_at": held_expiry,
            "trigger_context": {"cancel_requested_at": cancel_at},
        },
    )
    if not taken.applied:
        raise TaskRequestConflictError(
            f"request {request_id} changed while it was being cancelled; cancel again"
        )

    async def close(to_state: str, code: str, summary: str, detail: str | None) -> dict[str, Any]:
        result = await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=request_id,
                from_state="running",
                to_state=to_state,
                reason=StateReason(code=code, summary=summary[:500]),
                actor=actor,
                idempotency_key=f"cancel-close:{request_id}:{canceller}",
            ),
            guard={"leased_by": canceller, "lease_expires_at": held_expiry},
            patch={"ended_at": time.time(), "exit_code": None, "error_detail": detail},
        )
        if not result.applied:
            raise TaskRequestConflictError(
                f"request {request_id} changed after the cancel took its lease; read it with show"
            )
        return {"id": request_id, "status": to_state, "outcome": to_state, "detail": detail}

    # Read again: no run can be added once the lease is the canceller's, so this read holds
    # every run the request will ever have started.
    fresh = await _read_request(db, request_id)
    newest = task_runs.last_run(task_runs.trigger_context(fresh.get("trigger_context")))
    if newest is None:
        return await close(
            "cancelled",
            RunReasons.CANCELLED_REQUEST,
            "request cancelled before its first run started",
            None,
        )
    entry = newest[1]
    seen = await asyncio.to_thread(task_runs.observe_run, entry, now=time.time())
    if seen.state == "alive":
        ended = await asyncio.to_thread(end_recorded_group, seen.inspection)
        if ended in _ENDED_BY_SIGNAL:
            return await close(
                "cancelled",
                RunReasons.CANCELLED_REQUEST,
                "request cancelled; its process group was ended",
                None,
            )
        detail = f"the run's process group could not be ended ({ended})"
    elif seen.state == "gone":
        if seen.end is not None:
            to_state, code, end_detail = task_runs.outcome_for_end(
                seen.end, cancel_requested_at=cancel_at
            )
            return await close(
                to_state, code, f"run {entry.get('run_id')} ended {seen.end.word}", end_detail
            )
        return await close(
            "cancelled",
            RunReasons.CANCELLED_REQUEST,
            "request cancelled; its run had ended without recording an end",
            None,
        )
    else:
        detail = seen.detail or "the run has not recorded its process yet"
    return {
        "id": request_id,
        "status": "running",
        "outcome": "cancel_requested",
        "detail": f"{detail}; the reaper ends it once the canceller's lease lapses",
    }
