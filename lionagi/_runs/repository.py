# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The Run repository port (ADR-0123 D3) and its refusal error."""

from __future__ import annotations

from typing import Protocol

from lionagi._errors import LionError

from .lifecycle import RunLifecycleOutcome
from .records import RunCreate, RunRecord, RunTerminalOutcome, RunTransition

__all__ = ("RunRepository", "RunTransitionRefusedError")


class RunTransitionRefusedError(LionError):
    """A transition or finalize the lifecycle did not apply.

    ``outcome.result`` says why (``conflict`` or ``rejected``) and ``outcome.record`` is the
    Run as it stands, unchanged by the refused command.
    """

    default_message = "the Run lifecycle refused the command"
    default_status_code = 409

    def __init__(self, outcome: RunLifecycleOutcome) -> None:
        super().__init__(
            f"Run {outcome.record.run_id!r} is {outcome.current_status!r}; "
            f"the command was refused as a {outcome.result}",
            details={
                "run_id": outcome.record.run_id,
                "result": outcome.result,
                "status": outcome.current_status,
            },
        )
        self.outcome = outcome


class RunRepository(Protocol):
    """Creates, moves, ends and reads Runs.

    Four of the seven ADR-0123 D3 methods. ``attach_plan``, ``attach_session`` and
    ``list`` are not present yet; each arrives with its first caller.

    ``transition`` and ``finalize`` hand one command to the repository's lifecycle and
    report what it did; they never check or write status themselves. Either raises
    ``RunTransitionRefusedError`` when the lifecycle did not apply the command.

    ``durable`` is False for a repository whose Runs last only as long as it does; such a
    repository claims no history and no continuation of an earlier Run.
    """

    @property
    def durable(self) -> bool: ...

    async def create(self, spec: RunCreate) -> RunRecord: ...

    async def transition(self, transition: RunTransition) -> RunRecord: ...

    async def finalize(self, terminal: RunTerminalOutcome) -> RunRecord: ...

    async def get(self, run_id: str) -> RunRecord | None: ...
