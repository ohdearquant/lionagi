"""A flow of a Session, as a run whose steps are its operations (ADR-0159 D7)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from lionagi.runtime._waits import finished, seen_through
from lionagi.runtime.actor import ending_of, error_text

from ._chat import Admission, admitted, entered
from ._operation import Feed, given

if TYPE_CHECKING:
    from lionagi.operations.flow import DependencyAwareExecutor, FlowEvent, ReactiveExecutor
    from lionagi.runtime.runstore import RunStore

    from .branch import Branch
    from .session import Session

__all__ = ("Flow", "ran", "streaming")


class Flow:
    """A flow under way, as its executor sees it."""

    __slots__ = ("_admission",)

    def __init__(self, admission: Admission) -> None:
        self._admission = admission

    @asynccontextmanager
    async def operation(
        self, branch: Branch, name: str, given_by: list[str]
    ) -> AsyncIterator[None]:
        """What is called on `branch` meanwhile is the operation `name`, which was given the results of the
        operations `given_by`. On another Branch than the flow's it waits for the calls made there before."""
        async with admitted(branch) as held:
            with entered(_Step(branch, held.outer or held, self._admission, name, given_by)):
                yield


class _Step(Admission):
    """The admission of one operation of a flow. Its run is the flow's next step, and a call made inside it is a
    step of that run."""

    __slots__ = ("flow", "given_by", "name")

    def __init__(
        self, branch: Branch, outer: Admission, flow: Admission, name: str, given_by: list[str]
    ) -> None:
        super().__init__(branch, outer)
        self.flow, self.name, self.given_by = flow, name, given_by

    def step(self, name: str) -> dict[str, Any] | None:
        if self.run is not None:
            return super().step(name)
        return {**self.flow.step(self.name), "inputs_from": self.given_by}


@asynccontextmanager
async def _recorded(
    session: Session, branch: Branch, executor: DependencyAwareExecutor
) -> AsyncIterator[None]:
    """The flow's row in the Session's store, open while the executor runs and closed with how that ended.

    The flow holds its Branch until it is over. An operation it runs there is part of it, and so is a call that
    a hook of the flow makes there, which is a step like an operation.
    """
    store = session.store
    async with admitted(branch) as held:
        admission = Admission(branch, held.outer or held)
        flow = admission.run = uuid4().hex
        cancelled = await seen_through(store.open_flow(flow, session.name, f"session-{session.id}"))
        try:
            if cancelled is not None:
                raise cancelled
            with entered(admission):
                executor._flow = Flow(admission)
                yield
        except BaseException as error:
            cancelled = await seen_through(_closed_with(error, store, flow, executor))
            if cancelled is not None and not isinstance(error, asyncio.CancelledError):
                raise cancelled from error
            raise
        await finished(store.close_flow(flow, "success", executor._outline()))


async def _closed_with(
    error: BaseException, store: RunStore, flow: str, executor: DependencyAwareExecutor
) -> None:
    with suppress(Exception):  # the error that ended the flow is the one its caller hears
        await store.close_flow(flow, ending_of(error), executor._outline(), error=error_text(error))


async def ran(
    session: Session, branch: Branch, executor: DependencyAwareExecutor
) -> dict[str, Any]:
    """The result of a flow."""
    async with _recorded(session, branch, executor):
        result = await executor.execute()
    # once the Branch is free: a handler may use it
    await session.bus.drain()
    return result


def streaming(
    session: Session, branch: Branch, executor: ReactiveExecutor
) -> AsyncGenerator[FlowEvent, None]:
    """The events of a flow, each as it comes. The flow does not wait for the program that reads them: a call
    this makes on the flow's Branch meanwhile waits until the flow is over. Closing it cancels the flow."""
    feed = Feed()

    async def work() -> None:
        async with (
            _recorded(session, branch, executor),
            aclosing(executor.execute_stream()) as events,
        ):
            async for event in events:
                feed.put(event)
        await session.bus.drain()

    return given(feed, work)
