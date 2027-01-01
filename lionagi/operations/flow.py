"""A flow of a Session (ADR-0164 D5, D6): operations that wait for each other, each a step of one run.

Every operation is a task. It waits until those it depends on are over, finds whether it runs, takes its turn on its
Branch and a place among those that may run at a time, and is called. One that asked for another try is over once
the last of its tries is, so what waits for it never sees it replaced.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext, suppress
from graphlib import CycleError, TopologicalSorter
from inspect import isawaitable
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from pydantic import BaseModel

from lionagi._errors import OperationError
from lionagi.conversation._chat import Admission, admitted, entered
from lionagi.conversation._operation import Feed, given
from lionagi.libs.nested import deep_update
from lionagi.ln import to_dict
from lionagi.ln.concurrency import CapacityLimiter, Lock
from lionagi.protocols.flow_requests import EscalationRequest, SpawnRequest
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.messages import System
from lionagi.runtime._waits import finished, seen_through
from lionagi.runtime.actor import ending_of, error_text

from ._unrecorded import unrecorded_in
from .node import FlowEvent, Operation

if TYPE_CHECKING:
    from lionagi.conversation.branch import Branch
    from lionagi.conversation.session import Session
    from lionagi.runtime.runstore import RunStore

__all__ = ("Flow", "FlowEvent", "streamed")

logger = logging.getLogger(__name__)

# the states an operation stays in, and what an event calls them
_OVER = {
    EventStatus.COMPLETED: "completed",
    EventStatus.FAILED: "failed",
    EventStatus.SKIPPED: "skipped",
    EventStatus.CANCELLED: "cancelled",
    EventStatus.ABORTED: "cancelled",
}
_PLAIN = (str, int, float, bool, type(None))

Build = Callable[[SpawnRequest, Operation], Operation | None]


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


class Flow:
    """One flow. With `reactive` an operation may ask for others, or for another try. `heard` is told what became
    of each operation once it is over."""

    def __init__(
        self,
        session: Session,
        operations: Iterable[Operation],
        branch: Branch,
        *,
        context: Mapping[str, Any] | None = None,
        max_concurrent: int | None = None,
        needs_all_success: bool = False,
        reactive: bool = False,
        node_builder: Build | None = None,
        max_spawn: int = 50,
        heard: Callable[[FlowEvent], None] | None = None,
    ) -> None:
        self._session, self._root = session, branch
        self._given = operations
        self._context: dict[str, Any] = dict(context or {})
        self._limit = max_concurrent
        self._places: AbstractAsyncContextManager[Any] = (
            nullcontext() if max_concurrent is None else CapacityLimiter(max_concurrent)
        )
        self._needs_all = needs_all_success
        self._reactive = reactive
        self._build = node_builder or _built
        self._max_spawn = max_spawn
        self._heard = heard
        self._admission: Admission | None = None

        self._operations: dict[UUID, Operation] = {}
        self._branches: dict[UUID, Branch] = {}  # by operation
        self._turns: defaultdict[UUID, Lock] = defaultdict(Lock)  # by Branch
        self._inheriting: set[UUID] = set()
        self._over: dict[UUID, asyncio.Event] = {}
        self._refusals: dict[UUID, dict[str, Any] | None] = {}
        self._results: dict[UUID, Any] = {}
        self._called: dict[UUID, dict[str, Any]] = {}  # the arguments, for another try
        self._began: dict[UUID, float] = {}
        self._unsettled: dict[UUID, Operation] = {}  # told as queued, and not yet as over

        self._added: dict[UUID, UUID | None] = {}  # with the one it follows
        self._seen: dict[int, SpawnRequest] = {}
        self._dropped: list[dict[str, Any]] = []
        self._escalated: dict[UUID, None] = {}

        self._tasks: set[asyncio.Task[None]] = set()
        self._idle = asyncio.Event()
        self._ending = self._stopped = False
        self._error: BaseException | None = None

    async def run(self) -> dict[str, Any]:
        """What `Session.flow` returns."""
        self._take()
        try:
            async with self._recorded():
                await self._work()
                result = self._result()
        finally:
            for operation in self._operations.values():
                self._let_go(operation)
        # once the Branch is free: a handler may use it
        await self._session.bus.drain()
        return result

    # --- before it starts --------------------------------------------------------------------

    def _take(self) -> None:
        """Checks the operations, and takes them all or none."""
        known: dict[UUID, Operation] = {}
        for operation in self._given:
            if not isinstance(operation, Operation):
                raise OperationError(f"a flow takes Operations, not a {type(operation).__name__}")
            if operation.id in known:
                raise OperationError(f"operation {_label(operation)} is given twice")
            if operation._flow is not None:  # one that is tried again there is over by its status
                raise OperationError(
                    f"operation {_label(operation)} is in a flow that is not over yet"
                )
            known[operation.id] = operation
        left = {uid: op for uid, op in known.items() if op.status not in _OVER}
        for operation in left.values():
            if unknown := [str(uid) for uid in operation.depends_on if uid not in known]:
                raise OperationError(
                    f"operation {_label(operation)} depends on what is not in this flow: "
                    f"{', '.join(unknown)}"
                )
            if operation.branch_id is not None and self._held(operation.branch_id) is None:
                raise OperationError(
                    f"operation {_label(operation)} is to run on branch {operation.branch_id}, which this "
                    "Session does not have"
                )
        try:
            TopologicalSorter(
                {uid: [dep for dep in op.depends_on if dep in left] for uid, op in left.items()}
            ).prepare()
        except CycleError as error:
            names = " -> ".join(_label(left[uid]) for uid in error.args[1])
            raise OperationError(f"operations wait for each other in a circle: {names}") from None
        if refused := [why for op in left.values() if (why := self._cannot_inherit(op, known))]:
            raise OperationError(
                "inherit_context is not honoured on an explicit branch other than the primary "
                f"dependency's, or when that is gone: {'; '.join(refused)}. Drop the operation's branch to run "
                "on a clone that inherits the conversation, or give it the primary dependency's branch to "
                "share it."
            )
        self._operations = known
        for uid, operation in known.items():
            self._over[uid] = asyncio.Event()
            named = None if operation.branch_id is None else self._held(operation.branch_id)
            if named is not None:  # one that ran before may have let its Branch go
                self._branches[uid] = named
            if uid in left:
                operation._flow = self

    def _let_go(self, operation: Operation) -> None:
        if operation._flow is self:
            operation._flow = None

    def _cannot_inherit(self, operation: Operation, known: dict[UUID, Operation]) -> str | None:
        """An operation would lose the conversation it asks for on a Branch other than that of the one it
        inherits from, or when that Branch is gone."""
        if not operation.inherit_context or not operation.depends_on:
            return None
        source = known[operation.depends_on[0]]
        if operation.branch_id is None:
            source = _last(source)
            if source.status not in _OVER or source.status is EventStatus.SKIPPED:
                return None
            if source.branch_id is None or self._held(source.branch_id) is not None:
                return None
        elif source.branch_id == operation.branch_id:
            return None
        return (
            f"operation {_label(operation)} on branch {operation.branch_id}, primary dependency "
            f"{_label(source)} on branch {source.branch_id}"
        )

    def _held(self, uid: UUID) -> Branch | None:
        return self._root if uid == self._root.id else self._session.get_branch(uid, None)

    async def _place(self) -> None:
        """Gives each operation its Branch: the one it names, a clone of the flow's when it waits for others or
        may run beside others, and else the flow's own (ADR-0145 Amendment 3)."""
        first: list[Operation] = []
        after: list[Operation] = []
        for operation in self._operations.values():
            if operation.branch_id is None and operation.status not in _OVER:
                (after if operation.depends_on else first).append(operation)
        if len(first) == 1 or self._limit == 1:
            self._branches.update((operation.id, self._root) for operation in first)
            first = []
        async with self._session._lock:
            for operation in (*first, *after):
                self._branches[operation.id] = self._clone(self._root)
                if operation.inherit_context:
                    self._inheriting.add(operation.id)

    def _clone(self, branch: Branch) -> Branch:
        clone = branch.clone(sender=self._session.id)
        self._session.include_branches(clone)
        return clone

    # --- the record --------------------------------------------------------------------------

    @asynccontextmanager
    async def _recorded(self) -> AsyncIterator[None]:
        """The flow's row in the Session's store, open while the operations run and closed with how that ended.

        The flow holds its Branch until it is over. An operation it runs there is part of it, and so is a call
        that a hook makes there, which is a step like an operation."""
        session, store, branch = self._session, self._session.store, self._root
        async with admitted(branch) as held:
            self._admission = admission = Admission(branch, held.outer or held)
            flow = admission.run = uuid4().hex
            opened = store.open_flow(flow, session.name, f"session-{session.id}")
            cancelled = await seen_through(opened)
            try:
                if cancelled is not None:
                    raise cancelled
                with entered(admission):
                    yield
            except BaseException as error:
                cancelled = await seen_through(self._closed_with(error, store, flow))
                if cancelled is not None and not isinstance(error, asyncio.CancelledError):
                    raise cancelled from error
                raise
            await finished(store.close_flow(flow, "success", self._outline()))

    async def _closed_with(self, error: BaseException, store: RunStore, flow: str) -> None:
        with suppress(Exception):  # the error that ended the flow is the one its caller hears
            await store.close_flow(flow, ending_of(error), self._outline(), error=error_text(error))

    @asynccontextmanager
    async def _step(self, branch: Branch, name: str, given_by: list[str]) -> AsyncIterator[None]:
        """What is called on `branch` meanwhile is the operation `name`, which was given the results of the
        operations `given_by`. On another Branch than the flow's it waits for the calls made there before."""
        async with admitted(branch) as held:
            with entered(_Step(branch, held.outer or held, self._admission, name, given_by)):
                yield

    # --- the tasks ---------------------------------------------------------------------------

    async def _work(self) -> None:
        await self._place()
        operations = tuple(self._operations.values())
        for operation in operations:
            self._queued(operation)
        try:
            for operation in operations:
                self._start(operation)
            if operations:
                await self._idle.wait()
        except BaseException:
            self._stop()
            await seen_through(self._idle.wait())
            raise
        finally:
            for operation in tuple(self._unsettled.values()):
                if operation.status not in _OVER:
                    operation.status = EventStatus.CANCELLED
                self._tell_over(operation)
        if self._error is not None:
            raise self._error

    def _start(self, operation: Operation) -> None:
        if not self._stopped:
            task = asyncio.create_task(self._go(operation))
            self._tasks.add(task)
            task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        error = None if task.cancelled() else task.exception()
        if error is not None:
            if self._error is None:
                self._error = error
            else:
                logger.warning("flow error alongside the one that is raised: %s", error)
        if error is not None or task.cancelled():
            self._stop()
        if not self._tasks:
            self._idle.set()

    def _stop(self) -> None:
        """Starts nothing more, and cancels what is under way."""
        self._ending = True
        if not self._stopped:
            self._stopped = True
            for task in tuple(self._tasks):
                task.cancel()

    # --- one operation -----------------------------------------------------------------------

    async def _go(self, operation: Operation) -> None:
        """The operation and every other try of it, until it is over for those that wait for it."""
        tries = [operation]
        if operation.status in _OVER:  # it ran in an earlier flow
            self._settled(operation)
        else:
            await self._attempt(operation)
            left = deque(self._asked(operation))
            while left:
                again = left.popleft()
                await self._attempt(again)
                tries.append(again)
                left.extend(self._asked(again))
        for ended in tries:
            self._let_go(ended)
            self._over[ended.id].set()

    async def _attempt(self, operation: Operation) -> None:
        execution = operation.execution
        try:
            runs, why = await self._way(operation)
            if runs:
                await self._call(operation)
            else:
                execution.status, execution.response = EventStatus.SKIPPED, why
        except Exception as error:
            execution.add_error(error)
            execution.status = EventStatus.FAILED
            self._results[operation.id] = {"error": str(error)}
            if (refusal := unrecorded_in(error)) is not None:
                # a write the store did not take stops the flow and not one operation alone (ADR-0159 D7)
                self._ending = True
                self._tell_over(operation)
                raise refusal  # noqa: B904 -- raised as found, keeping its own cause
            self._settled(operation)
            return
        except BaseException as error:
            self._ending = True
            execution.add_error(error)
            execution.status = EventStatus.CANCELLED
            self._tell_over(operation)
            raise
        if runs or why is not None:
            self._results[operation.id] = execution.response
        self._settled(operation)

    async def _way(self, operation: Operation) -> tuple[bool, dict[str, Any] | None]:
        """Whether the operation runs, once all it depends on are over, and why not when a gate or a failure is
        the reason. A gate that refused closes every way. Else one way is enough, or all have to be open."""
        before = {}
        for uid in operation.depends_on:
            await self._over[uid].wait()
            before[uid] = _last(self._operations[uid])
        for source in before.values():
            if (refusal := self._refusal(source)) is not None:
                return False, refusal

        failed: list[dict[str, str]] = []
        is_open, is_closed = not before, False
        for source in before.values():
            if source.status is EventStatus.COMPLETED:
                is_open = True
                continue
            if source.status is EventStatus.SKIPPED:
                origins = (source.response or {}).get("failed_operations", [])
            else:  # it failed, or an earlier flow left it cancelled or aborted: all here are over
                origins = [{"id": str(source.id), "name": _name(source)}]
            is_closed = True
            failed.extend(origin for origin in origins if origin not in failed)
        if (self._needs_all and is_closed) or (not is_open and failed):
            why = {"skipped": True, "reason_code": "upstream_failed", "failed_operations": failed}
            return False, why
        if not is_open or operation.when is None:
            return is_open, None

        results = {
            uid: source.response
            for uid, source in before.items()
            if source.status is EventStatus.COMPLETED
        }
        runs = operation.when(results, self._context)
        return bool(await runs if isawaitable(runs) else runs), None

    def _refusal(self, operation: Operation) -> dict[str, Any] | None:
        if operation.id not in self._refusals:
            self._refusals[operation.id] = _refusal(operation)
        return self._refusals[operation.id]

    async def _call(self, operation: Operation) -> None:
        branch, execution = self._branches[operation.id], operation.execution
        async with self._turns[branch.id], self._places:
            if self._ending:
                raise asyncio.CancelledError("an operation of this flow was cancelled")
            try:
                arguments, given_by = self._arguments(operation)
                if operation.id in self._inheriting:
                    self._inherit(operation, branch)
                operation.branch_id = branch.id
                self._began[operation.id] = time.monotonic()
                self._tell_state("started", operation)
                execution.status = EventStatus.PROCESSING
                async with self._step(branch, _name(operation), given_by):
                    response = await self._answer(operation, branch, arguments)
                self._share(operation, response)
            finally:
                if (began := self._began.get(operation.id)) is not None:
                    execution.duration = time.monotonic() - began
            execution.response, execution.status = response, EventStatus.COMPLETED
            if self._reactive:
                self._called[operation.id] = arguments

    async def _answer(self, operation: Operation, branch: Branch, arguments: dict[str, Any]) -> Any:
        method = branch.get_operation(operation.operation)
        if method is None:
            raise OperationError(f"Unsupported operation type: {operation.operation}")
        if operation.operation == "ReActStream":
            return [item async for item in method(**arguments)]
        return await method(**arguments)

    def _arguments(self, operation: Operation) -> tuple[dict[str, Any], list[str]]:
        """What the operation is called with, and the names of those whose results are in it: its `context` has
        the result of each it depends on that succeeded, and what the flow shares."""
        arguments = dict(operation.parameters)  # of a pydantic object, its fields
        results, names = {}, []
        parent = self._added.get(operation.id)
        if (
            parent is not None and not operation.depends_on
        ):  # another try, which has the request already
            names.append(_name(self._operations[parent]))
        for uid in operation.depends_on:
            source = _last(self._operations[uid])
            if source.status is EventStatus.COMPLETED:
                results[f"{uid}_result"] = _plain(source.response)
                names.append(_name(source))
        if operation.depends_on:
            arguments["context"] = _with(arguments, results)
        if self._context:
            arguments["context"] = _with(arguments, self._context)
        return arguments, names

    def _inherit(self, operation: Operation, branch: Branch) -> None:
        """Copies the conversation of the first it depends on. The Branch keeps its own system message, which is
        the one a chat shows, and takes none of the other's."""
        source = _last(self._operations[operation.depends_on[0]])
        if source.status is EventStatus.SKIPPED or source.branch_id is None:
            return
        held = self._branches.get(source.id) or self._held(source.branch_id)
        branch.msgs._replace(m.clone() for m in held.msgs.messages if not isinstance(m, System))

    def _share(self, operation: Operation, response: Any) -> None:
        if isinstance(response, dict) and "context" in response:
            shared = response["context"]
            if not isinstance(shared, Mapping):
                raise TypeError(
                    f"Operation {_name(operation)} response['context'] must be a Mapping, got "
                    f"{type(shared).__name__}."
                )
            deep_update(self._context, dict(shared))

    # --- what an operation asks for ----------------------------------------------------------

    def _asked(self, operation: Operation) -> list[Operation]:
        """Adds the operations that this one's result asks for, and gives the tries that are to follow it."""
        arguments = self._called.pop(operation.id, None)
        if arguments is None:  # it was not called, or did not succeed, or the flow is not reactive
            return []
        spawns: list[SpawnRequest] = []
        escalations: list[EscalationRequest] = []
        _requests_in(operation.response, spawns, escalations)
        for request in spawns:
            self._spawn(request, operation)
        tries, seen = [], []
        for request in escalations:
            key = (request.reason, request.urgency, request.context)
            if key in seen:
                continue
            seen.append(key)
            again = self._escalate(request, operation, arguments)
            if again is not None:
                tries.append(again)
        return tries

    def _spawn(self, request: SpawnRequest, emitter: Operation) -> None:
        def dropped(reason: str, **more: Any) -> None:
            logger.warning("an operation asked for by %s is not added: %s", _label(emitter), reason)
            self._drop(reason, request.assignee, emitter, **more)

        if id(request) in self._seen:
            return dropped("duplicate")
        self._seen[id(request)] = request
        try:
            added = self._build(request, emitter)
            if not isinstance(added, Operation | None):
                raise TypeError(f"node_builder gave a {type(added).__name__}, not an Operation")
        except Exception as error:
            return dropped("builder_error", error=str(error)[:500])
        if added is None:
            return dropped("null_child")
        op_id = str(added.id)
        if len(self._added) >= self._max_spawn:
            return dropped("max_spawn_exceeded", op_id=op_id)
        if added.id in self._operations or added._flow is not None:
            return dropped("duplicate", op_id=op_id)
        if added.inherit_context:
            return dropped("inherit_context", op_id=op_id)
        if any(uid not in self._operations for uid in added.depends_on):
            return dropped("depends_on", op_id=op_id)
        base = self._root if request.independent else self._branches[emitter.id]
        if added.branch_id is not None:
            base = self._held(added.branch_id)
            if base is None:
                return dropped("branch", op_id=op_id)
        if not request.independent and emitter.id not in added.depends_on:
            added.depends_on = (*added.depends_on, emitter.id)
        self._add(added, emitter, base, request.assignee, independent=request.independent)
        self._start(added)
        return None

    def _escalate(
        self, request: EscalationRequest, operation: Operation, arguments: dict[str, Any]
    ) -> Operation | None:
        """Another try, with the reason in its instruction, unless the request says otherwise."""
        usual = "higher_tier" if request.urgency == "blocked" else "notify"
        route = request.context.get("route", usual)
        self._tell(
            "escalated", operation, reason=request.reason, route=route, escalation_request=request
        )
        if route != "higher_tier":
            if route != "notify":
                self._escalated[operation.id] = None
            return None
        asked = {f"{operation.id}_result": _plain(operation.response)}
        original = _given(arguments, "instruction") or ""
        again = Operation(
            operation=operation.operation,
            parameters={
                **arguments,
                "instruction": f"[escalation] {request.reason}\nOriginal: {original}",
                "context": _with(arguments, asked),
            },
            name=f"{_name(operation)} escalation retry",
            is_gate=operation.is_gate,
        )
        if len(self._added) >= self._max_spawn:
            self._drop("max_spawn_exceeded", None, operation, op_id=str(again.id))
            return None
        _last(operation).retry = again
        self._escalated[operation.id] = None
        self._add(again, operation, self._branches[operation.id], None, independent=False)
        return again

    def _drop(self, reason: str, assignee: str | None, emitter: Operation, **more: Any) -> None:
        self._dropped.append(
            {"reason": reason, "assignee": assignee, "emitter_id": emitter.id, **more}
        )

    def _add(
        self,
        operation: Operation,
        emitter: Operation,
        base: Branch,
        assignee: str | None,
        *,
        independent: bool,
    ) -> None:
        self._operations[operation.id] = operation
        operation._flow = self
        self._over[operation.id] = asyncio.Event()
        self._added[operation.id] = None if independent else emitter.id
        self._branches[operation.id] = self._clone(base)
        instruction = dict(operation.parameters).get("instruction")
        self._tell(
            "spawned",
            operation,
            parent_id=str(emitter.id),
            independent=independent,
            assignee=assignee,
            instruction=None if instruction is None else str(instruction)[:512],
        )
        self._queued(operation)

    # --- what is told, and what is returned --------------------------------------------------

    def _tell(self, kind: str, operation: Operation, **fields: Any) -> None:
        self._session.bus.emit(
            f"flow.operation.{kind}",
            branch=str(self._branches.get(operation.id, self._root).id),
            operation=str(operation.id),
            name=_name(operation),
            **fields,
        )

    def _tell_state(self, state: str, operation: Operation, elapsed: float = 0.0) -> None:
        parent = self._added.get(operation.id)
        self._tell(
            state,
            operation,
            elapsed=elapsed,
            parent_id=None if parent is None else str(parent),
            depends_on=[str(uid) for uid in operation.depends_on],
        )

    def _queued(self, operation: Operation) -> None:
        told = operation.status is EventStatus.FAILED and operation.response is not None
        if told or operation.status is EventStatus.COMPLETED:  # it ran in an earlier flow
            self._results[operation.id] = operation.response
        self._unsettled[operation.id] = operation
        self._tell_state("queued", operation)

    def _tell_over(self, operation: Operation) -> None:
        """Once for each operation that was told as queued."""
        if self._unsettled.pop(operation.id, None) is not None:
            now = time.monotonic()
            elapsed = now - self._began.get(operation.id, now)
            self._tell_state(_OVER[operation.status], operation, elapsed)

    def _settled(self, operation: Operation) -> None:
        self._tell_over(operation)
        if self._heard is not None:
            self._heard(
                FlowEvent(
                    operation_id=str(operation.id),
                    name=_name(operation),
                    status=_OVER[operation.status],
                    result=self._results.get(operation.id, operation.response),
                    spawned=operation.id in self._added,
                )
            )

    def _of(self, *states: EventStatus) -> list[Operation]:
        return [op for op in self._operations.values() if op.status in states]

    def _completed(self) -> list[UUID]:
        """Those that ran, the failed ones too, in the order they ended. One that failed before this flow is not
        among them, and is told by its response: one that fails here has none."""
        left = {op.id for op in self._of(EventStatus.SKIPPED)}
        left |= {op.id for op in self._of(EventStatus.FAILED) if op.response is not None}
        return [uid for uid in self._results if uid not in left]

    def _outline(self) -> dict[str, list[str]]:
        """The operations that completed, failed and were skipped, by name: what a flow's record ends with."""
        return {
            _OVER[state]: [_name(operation) for operation in self._of(state)]
            for state in (EventStatus.COMPLETED, EventStatus.FAILED, EventStatus.SKIPPED)
        }

    def _result(self) -> dict[str, Any]:
        skipped = self._of(EventStatus.SKIPPED)
        gates = [
            op
            for op in self._of(EventStatus.COMPLETED, EventStatus.FAILED, EventStatus.CANCELLED)
            if op.is_gate and self._refusal(op) is not None
        ]
        result = {
            "run": self._admission.run,
            "completed_operations": self._completed(),
            "operation_results": self._results,
            "final_context": self._context,
            "skipped_operations": [op.id for op in skipped],
            "failed_operations": [op.id for op in self._of(EventStatus.FAILED)],
            "operation_branches": {uid: self._branches[uid].id for uid in self._began},
            "gate_rejected_operations": [str(op.id) for op in gates],
            "gate_short_circuited_operations": [
                str(op.id) for op in skipped if self._refusal(op) is not None
            ],
        }
        if self._reactive:
            result |= {
                "spawned_operations": len(self._added),
                "spawned_ids": list(self._added),
                "escalated_operations": list(self._escalated),
                "dropped_spawns": self._dropped,
            }
        return result


def streamed(
    make: Callable[[Callable[[FlowEvent], None]], Flow],
) -> AsyncGenerator[FlowEvent, None]:
    """The events of the flow that `make` gives, each as it comes. The flow does not wait for the program that
    reads them: a call this makes on the flow's Branch meanwhile waits until the flow is over. Closing it cancels
    the flow."""
    feed = Feed()
    return given(feed, make(feed.put).run)


def _name(operation: Operation) -> str:
    return str(operation.id)[:8] if operation.name is None else operation.name


def _label(operation: Operation) -> str:
    return str(operation.id) if operation.name is None else f"{operation.name} ({operation.id})"


def _last(operation: Operation) -> Operation:
    """The last try of an operation, which is what those that depend on it are given."""
    while operation.retry is not None:
        operation = operation.retry
    return operation


def _plain(value: Any) -> Any:
    return value if isinstance(value, _PLAIN) else to_dict(value, recursive=True)


def _given(arguments: Mapping[str, Any], name: str) -> Any:
    """An argument, or what the `instruct` among the arguments says for it."""
    value, instruct = arguments.get(name), arguments.get("instruct")
    if value is not None or instruct is None:
        return value
    return instruct.get(name) if isinstance(instruct, Mapping) else getattr(instruct, name, None)


def _with(arguments: Mapping[str, Any], more: Mapping[str, Any]) -> dict[str, Any]:
    """The `context` of the arguments with more in it. One that is no dict is kept as `original_context`."""
    context = _given(arguments, "context")
    if context is None:
        return dict(more)
    return {**(context if isinstance(context, dict) else {"original_context": context}), **more}


def _refusal(operation: Operation) -> dict[str, Any] | None:
    """Why everything after the operation is closed: it is a gate that refused, failed or was cancelled, or one
    did that skipped it."""
    response = operation.response
    if operation.status is EventStatus.SKIPPED:
        return response if isinstance(response, dict) and "gate_id" in response else None
    if not operation.is_gate:
        return None
    code = "upstream_gate_reject"
    if operation.status is EventStatus.COMPLETED:
        said = _plain(response)
        verdict = said.get("gate_verdict") if isinstance(said, Mapping) else None
        if not isinstance(verdict, str) or verdict.strip().lower() != "reject":
            return None
        own = said.get("gate_reason_code")
        if isinstance(own, str) and own.strip():
            code = own.strip()
    return {
        "skipped": True,
        "reason_code": code,
        "gate_id": str(operation.id),
        "gate_name": _name(operation),
    }


def _requests_in(
    value: Any, spawns: list[SpawnRequest], escalations: list[EscalationRequest], depth: int = 0
) -> None:
    """The requests a result is or holds, in its lists and fields."""
    if isinstance(value, SpawnRequest):
        spawns.append(value)
    elif isinstance(value, EscalationRequest):
        escalations.append(value)
    elif depth < 5:
        if isinstance(value, BaseModel):
            value = value.__dict__
        if isinstance(value, dict):
            value = value.values()
        elif not isinstance(value, list | tuple):
            return
        for held in value:
            _requests_in(held, spawns, escalations, depth + 1)


def _built(request: SpawnRequest, _: Operation) -> Operation:
    return Operation(operation=request.operation, parameters={"instruction": request.instruction})
