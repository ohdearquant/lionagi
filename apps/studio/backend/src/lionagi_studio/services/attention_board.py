# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Read one Studio attention projection from independently sampled sources."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from math import floor
from typing import Any, Literal, cast

from fastapi import Request
from pydantic import BaseModel
from starlette.exceptions import HTTPException

from lionagi.ln.concurrency import gather
from lionhub.serve.daemon.services.invocations import list_invocations
from lionhub.serve.daemon.services.runs import list_runs
from lionhub.serve.daemon.services.schedules import list_schedules

from ..registry import studio_route
from ._attention_projection import AttentionItem, project_attention
from .attention import list_dispositions
from .shows import list_gated_plays

_RUNS_LIMIT = 200
_INVOCATIONS_LIMIT = 100
_SCHEDULES_LIMIT = 100  # Keep the existing schedule reader's page size.
_GATED_PLAYS_LIMIT = 1024
# Gated plays are read from every show on disk. Requests inside this many seconds
# of the last successful read share it, so concurrent pollers pay for one walk.
_GATED_PLAYS_FRESH_SEC = 5.0
_DISPOSITIONS_LIMIT = 4096


class AttentionSource(BaseModel):
    state: Literal["fresh", "stale", "never_loaded"]
    sampled_at: float | None = None
    error_class: Literal["timeout", "unavailable", "read_failed"] | None = None
    truncated: bool = False


class AttentionBoard(BaseModel):
    now: float
    sources: dict[str, AttentionSource]
    active: list[AttentionItem]
    discharged: list[AttentionItem]
    unacknowledged_count: int | None
    system_empty: bool
    runs: list[dict[str, Any]] | None = None
    invocations: list[dict[str, Any]] | None = None


@dataclass(frozen=True, slots=True)
class _Sample:
    rows: list[dict[str, Any]]
    sampled_at: float
    started_at: float
    truncated: bool
    completed_at: float


_Reader = Callable[[], Awaitable[list[dict[str, Any]]]]


class _AttentionSampler:
    """Retain the last successful sample of each source for this app."""

    def __init__(self) -> None:
        self._last: dict[str, _Sample] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def sample(
        self,
        name: str,
        read: _Reader,
        *,
        fallback: _Sample | None,
        required: bool = False,
        limit: int | None = None,
        fresh_for: float = 0.0,
    ) -> tuple[list[dict[str, Any]], AttentionSource]:
        """Read one source, or reuse its last successful read for ``fresh_for`` seconds.

        A reused read keeps its own ``sampled_at``. A failed read is never reused, so
        the next request inside the window reads again.
        """
        if fresh_for <= 0:
            return await self._read(name, read, fallback=fallback, required=required, limit=limit)
        # A request that finds the last read expired while another request is
        # reading waits for that read instead of starting a second one.
        async with self._locks.setdefault(name, asyncio.Lock()):
            last = self._last.get(name)
            if last is not None and time.monotonic() - last.completed_at < fresh_for:
                return last.rows, AttentionSource(
                    state="fresh", sampled_at=last.sampled_at, truncated=last.truncated
                )
            return await self._read(name, read, fallback=fallback, required=required, limit=limit)

    async def _read(
        self,
        name: str,
        read: _Reader,
        *,
        fallback: _Sample | None,
        required: bool,
        limit: int | None,
    ) -> tuple[list[dict[str, Any]], AttentionSource]:
        started_at = time.monotonic()
        try:
            rows = await read()
        except Exception as exc:
            if required:
                if isinstance(exc, HTTPException) and exc.status_code == 404:
                    raise HTTPException(
                        status_code=424, detail="A required attention source is unavailable"
                    ) from exc
                raise
            error: Literal["timeout", "unavailable", "read_failed"] = "read_failed"
            if isinstance(exc, TimeoutError):
                error = "timeout"
            elif isinstance(exc, OSError):
                error = "unavailable"
            if fallback is None:
                return [], AttentionSource(state="never_loaded", error_class=error)
            return fallback.rows, AttentionSource(
                state="stale",
                sampled_at=fallback.sampled_at,
                error_class=error,
                truncated=fallback.truncated,
            )

        truncated = limit is not None and len(rows) > limit
        sample = _Sample(rows[:limit], time.time(), started_at, truncated, time.monotonic())
        last = self._last.get(name)
        if last is None or last.started_at <= started_at:
            self._last[name] = sample
        return sample.rows, AttentionSource(
            state="fresh", sampled_at=sample.sampled_at, truncated=truncated
        )


async def _disposition_rows(now: float) -> list[dict[str, Any]]:
    rows = await list_dispositions(now=now, limit=_DISPOSITIONS_LIMIT + 1)
    return list(rows.values())


@studio_route("/attention/", method="GET", area="attention", response_model=AttentionBoard)
async def read_attention_board(request: Request, include_board: bool = False) -> AttentionBoard:
    """Project the same attention rows for tools and both browser views."""
    sampler = getattr(request.app.state, "attention_sampler", None)
    if sampler is None:
        sampler = request.app.state.attention_sampler = _AttentionSampler()

    now = time.time()
    # A later concurrent request may see a hold after it expires. Its sample
    # cannot replace the evidence for this response's earlier clock.
    prior = sampler._last.copy()

    def sample(
        name: str,
        reader: _Reader,
        *,
        required: bool = False,
        limit: int | None = None,
        fresh_for: float = 0.0,
    ):
        return sampler.sample(
            name,
            reader,
            fallback=prior.get(name),
            required=required,
            limit=limit,
            fresh_for=fresh_for,
        )

    samples = cast(
        list[tuple[list[dict[str, Any]], AttentionSource]],
        await gather(
            sample("runs", lambda: list_runs(limit=_RUNS_LIMIT), required=True),
            sample(
                "invocations", lambda: list_invocations(limit=_INVOCATIONS_LIMIT), required=True
            ),
            sample(
                "schedules",
                lambda: list_schedules(enabled=True, limit=_SCHEDULES_LIMIT + 1),
                limit=_SCHEDULES_LIMIT,
            ),
            sample(
                "gated_plays",
                lambda: list_gated_plays(limit=_GATED_PLAYS_LIMIT + 1),
                limit=_GATED_PLAYS_LIMIT,
                fresh_for=_GATED_PLAYS_FRESH_SEC,
            ),
            sample("dispositions", lambda: _disposition_rows(now), limit=_DISPOSITIONS_LIMIT),
        ),
    )
    (
        (runs, runs_source),
        (invocations, invocations_source),
        (schedules, schedules_source),
        (
            plays,
            plays_source,
        ),
        (disposition_rows, dispositions_source),
    ) = samples
    dispositions = {
        row["item_id"]: row
        for row in disposition_rows
        if row["expires_at"] is None or row["expires_at"] > now
    }
    active, discharged = project_attention(
        runs=runs,
        invocations=invocations,
        schedules=schedules,
        dispositions=dispositions,
        gated_plays=plays,
        now_sec=floor(now),
    )
    sources = {
        "runs": runs_source,
        "invocations": invocations_source,
        "schedules": schedules_source,
        "gated_plays": plays_source,
        "dispositions": dispositions_source,
    }
    # A stale source still projects its last rows, but the count cannot claim
    # them as current: a deleted hold or a new gate is invisible until it reloads.
    complete = not any(source.state != "fresh" or source.truncated for source in sources.values())
    return AttentionBoard(
        now=now,
        sources=sources,
        active=active,
        discharged=discharged,
        unacknowledged_count=sum("disposition" not in row for row in active) if complete else None,
        system_empty=complete and not (runs or invocations or schedules or plays),
        runs=runs if include_board else None,
        invocations=invocations if include_board else None,
    )
