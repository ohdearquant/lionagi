# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A Run repository whose Runs live as long as the repository does."""

from __future__ import annotations

from uuid import uuid4

from .lifecycle import RunLifecycle, RunLifecycleOutcome
from .records import RunCreate, RunRecord, RunTerminalOutcome, RunTransition
from .repository import RunTransitionRefusedError

__all__ = ("InMemoryRunRepository",)


class InMemoryRunRepository:
    """Keeps each Run and its terminal outcome for the life of this object.

    It mints Run IDs and delegates every status write to its ``RunLifecycle``. It is not
    durable: it holds no history beyond its own lifetime and continues no earlier Run.
    """

    def __init__(self, *, lifecycle: RunLifecycle | None = None) -> None:
        self._lifecycle = lifecycle if lifecycle is not None else RunLifecycle()

    @property
    def durable(self) -> bool:
        return False

    async def create(self, spec: RunCreate) -> RunRecord:
        if type(spec) is not RunCreate:
            raise TypeError(f"expected a RunCreate, got {type(spec).__name__}")
        return self._lifecycle.initialize(run_id=uuid4().hex, invocation_id=spec.invocation_id)

    async def transition(self, transition: RunTransition) -> RunRecord:
        return _applied(self._lifecycle.transition(transition))

    async def finalize(self, terminal: RunTerminalOutcome) -> RunRecord:
        return _applied(self._lifecycle.terminalize(terminal))

    async def get(self, run_id: str) -> RunRecord | None:
        return self._lifecycle.get(run_id)


def _applied(outcome: RunLifecycleOutcome) -> RunRecord:
    if outcome.result != "applied":
        raise RunTransitionRefusedError(outcome)
    return outcome.record
