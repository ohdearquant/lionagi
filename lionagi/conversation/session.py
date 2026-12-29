"""`Session`, the Branches of one piece of work and what they share (ADR-0158 D8)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import (
    JsonValue,
    PrivateAttr,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    field_serializer,
    model_serializer,
)

from lionagi._errors import ItemNotFoundError
from lionagi.ln import is_coro_func
from lionagi.ln._utils import quick_factory
from lionagi.ln.concurrency import Lock
from lionagi.protocols._concepts import Relational
from lionagi.protocols.generic import ID
from lionagi.protocols.graph.node import Node
from lionagi.protocols.messages import RoledMessage, SenderRecipient, System

from ._saved import made, stored
from .branch import Branch, run_store

if TYPE_CHECKING:
    from pandas import DataFrame

    from lionagi.ln import AlcallParams
    from lionagi.operations.flow import (
        DependencyAwareExecutor,
        FlowEvent,
        ReactiveExecutor,
    )
    from lionagi.operations.node import Operation
    from lionagi.protocols.action.lion_tool import LionTool
    from lionagi.protocols.action.tool import FuncTool
    from lionagi.protocols.graph.graph import Graph
    from lionagi.protocols.memory import MemoryStore
    from lionagi.runtime.actor import AfterFn, BeforeFn
    from lionagi.runtime.bus import Bus, Event, Handler
    from lionagi.runtime.runstore import RunStore

    from ._chat import BeforeModelFn

__all__ = ("Session",)

_1X = "lionagi.session.session.Session"  # the class a Session saved by lionagi 1.x names
_ANY = TypeAdapter(Any)


def _read_branches(value: Any) -> list[Branch]:
    """The Branches a Session was saved with: Branches or their dicts in order, or the saved form
    `{"collections": [...], "progression": {"order": [...]}}`, which lionagi 1.x wrote too."""
    if isinstance(value, Mapping):
        items = [
            b if isinstance(b, Branch) else Branch.from_dict(b)
            for b in value.get("collections") or ()
        ]
        order = value.get("order")
        if order is None and isinstance(progression := value.get("progression"), Mapping):
            order = progression.get("order")
        if order is not None:
            by_id = {b.id: b for b in items}
            ids = [ID.get_id(uid) for uid in order]
            if len(set(ids)) != len(ids) or set(ids) != set(by_id):
                raise ValueError("the saved order does not name the saved Branches, each once")
            items = [by_id[uid] for uid in ids]
        return items
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise TypeError(f"Branches, or their saved form, not {type(value).__name__}")
    return [b if isinstance(b, Branch) else Branch.from_dict(b) for b in value]


def _settle(branch: Branch) -> None:
    """Gives an actor that is there already what one made now would have: the hooks of the Session, who hears
    its bus and, before the first run, the store."""
    if branch._actor is not None:
        from ._chat import joined, store_of

        joined(branch)
        if not branch._ran:
            branch._actor.store = store_of(branch)


class Session(Node, Relational):
    """Branches that work together, one of them the default.

    Every Branch in a Session has the Session's hooks, `before`, `after` and `before_model`, is heard on its
    `bus`, and has its memory and its store of runs unless the Branch came with its own. A Branch is in one
    Session at a time; one Branch's answer reaches another as the `context` of its next call, or as an edge of
    a flow.

    `branches` are the ones to begin with, and `default_branch` the one an operation uses when none is named:
    the first of them when it is left out, and a new one when there is none. `store` keeps the record of every
    flow, and of what the Branches do in it and beside it, in memory when none is given.
    """

    default_branch: Branch | None = None
    name: str = "Session"
    user: SenderRecipient | None = None

    _branches: dict[UUID, Branch] = PrivateAttr({})
    # held while the Branches change, by a task that must not see them half changed
    _lock: Lock = PrivateAttr(default_factory=quick_factory(Lock))
    _shared: tuple[list[BeforeFn], list[AfterFn], list[BeforeModelFn]] = PrivateAttr()
    _bus: Bus | None = PrivateAttr(None)
    _memory: MemoryStore | None = PrivateAttr(None)
    _store: RunStore | None = PrivateAttr(None)
    _operations: dict[str, Callable[..., Awaitable[Any]]] = PrivateAttr({})

    def __init__(
        self,
        *,
        branches: Iterable[Branch] | None = None,
        default_branch: Branch | None = None,
        memory: MemoryStore | None = None,
        store: RunStore | None = None,
        **kwargs: Any,
    ) -> None:
        held = [] if branches is None else _read_branches(branches)
        super().__init__(**kwargs)
        self._shared = ([], [], [])
        self._memory = memory
        self._store = run_store(store)
        if default_branch is None:
            default_branch = held[0] if held else Branch()
        self.include_branches([*held, default_branch])
        self.default_branch = default_branch

    @property
    def branches(self) -> tuple[Branch, ...]:
        """The Branches, in the order they joined. `get_branch` finds one by its id or its name, and
        `include_branches`, `new_branch` and `remove_branch` change them."""
        return tuple(self._branches.values())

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
    def bus(self) -> Bus:
        """What happens on every Branch here, as events by kind. Each has the Branch's id as `branch` in its
        payload. `bus.events(pattern)` are the last ones, kept in memory alone."""
        if self._bus is None:
            from lionagi.runtime.bus import Bus

            self._bus = Bus()
        return self._bus

    @property
    def befores(self) -> list[BeforeFn]:
        """The functions given to `before`, in the order they are asked. Remove one to have it asked no more."""
        return self._shared[0]

    @property
    def afters(self) -> list[AfterFn]:
        """The functions given to `after`, in the order they are called."""
        return self._shared[1]

    @property
    def model_befores(self) -> list[BeforeModelFn]:
        """The functions given to `before_model`, in the order they are asked."""
        return self._shared[2]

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
            self._branches.setdefault(branch.id, branch)
            branch._owning_session_id = self.id
            branch.user = self.id
            branch._shared = self._shared
            branch._heard_by = self._hears(str(branch.id))
            if branch._memory is None:
                branch._memory = self.memory
            branch._store_from = lambda: self.store
            _settle(branch)
            branch._operations = self._operations
            if self.default_branch is None:
                self.default_branch = branch

    async def ainclude_branches(self, branches: Branch | Iterable[Branch]) -> None:
        """`include_branches`, while no other task changes the Branches."""
        async with self._lock:
            self.include_branches(branches)

    def new_branch(
        self,
        system: System | JsonValue = None,
        system_sender: SenderRecipient | None = None,
        system_datetime: bool | str | None = None,
        user: SenderRecipient | None = None,
        name: str | None = None,
        messages: Iterable[RoledMessage] | None = None,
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
        with contextlib.suppress(ValueError):
            if (held := self._branches.get(ID.get_id(branch))) is not None:
                return held
        if isinstance(branch, str):
            for held in self.branches:
                if held.name == branch:
                    return held
        if default is ...:
            raise ItemNotFoundError(f"Branch '{branch}' not found.")
        return default

    def remove_branch(self, branch: ID.Ref) -> None:
        """Lets a Branch go, with its messages, its logs, its memory and the store its runs are in, and without
        the Session's hooks. It may join another Session."""
        uid = ID.get_id(branch)
        if uid not in self._branches:
            raise ItemNotFoundError(f"Branch {uid} does not exist.")
        gone = self._branches.pop(uid)
        gone._owning_session_id = None
        gone._shared = ([], [], [])
        gone._store_from = gone._heard_by = None
        _settle(gone)
        gone._operations = {}
        if gone.user == self.id:
            gone.user = None
        if self.default_branch is gone:
            self.default_branch = next(iter(self._branches.values()), None)

    def split(self, branch: ID.Ref) -> Branch:
        """A clone of the Branch, in this Session."""
        clone = self.get_branch(branch).clone(sender=self.id)
        self.include_branches(clone)
        return clone

    async def asplit(self, branch: ID.Ref) -> Branch:
        """`split`, while no other task changes the Branches or the messages."""
        async with self._lock:
            clone = await self.get_branch(branch).aclone(sender=self.id)
            self.include_branches(clone)
            return clone

    def change_default_branch(self, branch: ID.Ref) -> None:
        self.default_branch = self.get_branch(branch)

    # --- operations by name, and flows of them ------------------------------------------------

    def register_operation(
        self, operation: str, func: Callable[..., Awaitable[Any]], *, update: bool = False
    ) -> None:
        """Gives the Branches here an async function as an operation of that name. A name that is taken is
        refused unless `update` is true, and one that `Branch` itself has is always refused."""
        if hasattr(Branch, operation) or operation in Branch.model_fields:
            raise ValueError(
                f"Operation '{operation}' would never run: Branch has that name itself. Use another."
            )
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
        return self.get_branch(branch) if isinstance(branch, str | UUID) else branch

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
        `on_turn`; its runs are in the store. The flow stops when the store raises a `StoreError`.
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

    # --- hooks and events ---------------------------------------------------------------------

    def before(self, fn: BeforeFn) -> BeforeFn:
        """`Branch.before` for every Branch here, those that join later and the clones of them included. It is
        asked ahead of a Branch's own."""
        self.befores.append(fn)
        return fn

    def after(self, fn: AfterFn) -> AfterFn:
        """`Branch.after` for every Branch here, ahead of a Branch's own."""
        self.afters.append(fn)
        return fn

    def before_model(self, fn: BeforeModelFn) -> BeforeModelFn:
        """`Branch.before_model` for every Branch here, those that join later and the clones of them included. It
        is asked ahead of a Branch's own."""
        self.model_befores.append(fn)
        return fn

    def on(self, pattern: str) -> Callable[[Handler], Handler]:
        """Calls the function it decorates with each event whose kind matches: a kind, the beginning of kinds up
        to a dot, such as `command.`, or `*`. An async one is not waited for. `bus.drain` waits."""
        return self.bus.on(pattern)

    def _hears(self, branch: str) -> Callable[[Event], None]:
        def forward(event: Event) -> None:
            self.bus.emit(event.kind, **{**event.payload, "branch": branch})

        return forward

    # --- all the messages ---------------------------------------------------------------------

    def concat_messages(self, branches: Iterable[ID.Ref] | None = None) -> tuple[RoledMessage, ...]:
        """The messages of `branches`, or of all of them when none are given, Branch after Branch and each
        message once."""
        chosen = self.branches if branches is None else [self._held(b) for b in branches]
        found = {m.id: m for branch in chosen for m in branch.messages}
        return tuple(found.values())

    def _held(self, branch: ID.Ref) -> Branch:
        with contextlib.suppress(ValueError):
            if (held := self._branches.get(ID.get_id(branch))) is not None:
                return held
        raise ValueError("Branch does not exist.")

    def to_df(self, branches: Iterable[ID.Ref] | None = None) -> DataFrame:
        """`concat_messages` as a table."""
        import pandas as pd

        from lionagi.protocols.messages.base import MESSAGE_FIELDS

        held = [m.to_dict() for m in self.concat_messages(branches)]
        frame = pd.DataFrame(held)
        return frame[list(MESSAGE_FIELDS)] if held else frame.reindex(columns=list(MESSAGE_FIELDS))

    # --- saving -------------------------------------------------------------------------------

    @model_serializer(mode="wrap")
    def _write(
        self, handler: SerializerFunctionWrapHandler, info: SerializationInfo
    ) -> dict[str, Any]:
        """The fields, and each Branch as `Branch.to_dict` writes it, in their order: in `to_dict`, `to_json` and
        `model_dump` alike."""
        data = handler(self)

        def chosen(value: Any) -> dict[str, Any]:
            """What pydantic leaves of it by `include` and `exclude`, which may name parts of a Branch."""
            return _ANY.dump_python(
                {"branches": value}, mode=info.mode, include=info.include, exclude=info.exclude
            )

        if chosen(None):
            mode = "json" if info.mode == "json" else "python"
            data |= chosen(
                {
                    "collections": [branch.to_dict(mode=mode) for branch in self.branches],
                    "progression": {"order": [str(branch.id) for branch in self.branches]},
                }
            )
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Session:
        """The Session `to_dict`, `to_json` or `model_dump` wrote, by this version or by lionagi 1.x.

        Each Branch is read as `Branch.from_dict` reads it. The hooks, the events, the memory, the
        store and the registered operations are not stored.
        """
        known = stored(cls, data, _1X)
        if (held := known.get("branches")) is not None:
            known["branches"] = branches = _read_branches(held)
            if isinstance(default := known.get("default_branch"), str | UUID):
                known["default_branch"] = next(
                    (b for b in branches if b.id == ID.get_id(default)), None
                )
        return made(cls, known, "branches")

    @field_serializer("user")
    def _write_user(self, user: Any) -> str | None:
        return None if user is None else str(user)

    @field_serializer("default_branch")
    def _write_default(self, branch: Branch | None) -> str | None:
        """Its id: the Branch itself is one of `branches`."""
        return None if branch is None else str(branch.id)
