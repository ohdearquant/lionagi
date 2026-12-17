# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""One Run per independently admitted chat on a Branch (ADR-0123 Amendment 2)."""

from __future__ import annotations

import asyncio
import contextlib
from uuid import uuid4

from .memory import InMemoryRunRepository
from .records import RunCreate, RunRecord, RunTerminalOutcome, RunTransition
from .repository import RunRepository

__all__ = ("ChatRuns",)


class ChatRuns:
    """Creates the Run of each independently admitted chat on one Branch and ends it.

    A Branch that asks for no persistence holds its Runs in a private in-memory repository
    for as long as the Branch lives. Calls made inside an admitted chat borrow its Run and
    never reach this object.

    A chat has no queue and no provisioning step of its own, so its Run moves from
    ``preparing`` through ``queued`` to ``running`` as the chat begins. The terminal outcome
    follows how the chat ended:

    - returned: ``completed``, quality ``full``;
    - cancelled, or a stream closed before it was exhausted: ``cancelled``;
    - ``TimeoutError``: ``timed_out``;
    - any other exception: ``failed``.

    Every ending other than ``completed`` has quality ``indeterminate``. A chat has no
    acceptance check, so acceptance is ``not_applicable`` in every case.
    """

    __slots__ = ("_repository",)

    def __init__(self, repository: RunRepository | None = None) -> None:
        self._repository = repository if repository is not None else InMemoryRunRepository()

    @property
    def repository(self) -> RunRepository:
        return self._repository

    async def begin(self) -> RunRecord:
        """Create the Run of an admitted chat and move it to ``running``.

        When the Run is created but cannot be moved on, it is ended as ``failed`` and the
        error that stopped it is raised, so no chat runs without a running Run.
        """
        record = await self._repository.create(RunCreate(invocation_id=uuid4().hex))
        try:
            for frm, to in (("preparing", "queued"), ("queued", "running")):
                record = await self._repository.transition(
                    RunTransition(run_id=record.run_id, to_status=to, expected_status=frm)
                )
        except BaseException as error:
            await self.end(record.run_id, error)
            raise
        return record

    async def end(self, run_id: str, error: BaseException | None) -> None:
        """Write the terminal outcome of the Run ``run_id``.

        ``error`` is what ended the chat, or None when it returned. When there is one, a
        failure to write the outcome is dropped so that ``error`` reaches the caller as it
        was raised.
        """
        outcome = _outcome(run_id, error)
        if error is None:
            await self._repository.finalize(outcome)
            return
        with contextlib.suppress(Exception):
            await self._repository.finalize(outcome)


def _outcome(run_id: str, error: BaseException | None) -> RunTerminalOutcome:
    if error is None:
        status, quality, reason = "completed", "full", "chat_returned"
    elif isinstance(error, asyncio.CancelledError):
        status, quality, reason = "cancelled", "indeterminate", "chat_cancelled"
    elif isinstance(error, GeneratorExit):
        status, quality, reason = "cancelled", "indeterminate", "stream_closed"
    elif isinstance(error, TimeoutError):
        status, quality, reason = "timed_out", "indeterminate", "chat_timed_out"
    else:
        status, quality, reason = "failed", "indeterminate", "chat_raised"
    return RunTerminalOutcome(
        run_id=run_id,
        status=status,
        acceptance="not_applicable",
        quality=quality,
        reason_code=reason,
    )
