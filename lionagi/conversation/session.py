"""`Session`, the Branches of one piece of work and what passes between them (ADR-0158 D8)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import UUID

from pydantic import Field, JsonValue, PrivateAttr, field_serializer

from lionagi._errors import ItemNotFoundError
from lionagi.ln import is_coro_func
from lionagi.protocols._concepts import Relational
from lionagi.protocols.generic import ID, Pile, Progression
from lionagi.protocols.graph.node import Node
from lionagi.protocols.messages import RoledMessage, SenderRecipient, System

from ._saved import made, stored
from .branch import Branch, run_store

if TYPE_CHECKING:
    from pandas import DataFrame

    from lionagi.hooks.bus import HookBus
    from lionagi.ln import AlcallParams
    from lionagi.operations.flow import (
        DependencyAwareExecutor,
        FlowEvent,
        ReactiveExecutor,
    )
    from lionagi.operations.node import Operation
    from lionagi.protocols.action.lion_tool import LionTool
    from lionagi.protocols.action.tool import FuncTool
    from lionagi.protocols.generic import Flow
    from lionagi.protocols.graph.graph import Graph
    from lionagi.protocols.memory import MemoryStore
    from lionagi.protocols.messages import Message
    from lionagi.runtime.runstore import RunStore
    from lionagi.session.exchange import Exchange
    from lionagi.session.observer import SessionObserver

__all__ = ("Session",)

_1X = "lionagi.session.session.Session"  # the class a Session saved by lionagi 1.x names


def _pile(branches: Iterable[Branch] = ()) -> Pile[Branch]:
    return Pile(collections=list(branches), item_type={Branch}, strict_type=False)


def _take_store(branch: Branch) -> None:
    """Gives an actor that was asked for before the first run, for a hook say, the store it would be made
    with now."""
    if branch._actor is not None and not branch._ran:
        from ._chat import store_of

        branch._actor.store = store_of(branch)


class Session(Node, Relational):
    """Branches that work together, one of them the default.

    Every Branch in a Session has the Session's observers, its gate and its hook bus, and its memory and its
    store of runs unless the Branch came with its own. Messages go between them by `send`, `sync` and
    `receive`, which no model sees. A Branch is in one Session at a time.

    `branches` are the ones to begin with, and `default_branch` the one an operation uses when none is named:
    the first of them when it is left out, and a new one when there is none. `store` keeps the record of every
    flow, and of what the Branches do in it and beside it, in memory when none is given.
    """

    _over_runtime: ClassVar[bool] = True  # which the flow 1.x shares asks the class

    branches: Pile[Branch] = Field(default_factory=_pile)
    default_branch: Branch | None = None
    name: str = "Session"
    user: SenderRecipient | None = None

    _exchange: Exchange = PrivateAttr()
    _observer: SessionObserver | None = PrivateAttr(None)
    _hooks: HookBus | None = PrivateAttr(None)
    _memory: MemoryStore | None = PrivateAttr(None)
    _store: RunStore | None = PrivateAttr(None)
    _operations: dict[str, Callable[..., Awaitable[Any]]] = PrivateAttr(default_factory=dict)

    def __init__(
        self,
        *,
        branches: Pile[Branch] | Iterable[Branch] | None = None,
        default_branch: Branch | None = None,
        exchange: Exchange | None = None,
        memory: MemoryStore | None = None,
        store: RunStore | None = None,
        **kwargs: Any,
    ) -> None:
        if branches is not None:
            kwargs["branches"] = branches if isinstance(branches, Pile) else _pile(branches)
        super().__init__(**kwargs)
        if exchange is None:
            from lionagi.session.exchange import Exchange

            exchange = Exchange()
        self._exchange = exchange
        self._memory = memory
        self._store = run_store(store)
        held = list(self.branches)
        if default_branch is None:
            default_branch = held[0] if held else Branch()
        self.include_branches([*held, default_branch])
        self.default_branch = default_branch

    @property
    def exchange(self) -> Exchange:
        """What carries the messages between the Branches."""
        return self._exchange

    @property
    def memory(self) -> MemoryStore:
        """What the Branches that came with no memory of their own remember together."""
        if self._memory is None:
            from lionagi.protocols.memory import InMemoryStore

            self._memory = InMemoryStore()
        return self._memory

    @property
    def store(self) -> RunStore:
        """The record of the flows here, and of the Branches that came with no store of their own."""
        if self._store is None:
            from lionagi.runtime.runstore import MemoryStore

            self._store = MemoryStore()
        return self._store

    @property
    def observer(self) -> SessionObserver:
        """Who tells the subscribers of each event, and asks the gate."""
        if self._observer is None:
            from lionagi.session.observer import SessionObserver

            self._observer = SessionObserver(session=self)
        return self._observer

    @property
    def hooks(self) -> HookBus:
        """The hook bus of every Branch here, made when first asked for."""
        if self._hooks is None:
            from lionagi.hooks import build_session_bus

            self._hooks = build_session_bus(observer=self.observer)
            for branch in self.branches:
                branch.attach_hook_bus(self._hooks)
        return self._hooks

    # --- the Branches -------------------------------------------------------------------------

    def include_branches(self, branches: Branch | Iterable[Branch]) -> None:
        """Takes in every one of `branches`, or none of them when one is in another Session."""
        given = [branches] if isinstance(branches, Branch) else list(branches)
        for branch in given:
            if not isinstance(branch, Branch):
                raise TypeError(f"a Session holds Branches, not a {type(branch).__name__}")
            if branch._owning_session_id not in (None, self.id):
                raise ValueError(
                    f"Branch {branch.id} is already owned by session {branch._owning_session_id}; call "
                    "remove_branch() on the owning session first to reparent it."
                )
        for branch in given:
            if branch not in self.branches:
                self.branches.include(branch)
            branch._owning_session_id = self.id
            branch.user = self.id
            branch._observer = self.observer
            if self._hooks is not None:
                branch.attach_hook_bus(self._hooks)
            if branch._memory is None:
                branch._memory = self.memory
            branch._store_from = lambda: self.store
            _take_store(branch)
            branch._operations = self._operations
            if not self.exchange.has(branch.id):
                self.exchange.register(branch.id)
            if self.default_branch is None:
                self.default_branch = branch

    async def ainclude_branches(self, branches: Branch | Iterable[Branch]) -> None:
        """`include_branches`, while no other task changes the Branches."""
        async with self.branches:
            self.include_branches(branches)

    def new_branch(
        self,
        system: System | JsonValue = None,
        system_sender: SenderRecipient | None = None,
        system_datetime: bool | str | None = None,
        user: SenderRecipient | None = None,
        name: str | None = None,
        messages: Pile[RoledMessage] | None = None,
        tools: FuncTool | LionTool | list[FuncTool | LionTool] | None = None,
        as_default_branch: bool = False,
        **kwargs: Any,
    ) -> Branch:
        """A new Branch in this Session. `kwargs` are the other arguments of `Branch`."""
        branch = Branch(
            system=system,
            system_sender=system_sender,
            system_datetime=system_datetime,
            user=user,
            name=name,
            messages=messages,
            tools=tools,
            **kwargs,
        )
        self.include_branches(branch)
        if as_default_branch:
            self.default_branch = branch
        return branch

    def get_branch(self, branch: ID.Ref | str, default: Any = ..., /) -> Branch:
        """The Branch of that id or, when there is none, the first of that name."""
        with contextlib.suppress(ItemNotFoundError, ValueError):
            return self.branches[ID.get_id(branch)]
        if isinstance(branch, str):
            for held in self.branches:
                if held.name == branch:
                    return held
        if default is ...:
            raise ItemNotFoundError(f"Branch '{branch}' not found.")
        return default

    def remove_branch(self, branch: ID.Ref) -> None:
        """Lets a Branch go, with its messages, its logs, its memory and the store its runs are in. It may
        join another Session."""
        uid = ID.get_id(branch)
        if uid not in self.branches:
            raise ItemNotFoundError(f"Branch {uid} does not exist.")
        gone = self.branches[uid]
        self.branches.exclude(gone)
        self.exchange.unregister(gone.id)
        gone._owning_session_id = None
        gone._observer = gone._store_from = None
        _take_store(gone)
        gone._operations = {}
        gone.attach_hook_bus(None)
        if gone.user == self.id:
            gone.user = None
        if self.default_branch is gone:
            self.default_branch = self.branches[0] if self.branches else None

    def split(self, branch: ID.Ref) -> Branch:
        """A clone of the Branch, in this Session."""
        clone = self.branches[branch].clone(sender=self.id)
        self.include_branches(clone)
        return clone

    async def asplit(self, branch: ID.Ref) -> Branch:
        """`split`, while no other task changes the Branches or the messages."""
        async with self.branches:
            clone = await self.branches[branch].aclone(sender=self.id)
            self.include_branches(clone)
            return clone

    def change_default_branch(self, branch: ID.Ref) -> None:
        self.default_branch = self.branches[branch]

    # --- operations by name, and flows of them ------------------------------------------------

    def register_operation(
        self, operation: str, func: Callable[..., Awaitable[Any]], *, update: bool = False
    ) -> None:
        """Gives the Branches here an async function as an operation of that name. A name that is taken is
        refused unless `update` is true."""
        if operation in self._operations and not update:
            raise ValueError(f"Operation '{operation}' is already registered.")
        if not is_coro_func(func):
            raise ValueError(f"Operation '{operation}' must be an async function.")
        self._operations[operation] = func

    def operation(self, name: str | None = None, *, update: bool = False) -> Callable[..., Any]:
        """`register_operation` as a decorator, by the function's own name when none is given."""

        def register(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
            self.register_operation(func.__name__ if name is None else name, func, update=update)
            return func

        return register

    async def run_operation(
        self, operation: str, *, branch: Branch | ID.Ref | None = None, **kwargs: Any
    ) -> Any:
        """One operation, by its name, on `branch` or the default one."""
        call = self._named_or_default(branch).get_operation(operation)
        if call is None:
            raise ValueError(f"Unknown operation: {operation!r}")
        return await call(**kwargs)

    def _named_or_default(self, branch: Branch | ID.Ref | None) -> Branch:
        branch = branch or self.default_branch
        return self.branches[branch] if isinstance(branch, str | UUID) else branch

    async def flow(
        self,
        graph: Graph,
        *,
        context: dict[str, Any] | None = None,
        parallel: bool = True,
        max_concurrent: int = 5,
        verbose: bool = False,
        default_branch: Branch | ID.Ref | None = None,
        alcall_params: AlcallParams | None = None,
        on_progress: Any = None,
        reactive: bool = False,
        spawn_type: type | None = None,
        node_builder: Any = None,
        max_spawn: int = 50,
        executor_ref: dict[str, Any] | None = None,
        on_branch_created: Callable[[Branch], None] | None = None,
        spawn_branch_setup: Callable[[Operation, Branch], None] | None = None,
        on_op_complete: Callable[[Operation], None] | None = None,
        needs_all_success: bool = False,
        merge_response_context: bool = True,
        on_operation_starting: Callable[[Operation], Awaitable[None]] | None = None,
        on_operation_ended: Callable[[Operation], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Runs the operations of a graph, each once those it depends on are over.

        An operation that names a Branch runs there. One that depends on others runs on a clone of the flow's
        Branch, `default_branch`, and so does each that depends on none when there are two or more of them and
        they can run at the same time. Operations on one Branch run one at a time. The flow holds its Branch
        until it is over: another call there waits.

        The flow is a run in `store` and each operation a step of it. What a clone says is told to no
        `on_turn`; its runs are in the store. The flow stops with a `StoreError` when a run cannot be recorded.
        """
        from lionagi.operations.flow import flow

        return await flow(
            session=self,
            graph=graph,
            branch=self._named_or_default(default_branch),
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

    def flow_stream(
        self,
        graph: Graph,
        *,
        context: dict[str, Any] | None = None,
        max_concurrent: int = 5,
        verbose: bool = False,
        default_branch: Branch | ID.Ref | None = None,
        alcall_params: AlcallParams | None = None,
        spawn_type: type | None = None,
        node_builder: Any = None,
        max_spawn: int = 50,
    ) -> AsyncGenerator[FlowEvent, None]:
        """`flow`, as an event for each operation when it is over. The flow does not wait for the program that
        reads them. Closing this before the end cancels it."""
        from lionagi.operations.flow import flow_stream

        return flow_stream(
            session=self,
            graph=graph,
            branch=self._named_or_default(default_branch),
            context=context,
            max_concurrent=max_concurrent,
            verbose=verbose,
            alcall_params=alcall_params,
            spawn_type=spawn_type,
            node_builder=node_builder,
            max_spawn=max_spawn,
        )

    async def _run_flow(self, executor: DependencyAwareExecutor, branch: Branch) -> dict[str, Any]:
        from ._flow import ran

        return await ran(self, branch, executor)

    def _stream_flow(
        self, executor: ReactiveExecutor, branch: Branch
    ) -> AsyncGenerator[FlowEvent, None]:
        from ._flow import streaming

        return streaming(self, branch, executor)

    # --- messages between them ----------------------------------------------------------------

    def register_participant(self, entity_id: UUID) -> Flow[Message, Progression]:
        """Gives something that is no Branch a mailbox here."""
        return self.exchange.register(entity_id)

    def send(
        self, sender: UUID, recipient: UUID | None, content: Any, channel: str | None = None
    ) -> Message:
        """Puts a message in the sender's outbox, for `recipient` or, when that is None, for everyone."""
        return self.exchange.send(sender, recipient, content, channel)

    def receive(self, owner_id: UUID, sender: UUID | None = None) -> list[Message]:
        """The delivered messages, from `sender` or from all, left where they are."""
        return self.exchange.receive(owner_id, sender)

    def pop_message(self, owner_id: UUID, sender: UUID) -> Message | None:
        """Takes the oldest delivered message from `sender` out of the mailbox."""
        return self.exchange.pop_message(owner_id, sender)

    async def collect(self, owner_id: UUID) -> int:
        """Delivers what one participant sent. Answers how many messages that was."""
        return await self.exchange.collect(owner_id)

    async def sync(self) -> int:
        """Delivers what everyone sent. Answers how many messages that was."""
        return await self.exchange.sync()

    # --- events -------------------------------------------------------------------------------

    def observe(
        self,
        *keys: type | Callable[..., Any] | Any,
        handler: Callable[..., Any] | None = None,
        role: str | None = None,
    ) -> Any:
        """Calls `handler` with every event that meets all of `keys`. A decorator when `handler` is left
        out."""
        return self.observer.observe(*keys, handler=handler, role=role)

    def route(self, condition: Callable[..., Any], *, into: str) -> SessionObserver:
        """Keeps the events that meet `condition` in the observer's list `into`."""
        return self.observer.route(condition, into=into)

    def gate(self, check: Callable[..., Any]) -> SessionObserver:
        """Asks `check` before every action of a Branch here. What it refuses does not happen."""
        return self.observer.gate(check)

    def clear_gate(self) -> SessionObserver:
        return self.observer.clear_gate()

    async def emit(self, event: Any) -> list[Any]:
        """Tells the subscribers of `event` and answers what they returned."""
        return await self.observer.emit(event)

    async def authorize(self, action: Any) -> bool:
        """Whether the gate lets `action` happen. Everything may, while there is none."""
        return await self.observer.authorize(action)

    # --- all the messages ---------------------------------------------------------------------

    def concat_messages(self, branches: Iterable[ID.Ref] | None = None) -> Pile[RoledMessage]:
        """The messages of `branches`, or of all of them when none are given, Branch after Branch and each
        message once."""
        chosen = list(self.branches if branches is None else branches)
        if any(branch not in self.branches for branch in chosen):
            raise ValueError("Branch does not exist.")
        found = {m.id: m for branch in chosen for m in self.branches[branch].messages}
        return Pile(collections=list(found.values()), item_type={RoledMessage}, strict_type=False)

    def to_df(self, branches: Iterable[ID.Ref] | None = None) -> DataFrame:
        """`concat_messages` as a table."""
        from lionagi.protocols.messages.base import MESSAGE_FIELDS

        return self.concat_messages(branches).to_df(columns=MESSAGE_FIELDS)

    # --- saving -------------------------------------------------------------------------------

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Session:
        """The Session `to_dict` wrote, by this version or by lionagi 1.x.

        Each Branch is read as `Branch.from_dict` reads it. The observers, the gate, the hooks, the memory,
        the store, the registered operations and the messages between Branches are not stored.
        """
        known = stored(cls, data, _1X)
        if isinstance(held := known.get("branches"), Mapping):
            branches = [Branch.from_dict(one) for one in held.get("collections") or ()]
            known["branches"] = Pile.from_dict(
                {**held, "collections": branches, "item_type": {Branch}}
            )
            if (default := known.get("default_branch")) is not None:
                known["default_branch"] = next((b for b in branches if str(b.id) == default), None)
        return made(cls, known)

    @field_serializer("user")
    def _write_user(self, user: Any) -> str | None:
        return None if user is None else str(user)

    @field_serializer("default_branch")
    def _write_default(self, branch: Branch | None) -> str | None:
        """Its id: the Branch itself is one of `branches`."""
        return None if branch is None else str(branch.id)
