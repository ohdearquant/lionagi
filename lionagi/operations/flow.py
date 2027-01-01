# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Dependency-aware graph execution. New graph-execution surfaces must
delegate through ``Session.flow`` or the existing streaming flow kernel,
not build their own executor."""

import asyncio
import contextlib
import contextvars
import inspect
import json
import logging
import math
import os
import sys
import threading
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

import anyio
import sniffio

from lionagi._errors import ExecutionError, OperationError
from lionagi._removed import warn_removed
from lionagi.ln import AlcallParams, coerce_created_at
from lionagi.ln.concurrency import (
    BaseExceptionGroup,
    CancelScope,
    CapacityLimiter,
    ConcurrencyEvent,
    Lock,
    create_task_group,
    get_cancelled_exc_class,
    is_cancelled,
)
from lionagi.models.note import Note
from lionagi.operations._overlap import _counts_calls, _IndependentCall
from lionagi.operations.node import Operation, create_operation
from lionagi.protocols.generic.event import Event
from lionagi.protocols.graph.edge import Edge
from lionagi.protocols.types import EventStatus
from lionagi.utils import to_dict

if TYPE_CHECKING:
    from lionagi.protocols.graph.graph import Graph
    from lionagi.session.session import Branch, Session
    from lionagi.session.signal import Signal


logger = logging.getLogger(__name__)

UNLIMITED_CONCURRENCY = int(os.environ.get("LIONAGI_MAX_CONCURRENCY", "10000"))

# Where lionagi 2.0.0 places a flow's operations that can run at the same time on one Branch
# (ADR-0145 Amendment 3). Until then a flow emits one FutureWarning, before any operation starts.
_CLONED_ROOTS_WARNING = (
    "This flow can run two or more of its root operations at the same time on one Branch. "
    "lionagi 2.0.0 gives each of them its own clone of that Branch, so their messages no "
    "longer land on it; the result's operation_branches names the Branch each operation ran on."
)
_SHARED_BRANCH_WARNING = (
    "This flow can run two or more operations on one Branch at the same time: operations "
    "given the same branch_id, or its root operation and one whose branch_id names the "
    "flow's Branch. lionagi 2.0.0 runs them on that Branch one at a time."
)
_PLACEMENT_FIX = (
    "Give each operation its own branch_id, or pass parallel=False; either runs the same way "
    "before and after 2.0.0."
)

# The files a flow is started through, skipped so that the warning names the caller's line.
_FLOW_ENTRY_FILES = frozenset(
    {
        __file__,
        os.path.join(os.path.dirname(__file__), "_overlap.py"),
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "session", "session.py"),
    }
)


def _stacklevel_outside_flow_entry() -> int:
    """The ``warnings.warn`` stacklevel, counted from the function that calls this, of the
    first frame outside the files a flow is started through."""
    frame = sys._getframe(1)
    level = 1
    while frame.f_back is not None and frame.f_code.co_filename in _FLOW_ENTRY_FILES:
        frame = frame.f_back
        level += 1
    return level


# Gate-reject contract: see docs/internals/core.md (operations/flow.py).
GATE_VERDICT_KEY = "gate_verdict"
GATE_VERDICT_REJECT = "reject"
# A rejecting gate's result may name the reason code its dependents' skips carry.
GATE_REASON_CODE_KEY = "gate_reason_code"
SKIP_REASON_UPSTREAM_GATE_REJECT = "upstream_gate_reject"
SKIP_REASON_UPSTREAM_FAILED = "upstream_failed"

# Lifecycle status to announce for an operation that is already terminal when
# the flow reaches it -- a resumed run replaying work an earlier attempt
# finished. ABORTED is deliberately absent: it has no node-level lifecycle
# signal (the live ABORTED reasons are run-level), so mapping it here would
# assert an outcome the node vocabulary cannot represent.
_PRETERMINAL_ANNOUNCE_STATUS = {
    EventStatus.COMPLETED: "completed",
    EventStatus.FAILED: "failed",
    EventStatus.SKIPPED: "skipped",
    EventStatus.CANCELLED: "cancelled",
}


class _ResultKeptError(Exception):
    """An operation failed with a result worth keeping (ADR-0069 Amendment 6 H2).

    The executor records ``result`` as the failed operation's result in place of the
    ``{"error": ...}`` mapping it records for any other failure, so a command's result is
    kept whole when it fails.
    """

    def __init__(self, message: str, result: Any) -> None:
        super().__init__(message)
        self.result = result


# Tracks which Operation a reactive task is running (per-task contextvar).
_CURRENT_OP: contextvars.ContextVar = contextvars.ContextVar("reactive_current_op", default=None)

_OPERATOR_STEER_TEMPLATE = """\
[OPERATOR STEER]
A human operator sent these live corrections while this flow is running.
Attend to them before continuing. Most recent last.
{lines}
[/OPERATOR STEER]

"""


def _lift_instruct(operation: "Operation") -> None:
    """Give an operation the instruction and context its ``instruct`` carries as its own arguments.

    A flow adds results to ``context`` and operator messages to ``instruction``, and an argument given
    beside ``instruct`` wins over it: without this, what ``instruct`` says would be lost.
    """
    parameters = operation.parameters
    if operation.operation not in ("operate", "ReAct", "ReActStream"):
        return
    if not isinstance(parameters, dict) or not (instruct := parameters.get("instruct")):
        return
    for name in ("instruction", "context"):
        if parameters.get(name) is None:
            said = instruct.get(name) if isinstance(instruct, dict) else getattr(instruct, name)
            if said is not None:
                parameters[name] = dict(said) if isinstance(said, dict) else said


def _format_operator_ts(ts: Any) -> str:
    try:
        dt = coerce_created_at(float(ts))
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OSError):
        return str(ts)


def _render_operator_messages(operation: "Operation", context: dict[str, Any]) -> None:
    """Lift ``operator_messages`` out of context and render unconsumed
    entries into the instruction. Always pops the key so it never rides
    along as raw JSON; consume-once via the ``rendered_into_op`` breadcrumb."""
    messages = context.pop("operator_messages", None)
    if not messages:
        return

    pending = [m for m in messages if isinstance(m, dict) and not m.get("rendered_into_op")]
    if not pending:
        return

    lines = "\n".join(f"- {_format_operator_ts(m.get('ts'))}: {m.get('text', '')}" for m in pending)
    block = _OPERATOR_STEER_TEMPLATE.format(lines=lines)

    instruction = operation.parameters.get("instruction")
    instruction = "" if instruction is None else str(instruction)
    operation.parameters["instruction"] = block + instruction

    op_id = str(operation.id)
    for m in pending:
        m["rendered_into_op"] = op_id
    operation.metadata["rendered_into_op"] = op_id


def _leaf_errors(error: BaseException) -> list[BaseException]:
    """Every leaf failure *error* carries, however deeply a task group nested it."""
    if isinstance(error, BaseExceptionGroup):
        return [leaf for exc in error.exceptions for leaf in _leaf_errors(exc)]
    return [error]


def _over_runtime(session: "Session") -> bool:
    """Whether the Session is one of lionagi 2, which keeps a flow's record and places its operations by
    ADR-0159 D7. No Session of 1.x is."""
    return getattr(type(session), "_over_runtime", False) is True


def _store_failure(error: BaseException | None) -> BaseException | None:
    """The store's refusal (ADR-0128 D6), or the failure of a store that did not take what a run wrote, that
    *error* is or carries. Either stops a flow."""
    from lionagi._state_refusal import refusal_in, unrecorded_in  # noqa: PLC0415

    refusal = refusal_in(error)
    return refusal if refusal is not None else unrecorded_in(error)


def _refusal(error: BaseException) -> BaseException | None:
    """The store's refusal or failure that *error* carries through task-group wrapping.

    Only one failure is raised out of a flow, so every other one the group carries is logged
    here before that happens: a sibling left unlogged would leave the run's record naming one
    failure while others happened without a trace. Cancellations are the group's ordinary
    teardown noise and are not reported as errors.
    """
    refusal = _store_failure(error)
    if refusal is None:
        return None
    for other in _leaf_errors(error):
        if other is refusal or is_cancelled(other):
            continue
        logger.warning("flow error alongside the refusal that is raised: %s", other)
    return refusal


class _HookError(Exception):
    """What an operation hook raised, carried past the operation's own failure handling.

    A hook's failure is the flow's, not the operation's: the operation is left unsettled, so
    nothing that depends on it is released, and the flow raises the hook's own exception.
    """

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


def _stopping_error(error: BaseException) -> BaseException | None:
    """The failure a flow raises as itself: the store's refusal, else what a hook raised."""
    refusal = _refusal(error)
    if refusal is not None:
        return refusal
    return next((leaf.error for leaf in _leaf_errors(error) if isinstance(leaf, _HookError)), None)


@dataclass(slots=True)
class FlowEvent:
    """One operation's completion event."""

    operation_id: str
    name: str
    status: str  # "completed" | "failed" | "skipped" | "cancelled"
    result: Any
    spawned: bool = False  # True if this node was injected mid-run

    @property
    def ok(self) -> bool:
        return self.status == "completed"


@dataclass(eq=False, repr=False)
class _FlowAdmission(dict):
    """The CLI passes admission state alongside the shared executor reference."""

    deadline: float | None
    replacements: dict[UUID, UUID]
    settled_inputs_for: UUID | None = None
    invoke: Callable[[Operation], Awaitable[None]] | None = None
    deferred: set[UUID] = field(default_factory=set, init=False)


class DependencyAwareExecutor:
    """Executes operation graphs with dependency management and context inheritance."""

    def __init__(
        self,
        session: "Session",
        graph: "Graph",
        context: dict[str, Any] | None = None,
        max_concurrent: int = 5,
        verbose: bool = False,
        default_branch: "Branch" = None,
        alcall_params: AlcallParams | None = None,
        executor_ref: dict[str, Any] | None = None,
        on_branch_created: Callable[[Any], None] | None = None,
        needs_all_success: bool = False,
        merge_response_context: bool = True,
        on_operation_starting: Callable[[Operation], Awaitable[None]] | None = None,
        on_operation_ended: Callable[[Operation], Awaitable[None]] | None = None,
    ):
        """*needs_all_success* starts an operation only when every operation it depends on
        completed; one whose dependency failed, was cancelled or was skipped is skipped with
        reason ``upstream_failed``. Without it an operation runs on any open incoming path.
        *merge_response_context* False keeps a completed operation's ``response["context"]``
        out of the shared context. *on_operation_starting* is awaited for each operation
        about to be invoked, and *on_operation_ended* for each operation this executor ran or
        skipped, after its outcome is set and before any dependent is released. An exception
        from either stops the flow: the flow raises it as itself, and the operation is left
        unsettled, so no operation that depends on it is released.
        """
        self.session = session
        self.graph = graph
        self.context: Note = Note(**(context or {}))
        self.max_concurrent = max_concurrent
        self.verbose = verbose
        self._alcall = alcall_params or AlcallParams()
        self._default_branch = default_branch
        self.on_progress = None
        # Cached once per executor: does the installed on_progress callback
        # accept the name_is_fallback provenance kwarg? None = not yet probed.
        self._on_progress_accepts_fallback: bool | None = None
        # Persistence-only seam: invoked with every branch cloned during
        # pre-allocation, so a caller can wire persistence onto branches that
        # didn't exist when it set up the session's initial ones.
        self._on_branch_created = on_branch_created
        self._needs_all_success = needs_all_success
        self._merge_response_context = merge_response_context
        self._on_operation_starting = on_operation_starting
        self._on_operation_ended = on_operation_ended
        # Operations whose on_operation_ended hook has been awaited, so a failure in the
        # hook itself never awaits it a second time.
        self._ended_hooked: set[Any] = set()
        self.results = {}
        self.completion_events = {}
        self.operation_branches = {}
        self.skipped_operations = set()
        # Distinct from skipped_operations: an op whose invoke() raised, kept
        # separate from completed_operations (which still includes it, for
        # back-compat -- a FAILED op still produced an (error) result) so a
        # caller can tell a dead node from a genuine completion without
        # inspecting every result value by hand.
        self.failed_operations = set()
        # Operations that were already FAILED when execution began must not
        # open dependency paths or contribute their restored error payloads.
        self._preterminal_failed_operations = set()
        # Gate-reject bookkeeping (see the module-level contract comment).
        # ``_gate_rejections``: op_id of a rejecting or failed gate -> the
        # reason payload to attribute to anything downstream of it.
        # ``_skip_reasons``: op_id of any node this executor decided to skip
        # because of a (possibly transitive) upstream gate reject -> the same
        # payload, so a grandchild inherits the original gate's identity
        # rather than just "my parent was skipped".
        self._gate_rejections: dict[Any, dict[str, Any]] = {}
        self._skip_reasons: dict[Any, dict[str, Any]] = {}
        # op_id of a node skipped because every path into it ran through a
        # failed operation -> the failed operations it traces back to, as
        # ``{"id", "name"}`` rows. Dependents inherit the rows, like
        # ``_skip_reasons``.
        self._failure_skip_origins: dict[Any, list[dict[str, str]]] = {}
        # emitter op id -> the escalation retry that stands in for it on every
        # downstream edge (ReactiveExecutor only; always empty otherwise). A
        # dependent's incoming edge is resolved once, up front, so a retry
        # spliced in later needs this to redirect that already-captured edge
        # onto the node that actually produced the result.
        self._admission = executor_ref if isinstance(executor_ref, _FlowAdmission) else None
        self._escalation_replacement: dict[Any, Any] = (
            dict(self._admission.replacements) if self._admission is not None else {}
        )
        self._op_start_times = {}
        # Identity bookkeeping so every started operation gets exactly one
        # terminal on_progress signal, whichever exit path it takes.
        self._started_ops: set = set()
        self._terminal_emitted: set = set()
        # Operations announced as queued, by id. Anything in here is owed a
        # terminal signal, whether or not execution ever reached it.
        self._queued_announced: dict[Any, Operation] = {}
        self._pause_event: ConcurrencyEvent | None = None
        # Fire-and-forget flow signal tasks, retained until each finishes so a
        # weakly referenced task can't disappear before it runs.
        self._signal_tasks: set[asyncio.Task[Any]] = set()
        # AnyIO task group backing the current run, if any — lets
        # _emit_best_effort() schedule through anyio (Trio-safe) instead of
        # the asyncio-only loop.create_task() fallback.
        self._tg: Any = None
        # While a Session of lionagi 2 runs this: its flow, which keeps the record, the
        # operations whose results each operation was given, and the lock of each Branch in use.
        self._flow: Any = None
        self._given: dict[Any, list[str]] = {}
        self._branch_locks: dict[Any, Lock] = {}
        # Set synchronously so a control poller can reach pause()/resume() the
        # instant execute() starts.
        if executor_ref is not None:
            executor_ref["executor"] = self
        for node in graph.internal_nodes.values():
            if isinstance(node, Operation):
                self.completion_events[node.id] = ConcurrencyEvent()

                # If operation is already completed, mark it and store results
                if node.execution.status == EventStatus.COMPLETED:
                    self.completion_events[node.id].set()
                    if hasattr(node, "response"):
                        self.results[node.id] = node.response

    async def execute(self) -> dict[str, Any]:
        if not self.graph.is_acyclic():
            raise OperationError("Graph must be acyclic for flow execution")

        self._validate_edge_conditions()
        await self._preallocate_all_branches()

        capacity = self.max_concurrent if self.max_concurrent is not None else UNLIMITED_CONCURRENCY
        limiter = CapacityLimiter(capacity)

        nodes = [n for n in self.graph.internal_nodes.values() if isinstance(n, Operation)]
        for node in nodes:
            self._announce_queued(node)
        try:
            async with create_task_group() as tg:
                self._tg = tg
                try:
                    await self._alcall(nodes, self._execute_operation, limiter=limiter)
                finally:
                    self._tg = None
        except (get_cancelled_exc_class(), KeyboardInterrupt, SystemExit):
            # Any entry point that announces must also sweep. Announcing is
            # structural -- one helper, called from every path -- but this
            # sweep is hand-placed per entry point, so a new path gets the
            # announce for free and the settle only if someone remembers.
            # Without it, an announced operation stays queued forever.
            self._cancel_announced_unfinished()
            raise
        except BaseExceptionGroup as group:
            # A refused write is the one operation failure a flow raises (ADR-0128 D6), and a
            # hook's failure stops it too; either is raised as itself, with its own cause,
            # rather than inside the task groups' wrapping. This path also sweeps: a sibling
            # held behind the limiter never reaches its own terminal, so without the sweep it
            # keeps "queued" as its last signal.
            stopping = _stopping_error(group)
            if stopping is None:
                raise
            self._cancel_announced_unfinished()
            raise stopping from stopping.__cause__

        completed_ops = self._completed_operation_ids()

        result = {
            "completed_operations": completed_ops,
            "operation_results": self.results,
            "final_context": self.context.content,
            "skipped_operations": list(self.skipped_operations),
            "failed_operations": list(self.failed_operations),
            "operation_branches": self._operation_branch_ids(),
            **self._gate_result_fields(),
        }

        self._validate_execution_results(result)

        return result

    def _completed_operation_ids(self) -> list[Any]:
        excluded = self.skipped_operations | self._preterminal_failed_operations
        return [op_id for op_id in self.results if op_id not in excluded]

    def _outline(self) -> dict[str, list[str]]:
        """The operations that completed, failed and were skipped, by name: what a flow's record ends with."""
        completed = set(self._completed_operation_ids()) - self.failed_operations
        ended = (
            ("completed", completed),
            ("failed", self.failed_operations),
            ("skipped", self.skipped_operations),
        )
        nodes = [n for n in self.graph.internal_nodes.values() if isinstance(n, Operation)]
        return {
            how: [str(self._display_name(node)[0]) for node in nodes if node.id in ids]
            for how, ids in ended
        }

    def _gate_result_fields(self) -> dict[str, Any]:
        """``gate_rejected_operations``: gates that rejected, failed or were cancelled.
        ``gate_short_circuited_operations``: nodes skipped
        (directly or transitively) as a consequence -- a subset of
        ``skipped_operations``. Both empty when no gate ever rejected, so a
        caller checking ``bool(result["gate_rejected_operations"])`` sees no
        change for flows with no gate nodes."""
        return {
            "gate_rejected_operations": [str(op_id) for op_id in self._gate_rejections],
            "gate_short_circuited_operations": [
                str(op_id) for op_id in self._skip_reasons if op_id in self.skipped_operations
            ],
        }

    def _refuse_inherit_context_off_primary_branch(self) -> None:
        """Refuse an operation whose explicit branch would drop its inherited conversation.

        Pre-allocation reuses an explicit ``branch_id`` as is and never marks it for
        inheritance, so ``inherit_context`` on any branch other than the primary
        dependency's would run without the history it asked for (ADR-0023 Amendment 2).
        On the primary dependency's own branch the conversation is already shared. A
        primary dependency with no ``branch_id`` counts as another branch. An operation
        with no primary dependency has nothing to inherit and is not refused.
        """

        def label(operation: Operation) -> str:
            name, is_fallback = self._display_name(operation)
            return str(operation.id) if is_fallback else f"{name} ({operation.id})"

        nodes = self.graph.internal_nodes
        refused: list[str] = []
        for node in nodes.values():
            if not isinstance(node, Operation) or not node.branch_id:
                continue
            if not node.metadata.get("inherit_context"):
                continue
            primary_id = node.metadata.get("primary_dependency")
            if primary_id is None:
                continue
            primary = nodes.get(primary_id, None)
            if not isinstance(primary, Operation):
                primary = None
            primary_branch = primary.branch_id if primary is not None else None
            if primary_branch is not None and str(primary_branch) == str(node.branch_id):
                continue
            primary_label = label(primary) if primary is not None else str(primary_id)
            refused.append(
                f"operation {label(node)} on branch {node.branch_id}, primary dependency "
                f"{primary_label} on branch {primary_branch}"
            )
        if refused:
            raise OperationError(
                "inherit_context is not honoured on an explicit branch other than the "
                "primary dependency's: "
                + "; ".join(refused)
                + ". Drop the operation's branch to run on a clone that inherits the "
                "conversation, or give it the primary dependency's branch to share it."
            )

    async def _preallocate_all_branches(self):
        """Pre-allocate branches to eliminate runtime locking."""
        self._refuse_inherit_context_off_primary_branch()
        operations_needing_branches = []
        roots = []
        for node in self.graph.internal_nodes.values():
            if not isinstance(node, Operation):
                continue

            if node.branch_id:
                try:
                    branch = self.session.branches[node.branch_id]
                    self.operation_branches[node.id] = branch
                except Exception:
                    logger.debug(
                        "Branch %s not found in session for node %s; "
                        "will be assigned during execution.",
                        node.branch_id,
                        node.id,
                    )
                continue

            predecessors = self._get_predecessors(node)
            if predecessors or node.metadata.get("inherit_context"):
                operations_needing_branches.append(node)
            else:
                roots.append(node)

        # Two or more that can run at the same time each get a clone (ADR-0145 Amendment 3).
        if self._flow is not None and len(roots) > 1 and self.max_concurrent != 1:
            operations_needing_branches[:0] = roots

        if not operations_needing_branches:
            return

        # Clone the Branch the flow was given, the one its root operations run on.
        base = self._default_branch or self.session.default_branch
        async with self.session.branches.async_lock:
            for operation in operations_needing_branches:
                branch_clone = base.clone(sender=self.session.id)
                self.operation_branches[operation.id] = branch_clone
                try:
                    if hasattr(branch_clone, "id"):
                        branch_id = branch_clone.id
                        if isinstance(branch_id, str | UUID) or (
                            hasattr(branch_id, "__str__") and not hasattr(branch_id, "_mock_name")
                        ):
                            # Full session wiring (owner marker, observer,
                            # exchange), not a bare Pile insert that would
                            # leave the clone claimable by another session.
                            self.session.include_branches(branch_clone)
                except Exception:
                    logger.debug("Skipping branch clone registration (likely mock in test).")

                if self._on_branch_created is not None:
                    self._on_branch_created(branch_clone)

                if operation.metadata.get("inherit_context"):
                    branch_clone.metadata = branch_clone.metadata or {}
                    branch_clone.metadata["pending_context_inheritance"] = True
                    branch_clone.metadata["inherit_from_operation"] = operation.metadata.get(
                        "primary_dependency"
                    )

        if self.verbose:
            logger.debug("Pre-allocated %d branches", len(operations_needing_branches))

    def _get_predecessors(self, operation: Operation) -> tuple[Any, ...]:
        """Return a cached, immutable predecessor tuple for executor-internal
        use. Delegates to Graph's own memoized accessor, invalidated by
        Graph's own mutators, so this always reflects current topology."""
        return self.graph.get_predecessors_cached(operation)

    async def _branch_turn(self, operation: Operation) -> Lock | None:
        """The turn of an operation on its Branch, which the caller gives back: the operations of a flow on
        one Branch run one at a time (ADR-0145 Amendment 3). None in a 1.x flow, where they do not."""
        if self._flow is None:
            return None
        branch = (
            self.operation_branches.get(operation.id)
            or self._default_branch
            or self.session.default_branch
        )
        lock = self._branch_locks.setdefault(branch.id, Lock())
        await lock.acquire()
        return lock

    def _step(self, operation: Operation, branch: Any) -> Any:
        """The operation as a step of the flow's record, where the Session keeps one."""
        if self._flow is None:
            return contextlib.nullcontext()
        name = str(self._display_name(operation)[0])
        return self._flow.operation(branch, name, self._given.get(operation.id, []))

    def _placement_change_warning(self) -> str | None:
        """The ``FutureWarning`` text for a graph that lionagi 2.0.0 places differently, or None.

        ADR-0145 Amendment 3. Decided from the graph and ``max_concurrent`` alone, before any
        operation starts, so the same graph and arguments give the same answer on every run.
        A root operation has no predecessor, no ``branch_id`` and no ``inherit_context``; two
        operations can run at the same time when neither precedes the other. Operations are
        grouped by the Branch they run on: the one their ``branch_id`` names, and the flow's
        Branch for a sole root operation, which 2.0.0 keeps there.
        """
        if self.max_concurrent == 1:
            return None
        operations = [n for n in self.graph.internal_nodes.values() if isinstance(n, Operation)]
        roots = [
            op
            for op in operations
            if not op.branch_id
            and not op.metadata.get("inherit_context")
            and not self._get_predecessors(op)
        ]
        named: dict[str, list[Operation]] = {}
        for op in operations:
            if op.branch_id:
                named.setdefault(str(op.branch_id), []).append(op)
        flow_branch = self._default_branch or self.session.default_branch
        if len(roots) == 1 and flow_branch is not None:
            named.setdefault(str(flow_branch.id), []).append(roots[0])
        ancestors: dict[Any, set[Any]] = {}

        def ancestors_of(op: Operation) -> set[Any]:
            found = ancestors.get(op.id)
            if found is None:
                found = set()
                pending = list(self._get_predecessors(op))
                while pending:
                    node = pending.pop()
                    if node.id not in found:
                        found.add(node.id)
                        pending.extend(self._get_predecessors(node))
                ancestors[op.id] = found
            return found

        shared = any(
            first.id not in ancestors_of(second) and second.id not in ancestors_of(first)
            for group in named.values()
            for index, first in enumerate(group)
            for second in group[index + 1 :]
        )
        parts = []
        if len(roots) > 1:
            parts.append(_CLONED_ROOTS_WARNING)
        if shared:
            parts.append(_SHARED_BRANCH_WARNING)
        if not parts:
            return None
        return " ".join((*parts, _PLACEMENT_FIX))

    def _operation_branch_ids(self) -> dict[Any, Any]:
        """Each started operation's ID mapped to the ID of the Branch it ran on."""
        return {
            op_id: branch.id
            for op_id, branch in self.operation_branches.items()
            if op_id in self._started_ops
        }

    def pause(self) -> None:
        """Install a pause gate at the next operation boundary; idempotent."""
        if self._pause_event is None:
            self._pause_event = ConcurrencyEvent()

    def resume(self) -> None:
        """Release the pause gate; idempotent. A later pause() installs a fresh event."""
        if self._pause_event is not None:
            self._pause_event.set()
            self._pause_event = None

    def _emit_best_effort(self, factory: Callable[[], "Signal"]) -> None:
        """Build and schedule a fire-and-forget flow signal on the session
        bus. `factory` (not a pre-built signal) keeps construction inside
        this failure-isolation boundary; every failure mode is logged and
        never changes the caller's outcome — delivery is best-effort."""
        try:
            sig = factory()
        except Exception as e:  # noqa: BLE001
            logger.warning("flow signal construction failed: %s", e)
            return

        async def _emit() -> None:
            try:
                await self.session.emit(sig)
            except Exception as e:  # noqa: BLE001
                logger.warning("flow signal emission failed for %s: %s", type(sig).__name__, e)

        if self._tg is not None:
            # A flow run is in progress: schedule through its anyio task
            # group, which works under both asyncio and Trio (the raw
            # asyncio loop below only ever runs under asyncio).
            try:
                self._tg.start_soon(_emit)
            except Exception as e:  # noqa: BLE001
                logger.warning("flow signal scheduling failed for %s: %s", type(sig).__name__, e)
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no running loop — tests / sync contexts, not a failure

        coro = _emit()
        try:
            task = loop.create_task(coro)
        except Exception as e:  # noqa: BLE001
            coro.close()
            logger.warning("flow signal scheduling failed for %s: %s", type(sig).__name__, e)
            return

        self._signal_tasks.add(task)
        task.add_done_callback(self._signal_tasks.discard)

    def _emit_paused(self, operation: Operation) -> None:
        """Fire-and-forget NodePaused onto the session bus."""

        def _factory() -> "Signal":
            from lionagi.session.signal import NodePaused  # noqa: PLC0415

            op_id = str(operation.id)
            name, _ = self._display_name(operation)
            return NodePaused(op_id=op_id, name=name)

        self._emit_best_effort(_factory)

    def _display_name(self, operation: Operation) -> tuple[str, bool]:
        """Resolve a lifecycle-signal display name before a branch is bound:
        an explicit ``display_name`` or authored ``reference_id`` if the caller
        set one, else the op_id's own 8-char prefix as a last resort. Returns
        ``(name, is_fallback)`` so callers know whether the name is genuine
        without re-deriving it from string equality against the op_id prefix (a
        real name can coincide with that prefix by chance).
        """
        display_name = operation.metadata.get("display_name")
        if display_name is not None:
            return display_name, False
        ref_id = operation.metadata.get("reference_id")
        if ref_id is not None:
            return ref_id, False
        return str(operation.id)[:8], True

    def _branch_display_name(self, operation: Operation, branch: Any) -> tuple[str, bool]:
        """Resolve a lifecycle-signal display name once a branch is bound:
        the branch's own name if one was ever assigned (even by a hook that
        runs after queue-time), else the same fallback as ``_display_name``.
        Returns ``(name, is_fallback)``.
        """
        branch_name = getattr(branch, "name", None)
        if branch_name:
            return branch_name, False
        return self._display_name(operation)

    def _emit_progress(
        self, op_id: str, name: str, status: str, elapsed: float, name_is_fallback: bool
    ) -> None:
        """Invoke ``self.on_progress`` with the name-provenance bit, if the
        installed callback accepts it. Older callbacks (only 4 positional
        params, no ``**kwargs``) get the original call shape so they keep
        working unchanged; the provenance bit is additive, not required.
        """
        if not self.on_progress:
            return
        if self._on_progress_accepts_fallback is None:
            try:
                params = inspect.signature(self.on_progress).parameters.values()
                self._on_progress_accepts_fallback = any(
                    p.name == "name_is_fallback" or p.kind is inspect.Parameter.VAR_KEYWORD
                    for p in params
                )
            except (TypeError, ValueError):
                self._on_progress_accepts_fallback = False
        if self._on_progress_accepts_fallback:
            self.on_progress(op_id, name, status, elapsed, name_is_fallback=name_is_fallback)
        else:
            self.on_progress(op_id, name, status, elapsed)

    def _emit_terminal_once(
        self,
        operation: Operation,
        branch_name: str,
        status: str,
        elapsed: float,
        name_is_fallback: bool,
    ) -> None:
        """Emit a terminal on_progress signal for `operation` at most once.

        Every call site that reaches a terminal outcome (completed, failed,
        skipped, cancelled, or an unexpected flow-level error) goes through
        here, so a race between two exit paths for the same operation can
        never announce two terminal signals for one identity.
        """
        if operation.id in self._terminal_emitted:
            return
        self._terminal_emitted.add(operation.id)
        self._emit_progress(str(operation.id), branch_name, status, elapsed, name_is_fallback)

    def _announce_queued(self, operation: Operation) -> None:
        """Announce an operation as queued, and record that it was announced.

        The record is what makes cancellation settleable. A node's terminal
        signal is otherwise emitted by the per-operation handlers, which only
        run for nodes execution actually reached; a run cancelled before a
        node's task exists reaches none of them, and the node holds "queued"
        for the rest of the run. Recording the announcement means the owed
        terminals can be derived from what the watcher was told, rather than
        from how far execution happened to get.
        """
        self._queued_announced[operation.id] = operation
        if self.on_progress:
            name, name_is_fallback = self._display_name(operation)
            self._emit_progress(str(operation.id), name, "queued", 0.0, name_is_fallback)

    def _cancel_announced_unfinished(self) -> None:
        """Settle every announced operation that never reached a terminal.

        Deliberately keyed on the announced set rather than on execution
        state, so it does not need to know which of the entry paths a
        cancellation interrupted -- before the task group, between task
        creations, or inside an operation. Anything already terminal is left
        alone, since _emit_abandoned_terminal is a no-op for those.

        The invariant callers owe: any entry point that announces must also
        sweep. Announcing goes through one helper, so a new path picks it up
        for free; the sweep is placed by hand at each entry point's
        cancellation path, so a new path that forgets strands whatever it
        announced in `queued`.
        """
        for operation in list(self._queued_announced.values()):
            self._emit_abandoned_terminal(operation, "cancelled", require_started=False)

    def _emit_abandoned_terminal(
        self, operation: Operation, status: str = "failed", *, require_started: bool = True
    ) -> None:
        """Safety net for an operation that bypassed normal terminals.

        Cancellation and unexpected errors retain their distinct outcome;
        no-op if the operation already emitted a terminal.

        ``require_started`` guards the unexpected-error path, where announcing
        a failure for an operation that never ran would invent an outcome.
        Cancellation passes it False: an operation waiting on dependencies, on
        a pause gate, or on the capacity limiter has not started, and the graph
        the caller is watching already lists it. Left out, it holds whatever it
        last showed for the rest of the run -- and an operation cancelled while
        paused was announced as paused, so that is a node reporting a live
        state it is no longer in.
        """
        if require_started and operation.id not in self._started_ops:
            return
        if operation.id in self._terminal_emitted:
            return
        import time as _time

        branch = self.operation_branches.get(operation.id, self.session.default_branch)
        branch_name, name_is_fallback = self._branch_display_name(operation, branch)
        now = _time.monotonic()
        elapsed = now - self._op_start_times.get(operation.id, now)
        self._emit_terminal_once(operation, branch_name, status, elapsed, name_is_fallback)

    def _restored_failure_origins(self, operation: Operation) -> list[dict[str, str]]:
        """The failed operations a node restored already ``SKIPPED`` traced back to.

        Read from the ``skip_reason_failed_operations`` its skip left in its metadata, as
        ``{"id", "name"}`` rows; empty for a node skipped for any other reason.
        """
        failed_ids = operation.metadata.get("skip_reason_failed_operations") or ()
        nodes = {str(node_id): node for node_id, node in self.graph.internal_nodes.items()}
        origins: list[dict[str, str]] = []
        for failed_id in failed_ids:
            node = nodes.get(str(failed_id))
            name = self._display_name(node)[0] if isinstance(node, Operation) else str(failed_id)
            origin = {"id": str(failed_id), "name": name}
            if origin not in origins:
                origins.append(origin)
        return origins

    def _restored_gate_reason(self, operation: Operation) -> dict[str, Any] | None:
        """The gate veto a node restored already ``SKIPPED`` carried.

        Read from the ``skip_reason_*`` keys its skip left in its metadata, the reason code
        it recorded kept; None for a node skipped for any other reason, which names no gate.
        """
        metadata = operation.metadata
        if "skip_reason_gate_id" not in metadata:
            return None
        return {
            "reason_code": metadata.get("skip_reason_code") or SKIP_REASON_UPSTREAM_GATE_REJECT,
            "gate_id": metadata.get("skip_reason_gate_id"),
            "gate_name": metadata.get("skip_reason_gate_name"),
        }

    def _defer_if_expired(self, operation: Operation) -> bool:
        """End the queued attempt, leaving the assignment pending for resume."""
        admission = self._admission
        if (
            admission is None
            or admission.deadline is None
            or anyio.current_time() < admission.deadline
        ):
            return False
        admission.deferred.add(operation.id)
        self._emit_abandoned_terminal(operation, "cancelled", require_started=False)
        return True

    async def _execute_operation(self, operation: Operation, limiter: CapacityLimiter):
        if operation.execution.status in Event._TERMINAL_STATUSES:
            if operation.execution.status == EventStatus.FAILED:
                self.failed_operations.add(operation.id)
                self._preterminal_failed_operations.add(operation.id)
            elif operation.execution.status == EventStatus.SKIPPED:
                # Restored already skipped, it opens no path, as a node skipped in this
                # run does, and a dependent it leaves with none names the failed
                # operations its skip traced back to.
                self.skipped_operations.add(operation.id)
                origins = self._restored_failure_origins(operation)
                if origins:
                    self._failure_skip_origins[operation.id] = origins
                # A node a rejected gate skipped keeps that veto on every path through
                # it, as in the run that skipped it, and its dependents name the same gate.
                gate_reason = self._restored_gate_reason(operation)
                if gate_reason is not None:
                    self._skip_reasons[operation.id] = gate_reason
            elif operation.execution.status == EventStatus.COMPLETED and operation.metadata.get(
                "is_gate"
            ):
                # A gate restored completed with a REJECT verdict vetoes its dependents
                # as it did when it ran.
                self._record_gate_verdict(operation)
            if self.verbose:
                logger.debug(
                    "Skipping %s operation: %s",
                    operation.execution.status.value,
                    str(operation.id)[:8],
                )
            if operation.id not in self.results and operation.response is not None:
                self.results[operation.id] = operation.response

            # Every node is announced "queued" before execution begins, so an
            # operation that is already terminal on arrival has to be answered
            # here. Returning without a terminal leaves it announced and never
            # resolved, which reads as work still pending rather than work
            # already done -- the misreading a resumed run produces for every
            # operation an earlier attempt finished.
            announce_status = _PRETERMINAL_ANNOUNCE_STATUS.get(operation.execution.status)
            if announce_status is not None:
                branch = self.operation_branches.get(operation.id, self.session.default_branch)
                branch_name, name_is_fallback = self._branch_display_name(operation, branch)
                self._emit_terminal_once(
                    operation, branch_name, announce_status, 0.0, name_is_fallback
                )

            self._finish_operation(operation)
            return

        settle, turn = True, None
        try:
            # A separate synthesis pass has only settled inputs. Resolve its gate veto
            # before deciding whether the deadline withheld an invocation (ADR-0069 A3).
            settled = (
                self._admission is not None and self._admission.settled_inputs_for == operation.id
            )
            if not settled and self._defer_if_expired(operation):
                return
            should_execute = await self._check_edge_conditions(operation)
            if (should_execute or not settled) and self._defer_if_expired(operation):
                return

            if not should_execute:
                operation.execution.status = EventStatus.SKIPPED
                self.skipped_operations.add(operation.id)

                gate_reason = self._skip_reasons.get(operation.id)
                if gate_reason is not None:
                    # Visible, not silently absent: the metadata is there for
                    # any caller walking `graph.internal_nodes`, and the same
                    # payload lands in operation_results so it shows up
                    # wherever a completed operation's result would.
                    operation.metadata["skip_reason_code"] = gate_reason["reason_code"]
                    operation.metadata["skip_reason_gate_id"] = gate_reason["gate_id"]
                    operation.metadata["skip_reason_gate_name"] = gate_reason["gate_name"]
                    self.results[operation.id] = {
                        "skipped": True,
                        "reason_code": gate_reason["reason_code"],
                        "gate_id": gate_reason["gate_id"],
                        "gate_name": gate_reason["gate_name"],
                    }
                elif (failed_origins := self._failure_skip_origins.get(operation.id)) is not None:
                    operation.metadata["skip_reason_code"] = SKIP_REASON_UPSTREAM_FAILED
                    operation.metadata["skip_reason_failed_operations"] = [
                        origin["id"] for origin in failed_origins
                    ]
                    self.results[operation.id] = {
                        "skipped": True,
                        "reason_code": SKIP_REASON_UPSTREAM_FAILED,
                        "failed_operations": [dict(origin) for origin in failed_origins],
                    }

                if self.verbose:
                    logger.debug(
                        "Skipping operation due to edge conditions: %s",
                        str(operation.id)[:8],
                    )

                branch = self.operation_branches.get(operation.id, self.session.default_branch)
                branch_name, name_is_fallback = self._branch_display_name(operation, branch)
                self._emit_terminal_once(operation, branch_name, "skipped", 0.0, name_is_fallback)
                await self._operation_ended(operation)

                return

            await self._wait_for_dependencies(operation)
            turn = await self._branch_turn(operation)

            # Soft pause at the operation boundary: ops already past this point
            # (inside the limiter) run to completion; nothing new starts while
            # a gate is installed. Each loop iteration binds a distinct gate
            # instance, so a resume followed by a fresh pause re-emits and
            # re-waits correctly.
            while (gate := self._pause_event) is not None:
                if self._defer_if_expired(operation):
                    return
                self._emit_paused(operation)
                if self._admission is None or self._admission.deadline is None:
                    await gate.wait()
                else:
                    # Expiry wakes this waiter only. An invocation holds no deadline scope.
                    with anyio.CancelScope(deadline=self._admission.deadline):
                        await gate.wait()

            async with limiter:
                if self._defer_if_expired(operation):
                    return
                self._prepare_operation(operation)

                branch = self.operation_branches.get(operation.id, self.session.default_branch)
                branch_name, name_is_fallback = self._branch_display_name(operation, branch)
                operation._branch = branch

                # The hook can suspend past the deadline. Announce only an admitted call.
                if self._on_operation_starting is not None:
                    try:
                        await self._on_operation_starting(operation)
                    except Exception as exc:
                        raise _HookError(exc) from exc
                if self._defer_if_expired(operation):
                    return

                import time as _time

                self._op_start_times[operation.id] = _time.monotonic()
                self._started_ops.add(operation.id)

                self._emit_progress(str(operation.id), branch_name, "started", 0, name_is_fallback)
                if self.verbose:
                    logger.debug("Executing operation: %s", branch_name)

                # A steer can arrive during the hook or in the started callback itself.
                self._render_pending_operator_steers(operation)
                if self._admission is not None and self._admission.invoke is not None:
                    if self._defer_if_expired(operation):
                        return
                    await self._admission.invoke(operation)
                else:
                    async with self._step(operation, branch):
                        await operation.invoke()

                elapsed = _time.monotonic() - self._op_start_times.get(
                    operation.id, _time.monotonic()
                )

                if operation.execution.status == EventStatus.COMPLETED:
                    self.results[operation.id] = operation.response

                    # Deep-merge operation context into flow workspace to preserve nested keys.
                    if (
                        self._merge_response_context
                        and isinstance(operation.response, dict)
                        and "context" in operation.response
                    ):
                        from lionagi.libs.nested import deep_update

                        response_context = operation.response["context"]
                        if not isinstance(response_context, Mapping):
                            error = TypeError(
                                f"Operation {branch_name} response['context'] must be a Mapping, "
                                f"got {type(response_context).__name__}."
                            )
                            operation.execution.status = EventStatus.FAILED
                            operation.execution.error = error
                            self.results[operation.id] = {"error": str(error)}
                            self.failed_operations.add(operation.id)
                            self._emit_terminal_once(
                                operation, branch_name, "failed", elapsed, name_is_fallback
                            )
                            if self.verbose:
                                logger.error(
                                    "Operation %s failed (%.1fs): %s",
                                    branch_name,
                                    elapsed,
                                    error,
                                )
                            await self._operation_ended(operation)
                            return

                        deep_update(self.context.content, dict(response_context))

                    self._emit_terminal_once(
                        operation, branch_name, "completed", elapsed, name_is_fallback
                    )
                    if self.verbose:
                        logger.debug("Completed operation: %s (%.1fs)", branch_name, elapsed)

                    if operation.metadata.get("is_gate"):
                        self._record_gate_verdict(operation)

                elif operation.execution.status == EventStatus.FAILED:
                    error = operation.execution.error
                    if isinstance(error, _ResultKeptError):
                        self.results[operation.id] = error.result
                    else:
                        self.results[operation.id] = {"error": str(error)}
                    self.failed_operations.add(operation.id)
                    self._emit_terminal_once(
                        operation, branch_name, "failed", elapsed, name_is_fallback
                    )
                    if self.verbose:
                        logger.error(
                            "Operation %s failed (%.1fs): %s",
                            branch_name,
                            elapsed,
                            operation.execution.error,
                        )
                    refusal = _store_failure(operation.execution.error)
                    if refusal is not None:
                        # A write the store refused in compatibility mode, or did not take, stops the
                        # flow rather than failing one operation (ADR-0128 D6, ADR-0159 D7): nothing
                        # more is scheduled. The operation's error can hold it inside a group beside
                        # another failure.
                        raise refusal

                elif operation.execution.status == EventStatus.CANCELLED:
                    self._emit_terminal_once(
                        operation, branch_name, "cancelled", elapsed, name_is_fallback
                    )

                await self._operation_ended(operation)

        except (get_cancelled_exc_class(), KeyboardInterrupt, SystemExit):
            # Cancellation (task-group teardown, timeout, abandonment) skips
            # the normal completed/failed paths above; emit the terminal
            # this started operation is still owed so it never renders as
            # perpetually running.
            if operation.execution.status not in Event._TERMINAL_STATUSES:
                operation.execution.status = EventStatus.CANCELLED
            self._emit_abandoned_terminal(operation, "cancelled", require_started=False)
            raise

        except _HookError:
            settle = False
            raise

        except Exception as e:
            refusal = _store_failure(e)
            if refusal is not None:
                raise refusal  # noqa: B904 -- raised as found, keeping its own cause
            # Defensive net for unexpected flow-level errors; invoke() already handles FAILED status.
            if operation.id not in self.results:
                self.results[operation.id] = {"error": str(e)}
            self.failed_operations.add(operation.id)

            if self.verbose:
                logger.error("Operation %s failed: %s", str(operation.id)[:8], e)

            self._emit_abandoned_terminal(operation)
            try:
                await self._operation_ended(operation)
            except _HookError:
                settle = False
                raise

        finally:
            # A hook's failure stops the flow, and its operation is not settled: settling it
            # would release the operations that depend on it.
            if settle:
                self._finish_operation(operation)
            if turn is not None:
                turn.release()

    async def _operation_ended(self, operation: Operation) -> None:
        """Await ``on_operation_ended`` for *operation*, once, before its dependents wake."""
        if self._on_operation_ended is None or operation.id in self._ended_hooked:
            return
        self._ended_hooked.add(operation.id)
        try:
            await self._on_operation_ended(operation)
        except Exception as exc:
            raise _HookError(exc) from exc

    def _finish_operation(self, operation: Operation) -> None:
        # Publish the veto before waking dependents on another incoming path.
        if operation.metadata.get("is_gate") and (
            operation.execution.status in (EventStatus.FAILED, EventStatus.CANCELLED)
            or operation.id in self.failed_operations
        ):
            self._record_gate_rejection(operation)
        self.completion_events[operation.id].set()

    def _record_gate_verdict(self, operation: Operation) -> None:
        """Called on a completed ``is_gate`` operation; records a REJECT
        verdict (see the gate-reject contract in docs/internals/core.md) so
        ``_check_edge_conditions`` can veto this gate's dependents."""
        result = operation.response
        if result is not None and not isinstance(result, str | int | float | bool):
            result = to_dict(result, recursive=True)
        if not isinstance(result, Mapping):
            return

        verdict = result.get(GATE_VERDICT_KEY)
        if not isinstance(verdict, str) or verdict.strip().lower() != GATE_VERDICT_REJECT:
            return

        reason_code = result.get(GATE_REASON_CODE_KEY)
        if isinstance(reason_code, str) and reason_code.strip():
            self._record_gate_rejection(operation, reason_code=reason_code.strip())
        else:
            self._record_gate_rejection(operation)

    def _record_gate_rejection(
        self, operation: Operation, *, reason_code: str = SKIP_REASON_UPSTREAM_GATE_REJECT
    ) -> None:
        display_name, _ = self._display_name(operation)
        self._gate_rejections[operation.id] = {
            "reason_code": reason_code,
            "gate_id": str(operation.id),
            "gate_name": display_name,
        }

    async def _check_edge_conditions(self, operation: Operation) -> bool:
        """Return True if at least one valid incoming path exists or no
        edges; False if all incoming edges failed. A transitive gate reject
        is an absolute veto on top of that (docs/internals/core.md), recorded
        in ``self._skip_reasons`` so it propagates to dependents via the
        existing `skipped_operations` check below. A predecessor that failed,
        in this run or restored already FAILED, opens no path; when that
        leaves the node with none, the failed operations are recorded in
        ``self._failure_skip_origins`` and inherited by its dependents.

        With ``needs_all_success`` every predecessor must have succeeded: one that failed,
        was cancelled or was skipped skips the node, naming the failed (or cancelled)
        operations it traces back to.
        """
        # Snapshot before awaiting: iterating the live adjacency dict across
        # an await would raise RuntimeError if reactive injection attaches an
        # edge mid-wait. A dependency added after the snapshot is deferred
        # to the next check. The edge objects are resolved here too, not
        # per iteration: an escalation splice removes the emitter's original
        # edges while this coroutine waits on an earlier edge's head, and a
        # lookup of a removed id after that wait fails the dependent instead
        # of falling through to the replacement chain below.
        incoming_edges = tuple(
            self.graph.internal_edges[edge_id]
            for edge_id in self.graph.node_edge_mapping[operation.id]["in"]
        )
        if not incoming_edges:
            return True

        if operation.metadata.get("runs_on_any_outcome"):
            # A node marked so (a written graph's scope controller or a repaired item's loop
            # node, ADR-0069 Amendment 6 H4 and H5) waits for every predecessor to end and then
            # runs whatever each ended with, so it can report on them; no operation is marked
            # so unless its builder marks it.
            for edge in incoming_edges:
                if edge.head in self.completion_events:
                    await self.completion_events[edge.head].wait()
            return True

        has_valid_path = False
        # needs_all_success: set by a predecessor that failed, was cancelled or was skipped.
        blocked = False
        gate_reason: dict[str, Any] | None = None
        failed_origins: list[dict[str, str]] = []

        # Every incoming edge must be inspected before honoring a valid path:
        # the veto is "any incoming path through a rejected gate", not "the
        # first-listed valid edge wins" -- a node with a valid non-gate edge
        # listed before its rejected-gate edge must still be vetoed, so this
        # never exits early on `has_valid_path=True`.
        for edge in incoming_edges:
            head_id = edge.head
            if head_id in self.completion_events:
                await self.completion_events[head_id].wait()

            # An escalation retry can splice itself in as this edge's true
            # upstream while this coroutine was waiting above: splice_after
            # replaces the graph edge, but this loop already resolved `edge`
            # from the pre-splice snapshot, so `edge.head` still names the
            # escalated-away original. Follow the replacement chain (handles
            # repeated escalations of the same node) so the gate/skip
            # bookkeeping and condition evaluation below run against the node
            # that actually produced the result. Stop if the chain would
            # point back at `operation` itself: that means this edge *is*
            # the retry's own new link from the emitter it replaced, which
            # is a legitimate direct dependency, not a stale one -- resolving
            # it here would make the retry wait on its own completion event.
            while (
                head_id in self._escalation_replacement
                and self._escalation_replacement[head_id] != operation.id
            ):
                head_id = self._escalation_replacement[head_id]
                if head_id in self.completion_events:
                    await self.completion_events[head_id].wait()

            if self._admission is not None and head_id in self._admission.deferred:
                # There is no result to test. The caller rechecks admission after this wait.
                return False
            upstream_reason = self._skip_reasons.get(head_id) or self._gate_rejections.get(head_id)
            if upstream_reason is not None:
                gate_reason = gate_reason or upstream_reason
                continue

            head = self.graph.internal_nodes[head_id]
            if head_id in self.failed_operations or (
                self._needs_all_success and head.execution.status == EventStatus.CANCELLED
            ):
                # A failed operation opens no path, whether it failed in this
                # run or was restored already FAILED.
                origin = {"id": str(head_id), "name": self._display_name(head)[0]}
                if origin not in failed_origins:
                    failed_origins.append(origin)
                blocked = True
                continue

            if head_id in self.skipped_operations:
                for origin in self._failure_skip_origins.get(head_id, ()):
                    if origin not in failed_origins:
                        failed_origins.append(origin)
                blocked = True
                continue

            if has_valid_path:
                # Already know this node has a valid path; still scanning
                # remaining edges for a possible gate veto, so skip the
                # redundant condition evaluation.
                continue

            result_value = self.results.get(head_id)
            if result_value is not None and not isinstance(result_value, str | int | float | bool):
                result_value = to_dict(result_value, recursive=True)

            # apply() expects a plain dict (dict.get() semantics); pass Note.content not the Note itself.
            ctx = {"result": result_value, "context": self.context.content}

            if await edge.check_condition(ctx):
                has_valid_path = True

        if gate_reason is not None:
            self._skip_reasons[operation.id] = gate_reason
            return False

        if self._needs_all_success and blocked:
            self._failure_skip_origins[operation.id] = failed_origins
            return False

        if not has_valid_path and failed_origins:
            self._failure_skip_origins[operation.id] = failed_origins
        return has_valid_path

    async def _wait_for_dependencies(self, operation: Operation):
        """Wait for all dependencies to complete."""
        if operation.metadata.get("aggregation"):
            sources = operation.metadata.get("aggregation_sources", [])
            if self.verbose and sources:
                logger.debug(
                    "Aggregation %s waiting for %d sources",
                    str(operation.id)[:8],
                    len(sources),
                )

            # sources are strings from builder.py — convert back to UUID for completion_events lookup
            for source_id_str in sources:
                for op_id in self.completion_events.keys():
                    if str(op_id) == source_id_str:
                        await self.completion_events[op_id].wait()
                        break

        predecessors = self._get_predecessors(operation)
        for pred in predecessors:
            if self.verbose:
                logger.debug(
                    "Operation %s waiting for %s",
                    str(operation.id)[:8],
                    str(pred.id)[:8],
                )
            await self.completion_events[pred.id].wait()

    def _prepare_operation(self, operation: Operation):
        """Prepare operation with context and branch assignment."""
        _lift_instruct(operation)
        predecessors = self._get_predecessors(operation)
        if predecessors:
            pred_ctx = Note()
            given = self._given[operation.id] = []
            replacements = self._escalation_replacement
            for pred in predecessors:
                pred_id = pred.id
                seen_predecessors = {pred_id}
                while pred_id in replacements:
                    replacement_id = replacements[pred_id]
                    if (
                        replacement_id == operation.id
                        or replacement_id in seen_predecessors
                        or replacement_id not in self.graph.internal_nodes
                    ):
                        break
                    pred_id = replacement_id
                    seen_predecessors.add(pred_id)
                    pred = self.graph.internal_nodes[pred_id]

                if pred.id in self.skipped_operations or pred.id in self.failed_operations:
                    continue

                if pred.id in self.results:
                    given.append(str(self._display_name(pred)[0]))
                    result = self.results[pred.id]
                    if result is not None and not isinstance(result, str | int | float | bool):
                        result = to_dict(result, recursive=True)
                    pred_ctx[f"{str(pred.id)}_result"] = result

            pred_context = pred_ctx.content
            if "context" not in operation.parameters:
                operation.parameters["context"] = pred_context
            else:
                existing_context = operation.parameters["context"]
                if isinstance(existing_context, dict):
                    existing_context.update(pred_context)
                else:
                    operation.parameters["context"] = {
                        "original_context": existing_context,
                        **pred_context,
                    }

        if self.context:
            if "context" not in operation.parameters:
                operation.parameters["context"] = self.context.content.copy()
            else:
                existing_context = operation.parameters["context"]
                if isinstance(existing_context, dict):
                    existing_context.update(self.context.content)
                else:
                    operation.parameters["context"] = {
                        "original_context": existing_context,
                        **self.context.content,
                    }

        context = operation.parameters.get("context")
        if isinstance(context, dict):
            _render_operator_messages(operation, context)

        branch = self._resolve_branch_for_operation(operation)
        self.operation_branches[operation.id] = branch

    def _render_pending_operator_steers(self, operation: Operation) -> None:
        """Last-chance render, called immediately before the provider call —
        catches a steer landing in ``operator_messages`` after this
        operation's own ``_prepare_operation`` already ran (e.g. a
        control-plane poller appending mid-run)."""
        messages = self.context.content.get("operator_messages")
        if not messages:
            return
        if not any(isinstance(m, dict) and not m.get("rendered_into_op") for m in messages):
            return

        context = operation.parameters.get("context")
        if not isinstance(context, dict):
            context = {}
            operation.parameters["context"] = context
        context["operator_messages"] = messages
        _render_operator_messages(operation, context)

    def _resolve_branch_for_operation(self, operation: Operation) -> "Branch":
        """Resolve which branch an operation should use - all branches are pre-allocated."""
        if operation.id in self.operation_branches:
            branch = self.operation_branches[operation.id]

            if (
                hasattr(branch, "metadata")
                and branch.metadata
                and branch.metadata.get("pending_context_inheritance")
            ):
                primary_dep_id = branch.metadata.get("inherit_from_operation")
                if primary_dep_id and primary_dep_id in self.results:
                    primary_branch = self.operation_branches.get(
                        primary_dep_id, self.session.default_branch
                    )

                    # Copy messages without creating a new branch to avoid locking.
                    if hasattr(branch, "_message_manager") and hasattr(
                        primary_branch, "_message_manager"
                    ):
                        branch._message_manager.messages.clear()
                        for msg in primary_branch._message_manager.messages:
                            if hasattr(msg, "clone"):
                                branch._message_manager.messages.append(msg.clone())
                            else:
                                branch._message_manager.messages.append(msg)

                    branch.metadata["pending_context_inheritance"] = False

                    if self.verbose:
                        logger.debug(
                            "Operation %s inherited context from %s",
                            str(operation.id)[:8],
                            str(primary_dep_id)[:8],
                        )

            return branch

        if self.verbose:
            logger.warning(
                "Operation %s using default branch (not pre-allocated)",
                str(operation.id)[:8],
            )

        if hasattr(self, "_default_branch") and self._default_branch:
            return self._default_branch
        return self.session.default_branch

    def _validate_edge_conditions(self):
        """Validate that all edge conditions are properly configured."""
        for edge in self.graph.internal_edges.values():
            if edge.condition is not None:
                from lionagi.protocols._concepts import Condition

                if not isinstance(edge.condition, Condition):
                    raise TypeError(
                        f"Edge {edge.id} has invalid condition type: {type(edge.condition)}. "
                        "Must be a Condition subclass or None."
                    )

                if not hasattr(edge.condition, "apply"):
                    raise AttributeError(f"Edge {edge.id} condition missing 'apply' method.")

    def _validate_execution_results(self, results: dict[str, Any]):
        """Validate execution results for consistency."""
        completed = set(results.get("completed_operations", []))
        skipped = set(results.get("skipped_operations", []))

        overlap = completed & skipped
        if overlap:
            raise ExecutionError(
                f"Operations {overlap} appear in both completed and skipped lists! "
                "This indicates a bug in edge condition handling."
            )

        for node in self.graph.internal_nodes.values():
            if isinstance(node, Operation) and node.id in skipped:
                if node.execution.status != EventStatus.SKIPPED:
                    if self.verbose:
                        logger.warning(
                            "Skipped operation %s has status %s instead of SKIPPED",
                            node.id,
                            node.execution.status,
                        )


def _extract_spawn_requests(response: Any, spawn_type: type) -> list[Any]:
    """Extract SpawnRequest instances from a response (direct, list, or BaseModel/dict field values)."""
    from pydantic import BaseModel

    found: list[Any] = []

    def _visit(x: Any, depth: int = 0) -> None:
        if x is None or depth > 4:
            return
        if isinstance(x, spawn_type):
            found.append(x)
            return
        if isinstance(x, list | tuple):
            for item in x:
                _visit(item, depth + 1)
            return
        if isinstance(x, BaseModel):
            for v in x.__dict__.values():
                _visit(v, depth + 1)
            return
        if isinstance(x, dict):
            for v in x.values():
                _visit(v, depth + 1)

    _visit(response)
    return found


class ReactiveExecutor(DependencyAwareExecutor):
    """Self-expanding DAG executor: running ops may emit SpawnRequests to grow the graph."""

    def __init__(
        self,
        *args: Any,
        spawn_type: type | None = None,
        node_builder: Any = None,
        max_spawn: int = 50,
        on_branch_created: Callable[[Any], None] | None = None,
        spawn_branch_setup: Callable[[Operation, Any], None] | None = None,
        on_op_complete: Callable[[Operation], None] | None = None,
        **kwargs: Any,
    ):
        super().__init__(*args, on_branch_created=on_branch_created, **kwargs)
        if spawn_type is None:
            from lionagi.protocols.flow_requests import SpawnRequest

            spawn_type = SpawnRequest
        self.spawn_type = spawn_type
        self.node_builder = node_builder
        self.max_spawn = max_spawn
        # CLI-workspace seam: called with (spawned_operation, cloned_branch)
        # right after a spawned node's branch is cloned, so a caller can
        # retarget a CLI-backed chat_model's writable workspace to that
        # spawn's own artifact dir (the clone otherwise inherits the emitter's).
        self.spawn_branch_setup = spawn_branch_setup
        # Fired once per node at the tail of _run_tracked, before that task
        # returns to the task group — the only race-free point for inject().
        self.on_op_complete = on_op_complete
        self._spawn_count = 0
        self._dropped_spawns: list[dict[str, Any]] = []
        self._running = False
        self._graph_lock = threading.Lock()
        self._seen_reqs: set[int] = set()
        self._seen_escalations: set[tuple[Any, ...]] = set()
        self._spawned_ids: set[Any] = set()
        self._result_sink: Any = None
        self._escalated_ids: set[Any] = {
            UUID(self.graph.internal_nodes[retry].metadata["escalated_from"])
            for retry in self._escalation_replacement.values()
        }

    async def execute(self) -> dict[str, Any]:
        if not self.graph.is_acyclic():
            raise OperationError("Graph must be acyclic for flow execution")
        self._validate_edge_conditions()
        await self._preallocate_all_branches()

        capacity = self.max_concurrent if self.max_concurrent is not None else UNLIMITED_CONCURRENCY
        self._limiter = CapacityLimiter(capacity)

        initial = [n for n in self.graph.internal_nodes.values() if isinstance(n, Operation)]
        self._running = True
        observer = self.session.observer
        from lionagi.protocols.flow_requests import EscalationRequest  # noqa: PLC0415

        self.session.observe(self.spawn_type, self._on_bus_spawn)
        self.session.observe(EscalationRequest, self._on_bus_escalation)
        try:
            async with create_task_group() as tg:
                self._tg = tg
                for node in initial:
                    self._announce_queued(node)
                    tg.start_soon(self._run_tracked, node)
        except (get_cancelled_exc_class(), KeyboardInterrupt, SystemExit):
            # Any entry point that announces must also sweep -- see the note
            # at the first of these. Hand-placed, so a new entry point repeats
            # it or leaves its announced operations queued forever.
            self._cancel_announced_unfinished()
            raise
        except BaseExceptionGroup as group:
            stopping = _stopping_error(group)
            if stopping is None:
                raise
            # Sweep, as the cancellation path above does -- a sibling held behind the limiter
            # never reaches its own terminal, so without the sweep it keeps "queued".
            self._cancel_announced_unfinished()
            raise stopping from stopping.__cause__
        finally:
            self._running = False
            self._tg = None
            observer.unobserve(self._on_bus_spawn)
            observer.unobserve(self._on_bus_escalation)

        completed_ops = self._completed_operation_ids()
        result = {
            "completed_operations": completed_ops,
            "operation_results": self.results,
            "final_context": self.context.content,
            "skipped_operations": list(self.skipped_operations),
            "failed_operations": list(self.failed_operations),
            "spawned_operations": self._spawn_count,
            # The roster of every node _accept_node actually accepted into
            # the graph -- distinct from spawned_operations, which is only a
            # running count and can't tell a caller which ids to reconcile
            # against its own outcome sets (a node that reached a terminal
            # status like CANCELLED with no result is still in this roster
            # even though it never lands in results/failed/skipped).
            "spawned_ids": list(self._spawned_ids),
            "escalated_operations": list(self._escalated_ids),
            "dropped_spawns": self._dropped_spawns,
            "operation_branches": self._operation_branch_ids(),
            **self._gate_result_fields(),
        }
        self._validate_execution_results(result)
        return result

    async def execute_stream(self):
        """Yield a FlowEvent the instant each operation completes."""
        if not self.graph.is_acyclic():
            raise OperationError("Graph must be acyclic for flow execution")
        self._validate_edge_conditions()
        await self._preallocate_all_branches()

        capacity = self.max_concurrent if self.max_concurrent is not None else UNLIMITED_CONCURRENCY
        self._limiter = CapacityLimiter(capacity)
        send, recv = anyio.create_memory_object_stream(math.inf)
        self._result_sink = send

        initial = [n for n in self.graph.internal_nodes.values() if isinstance(n, Operation)]
        observer = self.session.observer
        from lionagi.protocols.flow_requests import EscalationRequest  # noqa: PLC0415

        self.session.observe(self.spawn_type, self._on_bus_spawn)
        self.session.observe(EscalationRequest, self._on_bus_escalation)
        self._running = True

        driver_cancel_scope = CancelScope()
        driver_done = anyio.Event()
        driver_errors: list[BaseException] = []

        async def _driver():
            # Owns its own task group (entered/exited in THIS task). The
            # generator must not span a task group across `yield` — anyio forbids
            # it — so the driver runs detached and the generator only drains the
            # channel. Closing `send` on completion ends the consumer's loop.
            try:
                with driver_cancel_scope:
                    try:
                        async with create_task_group() as tg:
                            self._tg = tg
                            for node in initial:
                                self._announce_queued(node)
                                tg.start_soon(self._run_tracked, node)
                    except get_cancelled_exc_class():
                        # Any entry point that announces must also sweep -- see the
                        # note at the first of these. Hand-placed, so a new entry
                        # point repeats it or strands its announced operations.
                        self._cancel_announced_unfinished()
                        raise  # let driver_cancel_scope absorb our own cancellation
                    except BaseException as e:  # noqa: BLE001
                        driver_errors.append(e)
                    finally:
                        await send.aclose()
            finally:
                # Also when the driver task itself is cancelled from outside (the event loop
                # shutting down): a stream closed after that waits on this and would never end.
                driver_done.set()

        # The driver needs a detached task: the generator must outlive any single
        # anyio task-group scope, which is unsafe on Trio once the consumer can
        # close the generator early. See docs/internals/providers.md#flow-stream-driver-task.
        if sniffio.current_async_library() == "trio":
            import trio  # noqa: PLC0415

            trio.lowlevel.spawn_system_task(_driver)
        else:
            asyncio.ensure_future(_driver())
        try:
            async with recv:
                async for event in recv:
                    yield event
            await driver_done.wait()  # normal end: surface any driver exception
        finally:
            self._running = False
            self._tg = None
            self._result_sink = None
            observer.unobserve(self._on_bus_spawn)
            observer.unobserve(self._on_bus_escalation)
            if not driver_done.is_set():  # early break / consumer close: tear down
                driver_cancel_scope.cancel()
                with contextlib.suppress(get_cancelled_exc_class(), Exception):
                    await driver_done.wait()
        if driver_errors:
            # A refusal settles announced nodes the way the driver's own cancellation path
            # does: the driver stopped, so a node it announced and never reached is still owed
            # a terminal. An ordinary driver error is raised as itself and leaves them exactly
            # as the earlier code did -- the per-operation handlers own their own terminals,
            # and the nodes the driver never reached keep the "queued" they were announced
            # with, as a consumer closing the stream early leaves them too.
            refusal = _refusal(driver_errors[0])
            if refusal is not None:
                self._cancel_announced_unfinished()
            raise refusal or driver_errors[0]

    async def _run_tracked(self, node: Operation) -> None:
        restored = self._admission is not None and node.execution.status in Event._TERMINAL_STATUSES
        token = _CURRENT_OP.set(node)
        try:
            await self._execute_operation(node, self._limiter)
        finally:
            _CURRENT_OP.reset(token)
        if restored or (self._admission is not None and node.id in self._admission.deferred):
            return
        if self._result_sink is not None:
            self._result_sink.send_nowait(self._make_event(node))
        from lionagi.protocols.flow_requests import EscalationRequest  # noqa: PLC0415

        for req in _extract_spawn_requests(self.results.get(node.id), self.spawn_type):
            self._inject_request(req, emitter=node)
        for req in _extract_spawn_requests(self.results.get(node.id), EscalationRequest):
            self._schedule_escalation(req, emitter=node)

        if self.on_op_complete is not None:
            # Best-effort, and still inside the task group tracking this
            # coroutine — a caller's inject() here is never rejected.
            try:
                self.on_op_complete(node)
            except Exception as e:  # noqa: BLE001
                logger.warning("on_op_complete callback raised for %s: %s", str(node.id)[:8], e)

    def _make_event(self, node: Operation) -> FlowEvent:
        if node.id in self.skipped_operations:
            status = "skipped"
        elif node.execution.status == EventStatus.CANCELLED:
            status = "cancelled"
        elif node.execution.status == EventStatus.FAILED:
            status = "failed"
        else:
            status = "completed"
        name, _ = self._display_name(node)
        return FlowEvent(
            operation_id=str(node.id),
            name=name,
            status=status,
            result=self.results.get(node.id),
            spawned=node.id in self._spawned_ids,
        )

    async def _on_bus_spawn(self, req: Any, _ctx: Any) -> None:
        if not self._running:
            return
        self._inject_request(req, emitter=_CURRENT_OP.get())

    async def _on_bus_escalation(self, req: Any, _ctx: Any) -> None:
        if not self._running:
            return
        self._schedule_escalation(req, emitter=_CURRENT_OP.get())

    def _schedule_escalation(self, req: Any, *, emitter: Operation | None) -> None:
        """Consume an EscalationRequest/help signal. An explicit
        ``context["route"]`` always wins; otherwise the route follows
        ``urgency`` — "blocked" defaults to "higher_tier" (retry), "fyi"
        defaults to "notify" (no retry; the emitter's completion is untouched)."""
        if id(req) in self._seen_reqs:
            return
        self._seen_reqs.add(id(req))

        context = getattr(req, "context", {}) or {}
        urgency = getattr(req, "urgency", "blocked")
        default_route = "higher_tier" if urgency == "blocked" else "notify"
        route = context.get("route", default_route)

        reason = getattr(req, "reason", "")
        emitter_id = emitter.id if emitter is not None else None
        try:
            context_key = json.dumps(context, sort_keys=True, separators=(",", ":"), default=repr)
        except (TypeError, ValueError):
            context_key = repr(context)
        dedupe_key = (emitter_id, reason, urgency, route, context_key)
        if dedupe_key in self._seen_escalations:
            return
        self._seen_escalations.add(dedupe_key)

        op_id = str(emitter_id) if emitter_id is not None else ""
        name = self._display_name(emitter)[0] if emitter is not None else ""

        self._emit_node_escalated(op_id, name, reason, route, req)

        if route == "higher_tier" and emitter is not None and self._tg is not None:
            params = emitter.parameters if isinstance(emitter.parameters, dict) else {}
            original_instr = params.get("instruction", "")
            escalation_instr = f"[escalation] {reason}\nOriginal: {original_instr}"
            child_params = {
                **{k: v for k, v in params.items() if k != "instruction"},
                "instruction": escalation_instr,
            }
            child = create_operation(emitter.operation, parameters=child_params)
            child.metadata["escalated_from"] = op_id
            # Readable label for anything attributing this child's work back to the
            # node it retries (e.g. mirroring a CLI engine's transcript) — cheaper to
            # carry now than to re-derive `name` from a stale emitter reference later.
            child.metadata["escalated_from_name"] = name
            # Keep the human label separate from the join key: repeated retries
            # of the same node share a label but must remain individually
            # addressable by their own stable operation identity.
            child.metadata["display_name"] = f"{name} escalation retry"
            child.metadata["reference_id"] = str(child.id)
            # A node that escalates again is spliced after the retry that
            # already stands in for it, so the retries form one chain
            # (emitter -> retry 1 -> retry 2 -> former successors) and the
            # replacement map stays a chain too. Splicing after the emitter
            # a second time would put retry 2 between the emitter and retry
            # 1 while the map pointed the emitter's dependents at retry 2:
            # a dependent would then gate on retry 2's result although its
            # predecessor in the graph is retry 1.
            anchor_id = emitter_id
            while anchor_id in self._escalation_replacement:
                anchor_id = self._escalation_replacement[anchor_id]
            if self._accept_node(
                child,
                emitter_id=anchor_id,
                # The retry waits for the emitter to finish, and NodeSpawned
                # reports that dependency. Its branch source is selected
                # separately below.
                independent=False,
                splice_after_emitter=True,
                base_branch=self.operation_branches.get(emitter_id),
            ):
                self._escalation_replacement[anchor_id] = child.id
                self._escalated_ids.add(emitter_id)
                self._tg.start_soon(self._run_tracked, child)
        elif route == "notify":
            # Soft help signal: NodeEscalated already fired above for
            # observability; the node is NOT marked escalated (it still
            # completes on its own terms — orthogonal channel, not a
            # give-up/retry decision).
            pass
        else:
            if emitter_id is not None:
                self._escalated_ids.add(emitter_id)

    def _emit_node_escalated(
        self, op_id: str, name: str, reason: str, route: str, req: Any
    ) -> None:
        """Fire-and-forget NodeEscalated onto the session bus."""

        def _factory() -> "Signal":
            from lionagi.session.signal import NodeEscalated  # noqa: PLC0415

            return NodeEscalated(
                op_id=op_id,
                name=name,
                reason=reason,
                route=route,
                escalation_request=req,
            )

        self._emit_best_effort(_factory)

    def _record_dropped_spawn(
        self, reason: str, *, assignee: Any, emitter_id: Any, **extra: Any
    ) -> None:
        entry: dict[str, Any] = {"reason": reason, "assignee": assignee, "emitter_id": emitter_id}
        entry.update(extra)
        self._dropped_spawns.append(entry)

    def _inject_request(self, req: Any, *, emitter: Operation | None) -> bool:
        emitter_id = emitter.id if emitter is not None else None
        assignee = getattr(req, "assignee", None)
        if id(req) in self._seen_reqs:
            # The same req surfaced twice (bus emission + post-completion result
            # scan can both see it) — a de-dup, not a spawn failure; the first
            # sighting already ran.
            self._record_dropped_spawn("duplicate", assignee=assignee, emitter_id=emitter_id)
            return False
        self._seen_reqs.add(id(req))
        builder = self.node_builder or _default_node_builder
        try:
            child = builder(req, emitter)
        except Exception as e:
            logger.warning("spawn node_builder failed: %s", e)
            self._record_dropped_spawn(
                "builder_error", assignee=assignee, emitter_id=emitter_id, error=str(e)[:500]
            )
            return False
        if child is None:
            self._record_dropped_spawn("null_child", assignee=assignee, emitter_id=emitter_id)
            return False
        if self._accept_node(
            child, emitter_id=emitter_id, independent=getattr(req, "independent", False)
        ):
            self._tg.start_soon(self._run_tracked, child)
            return True
        return False

    def inject(
        self,
        operation: Operation,
        *,
        after: Operation | str | None = None,
        independent: bool = False,
    ) -> bool:
        """Schedule a pre-built operation into the running flow."""
        if not self._running or self._tg is None:
            logger.warning("inject() called while flow is not running; dropped")
            return False
        emitter_id = after.id if isinstance(after, Operation) else after
        if self._accept_node(operation, emitter_id=emitter_id, independent=independent):
            self._tg.start_soon(self._run_tracked, operation)
            return True
        return False

    def can_inject(self, count: int = 1) -> bool:
        """Return whether a batch can fit without exceeding the spawn cap."""
        if count < 0:
            raise ValueError("count must be non-negative")
        with self._graph_lock:
            return (
                self._running
                and self._tg is not None
                and self._spawn_count + count <= self.max_spawn
            )

    def _accept_node(
        self,
        child: Operation,
        *,
        emitter_id: Any,
        independent: bool,
        splice_after_emitter: bool = False,
        base_branch: Any = None,
    ) -> bool:
        with self._graph_lock:
            if self._spawn_count >= self.max_spawn:
                logger.warning(
                    "spawn cap (%d) reached; dropping injected op %s",
                    self.max_spawn,
                    str(child.id)[:8],
                )
                self._record_dropped_spawn(
                    "max_spawn_exceeded",
                    assignee=child.metadata.get("assignee"),
                    emitter_id=emitter_id,
                    op_id=str(child.id),
                )
                return False

            newly_added = self.graph.internal_nodes.get(child.id, None) is None
            if newly_added and child.metadata.get("inherit_context"):
                # An added operation never takes part in branch preallocation, so nothing
                # would give it the conversation it asks to inherit (ADR-0023 Amendment 3).
                logger.warning(
                    "rejected spawn %s: inherit_context is not honoured on an operation "
                    "added to a running graph",
                    str(child.id)[:8],
                )
                self._record_dropped_spawn(
                    "inherit_context",
                    assignee=child.metadata.get("assignee"),
                    emitter_id=emitter_id,
                    op_id=str(child.id),
                )
                return False
            if newly_added:
                if splice_after_emitter:
                    # An escalation retry replaces the emitter on every existing
                    # downstream path: emitter -> retry -> former successors.
                    # Graph.splice_after preserves each moved edge's condition,
                    # label, and properties while adding the parent link.
                    edges = self.graph.splice_after(emitter_id, child)
                    edges[0].label = ["escalation"]
                else:
                    self.graph.add_node(child)
                self.completion_events[child.id] = ConcurrencyEvent()

            edge = None
            if not splice_after_emitter and not independent and emitter_id is not None:
                edge = Edge(head=emitter_id, tail=child.id, label=["spawn"])
                self.graph.add_edge(edge)

            if not splice_after_emitter and not self.graph.is_acyclic():
                if edge is not None:
                    self.graph.remove_edge(edge)
                if newly_added:
                    self.graph.remove_node(child.id)
                    self.completion_events.pop(child.id, None)
                logger.warning("rejected spawn %s: would create a cycle", str(child.id)[:8])
                self._record_dropped_spawn(
                    "cycle",
                    assignee=child.metadata.get("assignee"),
                    emitter_id=emitter_id,
                    op_id=str(child.id),
                )
                return False

            if newly_added:
                self._spawn_count += 1
                self._spawned_ids.add(child.id)

        if newly_added:
            # Store edge info in metadata so on_progress callbacks can attach it
            # to node lifecycle signals.
            if emitter_id is not None and not independent:
                child.metadata["parent_id"] = str(emitter_id)
            self._assign_injected_branch(
                child,
                emitter_id,
                independent,
                base_branch=base_branch,
            )
            self._emit_node_spawned(child, emitter_id, independent)
            self._announce_queued(child)
        return True

    def _emit_node_spawned(self, child: Operation, emitter_id: Any, independent: bool) -> None:
        """Fire-and-forget NodeSpawned onto the session bus."""

        def _factory() -> "Signal":
            from lionagi.session.signal import NodeSpawned  # noqa: PLC0415

            instr = None
            params = child.parameters
            if isinstance(params, dict):
                instr = params.get("instruction")
            elif hasattr(params, "instruction"):
                instr = getattr(params, "instruction", None)

            return NodeSpawned(
                op_id=str(child.id),
                parent_id=str(emitter_id) if emitter_id is not None else None,
                independent=independent,
                assignee=child.metadata.get("assignee"),
                instruction=str(instr)[:512] if instr is not None else None,
            )

        self._emit_best_effort(_factory)

    def _assign_injected_branch(
        self,
        child: Operation,
        emitter_id: Any,
        independent: bool,
        *,
        base_branch: Any = None,
    ) -> None:
        base = None
        if child.branch_id:
            try:
                base = self.session.branches[child.branch_id]
            except Exception:
                base = None
        if base is None:
            base = base_branch
        if base is None and not independent and emitter_id is not None:
            base = self.operation_branches.get(emitter_id)
        if base is None:
            base = self.session.default_branch

        clone = base.clone(sender=self.session.id)
        self.session.include_branches(clone)
        if self._on_branch_created is not None:
            self._on_branch_created(clone)
        if self.spawn_branch_setup is not None:
            self.spawn_branch_setup(child, clone)
        self.operation_branches[child.id] = clone
        child.branch_id = clone.id


def _default_node_builder(req: Any, emitter: Operation | None) -> Operation:
    return create_operation(
        req.operation or "operate",
        parameters={"instruction": req.instruction},
    )


def _check_loop() -> None:
    """Says that 2.0.0 runs no flow under another event loop than asyncio's."""
    if (library := sniffio.current_async_library()) != "asyncio":
        warn_removed("flow-loop", passed_on=True, library=library)


async def flow(
    session: "Session",
    graph: "Graph",
    *,
    branch: "Branch" = None,
    context: dict[str, Any] | None = None,
    parallel: bool = True,
    max_concurrent: int | None = None,
    verbose: bool = False,
    alcall_params: AlcallParams | None = None,
    on_progress: Any = None,
    reactive: bool = False,
    spawn_type: type | None = None,
    node_builder: Any = None,
    max_spawn: int = 50,
    executor_ref: dict[str, Any] | None = None,
    on_branch_created: Callable[[Any], None] | None = None,
    spawn_branch_setup: Callable[[Operation, Any], None] | None = None,
    on_op_complete: Callable[[Operation], None] | None = None,
    needs_all_success: bool = False,
    merge_response_context: bool = True,
    on_operation_starting: Callable[[Operation], Awaitable[None]] | None = None,
    on_operation_ended: Callable[[Operation], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Execute a graph with dependency management and optional reactive
    self-expansion. Returns ``{completed_operations, operation_results,
    final_context, skipped_operations}``, plus ``spawned_operations``/
    ``escalated_operations``/``dropped_spawns`` when ``reactive=True`` — see
    docs/internals/core.md for the full return-shape and hook contracts.
    ``needs_all_success``, ``merge_response_context``, ``on_operation_starting``
    and ``on_operation_ended`` are the executor's (``DependencyAwareExecutor``).

    Raises ``StateCompatibilityRefused`` when the store refuses a write one of
    the operations made: that refusal is raised as itself, and no result is
    returned, so a refused write never reads as a flow that succeeded without
    persistence. An exception from ``on_operation_starting`` or ``on_operation_ended``
    is raised the same way."""
    _check_loop()

    if not parallel:
        max_concurrent = 1

    options = {
        "needs_all_success": needs_all_success,
        "merge_response_context": merge_response_context,
        "on_operation_starting": on_operation_starting,
        "on_operation_ended": on_operation_ended,
    }
    if reactive:
        executor = ReactiveExecutor(
            session=session,
            graph=graph,
            context=context,
            max_concurrent=max_concurrent,
            verbose=verbose,
            default_branch=branch,
            alcall_params=alcall_params,
            spawn_type=spawn_type,
            node_builder=node_builder,
            max_spawn=max_spawn,
            executor_ref=executor_ref,
            on_branch_created=on_branch_created,
            spawn_branch_setup=spawn_branch_setup,
            on_op_complete=on_op_complete,
            **options,
        )
    else:
        executor = DependencyAwareExecutor(
            session=session,
            graph=graph,
            context=context,
            max_concurrent=max_concurrent,
            verbose=verbose,
            default_branch=branch,
            alcall_params=alcall_params,
            executor_ref=executor_ref,
            on_branch_created=on_branch_created,
            **options,
        )
    if on_progress is not None:
        executor.on_progress = on_progress

    root = branch or session.default_branch
    if _over_runtime(session):
        return await session._run_flow(executor, root)

    placement = executor._placement_change_warning()
    if placement is not None:
        warnings.warn(placement, FutureWarning, stacklevel=_stacklevel_outside_flow_entry())

    if not _counts_calls(root):
        return await executor.execute()
    # One call on the Branch its root operations run on: the operations it dispatches there
    # are part of it, and a chat started on that Branch from outside the flow overlaps it.
    async with _IndependentCall(root):
        return await executor.execute()


async def flow_stream(
    session: "Session",
    graph: "Graph",
    *,
    branch: "Branch" = None,
    context: dict[str, Any] | None = None,
    max_concurrent: int | None = None,
    verbose: bool = False,
    alcall_params: AlcallParams | None = None,
    spawn_type: type | None = None,
    node_builder: Any = None,
    max_spawn: int = 50,
) -> AsyncIterator[FlowEvent]:
    """Yield FlowEvents as each operation completes; self-expanding via SpawnRequests."""
    _check_loop()
    executor = ReactiveExecutor(
        session=session,
        graph=graph,
        context=context,
        max_concurrent=max_concurrent,
        verbose=verbose,
        default_branch=branch,
        alcall_params=alcall_params,
        spawn_type=spawn_type,
        node_builder=node_builder,
        max_spawn=max_spawn,
    )
    root = branch or session.default_branch
    if _over_runtime(session):
        async with contextlib.aclosing(session._stream_flow(executor, root)) as events:
            async for event in events:
                yield event
        return
    placement = executor._placement_change_warning()
    if placement is not None:
        warnings.warn(placement, FutureWarning, stacklevel=_stacklevel_outside_flow_entry())
    if not _counts_calls(root):
        async for event in executor.execute_stream():
            yield event
        return
    # Counted from its first step until it ends or is closed; see flow(). The operations run in
    # the driver task the first step starts, which copies the context that step runs in, so
    # only that step runs inside the call.
    events = executor.execute_stream()
    async with _IndependentCall(root, stream=True) as call:
        try:
            first = await call.step(events)
        except StopAsyncIteration:
            return
        yield first
        async for event in events:
            yield event


def cleanup_flow_results(
    result: dict[str, Any], keep_only: list[str] | None = None
) -> dict[str, Any]:
    """Clean up flow results to reduce memory usage."""
    if not isinstance(result, dict) or "operation_results" not in result:
        return result

    if keep_only is not None:
        filtered_results = {
            op_id: res for op_id, res in result["operation_results"].items() if op_id in keep_only
        }
        result["operation_results"] = filtered_results
        result["completed_operations"] = [
            op_id for op_id in result.get("completed_operations", []) if op_id in keep_only
        ]
    else:
        result["operation_results"] = {}
        result["completed_operations"] = []

    return result
