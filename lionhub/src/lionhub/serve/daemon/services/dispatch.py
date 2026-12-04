# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel

from lionhub.serve.daemon.routes import studio_route
from lionhub.state._dispatch_reads import dispatch_history, dispatch_rows, dispatch_snapshot


class DispatchSummary(BaseModel):
    id: str
    kind: str
    deliver_to: str
    status: str
    current_reason: str | None
    attempt: int
    max_attempts: int
    next_attempt_at: float
    ack_required: bool
    dedup_key: str | None
    session_id: str | None
    schedule_run_id: str | None
    last_error: str | None
    created_at: float
    expires_at: float | None
    updated_at: float | None


class DispatchList(BaseModel):
    dispatches: list[DispatchSummary]


class DispatchTransition(BaseModel):
    id: str
    entity_type: str
    entity_id: str
    previous_status: str | None
    status: str
    reason_code: str
    reason_summary: str | None
    evidence_refs: Any
    source: str
    actor: str | None
    created_at: float
    metadata: Any
    delivery_eligible: bool | None = None


class DispatchDetail(DispatchSummary):
    transitions: list[DispatchTransition]


def _snapshot(request: Request | None):
    engine_for = getattr(request.app.state, "dispatch_read_engine", None) if request else None
    return dispatch_snapshot(engine_for)


@studio_route(
    "/dispatch/",
    method="GET",
    area="dispatch",
    name="list_dispatches",
    description="List durable dispatch rows only. The reason filter matches the newest recorded transition.",
)
async def list_dispatches(
    status: str | None = None,
    reason: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    request: Request = None,
) -> DispatchList:
    async with _snapshot(request) as connection:
        rows = (
            []
            if connection is None
            else await dispatch_rows(
                connection, status=status, reason=reason, limit=limit, summary_only=True
            )
        )
    return DispatchList(dispatches=rows)


@studio_route(
    "/dispatch/{id}",
    method="GET",
    area="dispatch",
    name="get_dispatch",
    description="Read one durable dispatch row and its full transition history, newest first.",
    responses={404: {"description": "Dispatch not found"}},
)
async def get_dispatch(id: str, request: Request = None) -> DispatchDetail:  # noqa: A002 -- public route parameter
    async with _snapshot(request) as connection:
        if connection is not None:
            rows = await dispatch_rows(connection, dispatch_id=id, limit=1)
            if rows:
                return DispatchDetail(**rows[0], transitions=await dispatch_history(connection, id))
    raise HTTPException(status_code=404, detail="Dispatch not found")
