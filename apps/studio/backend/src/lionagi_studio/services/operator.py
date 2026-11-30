# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""HTTP surface for the durable ADR-0083 Studio Operator protocol."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from typing import Any, Literal

from fastapi import HTTPException, Query, Request, Response

from lionagi import _paths
from lionagi.ln.concurrency import current_time, sleep
from lionhub.serve.daemon.launch_access import (
    DECISION_TOKEN_HEADER,
    DecisionPrincipal,
    resolve_decision_capability,
)
from lionhub.serve.daemon.services._sse import sse_response

from ..operator.attachments import OperatorAttachments
from ..operator.coordinator import get_operator_coordinator
from ..operator.store import (
    OperatorConflictError,
    OperatorNotFoundError,
    OperatorStoreError,
    OperatorValidationError,
)
from ..operator.types import (
    AcknowledgeEffectRequest,
    ConfirmProposalRequest,
    CreateConversationRequest,
    DecideProposalRequest,
    ForkConversationRequest,
    OperatorAttachment,
    OperatorTurnRequest,
    OperatorViewReport,
    UpdateConversationRequest,
)
from ..registry import studio_route

# The name it logged under before the move, kept through 1.x so a handler on
# lionagi.studio still receives it.
_log = logging.getLogger("lionagi.studio.services.operator")
_ATTACHMENT_SWEEP_INTERVAL_SECONDS = 300
_attachment_sweep_task: asyncio.Task[None] | None = None


def _http_error(exc: OperatorStoreError) -> HTTPException:
    if isinstance(exc, OperatorNotFoundError):
        status = 404
    elif isinstance(exc, OperatorConflictError):
        status = 409
    elif isinstance(exc, OperatorValidationError):
        status = 400
    else:
        status = 503
    detail: dict[str, Any] = {
        "code": exc.code,
        "message": str(exc),
        "retryable": False,
    }
    details = getattr(exc, "details", None)
    if details:
        if details.get("code") == "stale_context":
            detail["code"] = "stale_context"
        detail["details"] = details
    return HTTPException(status_code=status, detail=detail)


def _attachments() -> OperatorAttachments:
    return OperatorAttachments(
        get_operator_coordinator().store, _paths.LIONAGI_HOME / "operator-attachments"
    )


async def _sweep_attachments() -> None:
    while True:
        try:
            await _attachments().sweep()
        except Exception:  # noqa: BLE001 -- a failed sweep does not stop the daemon or the next sweep
            _log.warning("Could not complete the Operator attachment sweep.")
        await sleep(_ATTACHMENT_SWEEP_INTERVAL_SECONDS)


async def operator_startup() -> list[str]:
    """Recover Operator turns interrupted by a previous daemon exit.

    Skipped where the configured store has no file. The Operator's tables live
    in the local StateDB file and nowhere else, so a server-backed or in-memory
    store holds nothing for this to recover — and raising here aborts the whole
    lifespan, so the daemon never starts serving and the 501 the routes would
    have answered is never reached. A subsystem that cannot run must not take
    the ones that can down with it.
    """
    from lionhub.orchestration.state_store import StoreNotAddressableError, require_file_store

    try:
        require_file_store()
    except StoreNotAddressableError as exc:
        _log.warning(
            "Studio Operator disabled: %s. Its routes answer 501; the rest of "
            "the daemon is unaffected.",
            exc,
        )
        return []
    recovered = await get_operator_coordinator().startup()
    global _attachment_sweep_task
    if _attachment_sweep_task is None or _attachment_sweep_task.done():
        _attachment_sweep_task = asyncio.create_task(_sweep_attachments())
    return recovered


async def operator_shutdown() -> None:
    global _attachment_sweep_task
    task, _attachment_sweep_task = _attachment_sweep_task, None
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    await get_operator_coordinator().shutdown()


@studio_route("/operator/conversations", method="GET", area="operator")
async def list_operator_conversations(
    limit: int = Query(default=100, ge=1, le=500),
    status: Literal["active", "archived", "all"] = Query(default="active"),
) -> dict[str, Any]:
    coordinator = get_operator_coordinator()
    try:
        await coordinator.ensure_started()
        rows = await coordinator.store.list_conversations(limit=limit, status=status)
        return {"conversations": rows}
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route("/operator/conversations", method="POST", area="operator")
async def create_operator_conversation(
    body: CreateConversationRequest | None = None,
) -> dict[str, Any]:
    body = body or CreateConversationRequest()
    try:
        return await get_operator_coordinator().create_conversation(
            project=body.project, title=body.title
        )
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route("/operator/conversations/{conversation_id}", method="PATCH", area="operator")
async def update_operator_conversation(
    conversation_id: str, body: UpdateConversationRequest
) -> dict[str, Any]:
    coordinator = get_operator_coordinator()
    fields = body.model_fields_set
    kwargs: dict[str, Any] = {}
    if "title" in fields:
        kwargs["title"] = body.title
    if "description" in fields:
        kwargs["description"] = body.description
    if "pinned" in fields:
        kwargs["pinned"] = body.pinned
    if "status" in fields:
        kwargs["status"] = body.status
    try:
        await coordinator.ensure_started()
        conversation = await coordinator.store.update_conversation(conversation_id, **kwargs)
        return {"conversation": conversation}
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/operator/conversations/{conversation_id}/fork",
    method="POST",
    area="operator",
    status_code=201,
)
async def fork_operator_conversation(
    conversation_id: str, body: ForkConversationRequest | None = None
) -> dict[str, Any]:
    coordinator = get_operator_coordinator()
    body = body or ForkConversationRequest()
    try:
        await coordinator.ensure_started()
        conversation = await coordinator.store.fork_conversation(
            conversation_id,
            up_to_sequence=body.up_to_sequence,
            title=body.title,
        )
        frames = await coordinator.store.list_frames(
            conversation["id"], after_sequence=0, limit=1000
        )
        return {"conversation": conversation, "frames": frames}
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route("/operator/conversations/{conversation_id}", method="GET", area="operator")
async def get_operator_conversation(
    conversation_id: str,
    after_sequence: int = Query(default=0, ge=0),
    limit: int = Query(default=1000, ge=1, le=1000),
) -> dict[str, Any]:
    try:
        return await get_operator_coordinator().snapshot(
            conversation_id, after_sequence=after_sequence, limit=limit
        )
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route("/operator/conversations/{conversation_id}", method="DELETE", area="operator")
async def delete_operator_conversation(conversation_id: str) -> dict[str, Any]:
    coordinator = get_operator_coordinator()
    try:
        await coordinator.ensure_started()
        await coordinator.store.archive_or_delete(conversation_id)
        return {"ok": True, "conversationId": conversation_id}
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/operator/conversations/{conversation_id}/turns",
    method="POST",
    area="operator",
    status_code=202,
)
async def submit_operator_turn(conversation_id: str, body: OperatorTurnRequest) -> dict[str, Any]:
    try:
        return await get_operator_coordinator().submit(
            conversation_id,
            instruction=body.instruction,
            context=body.context.model_dump(by_alias=True),
            expected_last_sequence=body.expected_last_sequence,
            model=body.model,
            provider=body.provider,
            effort=body.effort,
            clear_selection=body.clear_selection,
        )
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route("/operator/models", method="GET", area="operator")
async def list_operator_models() -> dict[str, Any]:
    """The Operator's model catalog: every model the daemon can actually drive,
    grouped by provider, with the reasoning-effort levels each accepts."""
    from ..operator.catalog import catalog_entries

    return {"models": catalog_entries()}


@studio_route(
    "/operator/conversations/{conversation_id}/view",
    method="POST",
    area="operator",
)
async def report_operator_view(conversation_id: str, body: OperatorViewReport) -> dict[str, Any]:
    """Record where the human is now, so the Operator can read it mid-turn.

    A turn's context is frozen at submit. Without this the Operator answers
    "where am I" with wherever the human was when they hit send, which is
    wrong precisely when they have moved since.

    A report that does not count higher than the one already stored by the same
    page is discarded, since reports race and the loser of that race is the
    stale view.
    """
    coordinator = get_operator_coordinator()
    view = body.model_dump(by_alias=True)
    seq = view.pop("observationSeq")
    observer = view.pop("observerId")
    try:
        await coordinator.ensure_started()
        applied = await coordinator.store.record_view(conversation_id, view, seq, observer)
        return {"ok": True, "applied": applied}
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/operator/conversations/{conversation_id}/requests/{request_id}/cancel",
    method="POST",
    area="operator",
    status_code=202,
)
async def cancel_operator_turn(conversation_id: str, request_id: str) -> dict[str, Any]:
    try:
        return await get_operator_coordinator().cancel(conversation_id, request_id)
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/operator/conversations/{conversation_id}/stream",
    method="GET",
    area="operator",
    include_in_schema=True,
)
async def stream_operator_conversation(
    conversation_id: str,
    request: Request,
    after_sequence: int = Query(default=0, ge=0),
):
    coordinator = get_operator_coordinator()
    try:
        await coordinator.ensure_started()
        await coordinator.store.get_conversation(conversation_id)
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc

    async def events():
        cursor = after_sequence
        heartbeat_at = current_time() + 5
        while True:
            if await request.is_disconnected():
                return
            frames = await coordinator.store.list_frames(
                conversation_id, after_sequence=cursor, limit=250
            )
            if frames:
                for frame in frames:
                    # The row was committed before list_frames returned.
                    cursor = frame["sequence"]
                    yield (
                        "data:" + json.dumps(frame, sort_keys=True, separators=(",", ":")) + "\n\n"
                    )
                heartbeat_at = current_time() + 5
                continue
            now = current_time()
            if now >= heartbeat_at:
                yield ": heartbeat\n\n"
                heartbeat_at = now + 5
            await sleep(0.05)

    return sse_response(events())


def _decision_principal(request: Request) -> DecisionPrincipal | None:
    """The principal a decision request's capability resolves to, or None.

    None covers a request without the header, which is still accepted today,
    a request without exactly one ``Origin`` header, and a capability this
    daemon cannot verify from the request's own origin (unknown, expired,
    revoked, from another start, another origin or another scope). Nothing
    here admits or refuses the request: API admission is the middleware's,
    unchanged.
    """
    presented = request.headers.get(DECISION_TOKEN_HEADER)
    if not presented:
        return None
    origins = request.headers.getlist("origin")
    if len(origins) != 1:
        return None
    return resolve_decision_capability(presented, origin=origins[0])


@studio_route(
    "/operator/conversations/{conversation_id}/proposals/{proposal_id}/confirm",
    method="POST",
    area="operator",
)
async def confirm_operator_proposal(
    conversation_id: str,
    proposal_id: str,
    body: ConfirmProposalRequest,
    request: Request,
) -> dict[str, Any]:
    """Allow a pending Operator proposal.

    Without ``LIONAGI_STUDIO_AUTH_TOKEN``, any process that can reach the daemon's
    listener, including programs run by other local accounts, can allow or deny
    Operator proposals. The permission prompt is a workflow safeguard, not
    isolation from local programs; set a token on a shared machine.

    A request may carry the decision capability ``li studio`` paired its page
    with in ``X-Studio-Decision-Token``; the decision then records the principal
    it resolves to. A request without it is recorded unattributed.
    """
    try:
        return await get_operator_coordinator().decide(
            conversation_id,
            proposal_id,
            allow=True,
            expected_command_hash=body.expected_command_hash,
            expected_target_version=body.expected_target_version,
            principal=_decision_principal(request),
        )
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/operator/conversations/{conversation_id}/proposals/{proposal_id}/decision",
    method="POST",
    area="operator",
)
async def decide_operator_proposal(
    conversation_id: str,
    proposal_id: str,
    body: DecideProposalRequest,
    request: Request,
) -> dict[str, Any]:
    """Allow or deny a pending Operator proposal.

    Without ``LIONAGI_STUDIO_AUTH_TOKEN``, any process that can reach the daemon's
    listener, including programs run by other local accounts, can allow or deny
    Operator proposals. The permission prompt is a workflow safeguard, not
    isolation from local programs; set a token on a shared machine.

    A request may carry the decision capability ``li studio`` paired its page
    with in ``X-Studio-Decision-Token``; the decision then records the principal
    it resolves to. A request without it is recorded unattributed.
    """
    try:
        return await get_operator_coordinator().decide(
            conversation_id,
            proposal_id,
            allow=body.decision == "allow",
            expected_command_hash=body.expected_command_hash,
            expected_target_version=body.expected_target_version,
            principal=_decision_principal(request),
        )
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/operator/conversations/{conversation_id}/effects/{effect_id}/ack",
    method="POST",
    area="operator",
)
async def acknowledge_operator_effect(
    conversation_id: str,
    effect_id: str,
    body: AcknowledgeEffectRequest,
) -> dict[str, Any]:
    coordinator = get_operator_coordinator()
    try:
        await coordinator.ensure_started()
        return await coordinator.store.acknowledge_effect(
            conversation_id,
            effect_id,
            status=body.status,
            rejection_code=body.rejection_code,
        )
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/operator/conversations/{conversation_id}/attachments",
    method="POST",
    area="operator",
    status_code=201,
    response_model=OperatorAttachment,
)
async def upload_operator_attachment(conversation_id: str, request: Request) -> OperatorAttachment:
    """Store image bytes uploaded directly as the request body."""
    try:
        return await _attachments().upload(conversation_id, request.stream())
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc


@studio_route(
    "/operator/conversations/{conversation_id}/attachments/{attachment_id}",
    method="GET",
    area="operator",
    response_class=Response,
    responses={
        200: {
            "content": {
                "image/png": {"schema": {"type": "string", "format": "binary"}},
                "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
                "image/gif": {"schema": {"type": "string", "format": "binary"}},
                "image/webp": {"schema": {"type": "string", "format": "binary"}},
            }
        }
    },
)
async def get_operator_attachment(conversation_id: str, attachment_id: str) -> Response:
    try:
        media_type, data = await _attachments().read(conversation_id, attachment_id)
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc
    return Response(
        data,
        media_type=media_type,
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
    )


@studio_route(
    "/operator/conversations/{conversation_id}/attachments/{attachment_id}",
    method="DELETE",
    area="operator",
    status_code=204,
    response_class=Response,
)
async def delete_operator_attachment(conversation_id: str, attachment_id: str) -> Response:
    try:
        await _attachments().delete(conversation_id, attachment_id)
    except OperatorStoreError as exc:
        raise _http_error(exc) from exc
    return Response(status_code=204)
