# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""ADR-0071 Amendment 1, A5: the terminal notice of a task request.

A request that carries notice fields (``trigger_context.notify``) is told how it ended once
it is terminal, through the delivery function ``agent.submit``'s runs use. The notice state
is the key ``trigger_context.notice``; there is no column for it.

A deliverer claims the notice first, with one UPDATE that requires the row's id, a terminal
status and no ``notice`` key, so of two deliverers exactly one changes the row and the other
sends nothing. The outcome is written by an UPDATE that requires the same claim id. A claim
left ``delivering`` for longer than :data:`NOTICE_CLAIM_TIMEOUT_SECONDS` is taken back by an
UPDATE that requires the claim id and the claim time it was read with. A crash between the
send and the outcome write therefore sends the notice again: delivery is at least once.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import text

from lionhub.orchestration.scheduler import task_runs
from lionhub.state.db import StateDB
from lionhub.state.json_keys import set_paths_sql

__all__ = ("NOTICE_CLAIM_TIMEOUT_SECONDS", "claim_notice", "deliver_notices", "record_notice")

#: Longer than the delivery's own 30 second timeout, so a delivery still running is never
#: taken back.
NOTICE_CLAIM_TIMEOUT_SECONDS = 120.0

_MAX_NOTICES_PER_PASS = 5
_MAX_ERROR_CHARS = 500
_TERMINAL_SQL = "status IN ('completed', 'failed', 'timed_out', 'skipped', 'cancelled')"


def _path_absent(dialect: str, *path: str) -> str:
    if dialect == "postgresql":
        return f"(CAST(trigger_context AS jsonb) #> '{{{','.join(path)}}}') IS NULL"
    return f"json_type(trigger_context, '$.{'.'.join(path)}') IS NULL"


def _path_text(dialect: str, *path: str) -> str:
    if dialect == "postgresql":
        return f"(CAST(trigger_context AS jsonb) #>> '{{{','.join(path)}}}')"
    return f"json_extract(trigger_context, '$.{'.'.join(path)}')"


def _path_number(dialect: str, *path: str) -> str:
    if dialect == "postgresql":
        return f"CAST({_path_text(dialect, *path)} AS double precision)"
    return _path_text(dialect, *path)


async def _update(
    db: StateDB, request_id: str, notice: dict[str, Any], where: list[str], params: dict[str, Any]
) -> bool:
    expr, bound = set_paths_sql(db.dialect, "trigger_context", {("notice",): notice}, prefix="nt")
    sql = (
        f"UPDATE schedule_runs SET trigger_context = {expr}, updated_at = :nt_now "  # noqa: S608 -- fixed paths, bound values
        f"WHERE id = :nt_id AND {' AND '.join(where)}"
    )
    async with db._tx() as conn:
        result = await conn.execute(
            text(sql), {**bound, **params, "nt_now": time.time(), "nt_id": request_id}
        )
    return result.rowcount == 1


async def claim_notice(
    db: StateDB,
    request_id: str,
    *,
    now: float,
    observed: tuple[str, float] | None = None,
) -> str | None:
    """Claim the notice of a terminal request; the claim id, or None when another holds it.

    With *observed* (a stale claim's id and time) the claim takes that one back instead,
    and only while it is still the claim this caller read.
    """
    claim = uuid.uuid4().hex
    where = [_TERMINAL_SQL]
    params: dict[str, Any] = {}
    if observed is None:
        where.append(_path_absent(db.dialect, "notice"))
    else:
        where += [
            f"{_path_text(db.dialect, 'notice', 'state')} = 'delivering'",
            f"{_path_text(db.dialect, 'notice', 'claim')} = :nt_claim",
            f"{_path_number(db.dialect, 'notice', 'at')} = :nt_at",
        ]
        params["nt_claim"], params["nt_at"] = observed
    notice = {"state": "delivering", "claim": claim, "at": now}
    return claim if await _update(db, request_id, notice, where, params) else None


def _notice_state(outcome: Mapping[str, Any]) -> str:
    if outcome.get("ok"):
        return "delivered"
    if not outcome.get("attempted") and not outcome.get("error"):
        return "not_attempted"
    return "failed"


async def record_notice(
    db: StateDB, request_id: str, *, claim: str, outcome: Mapping[str, Any], now: float
) -> bool:
    """Write the outcome of a delivery under *claim*; False when the claim is no longer held."""
    error = outcome.get("error")
    notice = {
        "state": _notice_state(outcome),
        "claim": claim,
        "at": now,
        "attempted": bool(outcome.get("attempted")),
        "ok": bool(outcome.get("ok")),
        "exit_code": outcome.get("exit_code"),
        "error": str(error)[:_MAX_ERROR_CHARS] if error else None,
    }
    where = [
        f"{_path_text(db.dialect, 'notice', 'state')} = 'delivering'",
        f"{_path_text(db.dialect, 'notice', 'claim')} = :nt_claim",
    ]
    return await _update(db, request_id, notice, where, {"nt_claim": claim})


async def _deliver(row: Mapping[str, Any], context: Mapping[str, Any]) -> dict[str, Any]:
    from lionhub.serve.mcp._notify_hook import deliver_terminal_notice

    notify = context.get("notify")
    notify = notify if isinstance(notify, Mapping) else {}
    newest = task_runs.last_run(context)
    run_id = (newest[1].get("run_id") if newest else None) or row["id"]
    job: dict[str, Any] = {"kind": "task", "label": f"task {row['id']}"}
    cwd = notify.get("cwd")
    if cwd:
        job["submit_cwd"] = cwd
        if notify.get("sender"):
            job["sender_cwd"] = cwd
    try:
        return await asyncio.to_thread(
            deliver_terminal_notice,
            run_id,
            job,
            row["status"],
            target=notify.get("seat"),
            command=notify.get("command"),
            sender=notify.get("sender"),
            reason_detail=row.get("error_detail"),
            request_id=row["id"],
        )
    except Exception as exc:  # noqa: BLE001 -- recorded as a failed delivery, never raised
        return {
            "attempted": True,
            "ok": False,
            "exit_code": None,
            "error": f"{type(exc).__name__}: {exc}",
        }


async def deliver_notices(
    db: StateDB, *, now: float | None = None, limit: int = _MAX_NOTICES_PER_PASS
) -> int:
    """Deliver the notice of each terminal request that asked for one and has none yet.

    Also takes back claims left ``delivering`` past the claim timeout. At most *limit*
    notices are sent per pass. Returns how many were sent and recorded.
    """
    now = now if now is not None else time.time()
    dialect = db.dialect
    sql = (
        "SELECT id, status, error_detail, trigger_context FROM schedule_runs "  # noqa: S608 -- fixed paths
        f"WHERE schedule_id IS NULL AND {_TERMINAL_SQL} "
        f"AND NOT ({_path_absent(dialect, 'notify')}) "
        f"AND ({_path_absent(dialect, 'notice')} OR "
        f"({_path_text(dialect, 'notice', 'state')} = 'delivering' "
        f"AND {_path_number(dialect, 'notice', 'at')} < :stale_before)) "
        "ORDER BY updated_at LIMIT :limit"
    )
    async with db._read() as conn:
        rows = (
            (
                await conn.execute(
                    text(sql),
                    {"stale_before": now - NOTICE_CLAIM_TIMEOUT_SECONDS, "limit": limit},
                )
            )
            .mappings()
            .all()
        )
    sent = 0
    for row in rows:
        context = task_runs.trigger_context(row["trigger_context"])
        notice = context.get("notice")
        observed = None
        if isinstance(notice, Mapping):
            observed = (notice.get("claim"), notice.get("at"))
        claim = await claim_notice(db, row["id"], now=now, observed=observed)
        if claim is None:
            continue
        outcome = await _deliver(row, context)
        if await record_notice(db, row["id"], claim=claim, outcome=outcome, now=time.time()):
            sent += 1
    return sent
