# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Public session orchestration and graph-execution facade; new graph-execution surfaces must delegate through ``Session.flow``/the streaming kernel and include conformance coverage."""

import contextlib
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from lionagi.hooks.bus import HookBus

    from .observer import SessionObserver

from pydantic import (
    Field,
    JsonValue,
    PrivateAttr,
    TypeAdapter,
    ValidationError,
    field_serializer,
    model_validator,
)
from typing_extensions import Self

from lionagi._deprecation import REMOVAL_RELEASE
from lionagi._removed import (
    NEW_ON_BRANCH,
    check_call,
    check_flow,
    check_observed,
    warn_method,
    warn_removed,
)
from lionagi.protocols.memory import InMemoryStore, MemoryStore
from lionagi.protocols.types import (
    ID,
    MESSAGE_FIELDS,
    Graph,
    Node,
    Pile,
    Progression,
    Relational,
    RoledMessage,
    SenderRecipient,
    System,
)

from .._errors import ItemNotFoundError
from ..ln import lcall
from ..operations._overlap import _IndependentCall
from ..protocols.generic import Flow
from ..protocols.messages import Message
from .branch import Branch, OperationManager, Tool
from .exchange import Exchange

_EXCHANGE = TypeAdapter(Exchange)


class Session(Node, Relational):
    """Multi-branch conversation session with exchange, observer, and hook bus."""

    branches: Pile[Branch] = Field(
        default_factory=lambda: Pile(item_type={Branch}, strict_type=False)
    )
    default_branch: Any = Field(default=None, exclude=True)
    name: str = Field(default="Session")
    user: SenderRecipient | None = None
    _operation_manager: OperationManager = PrivateAttr(default_factory=OperationManager)
    _observer: Any = PrivateAttr(default=None)
    _hooks: Any = PrivateAttr(default=None)
    _memory: MemoryStore | None = PrivateAttr(default=None)
    _exchange: Exchange = PrivateAttr(default_factory=Exchange)

    def __init__(
        self,
        *,
        memory: MemoryStore | None = None,
        exchange: Exchange | None = None,
        **kwargs: Any,
    ):
        if exchange is not None:
            # The field of 1.5 took an Exchange, made one from its to_dict shape and refused anything else
            # when the Session was made, with the error a field gives. So does this.
            try:
                exchange = _EXCHANGE.validate_python(exchange)
            except ValidationError as error:
                raise ValidationError.from_exception_data(
                    type(self).__name__,
                    [
                        {
                            "type": detail["type"],
                            "loc": ("exchange", *detail["loc"]),
                            "input": detail["input"],
                            **({"ctx": detail["ctx"]} if "ctx" in detail else {}),
                        }
                        for detail in error.errors()
                    ],
                ) from None
        super().__init__(**kwargs)
        if exchange is not None:
            # A program that hands a Session its own Exchange keeps it, with the branches registered on it.
            warn_removed("exchange", name="Session.exchange")
            self._exchange = exchange
            for branch in self.branches:
                if not exchange.has(branch.id):
                    exchange.register(branch.id)
        # `_initialize_branches` may have lazily created + wired a store already;
        # an explicit store here overrides it and rewires branches holding the temp one.
        temp = self._memory
        if memory is not None:
            self._memory = memory
            if temp is not None and temp is not memory:
                for branch in self.branches:
                    if branch._memory is temp:
                        branch._memory = memory

    @field_serializer("user")
    def _serialize_user(self, value: SenderRecipient | None) -> JsonValue:
        if value is None:
            return None
        return str(value)

    async def ainclude_branches(self, branches: ID[Branch].ItemSeq):
        async with self.branches:
            self.include_branches(branches)

    def include_branches(self, branches: ID[Branch].ItemSeq):
        # Preflight the whole batch before mutating anything, so a rejected
        # branch never leaves earlier batch members claimed by this session.
        candidates = [branches] if isinstance(branches, Branch) else list(branches)
        for b in candidates:
            if b._owning_session_id is not None and b._owning_session_id != self.id:
                raise ValueError(
                    f"Branch {b.id} is already owned by session "
                    f"{b._owning_session_id}; call remove_branch() on the "
                    "owning session first to reparent it."
                )

        def _take_in_branch(branch: Branch):
            if branch not in self.branches:
                self.branches.include(branch)

            branch._owning_session_id = self.id
            branch.user = self.id
            branch._operation_manager = self._operation_manager
            branch._observer = self.observer
            if self._hooks is not None:
                branch.attach_hook_bus(self._hooks)
            if branch._memory is None:
                # First claim wins; reading self.memory lazily creates and
                # shares one store instance across every branch taken in.
                branch._memory = self.memory
            if not self._exchange.has(branch.id):
                self._exchange.register(branch.id)
            if self.default_branch is None:
                self.default_branch = branch

        for i in candidates:
            _take_in_branch(i)

    def register_operation(self, operation: str, func: Callable, *, update: bool = False):
        self._operation_manager.register(operation, func, update=update)
        if operation in NEW_ON_BRANCH:
            warn_removed("operation-name", passed_on=True, name=operation)

    def operation(self, name: str | None = None, *, update: bool = False):
        """Decorator to register a function as a named operation."""

        def decorator(func: Callable) -> Callable:
            operation_name = name if name is not None else func.__name__
            self.register_operation(operation_name, func, update=update)
            return func

        return decorator

    async def run_operation(
        self, operation: str, *, branch: Branch | ID.Ref | None = None, **kwargs: Any
    ) -> Any:
        """Invoke a registered or built-in branch operation by name."""
        b = branch or self.default_branch
        if isinstance(b, str | UUID):
            b = self.branches[b]
        meth = b.get_operation(operation)
        if meth is None:
            raise ValueError(f"Unknown operation: {operation!r}")
        check_call(b, operation, kwargs, passed_on=True)
        return await meth(**kwargs)

    @property
    def hooks(self) -> "HookBus":
        """Lazily-created per-session hook bus."""
        warn_method("Session.hooks")
        if self._hooks is None:
            from lionagi.hooks import build_session_bus

            self._hooks = build_session_bus(observer=self.observer)
            for branch in self.branches:
                branch.attach_hook_bus(self._hooks)
        return self._hooks

    @property
    def observer(self) -> "SessionObserver":
        """Lazily-created reactive event dispatcher."""
        warn_method("Session.observer")
        if self._observer is None:
            from .observer import SessionObserver

            self._observer = SessionObserver(session=self)
        return self._observer

    @property
    def memory(self) -> MemoryStore:
        """This session's memory store: explicit backend or lazily-created shared `InMemoryStore`. Read-only — only settable via the `memory=` constructor param."""
        if self._memory is None:
            self._memory = InMemoryStore()
        return self._memory

    def observe(
        self,
        *keys: type | Callable | Any,
        handler: Callable | None = None,
        role: str | None = None,
    ) -> Any:
        """Subscribe a handler to AND-composed conditions. Usable as a decorator."""
        check_observed(keys)
        return self.observer.observe(*keys, handler=handler, role=role)

    def route(self, condition: Callable, *, into: str) -> "SessionObserver":
        warn_method("Session.route")
        return self.observer.route(condition, into=into)

    def gate(self, check: Callable) -> "SessionObserver":
        """Set the pre-invoke gate; event filtering by this gate is deprecated.

        Filter observations with route predicates or subscribers instead.
        """
        warn_method("Session.gate")
        return self.observer.gate(check)

    def clear_gate(self) -> "SessionObserver":
        """Remove the governance gate; dispatch and authorize() allow everything again."""
        warn_method("Session.clear_gate")
        return self.observer.clear_gate()

    async def emit(self, event: Any) -> list[Any]:
        warn_method("Session.emit")
        return await self.observer.emit(event)

    async def authorize(self, action: Any) -> bool:
        """Pre-invoke governance gate. Allows when no gate is set."""
        warn_method("Session.authorize")
        return await self.observer.authorize(action)

    @model_validator(mode="after")
    def _initialize_branches(self) -> Self:
        # 2.0.0 gives them as a tuple, where an id is never in it (ADR-0162 D8).
        self.branches._said_as = "Session.branches"
        if self.default_branch is None:
            self.default_branch = Branch()
        if self.default_branch not in self.branches:
            self.branches.include(self.default_branch)
        if self.branches:
            self.include_branches(self.branches)
        return self

    def _lookup_branch_by_name(self, name: str) -> Branch | None:
        for branch in self.branches:
            if branch.name == name:
                return branch
        return None

    def get_branch(self, branch: ID.Ref | str, default: Any = ..., /) -> Branch:
        with contextlib.suppress(ItemNotFoundError, ValueError):
            id_ = ID.get_id(branch)
            return self.branches[id_]

        if isinstance(branch, str):
            if b := self._lookup_branch_by_name(branch):
                return b

        if default is ...:
            raise ItemNotFoundError(f"Branch '{branch}' not found.")
        return default

    def new_branch(
        self,
        system: System | JsonValue = None,
        system_sender: SenderRecipient = None,
        system_datetime: bool | str | None = None,
        user: SenderRecipient = None,
        name: str | None = None,
        messages: Pile[RoledMessage] = None,
        tools: Tool | Callable | list = None,
        as_default_branch: bool = False,
        **kwargs,
    ) -> Branch:
        params = {
            k: v
            for k, v in locals().items()
            if k not in ("self", "as_default_branch", "kwargs") and v is not None
        }
        branch = Branch(**params, **kwargs)  # type: ignore
        self.include_branches(branch)
        if as_default_branch:
            self.default_branch = branch
        return branch

    def remove_branch(
        self,
        branch: ID.Ref,
        delete: bool | None = None,
    ):
        if delete is not None:
            _warn_inert_param("remove_branch", "delete")

        branch = ID.get_id(branch)

        if branch not in self.branches:
            _s = str(branch) if len(str(branch)) < 10 else str(branch)[:10] + "..."
            raise ItemNotFoundError(f"Branch {_s}.. does not exist.")
        resolved_branch: Branch = self.branches[branch]

        self.branches.exclude(resolved_branch)
        self._exchange.unregister(resolved_branch.id)

        # Routing infra is session-owned: torn down so branch reverts to clean,
        # reparentable state. Branch data (messages/memory/logs) stays with it.
        resolved_branch._owning_session_id = None
        resolved_branch._observer = None
        # Routed through attach_hook_bus (not `branch._hooks = None`) so the
        # branch's handlers actually unregister from this session's bus.
        resolved_branch.attach_hook_bus(None)
        resolved_branch._operation_manager = OperationManager()
        if resolved_branch.user == self.id:
            resolved_branch.user = None

        if self.default_branch.id == resolved_branch.id:
            if not self.branches:
                self.default_branch = None
            else:
                self.default_branch = self.branches[0]

    async def asplit(self, branch: ID.Ref) -> Branch:
        async with self.branches:
            resolved_branch: Branch = self.branches[branch]
            # Use aclone, not the sync split path: aclone holds the message
            # snapshot lock across the clone, so a concurrent sync-thread message
            # removal cannot race the copy and raise KeyError mid-clone.
            branch_clone = await resolved_branch.aclone(sender=self.id)
            self.include_branches(branch_clone)
            return branch_clone

    def split(self, branch: ID.Ref) -> Branch:
        resolved_branch: Branch = self.branches[branch]
        branch_clone = resolved_branch.clone(sender=self.id)
        self.include_branches(branch_clone)
        return branch_clone

    def change_default_branch(self, branch: ID.Ref):
        branch = self.branches[branch]
        if not isinstance(branch, Branch):
            raise ValueError("Input value for branch is not a valid branch.")
        self.default_branch = branch

    @property
    def exchange(self) -> Exchange:
        warn_removed("exchange", name="Session.exchange")
        return self._exchange

    @exchange.setter
    def exchange(self, value: Exchange) -> None:
        # Not checked, as in 1.5: an Element does not validate an assignment.
        warn_removed("exchange", name="Session.exchange")
        self._exchange = value

    def register_participant(self, entity_id: UUID) -> Flow[Message, Progression]:
        warn_removed("exchange", name="Session.register_participant")
        return self._exchange.register(entity_id)

    def send(
        self,
        sender: UUID,
        recipient: UUID | None,
        content: Any,
        channel: str | None = None,
    ) -> Message:
        warn_removed("exchange", name="Session.send")
        return self._exchange.send(sender, recipient, content, channel)

    def receive(self, owner_id: UUID, sender: UUID | None = None) -> list[Message]:
        warn_removed("exchange", name="Session.receive")
        return self._exchange.receive(owner_id, sender)

    def pop_message(self, owner_id: UUID, sender: UUID) -> Message | None:
        warn_removed("exchange", name="Session.pop_message")
        return self._exchange.pop_message(owner_id, sender)

    async def collect(self, owner_id: UUID) -> int:
        warn_removed("exchange", name="Session.collect")
        return await self._exchange.collect(owner_id)

    async def sync(self) -> int:
        warn_removed("exchange", name="Session.sync")
        return await self._exchange.sync()

    def to_df(
        self,
        branches: ID.RefSeq = None,
        exclude_clone: bool | None = None,
        exclude_load: bool | None = None,
    ):
        if exclude_clone is not None:
            _warn_inert_param("to_df", "exclude_clone")
        if exclude_load is not None:
            _warn_inert_param("to_df", "exclude_load")
        out = self.concat_messages(branches=branches)
        return out.to_df(columns=MESSAGE_FIELDS)

    def concat_messages(
        self,
        branches: ID.RefSeq = None,
        exclude_clone: bool | None = None,
        exclude_load: bool | None = None,
    ) -> Pile[RoledMessage]:
        if exclude_clone is not None:
            _warn_inert_param("concat_messages", "exclude_clone")
        if exclude_load is not None:
            _warn_inert_param("concat_messages", "exclude_load")
        branches = list(self.branches if branches is None else branches)

        if any(i not in self.branches for i in branches):
            raise ValueError("Branch does not exist.")

        messages = lcall(
            branches,
            lambda x: list(self.branches[x].messages),
            input_unique=True,
            input_flatten=True,
            input_dropna=True,
            output_flatten=True,
            output_unique=True,
        )
        return Pile(collections=messages, item_type={RoledMessage}, strict_type=False)

    async def flow(
        self,
        graph: Graph,
        *,
        context: dict[str, Any] | None = None,
        parallel: bool = True,
        max_concurrent: int = 5,
        verbose: bool = False,
        default_branch: Branch | ID.Ref | None = None,
        alcall_params: Any = None,
        on_progress: Any = None,
        reactive: bool = False,
        spawn_type: type | None = None,
        node_builder: Any = None,
        max_spawn: int = 50,
        executor_ref: dict[str, Any] | None = None,
        on_branch_created: Callable[[Any], None] | None = None,
        spawn_branch_setup: Callable[[Any, Any], None] | None = None,
        on_op_complete: Callable[[Any], None] | None = None,
        needs_all_success: bool = False,
        merge_response_context: bool = True,
        on_operation_starting: Callable[[Any], Awaitable[None]] | None = None,
        on_operation_ended: Callable[[Any], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Execute a graph-based DAG workflow, optionally reactive (self-expanding).

        ``needs_all_success``, ``merge_response_context``, ``on_operation_starting`` and
        ``on_operation_ended`` are passed to the executor
        (``lionagi.operations.flow.DependencyAwareExecutor``).
        """
        from lionagi.operations.flow import flow

        check_flow("flow", locals())

        branch = default_branch or self.default_branch
        if isinstance(branch, str | UUID):
            branch = self.branches[branch]

        # Counted here as well as in flow(), so an overlap names the line that called this.
        counted = isinstance(branch, Branch)
        async with _IndependentCall(branch) if counted else contextlib.nullcontext():
            return await flow(
                session=self,
                graph=graph,
                branch=branch,
                context=context,
                parallel=parallel,
                max_concurrent=max_concurrent,
                verbose=verbose,
                alcall_params=alcall_params,
                on_progress=on_progress,
                reactive=reactive,
                spawn_type=spawn_type,
                node_builder=node_builder,
                max_spawn=max_spawn,
                executor_ref=executor_ref,
                on_branch_created=on_branch_created,
                spawn_branch_setup=spawn_branch_setup,
                on_op_complete=on_op_complete,
                needs_all_success=needs_all_success,
                merge_response_context=merge_response_context,
                on_operation_starting=on_operation_starting,
                on_operation_ended=on_operation_ended,
            )

    async def flow_stream(
        self,
        graph: Graph,
        *,
        context: dict[str, Any] | None = None,
        max_concurrent: int = 5,
        verbose: bool = False,
        default_branch: Branch | ID.Ref | None = None,
        alcall_params: Any = None,
        spawn_type: type | None = None,
        node_builder: Any = None,
        max_spawn: int = 50,
    ):
        """Stream graph execution, yielding a FlowEvent per completed op."""
        from lionagi.operations.flow import flow_stream

        check_flow("flow_stream", locals())

        branch = default_branch or self.default_branch
        if isinstance(branch, str | UUID):
            branch = self.branches[branch]

        events = flow_stream(
            session=self,
            graph=graph,
            branch=branch,
            context=context,
            max_concurrent=max_concurrent,
            verbose=verbose,
            alcall_params=alcall_params,
            spawn_type=spawn_type,
            node_builder=node_builder,
            max_spawn=max_spawn,
        )
        if not isinstance(branch, Branch):
            async for event in events:
                yield event
            return
        # Counted here as well as in flow_stream(), so an overlap names the consumer's line;
        # only the first step runs inside the call, as there.
        async with _IndependentCall(branch, stream=True) as call:
            try:
                first = await call.step(events)
            except StopAsyncIteration:
                return
            yield first
            async for event in events:
                yield event


def _warn_inert_param(method: str, name: str) -> None:
    import warnings

    warnings.warn(
        f"Session.{method}({name}=...) has no effect and is deprecated; "
        f"it will be removed in lionagi {REMOVAL_RELEASE}.",
        DeprecationWarning,
        stacklevel=3,
    )


__all__ = ("Session",)
