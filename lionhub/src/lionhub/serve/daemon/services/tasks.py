# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""``/api/tasks``: post, list, show, cancel and retry task requests (ADR-0071 Amendment 1).

Every route calls one function of :mod:`lionhub.serve.daemon.services.task_applications`,
the same function ``li task`` and the ``task.*`` MCP verbs reach through this API. The routes
are local writes: the daemon's bearer and origin checks admit them as they admit a schedule
trigger, and a leg host refuses them with every other write it does not serve.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from lionhub.serve.daemon.routes import studio_route
from lionhub.serve.daemon.services.task_applications import (
    MAX_LIST_LIMIT,
    AdmissionRejectedError,
    TaskRequest,
    TaskRequestConflictError,
    TaskRequestNotFoundError,
    TaskRequestRefusedError,
    cancel_request,
    list_tasks,
    post_task,
    retry_task,
    show_task,
)
from lionhub.state.db import StateDB, read_only_open_supported, state_db_known_absent
from lionhub.state.transitions import Actor

__all__ = ("TaskPostBody",)

#: The actor a cancel through this API records on the request's transitions.
_API_ACTOR = Actor(type="operator", id="task_api")

_ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"description": "The request cannot be served as sent"},
    404: {"description": "No task request has this id"},
    409: {"description": "The request changed while it was being written; send it again"},
    429: {"description": "The waiter cap for the request's capabilities is full"},
}


class TaskPostBody(BaseModel):
    """The body of ``POST /api/tasks/``: the fields of a task request."""

    model_config = ConfigDict(extra="forbid")

    handler: str
    payload: Any = None
    required_capabilities: list[str] = Field(default_factory=list)
    execution_target: str = "host"
    notify_seat: str | None = None
    notify_sender: str | None = None
    notify_command: str | None = None
    submit_cwd: str | None = None


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, AdmissionRejectedError):
        return HTTPException(
            status_code=429,
            detail={"reason_code": exc.reason_code, "reason_summary": exc.reason_summary},
        )
    if isinstance(exc, TaskRequestNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, TaskRequestConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


_REFUSALS = (
    AdmissionRejectedError,
    TaskRequestConflictError,
    TaskRequestNotFoundError,
    TaskRequestRefusedError,
)


@studio_route(
    "/tasks/",
    method="POST",
    area="tasks",
    status_code=201,
    name="post_task",
    description="Post a task request. It is queued as an ad-hoc run that its handler serves.",
    responses=_ERRORS,
)
async def post_task_route(body: TaskPostBody) -> dict[str, Any]:
    request = TaskRequest(**body.model_dump())
    try:
        async with StateDB() as db:
            request_id = await post_task(db, request)
    except _REFUSALS as exc:
        raise _http_error(exc) from exc
    return {"id": request_id, "status": "queued"}


@studio_route(
    "/tasks/",
    method="GET",
    area="tasks",
    name="list_tasks",
    description="List task requests, newest first, by status and by handler.",
    responses=_ERRORS,
)
async def list_tasks_route(
    status: str | None = None,
    handler: str | None = None,
    limit: int = Query(50, ge=1, le=MAX_LIST_LIMIT),
) -> dict[str, Any]:
    if state_db_known_absent():
        return {"tasks": []}
    try:
        async with StateDB(readonly=read_only_open_supported()) as db:
            rows = await list_tasks(db, status=status, handler=handler, limit=limit)
    except _REFUSALS as exc:
        raise _http_error(exc) from exc
    return {"tasks": rows}


@studio_route(
    "/tasks/{id}",
    method="GET",
    area="tasks",
    name="show_task",
    description="Read one task request with its handler, runs, notice and retry_of.",
    responses=_ERRORS,
)
async def show_task_route(id: str) -> dict[str, Any]:  # noqa: A002 -- public route parameter
    if state_db_known_absent():
        raise HTTPException(status_code=404, detail=f"no task request {id!r}")
    try:
        async with StateDB(readonly=read_only_open_supported()) as db:
            return await show_task(db, id)
    except _REFUSALS as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/tasks/{id}/cancel",
    method="POST",
    area="tasks",
    name="cancel_task_request",
    description=(
        "Cancel a queued or running task request. A running one whose process cannot be "
        "reached yet answers outcome cancel_requested and is finished by the reaper."
    ),
    responses=_ERRORS,
)
async def cancel_task_route(id: str) -> dict[str, Any]:  # noqa: A002 -- public route parameter
    try:
        async with StateDB() as db:
            return await cancel_request(db, id, actor=_API_ACTOR)
    except _REFUSALS as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/tasks/{id}/retry",
    method="POST",
    area="tasks",
    status_code=201,
    name="retry_task",
    description="Post an ended task request again as a new request naming it in retry_of.",
    responses=_ERRORS,
)
async def retry_task_route(id: str) -> dict[str, Any]:  # noqa: A002 -- public route parameter
    try:
        async with StateDB() as db:
            request_id = await retry_task(db, id)
    except _REFUSALS as exc:
        raise _http_error(exc) from exc
    return {"id": request_id, "status": "queued", "retry_of": id}
